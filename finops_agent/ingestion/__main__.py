"""Real billing data into Gold.

    python -m finops_agent.ingestion init --gold data/finops.duckdb
    python -m finops_agent.ingestion register --departments d.csv --projects p.csv \\
        [--budgets b.csv]
    python -m finops_agent.ingestion load --provider AWS --period 2026-06 \\
        --export focus-aws-2026-06.csv --invoices invoices.csv [--fx-rates fx.csv] [--dry-run]

--gold defaults to FINOPS_GOLD_PATH. Exit code 0: done (or, with --dry-run,
would be). 1: a check or the reconciliation failed and nothing changed. 2: the
inputs could not be read. Reports are printed as JSON; --report also writes one.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

from finops_agent.clock import system_clock
from finops_agent.ingestion.loader import (
    IngestionError,
    IngestionSettings,
    _jsonable,
    load_month,
)
from finops_agent.ingestion.register import init_gold, load_register
from finops_agent.query_service.periods import business_today


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m finops_agent.ingestion")
    commands = parser.add_subparsers(dest="command", required=True)

    def gold(sub: argparse.ArgumentParser) -> None:
        default = os.environ.get("FINOPS_GOLD_PATH")
        sub.add_argument(
            "--gold", type=Path, default=Path(default) if default else None,
            required=default is None, help="the Gold DuckDB file (FINOPS_GOLD_PATH)",
        )  # fmt: skip
        sub.add_argument("--report", type=Path, help="also write the JSON report here")

    init = commands.add_parser("init", help="create an empty Gold file")
    gold(init)

    register = commands.add_parser("register", help="load departments, projects, budgets")
    gold(register)
    register.add_argument("--departments", type=Path, required=True)
    register.add_argument("--projects", type=Path, required=True)
    register.add_argument("--budgets", type=Path)
    register.add_argument("--dry-run", action="store_true", help="check only")

    load = commands.add_parser("load", help="load and publish one provider's billing month")
    gold(load)
    load.add_argument("--provider", required=True, help="AWS, AZURE or ONPREM")
    load.add_argument("--period", required=True, help="billing month, YYYY-MM")
    load.add_argument(
        "--export", type=Path, action="append", required=True,
        help="FOCUS export file (CSV or Parquet); repeat for a month split over files",
    )  # fmt: skip
    load.add_argument(
        "--invoices", type=Path, required=True,
        help="CSV: provider, billing_account_id, billing_period, currency, invoice_total",
    )  # fmt: skip
    load.add_argument(
        "--fx-rates", type=Path,
        help="CSV: billing_period, from_currency, rate[, rate_source] (to the reporting currency)",
    )  # fmt: skip
    load.add_argument("--as-of", type=date.fromisoformat, help="today's date (for tests)")
    load.add_argument("--dry-run", action="store_true", help="check and reconcile only")
    return parser


def _emit(data: dict[str, Any], report: Path | None) -> None:
    text = json.dumps(_jsonable(data), indent=2)
    print(text)
    if report:
        report.write_text(text + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    options = _parser().parse_args(argv)
    try:
        if options.command == "init":
            _emit({"created": str(init_gold(options.gold))}, options.report)
            return 0
        if options.command == "register":
            result = load_register(
                options.gold, departments=options.departments, projects=options.projects,
                budgets=options.budgets, dry_run=options.dry_run,
            )  # fmt: skip
            _emit(asdict(result), options.report)
            return 1 if result.errors else 0
        report = load_month(
            options.gold,
            provider=options.provider,
            period=options.period,
            exports=options.export,
            invoices=options.invoices,
            fx_rates=options.fx_rates,
            as_of=options.as_of or business_today(system_clock()),
            settings=IngestionSettings.from_env(),
            dry_run=options.dry_run,
        )
    except (IngestionError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    _emit(report.to_dict(), options.report)
    if report.errors and not report.dry_run:
        _notify_failure(report)
    return 1 if report.errors else 0


def _notify_failure(report: Any) -> None:
    """Tell finance through the notification outbox, when the app's store is configured."""
    url = os.environ.get("FINOPS_STORE_URL")
    if not url:
        return
    from finops_agent.notifications.service import notify_ingestion_failed
    from finops_agent.persistence.store import Store, create_store_engine

    notify_ingestion_failed(Store(create_store_engine(url)), report)


if __name__ == "__main__":
    sys.exit(main())
