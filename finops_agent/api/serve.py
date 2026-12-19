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
| ``FINOPS_GOLD_PATH`` | ``build/gold/small.duckdb`` | Gold data; synthetic, built if missing |
| ``FINOPS_GOLD_SYNTHETIC`` | ``1`` | ``0``: real bills (finops_agent.ingestion), never built |
| ``FINOPS_AS_OF`` | ``2026-06-22`` | "Today". The synthetic data closes in May 2026 |
| ``FINOPS_STORE_URL`` | ``build/finops.db`` | Business tables: a SQLite file or ``postgresql://`` |
| ``FINOPS_CHECKPOINT_URL`` | with the store | Checkpoints, if they should live elsewhere |
| ``FINOPS_MEMORY_URL`` | with the store | Long-term memory, if it should live elsewhere |
| ``FINOPS_MODEL_PROVIDER`` | ``scripted`` | ``scripted``, ``anthropic`` or ``bedrock`` |
| ``FINOPS_DEMO_LOGIN`` | off | ``1`` adds the password-less ``/demo/login`` |
| ``FINOPS_OTLP_ENDPOINT`` | off | Send traces to an OTLP/HTTP collector (Phoenix) |
| ``FINOPS_WEB_DIR`` | ``web/dist`` if built | The React UI build, served at ``/`` |
| ``FINOPS_OIDC_ISSUER`` | off | Sign in through this OpenID Connect provider (see below) |
| ``FINOPS_SIGNING_KEY_PATH`` | next to the store | Demo mode: the token signing key file |
| ``FINOPS_RATE_LIMIT_PER_MINUTE`` | ``30`` | Requests per user per minute (per worker) |
| ``FINOPS_DAILY_TOKEN_BUDGET`` | ``1000000`` | Model tokens per user per UTC day; 0 is no limit |

Signing in. Without ``FINOPS_OIDC_ISSUER`` the API runs in demo mode: it signs
tokens itself for the preset demo users (``/demo/login``, only with
``FINOPS_DEMO_LOGIN=1``), with a key kept in ``FINOPS_SIGNING_KEY_PATH`` so a
restart does not sign everybody out. With ``FINOPS_OIDC_ISSUER`` set, tokens come
from that provider and are checked against its published keys
(``FINOPS_OIDC_JWKS_URL``, by default ``<issuer>/.well-known/jwks.json``). The UI
signs in with the authorization code flow and PKCE, as ``FINOPS_OIDC_CLIENT_ID``
(a public client). ``FINOPS_OIDC_AUDIENCE`` is the audience the API accepts;
``FINOPS_JWT_USER_CLAIM`` and ``FINOPS_JWT_GROUPS_CLAIM`` name the claims that
carry the user id and the groups (``sub`` and ``groups`` by default). Demo
sign-in cannot be switched on together with a provider.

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
from finops_agent.identity.tokens import JwksVerifier, JwtVerifier
from finops_agent.observability.export import configure_export_from_env
from finops_agent.persistence.store import is_postgres_url
from finops_agent.runtime.guard import GuardSettings
from finops_agent.runtime.local import LocalRuntime, build_local_runtime
from finops_agent.synthetic.gold import (
    GOLD_MODEL_VERSION,
    GoldConfig,
    build_gold,
    gold_version,
    holds_ingested_data,
)
from finops_agent.ticketing.factory import tickets_from_env

DEFAULT_AS_OF = "2026-06-22"
DEFAULT_GOLD = "build/gold/small.duckdb"
DEFAULT_STORE = "build/finops.db"


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class OidcSettings:
    issuer: str
    audience: str
    jwks_url: str
    client_id: str
    scope: str
    user_claim: str
    groups_claim: str

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> OidcSettings | None:
        issuer = (env.get("FINOPS_OIDC_ISSUER") or "").strip().rstrip("/")
        if not issuer:
            return None
        client_id = (env.get("FINOPS_OIDC_CLIENT_ID") or "").strip()
        if not client_id:
            raise ValueError("FINOPS_OIDC_CLIENT_ID is required with FINOPS_OIDC_ISSUER")
        return cls(
            issuer=issuer,
            audience=(env.get("FINOPS_OIDC_AUDIENCE") or client_id).strip(),
            jwks_url=(env.get("FINOPS_OIDC_JWKS_URL") or f"{issuer}/.well-known/jwks.json").strip(),
            client_id=client_id,
            scope=(env.get("FINOPS_OIDC_SCOPE") or "openid profile email").strip(),
            user_claim=(env.get("FINOPS_JWT_USER_CLAIM") or "sub").strip(),
            groups_claim=(env.get("FINOPS_JWT_GROUPS_CLAIM") or "groups").strip(),
        )

    def verifier(self) -> JwtVerifier:
        return JwksVerifier(
            self.jwks_url,
            issuer=self.issuer,
            audience=self.audience,
            user_claim=self.user_claim,
            groups_claim=self.groups_claim,
        )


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
    signing_key_path: Path | None = None
    oidc: OidcSettings | None = None
    # False for real billing data: a missing Gold file is an error, never synthetic data.
    synthetic_gold: bool = True

    @property
    def auth_config(self) -> dict[str, str]:
        """What the UI needs to sign in. Public: no secret is in it."""
        if self.oidc is None:
            return {"mode": "demo" if self.demo_login else "none"}
        return {
            "mode": "oidc",
            "issuer": self.oidc.issuer,
            "client_id": self.oidc.client_id,
            "scope": self.oidc.scope,
            "audience": self.oidc.audience,
        }

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ServeSettings:
        env = os.environ if env is None else env
        as_of = (env.get("FINOPS_AS_OF") or DEFAULT_AS_OF).strip()
        store_url = (env.get("FINOPS_STORE_URL") or DEFAULT_STORE).strip()
        checkpoint_url = (env.get("FINOPS_CHECKPOINT_URL") or "").strip() or None
        memory_url = (env.get("FINOPS_MEMORY_URL") or "").strip() or None
        state_folder = Path((env.get("FINOPS_STATE_DIR") or "build").strip())
        if not is_postgres_url(store_url):
            # SQLite: one file each, next to the business tables, so a restart of
            # the process keeps paused threads and memory too.
            state_folder = Path(store_url.removeprefix("sqlite:///")).parent
            checkpoint_url = checkpoint_url or str(state_folder / "checkpoints.sqlite")
            memory_url = memory_url or str(state_folder / "memory.sqlite")
        oidc = OidcSettings.from_env(env)
        demo_login = _flag(env.get("FINOPS_DEMO_LOGIN"))
        if oidc is not None and demo_login:
            raise ValueError("FINOPS_DEMO_LOGIN cannot be on when FINOPS_OIDC_ISSUER is set")
        key = (env.get("FINOPS_SIGNING_KEY_PATH") or "").strip()
        return cls(
            host=(env.get("FINOPS_HOST") or "127.0.0.1").strip(),
            port=int(env.get("FINOPS_PORT") or 8000),
            gold_path=Path((env.get("FINOPS_GOLD_PATH") or DEFAULT_GOLD).strip()),
            as_of=None if as_of.lower() == "system" else as_of,
            store_url=store_url,
            checkpoint_url=checkpoint_url,
            memory_url=memory_url,
            demo_login=demo_login,
            web_dir=_web_dir(env.get("FINOPS_WEB_DIR")),
            signing_key_path=None if oidc else Path(key or state_folder / "keys" / "signing.pem"),
            oidc=oidc,
            synthetic_gold=(env.get("FINOPS_GOLD_SYNTHETIC") or "1").strip() != "0",
        )


def _web_dir(value: str | None) -> Path | None:
    """The UI build to serve: the given folder, else ``web/dist`` if it was built."""
    folder = Path(value.strip()) if value and value.strip() else Path("web/dist")
    return folder if (folder / "index.html").is_file() else None


def ensure_gold(path: Path, *, synthetic: bool = True) -> Path:
    """Build the synthetic Gold data if the file is missing or from an older generator.

    A file that holds months loaded from real billing exports is never replaced,
    and with ``synthetic=False`` nothing is ever built.
    """
    if not synthetic:
        if not path.exists():
            raise FileNotFoundError(
                f"No Gold data at {path}. Create it with: python -m finops_agent.ingestion "
                "init, then register and load (see deploy/README.md)"
            )
        return path
    if holds_ingested_data(path):
        return path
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
        ensure_gold(settings.gold_path, synthetic=settings.synthetic_gold),
        as_of=settings.as_of,
        store_url=settings.store_url,
        checkpoint_path=settings.checkpoint_url,
        memory_path=settings.memory_url,
        models=None if provider == "scripted" else build_models(env),
        verifier=settings.oidc.verifier() if settings.oidc else None,
        signing_key_path=settings.signing_key_path,
        guard=GuardSettings.from_env(env),
        tickets=tickets_from_env({**env, "FINOPS_STORE_URL": settings.store_url}),
    )


def create_served_app(env: Mapping[str, str] | None = None) -> FastAPI:
    """The app as the container serves it. The runtime is built when the app starts."""
    settings = ServeSettings.from_env(env)
    app = create_app(
        lambda: build_runtime(settings, env),
        demo_login=settings.demo_login,
        auth_config=settings.auth_config,
    )
    if settings.web_dir is not None:
        # Mounted last, so every API route above keeps precedence over the files.
        app.mount("/", StaticFiles(directory=settings.web_dir, html=True), name="web")
    return app


def main() -> None:
    import uvicorn

    from finops_agent.observability.logs import configure_logging

    configure_logging()
    settings = ServeSettings.from_env()
    workers = max(1, int(os.environ.get("FINOPS_WORKERS") or 1))
    uvicorn.run(
        # Several workers need an import string; each builds its own app and runtime.
        "finops_agent.api.serve:create_served_app" if workers > 1 else create_served_app(),
        factory=workers > 1,
        workers=workers,
        host=settings.host,
        port=settings.port,
        log_config=None,
        # Behind Caddy or a load balancer: trust its forwarded headers only from
        # the addresses in FORWARDED_ALLOW_IPS (uvicorn's own setting).
        proxy_headers=True,
        timeout_graceful_shutdown=30,
    )


if __name__ == "__main__":
    main()
