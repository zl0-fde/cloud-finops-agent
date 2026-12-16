"""Start the HTTP API from environment variables.

    python -m finops_agent.api.serve

This is the process the container runs. With no variables set it serves the
offline stack: scripted models, synthetic Gold data in DuckDB, SQLite files
under ``build/``. The personal edition sets three things:

    FINOPS_STORE_URL=postgresql://finops:...@postgres:5432/finops   # tables, checkpoints, memory
    FINOPS_MODEL_PROVIDER=anthropic                                  # with ANTHROPIC_API_KEY
    FINOPS_OTLP_ENDPOINT=http://phoenix:6006/v1/traces               # optional

| Variable | Default | Meaning |
|---|---|---|
| ``FINOPS_HOST`` / ``FINOPS_PORT`` | ``127.0.0.1`` / ``8000`` | Where to listen |
| ``FINOPS_GOLD_PATH`` | ``build/gold/small.duckdb`` | Synthetic Gold data; built if missing |
| ``FINOPS_AS_OF`` | ``2026-06-22`` | "Today". The synthetic data closes in May 2026 |
| ``FINOPS_STORE_URL`` | ``build/finops.db`` | Business tables: a SQLite file or ``postgresql://`` |
| ``FINOPS_CHECKPOINT_URL`` | with the store | Checkpoints, if they should live elsewhere |
| ``FINOPS_MEMORY_URL`` | with the store | Long-term memory, if it should live elsewhere |
| ``FINOPS_MODEL_PROVIDER`` | ``scripted`` | ``scripted``, ``anthropic`` or ``bedrock`` |
| ``FINOPS_DEMO_LOGIN`` | off | ``1`` adds the password-less ``/demo/login`` |
| ``FINOPS_OTLP_ENDPOINT`` | off | Send traces to an OTLP/HTTP collector (Phoenix) |
| ``FINOPS_WEB_DIR`` | ``web/dist`` if built | The React UI build, served at ``/`` |

"Today" is fixed on purpose: the synthetic data ends at a known month, and with
the real date every "last month" would point at a month that has no data. Set
``FINOPS_AS_OF=system`` to use the real clock.

No secret is read here. The Claude API key is read by the SDK from
``ANTHROPIC_API_KEY``; it is never logged, returned or stored.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from finops_agent.agents.factory import build_models
from finops_agent.api.app import create_app
from finops_agent.observability.export import configure_export_from_env
from finops_agent.persistence.store import is_postgres_url
from finops_agent.runtime.local import LocalRuntime, build_local_runtime
from finops_agent.synthetic.gold import GOLD_MODEL_VERSION, GoldConfig, build_gold, gold_version

DEFAULT_AS_OF = "2026-06-22"
DEFAULT_GOLD = "build/gold/small.duckdb"
DEFAULT_STORE = "build/finops.db"


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class ServeSettings:
    host: str
    port: int
    gold_path: Path
    as_of: str | None  # None: the real clock
    store_url: str
    checkpoint_url: str | None
    memory_url: str | None
    demo_login: bool
    web_dir: Path | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ServeSettings:
        env = os.environ if env is None else env
        as_of = (env.get("FINOPS_AS_OF") or DEFAULT_AS_OF).strip()
        store_url = (env.get("FINOPS_STORE_URL") or DEFAULT_STORE).strip()
        checkpoint_url = (env.get("FINOPS_CHECKPOINT_URL") or "").strip() or None
        memory_url = (env.get("FINOPS_MEMORY_URL") or "").strip() or None
        if not is_postgres_url(store_url):
            # SQLite: one file each, next to the business tables, so a restart of
            # the process keeps paused threads and memory too.
            folder = Path(store_url.removeprefix("sqlite:///")).parent
            checkpoint_url = checkpoint_url or str(folder / "checkpoints.sqlite")
            memory_url = memory_url or str(folder / "memory.sqlite")
        return cls(
            host=(env.get("FINOPS_HOST") or "127.0.0.1").strip(),
            port=int(env.get("FINOPS_PORT") or 8000),
            gold_path=Path((env.get("FINOPS_GOLD_PATH") or DEFAULT_GOLD).strip()),
            as_of=None if as_of.lower() == "system" else as_of,
            store_url=store_url,
            checkpoint_url=checkpoint_url,
            memory_url=memory_url,
            demo_login=_flag(env.get("FINOPS_DEMO_LOGIN")),
            web_dir=_web_dir(env.get("FINOPS_WEB_DIR")),
        )


def _web_dir(value: str | None) -> Path | None:
    """The UI build to serve: the given folder, else ``web/dist`` if it was built."""
    folder = Path(value.strip()) if value and value.strip() else Path("web/dist")
    return folder if (folder / "index.html").is_file() else None


def ensure_gold(path: Path) -> Path:
    """Build the synthetic Gold data if the file is missing or from an older generator."""
    found = gold_version(path)
    if found != GOLD_MODEL_VERSION:
        if found is not None:
            path.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        build_gold(path, GoldConfig.small())
    return path


def build_runtime(settings: ServeSettings, env: Mapping[str, str] | None = None) -> LocalRuntime:
    env = os.environ if env is None else env
    configure_export_from_env(env)
    provider = (env.get("FINOPS_MODEL_PROVIDER") or "scripted").strip().lower()
    return build_local_runtime(
        ensure_gold(settings.gold_path),
        as_of=settings.as_of,
        store_url=settings.store_url,
        checkpoint_path=settings.checkpoint_url,
        memory_path=settings.memory_url,
        models=None if provider == "scripted" else build_models(env),
    )


def create_served_app(env: Mapping[str, str] | None = None) -> FastAPI:
    """The app as the container serves it. The runtime is built when the app starts."""
    settings = ServeSettings.from_env(env)
    app = create_app(lambda: build_runtime(settings, env), demo_login=settings.demo_login)
    if settings.web_dir is not None:
        # Mounted last, so every API route above keeps precedence over the files.
        app.mount("/", StaticFiles(directory=settings.web_dir, html=True), name="web")
    return app


def main() -> None:
    import uvicorn

    settings = ServeSettings.from_env()
    uvicorn.run(create_served_app(), host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
