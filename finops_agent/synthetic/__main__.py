"""Build the local Gold database: ``python -m finops_agent.synthetic``."""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from finops_agent.synthetic.gold import GoldConfig, build_gold

DEFAULT_PATH = Path("build/gold/finops_gold.duckdb")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate the synthetic Gold layer")
    parser.add_argument("--output", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--small", action="store_true", help="40 projects instead of 300")
    arguments = parser.parse_args()

    started = time.perf_counter()
    summary = build_gold(arguments.output, GoldConfig.small() if arguments.small else GoldConfig())
    elapsed = time.perf_counter() - started
    print(f"Wrote {summary.path} in {elapsed:.1f}s")
    for table, count in summary.row_counts.items():
        print(f"  {table:<28}{count:>10,}")


if __name__ == "__main__":
    main()
