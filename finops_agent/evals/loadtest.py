"""Load and cost test against a running API.

    python -m finops_agent.evals.loadtest --url http://127.0.0.1:8000 --requests 200 \
        --concurrency 10
    python -m finops_agent.evals.loadtest --url ... --enforce        # exit 1 if a target is missed

The questions follow the mix in docs/PROJECT_SPEC.md section 1: 35 % simple
lookups, 40 % comparisons and causes, 25 % optimization and policy, asked by the
demo users (the API needs FINOPS_DEMO_LOGIN=1; with an identity provider, pass
``--token`` instead). It reports, per kind of question (simple: lookup and policy;
multi_step: change and optimization):

- latency P50 / P95 / P99 against the targets: 10 s simple, 30 s multi-step (P95);
- statuses, errors and 429s (raise FINOPS_RATE_LIMIT_PER_MINUTE on the API first,
  or the limit is what gets measured);
- model tokens per request and, with ``--prices`` (the same JSON as
  FINOPS_MODEL_PRICES), estimated USD per request against the ~5 cent target.

With scripted models the numbers say how fast the system around the model is;
with real models they are the real latency and cost. Real models are billed:
estimate first with a small ``--requests``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

TARGET_P95 = {"simple": 10.0, "multi_step": 30.0}
TARGET_COST_USD = 0.05

# (weight, kind, user, question): the spec's mix of 35 / 40 / 25.
MIX: tuple[tuple[int, str, str, str], ...] = (
    (20, "simple", "omar.lim", "How much did PRJ-0102 spend in July 2025?"),
    (15, "simple", "fiona.tan", "What was the invoice cost of PRJ-0102 for 2026-05?"),
    (20, "multi_step", "mei.wong", "Why was Radiology Image Archive cheaper in May than in April?"),
    (20, "multi_step", "omar.lim",
     "How did the cost of PRJ-0102 change from March 2026 to April 2026?"),
    (10, "multi_step", "ravi.kumar", "How can we save money on PRJ-0103?"),
    (15, "simple", "mei.wong", "Who must approve a Savings Plan purchase?"),
)  # fmt: skip


def percentile(values: list[float], share: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(share * (len(ordered) - 1))))
    return ordered[index]


@dataclass
class Sample:
    kind: str
    seconds: float
    http_status: int
    status: str | None = None
    tokens: dict[str, dict[str, int]] = field(default_factory=dict)  # model -> in/out


def estimated_cost(sample: Sample, prices: dict[str, tuple[float, float]]) -> float | None:
    total = 0.0
    for model, counts in sample.tokens.items():
        price = prices.get(model)
        if price is None:
            return None  # a model without a price: no estimate rather than a wrong one
        total += (counts["input"] * price[0] + counts["output"] * price[1]) / 1_000_000
    return total


def summarise(samples: list[Sample], prices: dict[str, tuple[float, float]],
              elapsed: float) -> dict[str, Any]:  # fmt: skip
    report: dict[str, Any] = {
        "requests": len(samples),
        "elapsed_seconds": round(elapsed, 2),
        "throughput_per_second": round(len(samples) / elapsed, 2) if elapsed else 0.0,
        "http_status": {},
        "kinds": {},
        "targets_met": True,
    }
    for sample in samples:
        report["http_status"][str(sample.http_status)] = (
            report["http_status"].get(str(sample.http_status), 0) + 1
        )
    for kind in ("simple", "multi_step"):
        group = [s for s in samples if s.kind == kind]
        answered = [s for s in group if s.http_status == 200]
        latencies = [s.seconds for s in answered]
        costs = [c for c in (estimated_cost(s, prices) for s in answered) if c is not None]
        tokens = [sum(v["input"] + v["output"] for v in s.tokens.values()) for s in answered]
        p95 = percentile(latencies, 0.95)
        entry = {
            "requests": len(group),
            "answered": len(answered),
            "statuses": {},
            "latency_p50": round(percentile(latencies, 0.50), 3),
            "latency_p95": round(p95, 3),
            "latency_p99": round(percentile(latencies, 0.99), 3),
            "p95_target": TARGET_P95[kind],
            "p95_met": bool(latencies) and p95 <= TARGET_P95[kind],
            "tokens_per_request": round(statistics.mean(tokens), 1) if tokens else 0,
            "usd_per_request": round(statistics.mean(costs), 5) if costs else None,
        }
        for sample in answered:
            entry["statuses"][sample.status or "?"] = (
                entry["statuses"].get(sample.status or "?", 0) + 1
            )
        if costs:
            entry["cost_met"] = entry["usd_per_request"] <= TARGET_COST_USD
        report["kinds"][kind] = entry
        if group and not entry["p95_met"]:
            report["targets_met"] = False
        if entry.get("cost_met") is False:
            report["targets_met"] = False
    errors = sum(n for status, n in report["http_status"].items() if status != "200")
    report["error_rate"] = round(errors / len(samples), 4) if samples else 0.0
    if report["error_rate"] > 0.01:
        report["targets_met"] = False
    return report


async def _token_for(client: httpx.AsyncClient, user: str, cache: dict[str, str]) -> str:
    if user not in cache:
        response = await client.post("/demo/login", json={"user_id": user})
        response.raise_for_status()
        cache[user] = response.json()["access_token"]
    return cache[user]


async def run(url: str, requests: int, concurrency: int, token: str | None,
              seed: int = 7) -> tuple[list[Sample], float]:  # fmt: skip
    rng = random.Random(seed)
    weights = [item[0] for item in MIX]
    plan = [rng.choices(MIX, weights)[0] for _ in range(requests)]
    samples: list[Sample] = []
    tokens: dict[str, str] = {}
    queue: asyncio.Queue[tuple[int, str, str, str]] = asyncio.Queue()
    for item in plan:
        queue.put_nowait(item)

    async with httpx.AsyncClient(base_url=url, timeout=120.0, trust_env=False) as client:

        async def worker() -> None:
            while not queue.empty():
                _, kind, user, question = queue.get_nowait()
                bearer = token or await _token_for(client, user, tokens)
                started = time.perf_counter()
                response = await client.post(
                    "/v1/questions",
                    json={"question": question},
                    headers={"Authorization": f"Bearer {bearer}"},
                )
                sample = Sample(kind, time.perf_counter() - started, response.status_code)
                if response.status_code == 200:
                    body = response.json()
                    sample.status = body.get("status")
                    for call in body.get("model_calls", []):
                        entry = sample.tokens.setdefault(
                            call["model_id"], {"input": 0, "output": 0}
                        )
                        entry["input"] += int(call.get("input_tokens") or 0)
                        entry["output"] += int(call.get("output_tokens") or 0)
                samples.append(sample)

        started = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        return samples, time.perf_counter() - started


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load and cost test against a running API")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--token", default=None, help="a bearer token (identity provider mode)")
    parser.add_argument("--prices", default=None, help='{"model": [usd_in_per_M, usd_out_per_M]}')
    parser.add_argument("--output", default=None)
    parser.add_argument("--enforce", action="store_true", help="exit 1 if a target is missed")
    options = parser.parse_args(argv)
    prices = {m: (float(p[0]), float(p[1])) for m, p in json.loads(options.prices or "{}").items()}
    samples, elapsed = asyncio.run(
        run(options.url, options.requests, options.concurrency, options.token)
    )
    report = summarise(samples, prices, elapsed)
    text = json.dumps(report, indent=2)
    if options.output:
        with open(options.output, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 1 if options.enforce and not report["targets_met"] else 0


if __name__ == "__main__":
    sys.exit(main())
