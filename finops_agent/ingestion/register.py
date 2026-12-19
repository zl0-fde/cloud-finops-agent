"""The reference data around real bills: an empty Gold file, departments, projects, budgets.

``init_gold`` creates a Gold file with every table and the serving view but no
cost data. ``load_register`` replaces the department, project and application
dimensions (and, if given, the budgets) from CSV files, after checks. Both work on
a copy and move it into place atomically, like the billing import.

CSV columns:

- departments: department_code, department_name, cost_center, institution_code,
  institution_name, cluster_code, cluster_name
- projects: project_id, project_name, owning_department_code, start_date, and
  optionally aliases (separated by |), end_date, institution_code,
  institution_name, owner_employee_id
- budgets: billing_period, project_id, budget_amount, and optionally currency
  (must be the reporting currency) and cost_basis (effective_cost by default)

Shared platform projects whose cost is allocated under POL-FIN-007 must have ids
that start with ``PRJ-SHARED-``.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from finops_agent.ingestion.loader import IngestionError, Issue, _exclusive, _quote
from finops_agent.synthetic.gold import (
    DAILY_AGGREGATE_SELECT,
    REPORTING_CURRENCY,
    SCHEMA,
    SERVING_VIEW,
    UNKNOWN_KEY,
    GoldConfig,
    build_gold,
    stable_key,
)

DEPARTMENT_COLUMNS = (
    "department_code", "department_name", "cost_center", "institution_code",
    "institution_name", "cluster_code", "cluster_name",
)  # fmt: skip
PROJECT_COLUMNS = ("project_id", "project_name", "owning_department_code", "start_date")
PROJECT_OPTIONAL = (
    "aliases", "end_date", "institution_code", "institution_name", "owner_employee_id",
)  # fmt: skip
BUDGET_COLUMNS = ("billing_period", "project_id", "budget_amount")
PROVIDERS = (
    ("AWS", "Amazon Web Services"),
    ("AZURE", "Microsoft Azure"),
    ("ONPREM", "On-premises private cloud"),
)


@dataclass
class RegisterReport:
    departments: int = 0
    projects: int = 0
    budgets: int = 0
    issues: list[Issue] = field(default_factory=list)
    applied: bool = False

    @property
    def errors(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity == "error"]


def init_gold(path: Path | str) -> Path:
    """A new Gold file with the full schema and no data. Refuses to overwrite."""
    path = Path(path)
    if path.exists():
        raise IngestionError(f"{path} already exists")
    if path.stem.lower() == "gold":
        raise IngestionError('The Gold file cannot be named "gold": use e.g. finops.duckdb')
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="finops-gold-schema-") as temp:
        template = Path(temp) / "template.duckdb"
        build_gold(template, GoldConfig.small())
        work = path.with_name(f".{path.name}.init-{uuid.uuid4().hex[:8]}")
        try:
            with duckdb.connect(str(work)) as con:
                con.execute(f"ATTACH {_quote(template)} AS template (READ_ONLY)")
                con.execute(f"CREATE SCHEMA {SCHEMA}")
                tables = con.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_catalog = 'template' AND table_schema = ? "
                    "AND table_type = 'BASE TABLE'",
                    [SCHEMA],
                ).fetchall()
                for (table,) in tables:
                    con.execute(
                        f"CREATE TABLE {SCHEMA}.{table} AS "
                        f"SELECT * FROM template.{SCHEMA}.{table} LIMIT 0"
                    )
                con.execute("DETACH template")
                con.executemany(
                    f"INSERT INTO {SCHEMA}.dim_provider VALUES (?, ?, ?)",
                    [[stable_key("provider", code), code, name] for code, name in PROVIDERS],
                )
                _insert_unknown_members(con)
                con.execute(SERVING_VIEW)
            os.replace(work, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                work.unlink()
    return path


def _insert_unknown_members(con: duckdb.DuckDBPyConnection) -> None:
    """The -1 rows that unattributed cost joins to."""
    con.execute(
        f"INSERT INTO {SCHEMA}.dim_cost_center VALUES (?, 'UNKNOWN', 'UNKNOWN', 'Unknown', "
        "'UNK', 'Unknown', 'UNK', 'Unknown', DATE '1900-01-01', NULL, true)",
        [UNKNOWN_KEY],
    )
    con.execute(
        f"INSERT INTO {SCHEMA}.dim_project VALUES (?, 'UNKNOWN', 'Unknown', '', 'UNK', "
        "'Unknown', 'UNKNOWN', NULL, NULL, 'unknown')",
        [UNKNOWN_KEY],
    )
    con.execute(
        f"INSERT INTO {SCHEMA}.dim_application VALUES (?, 'UNKNOWN', 'Unknown', 'Unknown', '')",
        [UNKNOWN_KEY],
    )


def _columns(con: duckdb.DuckDBPyConnection, path: Path) -> set[str]:
    try:
        return {
            row[0].lower()
            for row in con.execute(
                f"DESCRIBE SELECT * FROM read_csv({_quote(path)}, header=true, all_varchar=true)"
            ).fetchall()
        }
    except duckdb.Error as exc:
        raise IngestionError(f"Cannot read {path.name}: {type(exc).__name__}") from exc


def _stage_csv(
    con: duckdb.DuckDBPyConnection,
    name: str,
    path: Path,
    required: tuple[str, ...],
    optional: tuple[str, ...] = (),
) -> None:
    present = _columns(con, path)
    missing = [column for column in required if column not in present]
    if missing:
        raise IngestionError(f"{path.name} has no {', '.join(missing)} column")
    selects = [f"nullif(trim({column}), '') AS {column}" for column in required]
    selects += [
        f"nullif(trim({column}), '') AS {column}" if column in present
        else f"CAST(NULL AS VARCHAR) AS {column}"
        for column in optional
    ]  # fmt: skip
    con.execute(
        f"CREATE TEMP TABLE {name} AS SELECT {', '.join(selects)} "
        f"FROM read_csv({_quote(path)}, header=true, all_varchar=true)"
    )


def load_register(
    gold_path: Path | str,
    *,
    departments: Path | str,
    projects: Path | str,
    budgets: Path | str | None = None,
    dry_run: bool = False,
) -> RegisterReport:
    """Replace departments, projects and applications (and budgets, if given)."""
    gold_path = Path(gold_path)
    if not gold_path.exists():
        raise IngestionError(f"No Gold file at {gold_path}; create one with init")
    for path in (departments, projects, *([budgets] if budgets else [])):
        if not Path(path).is_file():
            raise IngestionError(f"File not found: {path}")
    report = RegisterReport()
    with _exclusive(gold_path):
        work = gold_path.with_name(f".{gold_path.name}.register-{uuid.uuid4().hex[:8]}")
        shutil.copy2(gold_path, work)
        try:
            con = duckdb.connect(str(work))
            try:
                con.create_function(
                    "skey2", lambda a, b: stable_key(a, b), ["VARCHAR", "VARCHAR"], "BIGINT",
                    side_effects=False,
                )  # fmt: skip
                _stage_csv(con, "dep", Path(departments), DEPARTMENT_COLUMNS)
                _stage_csv(con, "prj", Path(projects), PROJECT_COLUMNS, PROJECT_OPTIONAL)
                if budgets:
                    _stage_csv(con, "bud", Path(budgets), BUDGET_COLUMNS,
                               ("currency", "cost_basis"))  # fmt: skip
                _check_register(con, report, with_budgets=bool(budgets))
                if report.errors or dry_run:
                    return report
                _apply_register(con, with_budgets=bool(budgets))
            finally:
                con.close()
            os.replace(work, gold_path)
            report.applied = True
            return report
        finally:
            with contextlib.suppress(FileNotFoundError):
                work.unlink()


def _check_register(
    con: duckdb.DuckDBPyConnection, report: RegisterReport, *, with_budgets: bool
) -> None:
    def count(sql: str) -> int:
        return int(con.execute(sql).fetchone()[0] or 0)

    def error(code: str, detail: str, sql: str) -> None:
        rows = count(sql)
        if rows:
            report.issues.append(Issue(code, "error", detail, rows))

    report.departments = count("SELECT COUNT(*) FROM dep")
    report.projects = count("SELECT COUNT(*) FROM prj")
    error("missing_value", "Departments with an empty required column",
          "SELECT COUNT(*) FROM dep WHERE " + " OR ".join(
              f"{column} IS NULL" for column in DEPARTMENT_COLUMNS))  # fmt: skip
    error(
        "duplicate_department",
        "Department codes listed more than once",
        "SELECT COUNT(*) FROM (SELECT department_code FROM dep GROUP BY 1 HAVING COUNT(*) > 1)",
    )
    error("missing_value", "Projects with an empty required column",
          "SELECT COUNT(*) FROM prj WHERE " + " OR ".join(
              f"{column} IS NULL" for column in PROJECT_COLUMNS))  # fmt: skip
    error(
        "duplicate_project",
        "Project ids listed more than once",
        "SELECT COUNT(*) FROM (SELECT project_id FROM prj GROUP BY 1 HAVING COUNT(*) > 1)",
    )
    error(
        "reserved_id",
        "UNKNOWN is reserved for unattributed cost",
        "SELECT COUNT(*) FROM prj WHERE upper(project_id) = 'UNKNOWN'",
    )
    error("unknown_department", "Projects owned by a department not in the departments file",
          "SELECT COUNT(*) FROM prj WHERE owning_department_code NOT IN "
          "(SELECT department_code FROM dep)")  # fmt: skip
    error("bad_date", "start_date or end_date is not a date (YYYY-MM-DD)",
          "SELECT COUNT(*) FROM prj WHERE TRY_CAST(start_date AS DATE) IS NULL OR "
          "(end_date IS NOT NULL AND TRY_CAST(end_date AS DATE) IS NULL)")  # fmt: skip
    if not with_budgets:
        return
    report.budgets = count("SELECT COUNT(*) FROM bud")
    error(
        "unknown_project",
        "Budgets for a project not in the projects file",
        "SELECT COUNT(*) FROM bud WHERE project_id NOT IN (SELECT project_id FROM prj)",
    )
    error("bad_period", "billing_period is not YYYY-MM",
          "SELECT COUNT(*) FROM bud WHERE NOT regexp_full_match(coalesce(billing_period, ''), "
          "'[0-9]{4}-(0[1-9]|1[0-2])')")  # fmt: skip
    error(
        "unreadable_amount",
        "budget_amount is not a number",
        "SELECT COUNT(*) FROM bud WHERE TRY_CAST(budget_amount AS DECIMAL(18,2)) IS NULL",
    )
    error("wrong_currency", f"Budgets must be in the reporting currency, {REPORTING_CURRENCY}",
          f"SELECT COUNT(*) FROM bud WHERE coalesce(upper(currency), '{REPORTING_CURRENCY}') "
          f"<> '{REPORTING_CURRENCY}'")  # fmt: skip
    error("unknown_cost_basis", "cost_basis must be effective_cost or billed_cost",
          "SELECT COUNT(*) FROM bud WHERE coalesce(cost_basis, 'effective_cost') "
          "NOT IN ('effective_cost', 'billed_cost')")  # fmt: skip
    error("duplicate_budget", "More than one budget for a project and month",
          "SELECT COUNT(*) FROM (SELECT project_id, billing_period FROM bud "
          "GROUP BY ALL HAVING COUNT(*) > 1)")  # fmt: skip


def _apply_register(con: duckdb.DuckDBPyConnection, *, with_budgets: bool) -> None:
    con.execute("BEGIN")
    for table in ("dim_cost_center", "dim_project", "dim_application"):
        con.execute(f"DELETE FROM {SCHEMA}.{table}")
    _insert_unknown_members(con)
    con.execute(
        f"""
        INSERT INTO {SCHEMA}.dim_cost_center
        SELECT skey2('cost_center', department_code), cost_center, department_code,
               department_name, institution_code, institution_name, cluster_code,
               cluster_name, DATE '2000-01-01', NULL, true
        FROM dep
        """
    )
    con.execute(
        f"""
        INSERT INTO {SCHEMA}.dim_project
        SELECT skey2('project', p.project_id), p.project_id, p.project_name,
               coalesce(p.aliases, ''),
               coalesce(p.institution_code, d.institution_code),
               coalesce(p.institution_name, d.institution_name),
               p.owning_department_code, CAST(p.start_date AS DATE),
               CAST(p.end_date AS DATE),
               CASE WHEN p.end_date IS NULL THEN 'active' ELSE 'ending' END
        FROM prj p JOIN dep d ON d.department_code = p.owning_department_code
        """
    )
    con.execute(
        f"""
        INSERT INTO {SCHEMA}.dim_application
        SELECT skey2('application', project_id), project_id, project_name, project_name,
               coalesce(owner_employee_id, '')
        FROM prj
        """
    )
    # Cost already loaded keeps pointing at the right rows: the keys come from the ids.
    # Rows whose project has left the register fall back to UNKNOWN.
    con.execute(
        f"UPDATE {SCHEMA}.fact_finops_cost SET project_key = {UNKNOWN_KEY}, "
        f"application_key = {UNKNOWN_KEY}, cost_center_key = {UNKNOWN_KEY} "
        f"WHERE project_key NOT IN (SELECT project_key FROM {SCHEMA}.dim_project)"
    )
    for column, table, key in (
        ("application_key", "dim_application", "application_key"),
        ("cost_center_key", "dim_cost_center", "cost_center_key"),
    ):
        con.execute(
            f"UPDATE {SCHEMA}.fact_finops_cost SET {column} = {UNKNOWN_KEY} "
            f"WHERE {column} NOT IN (SELECT {key} FROM {SCHEMA}.{table})"
        )
    con.execute(
        f"""
        UPDATE {SCHEMA}.fact_finops_cost f SET cost_center_key = c.cost_center_key
        FROM {SCHEMA}.dim_project p, {SCHEMA}.dim_cost_center c
        WHERE p.project_key = f.project_key AND c.department_code = p.owning_department_code
          AND f.project_key <> {UNKNOWN_KEY}
        """
    )
    if with_budgets:
        con.execute(f"DELETE FROM {SCHEMA}.ref_budget")
        con.execute(
            f"""
            INSERT INTO {SCHEMA}.ref_budget
            SELECT b.billing_period, b.project_id, p.owning_department_code,
                   '{REPORTING_CURRENCY}', coalesce(b.cost_basis, 'effective_cost'),
                   CAST(b.budget_amount AS DECIMAL(18,2))
            FROM bud b JOIN prj p ON p.project_id = b.project_id
            """
        )
    # The aggregate carries the project's department: rebuild it from the view.
    con.execute(f"DELETE FROM {SCHEMA}.agg_daily_cost")
    con.execute(f"INSERT INTO {SCHEMA}.agg_daily_cost {DAILY_AGGREGATE_SELECT} GROUP BY ALL")
    con.execute("COMMIT")
    con.execute("CHECKPOINT")
