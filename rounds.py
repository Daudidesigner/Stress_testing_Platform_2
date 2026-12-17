"""Reporting rounds: which workbook's data the platform is serving.

A round is one workbook's dataset - its reporting date (the Data sheet's
banner, cell B2), the reporting period it covers (Data!D2: 6 months in the
2024 round) and the workbook it was loaded from. The loaders register a round
before writing its data, and the API resolves its `?round=` parameter through
here.

One round is loaded:

    2024-03-30  ST_Model.xlsm   the reporting round: its data and assumptions
                                must reproduce its results.

GDP (MF Scenario D30) is 107,657.40 - a module constant in model_scenario.py
rather than a per-round value.
"""
import os
from datetime import date, datetime

from sqlalchemy import text

from database import engine

DEFAULT_ROUND = "2024-03-30"

# The sheets multiply their part-period terms by Data!$P$1 - a helper row of
# column numbers that is always 16, not a period (BOT_QUESTIONS A2). The 2024
# round reproduces the sheets as they compute, so every engine uses that same
# fixed factor; the reporting period itself remains the round's month_count for
# full-year scaling and disclosure.
SHEET_PERIOD_FACTOR = 16


def effective_months(month_count, assumptions=None):
    """The part-period factor the engines should use for a round.

    Always the sheet's fixed factor of 16. `month_count` and `assumptions` are
    accepted so existing callers keep working; neither changes the answer. A
    previous per-round `sheet_period_factor` switch was removed with the
    decision to reproduce the workbook.
    """
    return SHEET_PERIOD_FACTOR

# One-off migration that turns the single-round tables into round-scoped ones,
# plus idempotency guards. Every statement is safe to re-run.
_MIGRATIONS = [
    # The assumptions table gains its round. Everything in it today came from
    # ST_Model.xlsm, so the existing rows are backfilled to 2024-03-30 before
    # the column is made NOT NULL.
    "ALTER TABLE credit_risk_assumptions ADD COLUMN IF NOT EXISTS reporting_date DATE",
    "UPDATE credit_risk_assumptions SET reporting_date = DATE '2024-03-30' "
    "WHERE reporting_date IS NULL",
    "ALTER TABLE credit_risk_assumptions ALTER COLUMN reporting_date SET NOT NULL",
    "ALTER TABLE credit_risk_assumptions "
    "DROP CONSTRAINT IF EXISTS credit_risk_assumptions_assumption_name_key",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_assumptions_round_name "
    "ON credit_risk_assumptions (assumption_name, reporting_date)",
    # The data tables already carry a reporting date; make it a real date and
    # stop a half-finished load from silently doubling the pivot.
    "ALTER TABLE data_sheet_official ALTER COLUMN reporting_date TYPE DATE "
    "USING reporting_date::date",
    "ALTER TABLE credit_risk_baseline ALTER COLUMN reporting_date TYPE DATE "
    "USING reporting_date::date",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_data_sheet_round_cell "
    "ON data_sheet_official (reporting_date, row_number, column_key)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_baseline_round_cell "
    "ON credit_risk_baseline (reporting_date, row_number, column_key)",
    "CREATE INDEX IF NOT EXISTS ix_data_sheet_round "
    "ON data_sheet_official (reporting_date)",
    "CREATE INDEX IF NOT EXISTS ix_baseline_round "
    "ON credit_risk_baseline (reporting_date)",
    # Each assumption carries one value per scenario. `assumption_value` is
    # the Baseline column and stays the column every engine reads by default,
    # so the existing risk tabs keep working unchanged. Adverse and Severe are
    # added here and backfilled from the current value exactly once; the
    # information_schema guard matters because an unconditional UPDATE would
    # refill a value the Bank had deliberately cleared on every app start.
    """DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'credit_risk_assumptions'
                         AND column_name = 'adverse_value') THEN
            ALTER TABLE credit_risk_assumptions ADD COLUMN adverse_value NUMERIC;
            UPDATE credit_risk_assumptions SET adverse_value = assumption_value;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'credit_risk_assumptions'
                         AND column_name = 'severe_value') THEN
            ALTER TABLE credit_risk_assumptions ADD COLUMN severe_value NUMERIC;
            UPDATE credit_risk_assumptions SET severe_value = assumption_value;
        END IF;
    END $$""",
    # The Data sheet's own classification row (Domestic / Foreign / EAC / Gov)
    # is a bank property, not a per-cell value, so it gets its own table. The
    # report reads it to build the "Government banks" row of the T2.7 table.
    """CREATE TABLE IF NOT EXISTS bank_groups (
        reporting_date DATE NOT NULL
            REFERENCES reporting_rounds (reporting_date) ON DELETE CASCADE,
        column_key     VARCHAR(60) NOT NULL,
        group_name     VARCHAR(40) NOT NULL,
        PRIMARY KEY (reporting_date, column_key)
    )""",
    # A round loaded before this table existed has no classifications; the
    # report shows the Government row as a dash until the round is re-loaded.
]

ROUNDS_TABLE = """
CREATE TABLE IF NOT EXISTS reporting_rounds (
    reporting_date  DATE PRIMARY KEY,
    label           VARCHAR(80) NOT NULL,
    source_workbook TEXT NOT NULL,
    month_count     INT NOT NULL CHECK (month_count BETWEEN 1 AND 12),
    source_mtime    TIMESTAMPTZ,
    loaded_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# The ratings policy - the Bank's CAEL / Core-FSI table on Assumptions S rows
# 296-334, which grades every ratio 5 (riskiest) to 1 (safest) and maps the
# grade to a probability of default. One row per ratio per round; the regime
# selector and the PD scale are ordinary assumptions in the `Ratings` group.
# The three applicability flags are stored as the sheet has them (they are
# independent, not a partition); the `Q` mask the sheets multiply by is
# derived from them per regime in model_ratios.
RATINGS_POLICY_TABLE = """
CREATE TABLE IF NOT EXISTS ratings_policy (
    reporting_date   DATE NOT NULL REFERENCES reporting_rounds (reporting_date)
                          ON DELETE CASCADE,
    excel_row        INT NOT NULL,
    code             VARCHAR(60) NOT NULL,
    display_order    INT NOT NULL,
    group_name       VARCHAR(40) NOT NULL,
    label            TEXT NOT NULL,
    higher_is_better BOOLEAN,          -- NULL: the sheet never implemented
                                       -- this ratio's rating (see the seeder)
    t1 NUMERIC, t2 NUMERIC, t3 NUMERIC, t4 NUMERIC,
    w_cael_class   NUMERIC, w_cael_overall NUMERIC,
    w_fsi_class    NUMERIC, w_fsi_overall NUMERIC,
    applies_cael   BOOLEAN NOT NULL DEFAULT FALSE,
    applies_fsi    BOOLEAN NOT NULL DEFAULT FALSE,
    applies_both   BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (reporting_date, excel_row)
);
"""


def ensure_schema():
    """Create reporting_rounds and bring the round-scoped tables up to date."""
    with engine.begin() as conn:
        conn.execute(text(ROUNDS_TABLE))
        conn.execute(text(RATINGS_POLICY_TABLE))
        for statement in _MIGRATIONS:
            conn.execute(text(statement))


def recorded_path(workbook_path):
    """How the workbook is recorded, so it can be found again later.

    Relative to the project root when the file lives inside it (an uploaded
    round sits in `uploads/`), otherwise just its name: the verification
    harness and the ratings seeder both resolve `ROOT / source_workbook`.
    """
    root = os.path.dirname(os.path.abspath(__file__))
    full = os.path.abspath(workbook_path)
    if full.startswith(root + os.sep):
        return os.path.relpath(full, root).replace(os.sep, '/')
    return os.path.basename(workbook_path)


def register_round(workbook_path, reporting_date, month_count, label=None):
    """Record (or refresh) the round a workbook load is about to write.

    `reporting_date` is a `datetime.date`; `month_count` comes from Data!D2.
    The workbook's mtime is kept so a stale cached-value load is auditable.
    """
    label = label or f"{reporting_date.year} round"
    mtime = datetime.fromtimestamp(os.path.getmtime(workbook_path))
    recorded = recorded_path(workbook_path)
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO reporting_rounds
                (reporting_date, label, source_workbook, month_count, source_mtime)
            VALUES (:d, :label, :book, :months, :mtime)
            ON CONFLICT (reporting_date) DO UPDATE SET
                label = EXCLUDED.label,
                source_workbook = EXCLUDED.source_workbook,
                month_count = EXCLUDED.month_count,
                source_mtime = EXCLUDED.source_mtime,
                loaded_at = now()
        """), {"d": reporting_date, "label": label,
               "book": recorded,
               "months": int(month_count), "mtime": mtime})
    return {"reporting_date": reporting_date, "label": label,
            "source_workbook": recorded,
            "month_count": int(month_count)}


def round_meta(reporting_date):
    """The registered round as a dict, or None if it was never loaded."""
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT reporting_date, label, source_workbook, month_count, "
            "source_mtime, loaded_at FROM reporting_rounds "
            "WHERE reporting_date = :d"), {"d": reporting_date}).fetchone()
    if row is None:
        return None
    return {"reporting_date": row[0], "label": row[1],
            "source_workbook": row[2], "month_count": row[3],
            "source_mtime": row[4], "loaded_at": row[5]}


def delete_round(reporting_date):
    """Remove a round entirely: its data rows and its registration.

    Used by the upload when a load fails part-way through - a half-written
    round must never be served. `ratings_policy` follows the registration by
    foreign key, so deleting the round row takes its policy with it.
    """
    with engine.begin() as conn:
        for table in ('data_sheet_official', 'credit_risk_baseline',
                      'credit_risk_assumptions', 'bank_groups'):
            conn.execute(text(f"DELETE FROM {table} WHERE reporting_date = :d"),
                         {"d": reporting_date})
        conn.execute(text("DELETE FROM reporting_rounds WHERE reporting_date = :d"),
                     {"d": reporting_date})


def available_rounds():
    """Every registered round with its loaded row counts, oldest first."""
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT r.reporting_date, r.label, r.source_workbook, r.month_count,
                   r.source_mtime, r.loaded_at,
                   (SELECT count(*) FROM data_sheet_official d
                     WHERE d.reporting_date = r.reporting_date) AS data_rows,
                   (SELECT count(*) FROM credit_risk_assumptions a
                     WHERE a.reporting_date = r.reporting_date) AS assumptions,
                   (SELECT count(*) FROM credit_risk_baseline b
                     WHERE b.reporting_date = r.reporting_date) AS baseline_rows
            FROM reporting_rounds r ORDER BY r.reporting_date
        """)).fetchall()
    return [{"reporting_date": r[0], "label": r[1], "source_workbook": r[2],
             "month_count": r[3], "source_mtime": r[4], "loaded_at": r[5],
             "data_rows": r[6], "assumptions": r[7], "baseline_rows": r[8],
             "is_default": str(r[0]) == DEFAULT_ROUND} for r in rows]


def parse_round(raw, default=DEFAULT_ROUND):
    """A `?round=` value (or the default) as a date. ValueError if malformed."""
    if raw is None or not str(raw).strip():
        raw = default
    try:
        return date.fromisoformat(str(raw).strip())
    except ValueError:
        raise ValueError(f"round must be YYYY-MM-DD (got {raw!r})")


if __name__ == "__main__":
    ensure_schema()
    print(f"Schema ready. Default round: {DEFAULT_ROUND}")
    for r in available_rounds():
        flag = " (default)" if r["is_default"] else ""
        print(f"  {r['reporting_date']}  {r['label']:12} {r['source_workbook']:26} "
              f"{r['month_count']} months  data={r['data_rows']} "
              f"assumptions={r['assumptions']} baseline={r['baseline_rows']}{flag}")
