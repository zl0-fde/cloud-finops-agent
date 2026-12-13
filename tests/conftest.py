"""Shared fixtures. Every test runs offline: no cloud calls, no model API calls."""

from __future__ import annotations

import socket
from datetime import date
from pathlib import Path

import pytest

from finops_agent.contracts import DataScope, Principal
from finops_agent.query_service.executor import DuckDBExecutor
from finops_agent.query_service.service import QueryService
from finops_agent.synthetic.gold import GoldConfig, build_gold

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_real_connect = socket.socket.connect


def _offline_connect(self: socket.socket, address, *args, **kwargs):
    host = address[0] if isinstance(address, tuple) else address
    if isinstance(host, str | bytes) and self.family in (socket.AF_INET, socket.AF_INET6):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in _LOOPBACK:
            raise RuntimeError(f"Tests are offline; blocked a connection to {name}")
    return _real_connect(self, address, *args, **kwargs)


@pytest.fixture(autouse=True, scope="session")
def offline_guard():
    """Fail any test that tries to reach a real network endpoint or AWS."""
    patcher = pytest.MonkeyPatch()
    patcher.setattr(socket.socket, "connect", _offline_connect)
    try:
        from botocore.httpsession import URLLib3Session
    except ImportError:
        pass
    else:

        def blocked(self, request):
            raise RuntimeError(f"Tests are offline; blocked an AWS call to {request.url}")

        patcher.setattr(URLLib3Session, "send", blocked)
    yield
    patcher.undo()


@pytest.fixture(scope="session")
def gold_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("gold") / "finops_gold.duckdb"
    build_gold(path, GoldConfig.small())
    return path


@pytest.fixture(scope="session")
def query_service(gold_path: Path):
    executor = DuckDBExecutor(gold_path)
    yield QueryService(executor)
    executor.close()


@pytest.fixture(scope="session")
def admin() -> Principal:
    return Principal(user_id="u-admin", role="admin", scope=DataScope(all_data=True))


@pytest.fixture(scope="session")
def after_may_close() -> date:
    return date(2026, 6, 22)
