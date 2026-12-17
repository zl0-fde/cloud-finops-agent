"""The load test's report: percentiles, costs only with prices, targets."""

import socket
import threading
import time

import uvicorn

from finops_agent.api.serve import create_served_app
from finops_agent.evals import loadtest
from finops_agent.evals.loadtest import Sample, estimated_cost, percentile, summarise


def test_percentiles_and_costs():
    assert percentile([], 0.95) == 0.0
    assert percentile(list(map(float, range(1, 101))), 0.95) == 95.0
    sample = Sample("simple", 1.0, 200, "completed", {"m": {"input": 1_000_000, "output": 100_000}})
    assert estimated_cost(sample, {"m": (3.0, 15.0)}) == 4.5
    assert estimated_cost(sample, {}) is None  # no price: no guess


def test_targets_and_error_rate():
    fast = [Sample("simple", 0.5, 200, "completed") for _ in range(50)]
    slow = [Sample("multi_step", 40.0, 200, "completed") for _ in range(50)]
    report = summarise(fast + slow, {}, 10.0)
    assert report["kinds"]["simple"]["p95_met"] and not report["kinds"]["multi_step"]["p95_met"]
    assert not report["targets_met"]
    errors = summarise(fast + [Sample("simple", 0.1, 429)] * 2, {}, 1.0)
    assert errors["error_rate"] > 0.01 and not errors["targets_met"]
    assert errors["http_status"] == {"200": 50, "429": 2}


def test_a_short_run_against_a_real_server(gold_path, tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_DEMO_LOGIN": "1",
        "FINOPS_WEB_DIR": str(tmp_path / "no-ui"),
        "FINOPS_RATE_LIMIT_PER_MINUTE": "1000",
    }
    server = uvicorn.Server(uvicorn.Config(create_served_app(env), host="127.0.0.1", port=port,
                                           log_level="warning"))  # fmt: skip
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(300):
            if server.started:
                break
            time.sleep(0.1)
        code = loadtest.main(["--url", f"http://127.0.0.1:{port}", "--requests", "12",
                              "--concurrency", "3", "--enforce"])  # fmt: skip
        assert code == 0
    finally:
        server.should_exit = True
        thread.join(timeout=10)
