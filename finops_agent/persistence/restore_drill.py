"""Checks that a restored backup is usable and is a true copy of the live data.

``deploy/restore-drill.sh restore`` loads the latest dump into a scratch database
(and unpacks the latest Gold backup); this module then compares it with the live
system, and ``restore-drill.sh drop`` removes the scratch copy:

    python -m finops_agent.persistence.restore_drill \\
        --restored postgresql://.../finops_restore_drill \\
        [--restored-gold /backups/.drill/gold.duckdb]

The live side comes from FINOPS_STORE_URL and FINOPS_GOLD_PATH. Checks:

- the restored database has every business table, at the live schema version
  or an earlier one that the migrations still upgrade;
- its audit trail verifies, and its latest audit hash is part of the live chain
  (so the backup is a real earlier state of this system, not some other copy);
- it has tasks and audit events if the live system had any before the backup;
- the restored Gold file opens, and every month it has published with the same
  snapshot as live adds up to the same totals.

Exit code 0: the drill passed. 1: a check failed (a notification is queued).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import duckdb
from sqlalchemy import func, inspect, select, text

from finops_agent.persistence import audit_chain
from finops_agent.persistence.migrate import upgrade


@dataclass
class DrillReport:
    ok: bool = True
    checks: list[dict[str, Any]] = field(default_factory=list)

    def record(self, name: str, ok: bool, detail: str) -> None:
        self.checks.append({"check": name, "ok": ok, "detail": detail})
        self.ok = self.ok and ok


def _version(engine: Any) -> str | None:
    if "alembic_version" not in inspect(engine).get_table_names():
        return None
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar()


def _count(engine: Any, table: Any) -> int:
    with engine.connect() as connection:
        return int(connection.execute(select(func.count()).select_from(table)).scalar() or 0)


def check_store(restored: Any, live: Any, report: DrillReport) -> None:
    from finops_agent.persistence.store import audit_events, metadata, tasks

    present = set(inspect(restored).get_table_names())
    missing = sorted(table for table in metadata.tables if table not in present)
    report.record(
        "tables", not missing,
        f"missing: {', '.join(missing)}" if missing else f"{len(metadata.tables)} tables present",
    )  # fmt: skip
    if missing:
        return

    restored_version, live_version = _version(restored), _version(live)
    report.record(
        "schema_version",
        restored_version is not None and restored_version <= (live_version or ""),
        f"restored {restored_version}, live {live_version}",
    )

    # The current code must be able to run on the restored copy (it is a scratch
    # database, so upgrading it in place is fine).
    try:
        upgrade(restored)
        report.record("migrations", True, f"upgraded to {_version(restored)}")
    except Exception as exc:  # noqa: BLE001 (any failure fails the drill)
        report.record("migrations", False, type(exc).__name__)
        return

    chain = audit_chain.verify(restored)
    report.record(
        "audit_chain", chain["ok"],
        f"{chain['checked']} events verified" if chain["ok"]
        else f"broken at event {chain['broken_at']}: {chain['reason']}",
    )  # fmt: skip
    anchor = chain.get("latest_hash")
    if anchor:
        with live.connect() as connection:
            found = connection.execute(
                select(func.count()).select_from(audit_events).where(audit_events.c.hash == anchor)
            ).scalar()
        report.record(
            "audit_anchor", bool(found),
            "the backup's latest audit event is in the live chain" if found
            else "the backup's latest audit event is not in the live chain: not this system's "
            "data, or the live trail was rewritten",
        )  # fmt: skip

    for name, table in (("tasks", tasks), ("audit_events", audit_events)):
        restored_rows, live_rows = _count(restored, table), _count(live, table)
        # A backup of a system in use is not empty. (Live may hold fewer rows than
        # the backup once retention has run, so the counts are not compared.)
        report.record(
            f"{name}_rows", restored_rows > 0 or live_rows == 0,
            f"restored {restored_rows}, live {live_rows}",
        )  # fmt: skip


def check_gold(restored: Path, live: Path, report: DrillReport) -> None:
    try:
        con = duckdb.connect(str(restored), read_only=True)
    except duckdb.Error as exc:
        report.record("gold_opens", False, type(exc).__name__)
        return
    try:
        con.execute(f"ATTACH '{str(live).replace(chr(39), chr(39) * 2)}' AS live (READ_ONLY)")
        same = con.execute(
            """
            SELECT r.provider, r.billing_period FROM gold.gold_publications r
            JOIN live.gold.gold_publications l
              ON l.provider = r.provider AND l.billing_period = r.billing_period
             AND l.snapshot_id = r.snapshot_id
            """
        ).fetchall()
        report.record("gold_opens", True, f"{len(same)} months published with the same snapshot")
        differing = con.execute(
            """
            WITH months AS (
              SELECT r.provider, r.billing_period FROM gold.gold_publications r
              JOIN live.gold.gold_publications l
                ON l.provider = r.provider AND l.billing_period = r.billing_period
               AND l.snapshot_id = r.snapshot_id
            ),
            restored AS (
              SELECT f.provider, f.billing_period, f.currency, SUM(f.billed_cost) AS total
              FROM gold.fact_finops_cost f JOIN months USING (provider, billing_period)
              GROUP BY ALL
            ),
            current AS (
              SELECT f.provider, f.billing_period, f.currency, SUM(f.billed_cost) AS total
              FROM live.gold.fact_finops_cost f JOIN months USING (provider, billing_period)
              GROUP BY ALL
            )
            SELECT DISTINCT coalesce(r.provider, c.provider), coalesce(r.billing_period,
                   c.billing_period)
            FROM restored r FULL JOIN current c
              ON c.provider = r.provider AND c.billing_period = r.billing_period
             AND c.currency = r.currency
            WHERE r.total IS DISTINCT FROM c.total
            ORDER BY 1, 2
            """
        ).fetchall()
        report.record(
            "gold_totals", not differing,
            "every shared month adds up to the live totals" if not differing
            else "different totals for " + ", ".join(f"{p} {m}" for p, m in differing),
        )  # fmt: skip
    except duckdb.Error as exc:
        report.record("gold_totals", False, type(exc).__name__)
    finally:
        con.close()


def run(
    restored_url: str,
    live_url: str,
    *,
    restored_gold: Path | None = None,
    live_gold: Path | None = None,
) -> DrillReport:
    from finops_agent.persistence.store import create_store_engine

    report = DrillReport()
    restored = create_store_engine(restored_url)
    live = create_store_engine(live_url)
    try:
        check_store(restored, live, report)
    finally:
        restored.dispose()
        live.dispose()
    if restored_gold is not None:
        if live_gold is None or not live_gold.exists():
            report.record("gold_opens", False, "no live Gold file to compare with")
        else:
            check_gold(restored_gold, live_gold, report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m finops_agent.persistence.restore_drill")
    parser.add_argument("--restored", required=True, help="URL of the restored database")
    parser.add_argument("--restored-gold", type=Path, help="the unpacked Gold backup")
    options = parser.parse_args(argv)
    live_url = os.environ.get("FINOPS_STORE_URL") or "build/finops.db"
    live_gold = os.environ.get("FINOPS_GOLD_PATH")
    report = run(
        options.restored, live_url, restored_gold=options.restored_gold,
        live_gold=Path(live_gold) if live_gold else None,
    )  # fmt: skip
    print(json.dumps(asdict(report)))
    if not report.ok:
        _notify(live_url, report)
    return 0 if report.ok else 1


def _notify(live_url: str, report: DrillReport) -> None:
    from datetime import UTC, datetime

    from finops_agent.persistence.store import Store, create_store_engine

    failed = [check for check in report.checks if not check["ok"]]
    Store(create_store_engine(live_url)).enqueue_notification(
        dedup_key=f"restore_drill:{datetime.now(UTC):%Y-%m-%d}",
        kind="restore_drill_failed",
        subject="The backup restore drill failed",
        body="The latest backup could not be restored as a usable copy:\n"
        + "\n".join(f"- {check['check']}: {check['detail']}" for check in failed)
        + "\nSee docs/runbook.md, 'Restore drill failed'.",
    )


if __name__ == "__main__":
    sys.exit(main())
