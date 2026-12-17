"""Load a workbook's Data sheet into Postgres, as reported.

Reads the "Data" sheet of whichever workbook is given - the reporting round is
ST_Model.xlsm - and keys every row by the round's reporting date, so several
rounds can live in one table. The Data sheet
is one long column of reporting blocks sharing a single header row (row 3:
ALL / DOMESTIC / FOREIGN / EAC, four peer groups, then bank codes in columns
C..BN). This loader walks every block, not just the credit-risk one, so the web
app can show the sheet in full.

Block boundaries are spelled out in PARTS below rather than detected, because
the workbook's own formatting is not a reliable structure signal: row 93 is a
total but carries indent 2, row 95 is bold while its siblings are not, and
rows 254-259 sit at indent 6. Titles are taken from the sheet's own text.
Both workbooks share this row layout, so PARTS carries over as it stands.

The reporting date is read from the sheet's own banner (B2), not hardcoded.
Loading a round again replaces exactly that round's rows and leaves the other
round untouched.

Re-run whenever a model workbook is refreshed. Close it in Excel first.
"""
import sys
from datetime import date

import pandas as pd
from openpyxl.utils import get_column_letter
from sqlalchemy import text

import model_workbook
import rounds
from database import engine

HEADER_ROW = 3
# The row beneath the headers carries each bank's own classification
# (Domestic / Foreign / EAC / Gov).  It is a property of the institution, not
# a value in a reporting block, so it is loaded into its own table rather than
# data_sheet_official.  The report's T2.7 table needs it for the Government
# banks row.
CLASSIFICATION_ROW = 4
FIRST_COL, LAST_COL = 3, 66   # C .. BN

AGGREGATES = {"ALL", "DOMESTIC", "FOREIGN", "EAC"}
PEER_GROUPS = {"TOP 5", "TOP 10", "FROM 11 TO 30", "FROM 31 TO 52"}

# (part, section, first_row, last_row). A part is a top-level block of the
# sheet; sections subdivide it. Both names come from the sheet's own headings,
# except where noted. Heading rows themselves are not emitted as data rows.
PARTS = [
    # --- Table A1: balance sheet (rows 5-35) ---
    ("Table A1 - Balance sheet", "Assets",                                   5,  19),
    ("Table A1 - Balance sheet", "Liabilities",                             20,  28),
    ("Table A1 - Balance sheet", "Equity",                                  29,  35),

    # --- Income statement (heading row 37) ---
    ("Income statement", "Income statement",                                38,  60),

    # --- Table A2: other input data (heading row 62) ---
    ("Table A2 - Other input data", "Off Balance Sheet Activities",         64,  72),
    ("Table A2 - Other input data", "Capital",                              74,  84),
    ("Table A2 - Other input data", "Risk weighted assets",                 86,  86),

    # --- Credit risk data (heading row 88). Sections as per the sheet. ---
    # Row 88 is the block heading but carries the sheet's own residual figures
    # (CRDB -3.098 etc), so it is kept as a row rather than dropped.
    ("Credit risk data", "Credit risk data",                                88,  88),
    ("Credit risk data", "Loan classification",                             89,  96),
    ("Credit risk data", "Loss provisions (by loan category)",              99, 106),
    ("Credit risk data", "Provision coverage ratios",                      108, 109),
    ("Credit risk data", "Loss provisions (by provisioning category)",     111, 114),
    ("Credit risk data", "Loan loss provisions (by asset type)",           116, 125),
    ("Credit risk data", "Reconciliation",                                 128, 136),
    ("Credit risk data", "Collateral reported against",                    137, 143),
    # Starts at 145, not 146: row 145 holds the unallocated residual
    # (row 89 - row 146 = 9.98234 for ALL), which is reported data.
    ("Credit risk data", "Sectoral structure of lending",                  145, 158),
    ("Credit risk data", "NPLs by sector",                                 160, 174),
    ("Credit risk data", "Provisions by sector",                           177, 191),
    ("Credit risk data", "Write offs",                                     193, 204),
    ("Credit risk data", "Due from other banks",                           206, 208),
    ("Credit risk data", "Largest exposures",                              211, 216),
    ("Credit risk data", "Largest exposures - security cover",             218, 223),
    ("Credit risk data", "Largest exposures - security type",              225, 230),

    # --- Funding ---
    ("Customer Deposits", "Customer Deposits",                             232, 242),
    ("Due to Other Banks (Deposits & Loans)", "Due to Other Banks (Deposits & Loans)", 244, 247),

    # --- Interest rate risk (headings rows 249 / 266) ---
    ("Interest rate risk data - Local Currency", "Local currency",          250, 264),
    ("Interest rate risk data - Foreign Currency", "Foreign currency",      267, 282),

    # --- Government bond portfolio (heading row 284) ---
    ("Structure of the Govt bond portfolio", "Volume",                     285, 292),
    # Rows 294-299 repeat Bond 1..6 with no heading of their own. Left unnamed
    # rather than guessed at.
    ("Structure of the Govt bond portfolio", "Second bond block (unlabelled in source)", 294, 299),

    # --- Weighted average interest rates (headings rows 301 / 316) ---
    ("Weighted Average Interest Rate (Local)", "Assets",                   302, 308),
    ("Weighted Average Interest Rate (Local)", "Liabilities",              309, 314),
    ("Weighted Average Interest Rate (Fcy)", "Assets",                     317, 323),
    ("Weighted Average Interest Rate (Fcy)", "Liabilities",                324, 329),

    # --- Liquidity (heading row 331) ---
    ("Liquid Assets & Liabilities", "Short Term Assets",                   332, 337),
    ("Liquid Assets & Liabilities", "Short-term liabilities",              338, 344),

    # --- FX (heading row 345) ---
    ("Exchange rate risk data", "Exchange rate risk data",                 346, 353),

    # --- Historic profitability (headings rows 355 / 364) ---
    ("Past 5 Yr Profits", "Past 5 Yr Profits",                             356, 362),
    ("Past 5 Yr ROA (%)", "Past 5 Yr ROA (%)",                             365, 371),

    # --- Interbank exposure matrix (heading rows 373-374). Unlike every other
    # block, each row here is a bank, and the value is that bank's exposure to
    # the bank named in the column. ---
    ("Total Exposure (Deposit + Loan) Data", "Exposure of bank in row to bank in column", 379, 439),
]

# Rows that head a sub-block within their section (rendered bold, no indent).
TOTAL_ROWS = {
    # Table A1 + income statement
    19, 20, 28, 29, 34, 35,
    40, 45, 49, 52, 53, 56, 58, 60,
    # Table A2
    64, 74, 75, 82, 86,
    # Credit risk (as previously curated in load_credit_risk_data.py)
    88, 145,
    89, 90, 93, 99, 100, 103, 111, 116, 128, 129, 130, 131, 137,
    146, 160, 161, 162, 177, 178, 179, 193, 206, 211, 218, 225,
    # Funding / IRR / bonds / WAIR / liquidity / FX
    232, 233, 236, 239, 242, 244, 247,
    251, 258, 269, 276,
    285, 292,
    332, 338,
    346,
    439,
}
# Rows indented one extra level under the row above them.
LEVEL_2_ROWS = {
    91, 92, 94, 95, 96, 101, 102, 104, 105, 106, 112, 113,
    234, 235, 237, 238, 240, 241, 245, 246,
}


def column_group(key):
    if key in AGGREGATES:
        return "aggregate"
    if key in PEER_GROUPS:
        return "peer"
    return "bank"


def indent_for(row):
    if row in TOTAL_ROWS:
        return 0
    if row in LEVEL_2_ROWS:
        return 2
    return 1


def load(workbook_path=None, reporting_date=None):
    """Load one round's Data sheet. Idempotent per reporting date.

    Returns a summary dict; re-running a round replaces exactly that round's
    rows.
    """
    wb = model_workbook.open_model(workbook_path)
    ws = wb[model_workbook.DATA_SHEET]
    if reporting_date is None:
        reporting_date = date.fromisoformat(model_workbook.reporting_date(ws))

    columns = []
    for c in range(FIRST_COL, LAST_COL + 1):
        key = ws.cell(HEADER_ROW, c).value
        if key is None or not str(key).strip():
            continue
        key = str(key).strip()
        columns.append({
            "column_index": c,
            "excel_column": get_column_letter(c),
            "column_key": key,
            "column_group": column_group(key),
        })

    # Only institutions have a classification.  A bank with a blank cell is
    # left out rather than guessed at; the report shows it as missing.
    classifications = []
    for col in columns:
        if col["column_group"] != "bank":
            continue
        group = ws.cell(CLASSIFICATION_ROW, col["column_index"]).value
        if group is None or not str(group).strip():
            continue
        classifications.append({
            "reporting_date": reporting_date,
            "column_key": col["column_key"],
            "group_name": str(group).strip(),
        })

    records = []
    seen_rows = set()
    for part, section, first, last in PARTS:
        for r in range(first, last + 1):
            label = ws.cell(r, 2).value
            if label is None or not str(label).strip():
                continue
            label = str(label).strip()
            if r in seen_rows:
                raise SystemExit(f"row {r} claimed by two parts - fix PARTS")
            seen_rows.add(r)

            values = []
            for col in columns:
                value = ws.cell(r, col["column_index"]).value
                values.append(value if isinstance(value, (int, float)) else None)

            # A labelled row with no numbers anywhere is a note in the sheet
            # (e.g. "(show On Bal Sheet + Off Bal sheet equiv)"), not data.
            is_note = all(v is None for v in values)

            for col, value in zip(columns, values):
                records.append({
                    "row_number": r,
                    "part": part,
                    "section": section,
                    "label": label,
                    "indent": indent_for(r),
                    "is_total": r in TOTAL_ROWS,
                    "is_note": is_note,
                    "column_key": col["column_key"],
                    "column_group": col["column_group"],
                    "value": value,
                    "reporting_date": reporting_date,
                })

    df = pd.DataFrame(records)
    rounds.ensure_schema()
    with engine.begin() as conn:
        replaced = conn.execute(
            text("DELETE FROM data_sheet_official WHERE reporting_date = :d"),
            {"d": reporting_date}).rowcount
        df.to_sql("data_sheet_official", conn, if_exists="append", index=False)
        conn.execute(
            text("DELETE FROM bank_groups WHERE reporting_date = :d"),
            {"d": reporting_date})
        if classifications:
            conn.execute(text("""
                INSERT INTO bank_groups (reporting_date, column_key, group_name)
                VALUES (:reporting_date, :column_key, :group_name)
            """), classifications)

    line_items = df["row_number"].nunique()
    print(f"Saved data_sheet_official: {df.shape[0]} records, "
          f"{line_items} line items x {len(columns)} columns, "
          f"{df['part'].nunique()} parts, as at {reporting_date}"
          + (f" (replaced {replaced} rows)" if replaced else ""))
    print(f"Saved bank_groups: {len(classifications)} institution "
          f"classifications")
    for part, grp in df.groupby("part", sort=False):
        print(f"   {part:45} {grp['row_number'].nunique():4} line items")
    return {"reporting_date": reporting_date, "records": int(df.shape[0]),
            "line_items": int(line_items), "columns": len(columns),
            "replaced": int(replaced)}


def main():
    load(sys.argv[1] if len(sys.argv) > 1 else None)


if __name__ == "__main__":
    main()
