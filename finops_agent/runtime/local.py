"""Wires the whole agent together on one machine, with no cloud and no model API.

Each cloud component has a local stand-in behind the same interface: DuckDB for
Athena, in-process MCP servers for the tool services, an in-memory index for the
search cluster, a scripted reasoner for the models, SQLite for Postgres, and a
local key pair for the identity provider.

The same function assembles the personal edition: give it a ``postgresql://``
``store_url`` and real ``models`` and the business tables, the checkpoints and
the long-term memory are on Postgres and the models are Claude. Nothing else changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from finops_agent.agents.prompts import PROMPT_VERSION
from finops_agent.agents.reasoner import ModelRouter, Reasoner
from finops_agent.agents.scripted import ScriptedReasoner
from finops_agent.checks.business_rules import RULES_VERSION
from finops_agent.clock import Clock, fixed_clock, system_clock
from finops_agent.graph.state import Dependencies, Limits
from finops_agent.identity.directory import CallerAuthenticator, PermissionDirectory
from finops_agent.identity.seed import DemoUser, seed_access
from finops_agent.identity.tokens import JwtVerifier, LocalIssuer
from finops_agent.memory.user_memory import UserMemory
from finops_agent.observability.tracing import setup_local_tracing
from finops_agent.persistence.backends import Persistence, open_persistence
from finops_agent.persistence.store import Store
from finops_agent.query_service.executor import DuckDBExecutor
from finops_agent.query_service.mcp_server import build_query_server
from finops_agent.query_service.service import QueryService
from finops_agent.retrieval_service.bootstrap import KnowledgeBase, build_knowledge_base
from finops_agent.retrieval_service.documents import SourceDocument
from finops_agent.retrieval_service.mcp_server import build_knowledge_server
from finops_agent.runtime.guard import GuardSettings, UsageGuard
from finops_agent.runtime.service import AgentService
from finops_agent.runtime.versions import version_bundle
from finops_agent.ticketing.mcp_server import build_ticketing_server
from finops_agent.ticketing.tracker import TicketTracker
from finops_agent.tools.gateway import InMemoryEndpoint, ToolGateway


@dataclass
class LocalRuntime:
    service: AgentService
    issuer: LocalIssuer
    store: Store
    gateway: ToolGateway
    knowledge: KnowledgeBase
    tickets: TicketTracker
    # ScriptedReasoner by default (the offline evals queue faults on it).
    haiku: Reasoner
    sonnet: Reasoner
    router: ModelRouter
    memory: UserMemory
    clock: Clock
    _executor: DuckDBExecutor
    _persistence: Persistence
    gold_path: Path | None = None

    def token_for(self, user: DemoUser, **options: object) -> str:
        return self.issuer.issue(user.user_id, user.groups, **options)

    def ready(self) -> dict[str, bool]:
        """Whether each dependency answers now. Used by /readyz; never raises."""
        checks: dict[str, Any] = {
            "database": lambda: self.store.engine.connect().close(),
            "checkpoints": lambda: self._persistence.checkpointer.get_tuple(
                {"configurable": {"thread_id": "readiness-check", "checkpoint_ns": ""}}
            ),
            "memory": lambda: self._persistence.memory.get(("readiness",), "check"),
            "cost_data": lambda: self._executor_ready(),
            "document_index": lambda: self._index_ready(),
        }
        results: dict[str, bool] = {}
        for name, check in checks.items():
            try:
                outcome = check()
                results[name] = outcome is not False
            except Exception:
                results[name] = False
        return results

    def freshness(self) -> list[dict[str, Any]]:
        """How recent each source's cost data is, against its publication deadline."""
        if self.gold_path is None:
            return []
        from finops_agent.observability.freshness import data_freshness
        from finops_agent.query_service.periods import business_today

        return data_freshness(self.gold_path, business_today(self.clock()))

    def _executor_ready(self) -> bool:
        if self.gold_path is None:
            return True
        from finops_agent.synthetic.gold import gold_version

        found = gold_version(self.gold_path)
        return found not in (None, "unreadable")

    def _index_ready(self) -> bool:
        return bool(self.knowledge.service.index_version)

    def close(self) -> None:
        self.gateway.close()
        self._executor.close()
        self._persistence.close()

    def __enter__(self) -> LocalRuntime:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def build_local_runtime(
    gold_path: Path | str,
    *,
    as_of: str | date | None = None,
    store_url: str | Path | None = None,
    checkpoint_path: str | Path | None = None,
    memory_path: str | Path | None = None,
    limits: Limits | None = None,
    clock: Clock | None = None,
    documents: list[SourceDocument] | None = None,
    public_docs: Path | None = None,
    models: dict[str, Reasoner] | None = None,
    verifier: JwtVerifier | None = None,
    signing_key_path: str | Path | None = None,
    guard: GuardSettings | None = None,
    tickets: Any = None,
) -> LocalRuntime:
    """Build and start the local stack. ``as_of`` fixes "today" for demos and tests.

    ``store_url`` holds the business tables: in-memory SQLite when ``None``, a
    SQLite file, or a ``postgresql://`` URL. With Postgres, the checkpoints and the
    long-term memory go to the same database unless ``checkpoint_path`` /
    ``memory_path`` say otherwise (a path means a SQLite file; a URL another database).

    The knowledge base is built from the packaged synthetic documents unless
    ``documents`` is given. ``public_docs`` adds downloaded public pages from a
    local folder. ``models`` (``{"haiku": ..., "sonnet": ...}``, see
    ``agents/factory.py``) replaces the scripted models, e.g. with real Claude.
    """
    setup_local_tracing()
    clock = clock or (fixed_clock(as_of) if as_of else system_clock)
    persistence = open_persistence(
        store_url, checkpoint_url=checkpoint_path, memory_url=memory_path
    )
    store = persistence.store
    seed_access(store)
    issuer = LocalIssuer(key_path=signing_key_path)
    verifier = verifier or issuer.verifier()
    directory = PermissionDirectory(store)
    authenticator = CallerAuthenticator(verifier, directory)

    executor = DuckDBExecutor(gold_path)
    query_service = QueryService(executor)
    query_server = build_query_server(query_service, authenticator, clock)
    knowledge = build_knowledge_base(documents, public_docs=public_docs)
    knowledge_server = build_knowledge_server(knowledge.service, authenticator, clock)
    tickets = tickets if tickets is not None else TicketTracker()
    ticketing_server = build_ticketing_server(tickets, authenticator)
    gateway = ToolGateway(
        {
            "query": InMemoryEndpoint(query_server),
            "knowledge": InMemoryEndpoint(knowledge_server),
            "ticketing": InMemoryEndpoint(ticketing_server),
        },
        store=store,
    ).start()

    if models is None:
        haiku: Reasoner = ScriptedReasoner("scripted-haiku")
        sonnet: Reasoner = ScriptedReasoner("scripted-sonnet")
    else:
        haiku, sonnet = models["haiku"], models["sonnet"]
    router = ModelRouter({"haiku": haiku, "sonnet": sonnet})

    deps = Dependencies(
        gateway=gateway,
        router=router,
        store=store,
        directory=directory,
        clock=clock,
        limits=limits or Limits(),
        versions=lambda: version_bundle(
            {
                "prompt_version": PROMPT_VERSION,
                "models": router.model_ids(),
                "catalog_version": query_service.catalog.version,
                "index_version": knowledge.service.index_version,
                "embedding_model": knowledge.embedder.model_id,
                "rerank_model": knowledge.service.rerank_model,
                "rules_version": RULES_VERSION,
            }
        ),
    )
    service = AgentService(
        deps,
        verifier,
        persistence.checkpointer,
        store=persistence.memory,
        guard=UsageGuard(store, guard) if guard else None,
    )
    return LocalRuntime(
        service=service,
        issuer=issuer,
        store=store,
        gateway=gateway,
        knowledge=knowledge,
        tickets=tickets,
        haiku=haiku,
        sonnet=sonnet,
        router=router,
        memory=UserMemory(persistence.memory),
        clock=clock,
        _executor=executor,
        _persistence=persistence,
        gold_path=Path(gold_path),
    )
