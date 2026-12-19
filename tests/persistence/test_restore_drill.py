"""The restore drill: is a restored backup a usable, genuine copy of the live system?"""

from __future__ import annotations

import os
import shutil
import subprocess

import duckdb
import pytest
from sqlalchemy import text, update

from finops_agent.persistence.restore_drill import main, run
from finops_agent.persistence.store import Store, audit_events, create_store_engine


def live_store(path) -> Store:
    store = Store(create_store_engine(str(path)))
    for index in range(4):
        store.save_task(request_id=f"r{index}", thread_id="t", user_id="u", status="completed",
                        question="q")  # fmt: skip
        store.audit(f"r{index}", "u", "workflow", "step", {"n": index})
    return store


def checks(report) -> dict[str, bool]:
    return {check["check"]: check["ok"] for check in report.checks}


def test_a_copy_taken_earlier_passes_even_after_live_moved_on(tmp_path):
    live = live_store(tmp_path / "live.db")
    shutil.copy2(tmp_path / "live.db", tmp_path / "backup.db")
    live.audit("r9", "u", "workflow", "later", {})  # live keeps writing after the backup

    report = run(str(tmp_path / "backup.db"), str(tmp_path / "live.db"))
    assert report.ok, report.checks
    assert set(checks(report)) == {
        "tables", "schema_version", "migrations", "audit_chain", "audit_anchor",
        "tasks_rows", "audit_events_rows",
    }  # fmt: skip


def test_a_tampered_backup_fails(tmp_path):
    live_store(tmp_path / "live.db")
    shutil.copy2(tmp_path / "live.db", tmp_path / "backup.db")
    engine = create_store_engine(str(tmp_path / "backup.db"))
    with engine.begin() as connection:
        connection.execute(update(audit_events).where(audit_events.c.id == 2)
                           .values(detail='{"n": 99}'))  # fmt: skip
    report = run(str(tmp_path / "backup.db"), str(tmp_path / "live.db"))
    assert not report.ok and checks(report)["audit_chain"] is False


def test_a_backup_of_another_system_fails_the_anchor(tmp_path):
    live_store(tmp_path / "live.db")
    live_store(tmp_path / "other.db")  # same shape, its own audit trail
    report = run(str(tmp_path / "other.db"), str(tmp_path / "live.db"))
    assert checks(report)["audit_anchor"] is False and not report.ok


def test_an_empty_or_partial_backup_fails(tmp_path):
    live_store(tmp_path / "live.db")
    Store(create_store_engine(str(tmp_path / "empty.db")))
    report = run(str(tmp_path / "empty.db"), str(tmp_path / "live.db"))
    assert checks(report)["tasks_rows"] is False

    shutil.copy2(tmp_path / "live.db", tmp_path / "partial.db")
    with create_store_engine(str(tmp_path / "partial.db")).begin() as connection:
        connection.execute(text("DROP TABLE notifications"))
    report = run(str(tmp_path / "partial.db"), str(tmp_path / "live.db"))
    assert checks(report) == {"tables": False}


def test_gold_backups_must_add_up_to_the_live_totals(tmp_path, gold_path):
    live_store(tmp_path / "live.db")
    shutil.copy2(tmp_path / "live.db", tmp_path / "backup.db")
    restored_gold = tmp_path / "restored.duckdb"
    shutil.copy2(gold_path, restored_gold)

    report = run(str(tmp_path / "backup.db"), str(tmp_path / "live.db"),
                 restored_gold=restored_gold, live_gold=gold_path)  # fmt: skip
    assert report.ok and checks(report)["gold_totals"]

    with duckdb.connect(str(restored_gold)) as con:
        con.execute(
            "UPDATE gold.fact_finops_cost SET billed_cost = billed_cost + 1 "
            "WHERE fact_key = (SELECT min(fact_key) FROM gold.fact_finops_cost)"
        )
    report = run(str(tmp_path / "backup.db"), str(tmp_path / "live.db"),
                 restored_gold=restored_gold, live_gold=gold_path)  # fmt: skip
    assert checks(report)["gold_totals"] is False and not report.ok


def test_a_failed_drill_queues_a_notification(tmp_path, monkeypatch, capsys):
    live = live_store(tmp_path / "live.db")
    live_store(tmp_path / "other.db")
    monkeypatch.setenv("FINOPS_STORE_URL", str(tmp_path / "live.db"))
    monkeypatch.delenv("FINOPS_GOLD_PATH", raising=False)
    assert main(["--restored", str(tmp_path / "other.db")]) == 1
    (pending,) = live.pending_notifications(max_attempts=5)
    assert pending["kind"] == "restore_drill_failed" and "audit_anchor" in pending["body"]


# --------------------------------------------- the shell script, on a real Postgres

POSTGRES = os.environ.get("FINOPS_TEST_POSTGRES_URL")


def matching_client_tools() -> str | None:
    """The folder of Postgres client tools of the server's major version.

    A newer pg_dump writes settings an older server rejects, so the drill needs
    tools of the server's version (the compose job uses the same image).
    """
    if not POSTGRES:
        return None
    with create_store_engine(POSTGRES).connect() as connection:
        major = int(connection.execute(text("SHOW server_version_num")).scalar()) // 10000
    candidates = [f"/usr/lib/postgresql/{major}/bin"]
    found = shutil.which("pg_restore")
    if found:
        candidates.append(os.path.dirname(os.path.realpath(found)))
    for folder in candidates:
        tool = os.path.join(folder, "pg_restore")
        if not os.path.exists(tool):
            continue
        version = subprocess.run([tool, "--version"], capture_output=True, text=True).stdout
        if f" {major}." in version:
            return folder
    return None


PG_BIN = matching_client_tools()


@pytest.mark.skipif(
    PG_BIN is None,
    reason="needs FINOPS_TEST_POSTGRES_URL and Postgres client tools of the server's version",
)
def test_the_drill_script_restores_the_newest_dump_and_cleans_up(tmp_path):
    from finops_agent.persistence.store import sqlalchemy_url

    live = Store(create_store_engine(POSTGRES))
    live.audit("drill", "u", "workflow", "step", {})
    live.save_task(request_id="drill", thread_id="t", user_id="u", status="completed",
                   question="q")  # fmt: skip
    backups = tmp_path / "backups"
    backups.mkdir()
    subprocess.run(
        [os.path.join(PG_BIN, "pg_dump"), "--format=custom", "--no-owner",
         f"--file={backups / 'finops-20261219T000000Z.dump'}", POSTGRES],
        check=True,
    )  # fmt: skip
    env = {**os.environ, "DATABASE_URL": POSTGRES, "BACKUP_PATH": str(backups),
           "DRILL_DB": "finops_drill_test", "PG_BIN": PG_BIN}  # fmt: skip
    script = os.path.join(os.path.dirname(__file__), "..", "..", "deploy", "restore-drill.sh")
    subprocess.run(["sh", script, "restore"], env=env, check=True)
    try:
        restored = POSTGRES.rsplit("/", 1)[0] + "/finops_drill_test"
        report = run(restored, POSTGRES)
        assert report.ok, report.checks
    finally:
        subprocess.run(["sh", script, "drop"], env=env, check=True)
    engine = create_store_engine(POSTGRES)
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT COUNT(*) FROM pg_database WHERE datname = 'finops_drill_test'")
            ).scalar()
            == 0
        )
    assert sqlalchemy_url(POSTGRES)  # the URL form the drill uses is accepted

    # A dump older than the limit fails the drill before anything is restored.
    old = backups / "finops-20261219T000000Z.dump"
    os.utime(old, (0, 0))
    failed = subprocess.run(["sh", script, "restore"], env=env, capture_output=True, text=True)
    assert failed.returncode == 1 and "older than" in failed.stderr
