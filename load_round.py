"""Load one workbook round: its registration, data, assumptions and baseline.

Usage:
    python load_round.py [ST_Model.xlsm] [--label "2024 round"]

Reads the reporting date (Data!B2) and the reporting period (Data!D2) from the
workbook itself, registers the round in reporting_rounds, then runs the three
round-scoped loaders for it. Re-running a round replaces exactly that round's
rows.

The round:
    ST_Model.xlsm  as at 2024-03-30 - the reporting round, 6 months

`load_workbook` is the same pipeline the Data tab's upload runs; anything the
workbook itself can be checked for before a row is written lives in
`describe`, and raises `WorkbookError` with something the user can act on.

Close the workbook in Excel first: Excel holds an exclusive lock.
"""
import argparse
import os
import sys
from datetime import date

import load_credit_risk_baseline
import load_data_sheet
import model_workbook
import rounds
import seed_assumptions
import seed_ratings_policy

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                'verification'))
from snapshot import snapshot_if_locked                    # noqa: E402


class WorkbookError(ValueError):
    """The file is not a model workbook we can load, or cannot be read.

    Raised with a message meant for whoever supplied the file (the CLI user or
    whoever is looking at the Data tab's upload), never a traceback.
    """


def month_count(wb):
    """Data!D2, beside its "Month count is" label at C2 (3 or 6).

    The cell keeps its workbook coordinate here because that is where the value
    is read from. The messages do not: they are shown in the Data tab's upload
    banner, where a reader has no sheet to look at, so they name the reporting
    period instead. They used to read "Data!D2 is not a month count" and
    "Data!D2 is out of range".
    """
    value = wb[model_workbook.DATA_SHEET].cell(2, 4).value
    try:
        months = int(value)
    except (TypeError, ValueError):
        raise WorkbookError(
            f"the file's reporting period is not a month count ({value!r})")
    if not 1 <= months <= 12:
        raise WorkbookError(
            f"the file's reporting period is out of range ({months} months)")
    return months


def describe(read_path):
    """(reporting_date, month_count) read from the workbook's own banner.

    Everything that can be checked before a single row is written: the file
    opens as a workbook, it carries a Data sheet, the banner names a date and
    D2 a period. Raises `WorkbookError` when the file is not the model.
    """
    try:
        wb = model_workbook.open_model(read_path)
    except model_workbook.ModelFileLocked:
        raise
    except Exception as exc:                    # openpyxl's many parse failures
        raise WorkbookError(
            f"the file could not be read ({exc}). Upload the model as .xlsm or "
            f".xlsx, with its values calculated and saved.")
    if model_workbook.DATA_SHEET not in wb.sheetnames:
        # Was "the workbook has no 'Data' sheet - is this the stress-testing
        # model?" - a sheet name the reader cannot see.
        raise WorkbookError(
            f"the file is missing the {model_workbook.DATA_SHEET!r} block - "
            f"is this the stress-testing model?")
    try:
        reporting_date = date.fromisoformat(
            model_workbook.reporting_date(wb[model_workbook.DATA_SHEET]))
    except SystemExit as exc:                   # reporting_date's own message
        raise WorkbookError(str(exc))
    return reporting_date, month_count(wb)


def load_workbook(workbook_path, label=None):
    """Register and load one workbook round; returns the round's meta.

    Idempotent per round: a workbook whose banner names a date already loaded
    replaces exactly that round's rows and leaves every other round untouched.
    """
    # Excel holds an exclusive lock while a workbook is open; read a snapshot
    # instead of asking for it to be closed.  The round is still registered
    # against the real workbook's name and mtime.
    read_path = snapshot_if_locked(workbook_path)
    if os.path.abspath(read_path) != os.path.abspath(workbook_path):
        print(f"{workbook_path} is open in Excel - reading a snapshot of it")

    reporting_date, months = describe(read_path)
    rounds.ensure_schema()
    meta = rounds.register_round(workbook_path, reporting_date, months, label)

    load_data_sheet.load(read_path, reporting_date)
    seed_assumptions.load(read_path, reporting_date)
    seed_ratings_policy.load(read_path, reporting_date)
    load_credit_risk_baseline.load(reporting_date)
    return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("workbook", nargs="?", default=model_workbook.MODEL_FILE,
                        help="model workbook (default: %(default)s)")
    parser.add_argument("--label", help="round label, e.g. '2024 round'")
    args = parser.parse_args()

    try:
        meta = load_workbook(args.workbook, args.label)
    except WorkbookError as exc:
        raise SystemExit(f"{args.workbook}: {exc}")
    print(f"Round {meta['reporting_date']} ({meta['label']}): "
          f"{meta['month_count']} months from {meta['source_workbook']}")

    print()
    print("Loaded rounds:")
    for r in rounds.available_rounds():
        flag = " (default)" if r["is_default"] else ""
        print(f"  {r['reporting_date']}  {r['label']:12} "
              f"{r['source_workbook']:26} {r['month_count']} months  "
              f"data={r['data_rows']} assumptions={r['assumptions']} "
              f"baseline={r['baseline_rows']}{flag}")


if __name__ == "__main__":
    main()
