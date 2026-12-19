"""Load one provider's billing month from a FOCUS export into the Gold DuckDB file.

The work is done on a copy of the Gold file, in this order:

1. Stage the export as text (CSV or Parquet; several files make one month).
2. Check it. Errors: required columns, the billing month, numbers, dates,
   charge categories, exchange rates, and whether finance has closed the month.
   Warnings: missing or unknown project tags, invalid tag JSON, duplicate rows,
   charges dated outside the month.
3. Reconcile billed cost per billing account and currency to the invoices.
4. Only with no error: replace the month's rows in ``fact_finops_cost`` and
   ``agg_daily_cost``, add new accounts, resources, dates and rates, record the
   reconciliation, and publish the month in ``gold_publications``.
5. Check the loaded totals once more, then move the copy into place atomically.

A failed check changes nothing. The month stays unpublished, so the agent keeps
saying it is not available, and the late-data alert fires after the deadline.
The loader computes amounts with SQL; no model is involved.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import shutil
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from finops_agent.query_service.periods import (
    ALL_PROVIDERS,
    close_date,
    month_bounds,
    parse_period,
)
from finops_agent.synthetic.gold import (
    DAILY_AGGREGATE_SELECT,
    INGESTED_MODEL_PREFIX,
    REPORTING_CURRENCY,
    SCHEMA,
    UNKNOWN_KEY,
    stable_key,
)

MODEL_VERSION = f"{INGESTED_MODEL_PREFIX}v1"

REQUIRED_COLUMNS = (
    "BillingAccountId",
    "BillingCurrency",
    "BillingPeriodStart",
    "ChargePeriodStart",
    "ChargeCategory",
    "BilledCost",
    "EffectiveCost",
    "ServiceName",
)
OPTIONAL_COLUMNS = (
    "BillingAccountName",
    "SubAccountId",
    "SubAccountName",
    "ResourceId",
    "ResourceName",
    "RegionId",
    "ListCost",
    "ConsumedQuantity",
    "ConsumedUnit",
    "ChargeClass",
    "Tags",
)
# FOCUS ChargeCategory -> Gold charge_category. Credits and adjustments are the
# one-off categories the change decomposition reports separately.
CHARGE_CATEGORIES = {
    "usage": "usage",
    "purchase": "purchase",
    "tax": "tax",
    "credit": "credit",
    "adjustment": "adjustment",
}
INVOICE_COLUMNS = ("provider", "billing_account_id", "billing_period", "currency", "invoice_total")
FX_COLUMNS = ("billing_period", "from_currency", "rate")


class IngestionError(Exception):
    """The inputs cannot be read at all (as opposed to a failed check)."""


@dataclass(frozen=True)
class IngestionSettings:
    project_tag: str = "project"
    environment_tag: str = "environment"
    criticality_tag: str = "criticality"
    # Largest accepted difference between Gold and an invoice, per account and currency.
    tolerance: Decimal = Decimal("0.01")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> IngestionSettings:
        env = os.environ if env is None else env
        return cls(
            project_tag=env.get("FINOPS_INGEST_PROJECT_TAG") or cls.project_tag,
            environment_tag=env.get("FINOPS_INGEST_ENVIRONMENT_TAG") or cls.environment_tag,
            criticality_tag=env.get("FINOPS_INGEST_CRITICALITY_TAG") or cls.criticality_tag,
            tolerance=Decimal(env.get("FINOPS_RECONCILE_TOLERANCE") or cls.tolerance),
        )


@dataclass(frozen=True)
class Issue:
    code: str
    severity: str  # "error" stops the load; "warning" is reported
    detail: str
    rows: int = 0


@dataclass(frozen=True)
class ReconciliationLine:
    billing_account_id: str
    currency: str
    invoice_total: Decimal | None
    billed_total: Decimal | None
    difference: Decimal | None
    status: str  # matched | mismatch | missing_invoice | missing_billing_data


@dataclass
class IngestionReport:
    provider: str
    period: str
    batch_id: str
    rows: int = 0
    issues: list[Issue] = field(default_factory=list)
    reconciliation: list[ReconciliationLine] = field(default_factory=list)
    tag_coverage_pct: Decimal | None = None
    rounding_residual: Decimal = Decimal("0")
    published: bool = False
    dry_run: bool = False

    @property
    def errors(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [issue for issue in self.issues if issue.severity == "warning"]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return _jsonable(data)


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


# ------------------------------------------------------------------ entry point


def load_month(
    gold_path: Path | str,
    *,
    provider: str,
    period: str,
    exports: Sequence[Path | str],
    invoices: Path | str,
    as_of: date,
    fx_rates: Path | str | None = None,
    settings: IngestionSettings | None = None,
    dry_run: bool = False,
) -> IngestionReport:
    """Check, reconcile and (if both pass) load and publish one month."""
    settings = settings or IngestionSettings()
    provider = provider.upper()
    gold_path = Path(gold_path)
    export_paths = [Path(path) for path in exports]
    if provider not in ALL_PROVIDERS:
        raise IngestionError(f"Unknown provider {provider!r}; expected one of {ALL_PROVIDERS}")
    parse_period(period)
    if not gold_path.exists():
        raise IngestionError(f"No Gold file at {gold_path}")
    if not export_paths:
        raise IngestionError("No export files given")
    for path in [*export_paths, Path(invoices), *([Path(fx_rates)] if fx_rates else [])]:
        if not path.is_file():
            raise IngestionError(f"File not found: {path}")
    for tag in (settings.project_tag, settings.environment_tag, settings.criticality_tag):
        if not tag or '"' in tag or "\\" in tag:
            raise IngestionError(f"Unusable tag key {tag!r}")

    report = IngestionReport(provider, period, _batch_id(period, export_paths), dry_run=dry_run)
    with _exclusive(gold_path):
        work = gold_path.with_name(f".{gold_path.name}.ingest-{uuid.uuid4().hex[:8]}")
        shutil.copy2(gold_path, work)
        try:
            con = duckdb.connect(str(work))
            try:
                _register_keys(con)
                _stage(con, export_paths)
                _load_fx(con, fx_rates, period)
                _check(con, report, settings, as_of)
                if not any(issue.code in _FATAL_FOR_RECONCILIATION for issue in report.errors):
                    _reconcile(con, report, Path(invoices), settings)
                if report.errors or dry_run:
                    return report
                _apply(con, report, as_of)
                _verify(con, report)
            finally:
                con.close()
            if report.errors:
                return report
            os.replace(work, gold_path)
            report.published = True
            return report
        finally:
            with contextlib.suppress(FileNotFoundError):
                work.unlink()
            for suffix in (".wal",):
                with contextlib.suppress(FileNotFoundError):
                    work.with_name(work.name + suffix).unlink()


# Without these the totals per account cannot be computed, so reconciliation is skipped.
_FATAL_FOR_RECONCILIATION = {"missing_columns", "no_rows", "unreadable_amount", "wrong_period"}


@contextlib.contextmanager
def _exclusive(gold_path: Path) -> Iterator[None]:
    """One load at a time per Gold file."""
    lock_path = gold_path.with_name(f".{gold_path.name}.lock")
    with lock_path.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _batch_id(period: str, paths: Sequence[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    return f"focus-{period}-{digest.hexdigest()[:12]}"


def _register_keys(con: duckdb.DuckDBPyConnection) -> None:
    """The same surrogate keys as the synthetic builder, so reruns never renumber rows."""
    con.create_function(
        "skey2", lambda a, b: stable_key(a, b), ["VARCHAR", "VARCHAR"], "BIGINT",
        side_effects=False,
    )  # fmt: skip
    con.create_function(
        "skey3", lambda a, b, c: stable_key(a, b, c), ["VARCHAR", "VARCHAR", "VARCHAR"], "BIGINT",
        side_effects=False,
    )  # fmt: skip


def _quote(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


# ---------------------------------------------------------------------- staging


def _stage(con: duckdb.DuckDBPyConnection, paths: Sequence[Path]) -> None:
    """All columns as text in ``stg``, with FOCUS column names whatever their case."""
    parquet = [path.name.lower().endswith(".parquet") for path in paths]
    if any(parquet) and not all(parquet):
        raise IngestionError("Give either CSV or Parquet files for one month, not both")
    files = "[" + ", ".join(_quote(path) for path in paths) + "]"
    try:
        if all(parquet):
            con.execute(
                f"CREATE TEMP TABLE raw AS SELECT * FROM read_parquet({files}, "
                "union_by_name=true, filename=true)"
            )
        else:
            con.execute(
                f"CREATE TEMP TABLE raw AS SELECT * FROM read_csv({files}, header=true, "
                "all_varchar=true, union_by_name=true, filename=true)"
            )
    except duckdb.Error as exc:
        raise IngestionError(f"Cannot read the export: {type(exc).__name__}") from exc

    described = con.execute("DESCRIBE raw").fetchall()
    canonical = {name.lower(): name for name in (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS)}
    selects = []
    present = set()
    for name, kind, *_ in described:
        if name == "filename":
            selects.append('"filename" AS _file')
            continue
        target = canonical.get(name.lower())
        if target is None or target in present:
            continue
        present.add(target)
        column = '"' + name.replace('"', '""') + '"'
        # Parquet exports carry tags as a MAP or STRUCT: keep them as JSON text.
        if kind.startswith(("MAP", "STRUCT")):
            selects.append(f"CAST(to_json({column}) AS VARCHAR) AS {target}")
        else:
            selects.append(f"CAST({column} AS VARCHAR) AS {target}")
    for target in (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS):
        if target not in present:
            selects.append(f"CAST(NULL AS VARCHAR) AS {target}")
    con.execute(
        f"CREATE TEMP TABLE stg AS SELECT row_number() OVER () AS _row, {', '.join(selects)} "
        "FROM raw"
    )
    con.execute("DROP TABLE raw")
    missing = [column for column in REQUIRED_COLUMNS if column not in present]
    con.execute("CREATE TEMP TABLE stg_meta (missing VARCHAR)")
    if missing:
        con.executemany("INSERT INTO stg_meta VALUES (?)", [[column] for column in missing])


def _load_fx(con: duckdb.DuckDBPyConnection, fx_path: Path | str | None, period: str) -> None:
    """Rates for this month: the file's, else those already in Gold."""
    con.execute(
        "CREATE TEMP TABLE fx_new (billing_period VARCHAR, from_currency VARCHAR, "
        "rate DECIMAL(10,4), rate_source VARCHAR)"
    )
    if fx_path is None:
        return
    path = Path(fx_path)
    try:
        columns = {
            row[0].lower()
            for row in con.execute(
                f"DESCRIBE SELECT * FROM read_csv({_quote(path)}, header=true, all_varchar=true)"
            ).fetchall()
        }
    except duckdb.Error as exc:
        raise IngestionError(f"Cannot read the rates file: {type(exc).__name__}") from exc
    if not set(FX_COLUMNS) <= columns:
        raise IngestionError(f"The rates file needs the columns {', '.join(FX_COLUMNS)}")
    source = "rate_source" if "rate_source" in columns else f"'{path.name}'"
    con.execute(
        "INSERT INTO fx_new SELECT billing_period, upper(trim(from_currency)), "
        f"CAST(rate AS DECIMAL(10,4)), {source} "
        f"FROM read_csv({_quote(path)}, header=true, all_varchar=true) WHERE billing_period = ?",
        [period],
    )


# ----------------------------------------------------------------------- checks


def _count(con: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] = ()) -> int:
    return int(con.execute(sql, list(params)).fetchone()[0] or 0)


def _amount(column: str) -> str:
    """Text to an exact decimal; scientific notation goes through DOUBLE."""
    return (
        f"coalesce(TRY_CAST(trim({column}) AS DECIMAL(38,10)), "
        f"TRY_CAST(TRY_CAST(trim({column}) AS DOUBLE) AS DECIMAL(38,10)))"
    )


def _tag(key: str) -> str:
    path = '$."' + key + '"'
    return (
        f"CASE WHEN Tags IS NOT NULL AND json_valid(Tags) "
        f"THEN nullif(trim(json_extract_string(Tags, '{path}')), '') END"
    )


def _check(
    con: duckdb.DuckDBPyConnection,
    report: IngestionReport,
    settings: IngestionSettings,
    as_of: date,
) -> None:
    issues = report.issues
    period = report.period
    first, after = month_bounds(period)

    closes = close_date(report.provider, period)
    if as_of < closes:
        issues.append(Issue(
            "period_not_closed", "error",
            f"Finance closes {report.provider} {period} on {closes}; it cannot be published "
            f"before then (today is {as_of})",
        ))  # fmt: skip

    missing = [row[0] for row in con.execute("SELECT missing FROM stg_meta").fetchall()]
    if missing:
        issues.append(Issue(
            "missing_columns", "error", f"The export has no {', '.join(missing)} column",
        ))  # fmt: skip
        return
    report.rows = _count(con, "SELECT COUNT(*) FROM stg")
    if report.rows == 0:
        issues.append(Issue("no_rows", "error", "The export has no rows"))
        return

    con.execute(f"""
        CREATE TEMP TABLE src AS SELECT
          _row, _file,
          trim(BillingAccountId) AS billing_account_id,
          coalesce(nullif(trim(SubAccountId), ''), trim(BillingAccountId)) AS account_id,
          coalesce(nullif(trim(SubAccountName), ''), nullif(trim(BillingAccountName), ''),
                   nullif(trim(SubAccountId), ''), trim(BillingAccountId)) AS account_name,
          upper(trim(BillingCurrency)) AS currency,
          TRY_CAST(left(trim(BillingPeriodStart), 10) AS DATE) AS billing_period_start,
          TRY_CAST(left(trim(ChargePeriodStart), 10) AS DATE) AS charge_period_start,
          lower(trim(ChargeCategory)) AS charge_category_raw,
          lower(coalesce(trim(ChargeClass), '')) AS charge_class,
          {_amount("BilledCost")} AS billed,
          {_amount("EffectiveCost")} AS effective,
          coalesce({_amount("ListCost")}, {_amount("BilledCost")}) AS list,
          coalesce({_amount("ConsumedQuantity")}, 0) AS quantity,
          coalesce(nullif(trim(ConsumedUnit), ''), '') AS usage_unit,
          trim(ServiceName) AS service,
          nullif(trim(ResourceId), '') AS resource_id_raw,
          nullif(trim(ResourceName), '') AS resource_name,
          coalesce(nullif(trim(RegionId), ''), 'unknown') AS region,
          BilledCost AS billed_text, EffectiveCost AS effective_text,
          ListCost AS list_text, ConsumedQuantity AS quantity_text,
          Tags AS tags_text,
          {_tag(settings.project_tag)} AS project_tag,
          coalesce({_tag(settings.environment_tag)}, 'unknown') AS environment,
          coalesce({_tag(settings.criticality_tag)}, 'unknown') AS criticality
        FROM stg
    """)  # noqa: S608 (tag keys were validated; values are never interpolated)

    def error(code: str, detail: str, where: str, params: Sequence[Any] = ()) -> None:
        rows = _count(con, f"SELECT COUNT(*) FROM src WHERE {where}", params)
        if rows:
            issues.append(Issue(code, "error", detail, rows))

    def warning(code: str, detail: str, where: str, params: Sequence[Any] = ()) -> None:
        rows = _count(con, f"SELECT COUNT(*) FROM src WHERE {where}", params)
        if rows:
            issues.append(Issue(code, "warning", detail, rows))

    error(
        "wrong_period", f"Rows whose BillingPeriodStart is not {period}",
        "billing_period_start IS NULL OR billing_period_start <> ?", [first],
    )  # fmt: skip
    error(
        "unreadable_amount", "BilledCost or EffectiveCost missing or not a number",
        "billed IS NULL OR effective IS NULL",
    )  # fmt: skip
    error(
        "unreadable_amount", "ListCost or ConsumedQuantity present but not a number",
        f"(nullif(trim(list_text), '') IS NOT NULL AND {_amount('list_text')} IS NULL) OR "
        f"(nullif(trim(quantity_text), '') IS NOT NULL AND {_amount('quantity_text')} IS NULL)",
    )  # fmt: skip
    error(
        "unreadable_date", "ChargePeriodStart missing or not a date", "charge_period_start IS NULL"
    )
    error(
        "unknown_charge_category",
        f"ChargeCategory not one of {', '.join(sorted(CHARGE_CATEGORIES))}",
        "charge_category_raw IS NULL OR charge_category_raw NOT IN "
        "(" + ", ".join(f"'{c}'" for c in CHARGE_CATEGORIES) + ")",
    )  # fmt: skip
    error("missing_value", "BillingAccountId, BillingCurrency or ServiceName empty",
          "nullif(billing_account_id, '') IS NULL OR nullif(currency, '') IS NULL "
          "OR nullif(service, '') IS NULL")  # fmt: skip
    rateless = con.execute(
        f"""
        SELECT DISTINCT s.currency FROM src s
        WHERE s.currency IS NOT NULL AND s.currency <> ?
          AND NOT EXISTS (SELECT 1 FROM fx_new f WHERE f.from_currency = s.currency)
          AND NOT EXISTS (SELECT 1 FROM {SCHEMA}.ref_fx_rate r
                          WHERE r.billing_period = ? AND r.from_currency = s.currency)
        ORDER BY 1
        """,
        [REPORTING_CURRENCY, period],
    ).fetchall()
    if rateless:
        currencies = ", ".join(row[0] for row in rateless)
        issues.append(Issue(
            "no_fx_rate", "error",
            f"No {period} rate to {REPORTING_CURRENCY} for {currencies}: pass a rates file",
        ))  # fmt: skip

    warning(
        "charged_outside_month",
        "Usage or purchases dated outside the billing month (booked on its first day)",
        "charge_period_start IS NOT NULL AND (charge_period_start < ? OR charge_period_start >= ?) "
        "AND charge_category_raw IN ('usage', 'purchase') AND charge_class <> 'correction'",
        [first, after],
    )  # fmt: skip
    warning(
        "invalid_tags",
        "Tags that are not valid JSON (read as untagged)",
        "tags_text IS NOT NULL AND trim(tags_text) <> '' AND NOT json_valid(tags_text)",
    )
    warning(
        "missing_project_tag",
        f"Rows without a '{settings.project_tag}' tag (go to the shared pool as UNKNOWN)",
        "project_tag IS NULL",
    )  # fmt: skip
    warning(
        "unknown_project",
        f"'{settings.project_tag}' tag values not in the project register (counted as UNKNOWN)",
        f"project_tag IS NOT NULL AND project_tag NOT IN "
        f"(SELECT project_id FROM {SCHEMA}.dim_project WHERE project_id <> 'UNKNOWN')",
    )  # fmt: skip
    duplicates = report.rows - _count(
        con, "SELECT COUNT(*) FROM (SELECT DISTINCT * EXCLUDE (_row, _file) FROM stg)"
    )
    if duplicates:
        issues.append(Issue(
            "duplicate_rows", "warning",
            "Rows identical to another row (kept: reconciliation decides if the total is right)",
            duplicates,
        ))  # fmt: skip
    coverage = con.execute(
        f"""
        SELECT 100 * SUM(abs(billed)) FILTER (WHERE project_tag IN (
                 SELECT project_id FROM {SCHEMA}.dim_project WHERE project_id <> 'UNKNOWN'))
               / nullif(SUM(abs(billed)), 0)
        FROM src WHERE billed IS NOT NULL
        """
    ).fetchone()[0]
    if coverage is not None:
        report.tag_coverage_pct = Decimal(str(coverage)).quantize(Decimal("0.01"))


# ---------------------------------------------------------------- reconciliation


def _reconcile(
    con: duckdb.DuckDBPyConnection,
    report: IngestionReport,
    invoices: Path,
    settings: IngestionSettings,
) -> None:
    try:
        columns = {
            row[0].lower()
            for row in con.execute(
                f"DESCRIBE SELECT * FROM read_csv({_quote(invoices)}, header=true, "
                "all_varchar=true)"
            ).fetchall()
        }
    except duckdb.Error as exc:
        raise IngestionError(f"Cannot read the invoices file: {type(exc).__name__}") from exc
    if not set(INVOICE_COLUMNS) <= columns:
        raise IngestionError(f"The invoices file needs the columns {', '.join(INVOICE_COLUMNS)}")
    con.execute(
        f"""
        CREATE TEMP TABLE invoice AS
        SELECT trim(billing_account_id) AS billing_account_id, upper(trim(currency)) AS currency,
               SUM({_amount("invoice_total")}) AS invoice_total,
               COUNT(*) FILTER (WHERE {_amount("invoice_total")} IS NULL) AS unreadable
        FROM read_csv({_quote(invoices)}, header=true, all_varchar=true)
        WHERE upper(trim(provider)) = ? AND trim(billing_period) = ?
        GROUP BY ALL
        """,
        [report.provider, report.period],
    )
    if _count(con, "SELECT COUNT(*) FROM invoice WHERE unreadable > 0"):
        report.issues.append(Issue(
            "unreadable_invoice", "error", "An invoice total is not a number",
        ))  # fmt: skip
        return
    rows = con.execute(
        """
        WITH bill AS (
          SELECT billing_account_id, currency, ROUND(SUM(billed), 2) AS billed_total
          FROM src GROUP BY ALL
        )
        SELECT coalesce(b.billing_account_id, i.billing_account_id),
               coalesce(b.currency, i.currency),
               ROUND(i.invoice_total, 2), b.billed_total
        FROM bill b FULL OUTER JOIN invoice i
          ON i.billing_account_id = b.billing_account_id AND i.currency = b.currency
        ORDER BY 1, 2
        """
    ).fetchall()
    for account, currency, invoice_total, billed_total in rows:
        if invoice_total is None:
            status, difference = "missing_invoice", None
        elif billed_total is None:
            status, difference = "missing_billing_data", None
        else:
            difference = Decimal(billed_total) - Decimal(invoice_total)
            status = "matched" if abs(difference) <= settings.tolerance else "mismatch"
        report.reconciliation.append(ReconciliationLine(
            account, currency,
            None if invoice_total is None else Decimal(invoice_total),
            None if billed_total is None else Decimal(billed_total),
            difference, status,
        ))  # fmt: skip
    for line in report.reconciliation:
        if line.status == "matched":
            continue
        detail = {
            "missing_invoice": f"No invoice for account {line.billing_account_id} "
            f"in {line.currency}; billing data totals {line.billed_total}",
            "missing_billing_data": f"Invoice of {line.currency} {line.invoice_total} for "
            f"account {line.billing_account_id} has no billing data",
            "mismatch": f"Account {line.billing_account_id}: billing data {line.currency} "
            f"{line.billed_total} vs invoice {line.invoice_total} "
            f"(difference {line.difference}, tolerance {settings.tolerance})",
        }[line.status]
        report.issues.append(Issue(f"reconciliation_{line.status}", "error", detail))


# ------------------------------------------------------------------------- apply


def _apply(con: duckdb.DuckDBPyConnection, report: IngestionReport, as_of: date) -> None:
    provider, period, batch = report.provider, report.period, report.batch_id
    first, after = month_bounds(period)
    con.execute("BEGIN")
    # Rates first: the serving view converts with them.
    con.execute(
        f"""
        DELETE FROM {SCHEMA}.ref_fx_rate r USING fx_new f
        WHERE r.billing_period = f.billing_period AND r.from_currency = f.from_currency
        """
    )
    con.execute(
        f"INSERT INTO {SCHEMA}.ref_fx_rate BY NAME "
        f"SELECT billing_period, from_currency, '{REPORTING_CURRENCY}' AS to_currency, rate, "
        "rate_source FROM fx_new"
    )
    con.execute(
        f"""
        INSERT INTO {SCHEMA}.ref_fx_rate BY NAME
        SELECT ? AS billing_period, ? AS from_currency, ? AS to_currency,
               CAST(1 AS DECIMAL(10,4)) AS rate, 'reporting currency' AS rate_source
        WHERE NOT EXISTS (SELECT 1 FROM {SCHEMA}.ref_fx_rate
                          WHERE billing_period = ? AND from_currency = ?)
        """,
        [period, REPORTING_CURRENCY, REPORTING_CURRENCY, period, REPORTING_CURRENCY],
    )
    con.execute(
        f"""
        INSERT INTO {SCHEMA}.dim_date BY NAME
        SELECT CAST(strftime(d, '%Y%m%d') AS INTEGER) AS date_key, CAST(d AS DATE) AS calendar_date,
               year(d) AS year, month(d) AS month, day(d) AS day, ? AS billing_period
        FROM range(CAST(? AS DATE), CAST(? AS DATE), INTERVAL 1 DAY) t(d)
        WHERE CAST(strftime(d, '%Y%m%d') AS INTEGER) NOT IN (SELECT date_key FROM {SCHEMA}.dim_date)
        """,
        [period, first, after],
    )

    # The fact grain of Gold: one row per day, account, resource, project, service,
    # category and currency, summed exactly before any rounding.
    con.execute(
        """
        CREATE TEMP TABLE grain AS
        SELECT
          CASE WHEN charge_period_start >= ? AND charge_period_start < ?
               THEN charge_period_start ELSE CAST(? AS DATE) END AS usage_date,
          billing_account_id, account_id,
          coalesce(resource_id_raw, account_id || '/' || service) AS resource_id,
          p.project_id,
          CASE WHEN project_tag IS NULL THEN 'missing'
               WHEN p.project_id IS NULL THEN 'invalid' ELSE 'tagged' END AS tag_status,
          service, charge_category_raw AS charge_category,
          CASE WHEN strftime(charge_period_start, '%Y-%m') <> ?
                    AND (charge_class = 'correction'
                         OR charge_category_raw IN ('credit', 'adjustment'))
               THEN strftime(charge_period_start, '%Y-%m') ELSE '' END
            AS original_billing_period,
          currency, usage_unit,
          SUM(quantity) AS quantity, SUM(billed) AS billed,
          SUM(effective) AS effective, SUM(list) AS list
        FROM src
        LEFT JOIN (SELECT project_id FROM gold.dim_project WHERE project_id <> 'UNKNOWN') p
          ON p.project_id = src.project_tag
        GROUP BY ALL
        """,
        [first, after, first, period],
    )
    # Round to cents; each account's rounding remainder goes to its largest row, so
    # Gold adds up to the rounded exact total (what the invoice shows).
    con.execute(
        """
        CREATE TEMP TABLE rounded AS
        WITH ranked AS (
          SELECT *,
            row_number() OVER (
              PARTITION BY billing_account_id, currency
              ORDER BY abs(billed) DESC, usage_date, resource_id, charge_category,
                       service, coalesce(project_id, ''), original_billing_period, usage_unit
            ) AS position,
            ROUND(SUM(billed) OVER w, 2) - SUM(ROUND(billed, 2)) OVER w AS billed_rest,
            ROUND(SUM(effective) OVER w, 2) - SUM(ROUND(effective, 2)) OVER w AS effective_rest,
            ROUND(SUM(list) OVER w, 2) - SUM(ROUND(list, 2)) OVER w AS list_rest
          FROM grain
          WINDOW w AS (PARTITION BY billing_account_id, currency)
        )
        SELECT *,
          ROUND(billed, 2) + CASE WHEN position = 1 THEN billed_rest ELSE 0 END AS billed_cents,
          ROUND(effective, 2) + CASE WHEN position = 1 THEN effective_rest ELSE 0 END
            AS effective_cents,
          ROUND(list, 2) + CASE WHEN position = 1 THEN list_rest ELSE 0 END AS list_cents,
          md5(concat_ws('|', usage_date, billing_account_id, account_id, resource_id,
                        coalesce(project_id, ''), tag_status, service, charge_category,
                        original_billing_period, currency, usage_unit)) AS grain_hash
        FROM ranked
        """
    )
    residual = con.execute(
        "SELECT max(greatest(abs(billed_rest), abs(effective_rest), abs(list_rest))) "
        "FROM rounded WHERE position = 1"
    ).fetchone()[0]
    report.rounding_residual = Decimal(str(residual or 0))

    con.execute(
        f"""
        INSERT INTO {SCHEMA}.dim_account BY NAME
        SELECT skey3('account', ?, account_id) AS account_key, ? AS provider, account_id,
               any_value(account_name) AS account_name, any_value(currency) AS billing_currency
        FROM src
        WHERE account_id NOT IN (SELECT account_id FROM {SCHEMA}.dim_account WHERE provider = ?)
        GROUP BY account_id
        """,
        [provider, provider, provider],
    )
    con.execute(
        f"""
        INSERT INTO {SCHEMA}.dim_resource BY NAME
        SELECT skey3('resource', ?, resource_id) AS resource_key, ? AS provider,
               any_value(account_id) AS account_id, resource_id,
               coalesce(any_value(resource_name), resource_id) AS resource_name,
               any_value(service) AS service, any_value(region) AS region,
               any_value(environment) AS environment, any_value(criticality) AS criticality,
               CAST(? AS DATE) AS valid_from, CAST(NULL AS DATE) AS valid_to, true AS is_current
        FROM (SELECT *, coalesce(resource_id_raw, account_id || '/' || service) AS resource_id
              FROM src)
        WHERE resource_id NOT IN (SELECT resource_id FROM {SCHEMA}.dim_resource WHERE provider = ?)
        GROUP BY resource_id
        """,
        [provider, provider, first, provider],
    )

    close_version = _count(
        con,
        f"SELECT coalesce(max(close_version), 0) + 1 FROM {SCHEMA}.gold_publications "
        "WHERE provider = ? AND billing_period = ?",
        [provider, period],
    )
    con.execute(
        f"DELETE FROM {SCHEMA}.fact_finops_cost WHERE provider = ? AND billing_period = ?",
        [provider, period],
    )
    con.execute(
        f"""
        INSERT INTO {SCHEMA}.fact_finops_cost BY NAME
        SELECT
          skey3('fact', ? || ':' || ? || ':' || grain_hash, 'direct') AS fact_key,
          r.usage_date, ? AS billing_period,
          CAST(strftime(r.usage_date, '%Y%m%d') AS INTEGER) AS date_key,
          ? AS provider,
          skey3('account', ?, r.account_id) AS account_key,
          skey3('resource', ?, r.resource_id) AS resource_key,
          coalesce(p.project_key, {UNKNOWN_KEY}) AS project_key,
          coalesce(a.application_key, {UNKNOWN_KEY}) AS application_key,
          coalesce(c.cost_center_key, {UNKNOWN_KEY}) AS cost_center_key,
          r.service, r.charge_category, r.original_billing_period, r.currency,
          ROUND(r.quantity, 2) AS usage_quantity, r.usage_unit,
          r.billed_cents AS billed_cost, r.effective_cents AS effective_cost,
          r.list_cents AS list_cost,
          ? || ':' || ? || ':' || grain_hash AS source_record_id,
          'direct' AS allocation_id, 100.00 AS allocation_pct, r.tag_status,
          ? AS source_system, ? AS batch_id, ? AS close_version
        FROM rounded r
        LEFT JOIN {SCHEMA}.dim_project p ON p.project_id = r.project_id
        LEFT JOIN {SCHEMA}.dim_application a
          ON r.project_id IS NOT NULL AND a.application_key = skey2('application', r.project_id)
        LEFT JOIN (SELECT department_code, any_value(cost_center_key) AS cost_center_key
                   FROM {SCHEMA}.dim_cost_center WHERE is_current GROUP BY department_code) c
          ON c.department_code = p.owning_department_code
        """,
        [provider, period, period, provider, provider, provider, provider, period,
         f"{provider.lower()}_focus", batch, close_version],
    )  # fmt: skip
    con.execute(
        f"DELETE FROM {SCHEMA}.agg_daily_cost WHERE provider = ? AND billing_period = ?",
        [provider, period],
    )
    con.execute(
        f"INSERT INTO {SCHEMA}.agg_daily_cost {DAILY_AGGREGATE_SELECT} "
        "WHERE provider = ? AND billing_period = ? GROUP BY ALL",
        [provider, period],
    )

    con.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.gold_reconciliation (
          provider VARCHAR, billing_period VARCHAR, billing_account_id VARCHAR,
          currency VARCHAR, invoice_total DECIMAL(18,2), billed_total DECIMAL(18,2),
          difference DECIMAL(18,2), status VARCHAR, batch_id VARCHAR, checked_at TIMESTAMP
        )
        """
    )
    con.execute(
        f"DELETE FROM {SCHEMA}.gold_reconciliation WHERE provider = ? AND billing_period = ?",
        [provider, period],
    )
    checked_at = datetime.now(UTC).replace(tzinfo=None)
    con.executemany(
        f"INSERT INTO {SCHEMA}.gold_reconciliation VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            [provider, period, line.billing_account_id, line.currency, line.invoice_total,
             line.billed_total, line.difference, line.status, batch, checked_at]
            for line in report.reconciliation
        ],
    )  # fmt: skip
    con.execute(
        f"DELETE FROM {SCHEMA}.gold_publications WHERE provider = ? AND billing_period = ?",
        [provider, period],
    )
    con.execute(
        f"INSERT INTO {SCHEMA}.gold_publications VALUES (?, ?, ?, ?, ?, ?, ?)",
        [provider, period, close_date(provider, period), as_of, batch, close_version,
         MODEL_VERSION],
    )  # fmt: skip
    con.execute("COMMIT")
    con.execute("CHECKPOINT")


def _verify(con: duckdb.DuckDBPyConnection, report: IngestionReport) -> None:
    """What the agent will read must add up to the reconciled totals."""
    expected = {line.currency: Decimal("0") for line in report.reconciliation if line.billed_total}
    for line in report.reconciliation:
        if line.billed_total is not None:
            expected[line.currency] += line.billed_total
    loaded = {
        currency: Decimal(total)
        for currency, total in con.execute(
            f"""
            SELECT source_currency, SUM(source_billed_cost) FROM {SCHEMA}.vw_finops_cost
            WHERE provider = ? AND billing_period = ? GROUP BY 1
            """,
            [report.provider, report.period],
        ).fetchall()
    }
    if loaded != expected:
        report.issues.append(Issue(
            "load_mismatch", "error",
            f"Loaded totals {loaded} differ from the reconciled totals {expected}",
        ))  # fmt: skip
        return
    unconverted = _count(
        con,
        f"SELECT COUNT(*) FROM {SCHEMA}.vw_finops_cost "
        "WHERE provider = ? AND billing_period = ? AND billed_cost IS NULL",
        [report.provider, report.period],
    )
    if unconverted:
        report.issues.append(Issue(
            "load_mismatch", "error", "Rows without a converted amount", unconverted,
        ))  # fmt: skip
