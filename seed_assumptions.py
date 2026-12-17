"""Seed credit_risk_assumptions from the model's Assumptions S sheet.

Reads the "Assumptions S" sheet of whichever workbook is given and keys every
row by the round's reporting date. The 2024 round (ST_Model.xlsm) holds
minimum capital 10%, NPL increase 28.7%, provisioning 20%, and its own sector
and FX rates. Credit risk shock assumptions come
from rows 99-141 ("Credit Risk" Sheet Assumptions), capital assumptions from
rows 10-13, interest rate assumptions from rows 155-178 and the FX assumptions
from rows 187-195 with the Scenario selector at 270. Values are read out of the
workbook rather than hardcoded, so the
web app and the spreadsheet cannot drift apart. A blank cell in the sheet
means 0 (e.g. the Pass loan provisioning rate and the sector shocks left
empty).

A blank cell and a cell holding 0 are different things in the sheet and are
kept different here: blank is stored as NULL ("no assumption given"), 0 as 0
("explicitly no shock"). Six cells are blank: the collateral haircut, the
mining / tourism / NBFI / electricity & gas sector shocks, and Other.
Arithmetic treats NULL as zero, exactly as Excel treats an empty cell, so the
two produce the same numbers - but the distinction stays visible in the UI and
survives a round trip.

A ruling used to sit between the sheet and this table, forcing the pass-loan
provisioning rate to 3% because an earlier workbook carried 3% where the
assumptions sheet was blank. The model now leaves that cell blank in both
places, so the ruling has been withdrawn and the sheet governs; see
BOT_RULINGS below.

Each assumption also carries min/max bounds, which the API enforces on save.
The absence of bounds is what previously let the minimum capital requirement
be stored as -2.5.

Loading a round again replaces exactly that round's assumptions and leaves the
other round untouched. Re-run whenever a model workbook is refreshed. Close it
in Excel first.
NOTE: this resets any values edited in the web UI back to the workbook.
"""
import os
import sys
from datetime import date

from openpyxl.utils import get_column_letter
from sqlalchemy import text

import model_workbook
import rounds
from database import engine

# (shock_group, assumption_name, excel_row, unit, description, min, max, options)
# excel_row is the row on 'Assumptions S' whose column C holds the value.
SPEC = [
    # --- Capital assumptions (rows 5-13), apply to every shock ---
    ("Capital", "minimum_capital_requirement", 10, "%",
     "Minimum Capital Adequacy Ratio (Tier 1 & 2)", 0, 100, None),
    ("Capital", "applicable_tax_rate", 12, "%",
     "Applicable income tax rate", 0, 100, None),
    ("Capital", "percent_profit_retained", 13, "%",
     "Percentage of profit included in retained earnings", 0, 100, None),

    # --- Shock 1: Underprovisioning (rows 100-108) ---
    ("Shock 1", "shock1_pass_provisioning", 102, "%",
     "Assumed provisioning rate: Pass loans", 0, 100, None),
    ("Shock 1", "shock1_special_mention_provisioning", 103, "%",
     "Assumed provisioning rate: Special mention loans", 0, 100, None),
    ("Shock 1", "shock1_substandard_provisioning", 104, "%",
     "Assumed provisioning rate: Substandard loans", 0, 100, None),
    ("Shock 1", "shock1_doubtful_provisioning", 105, "%",
     "Assumed provisioning rate: Doubtful loans", 0, 100, None),
    ("Shock 1", "shock1_loss_provisioning", 106, "%",
     "Assumed provisioning rate: Loss loans", 0, 100, None),
    ("Shock 1", "shock1_collateral_haircut", 107, "%",
     "Assumed haircut on collateral", 0, 100, None),
    ("Shock 1", "shock1_impact_on_rwa_capital", 108, "%",
     "Impact on RWA / impact on capital", 0, 100, None),

    # --- Shock 2: Proportional increase in NPLs (rows 110-115) ---
    ("Shock 2", "shock2_npl_increase", 111, "%",
     "Assumed increase in NPLs", 0, 1000, None),
    ("Shock 2", "shock2_basis", 113, "",
     "The increase is proportional to", 1, 2,
     "1=Existing Performing Loans;2=Existing NPLs"),
    ("Shock 2", "shock2_provisioning_rate", 114, "%",
     "Assumed provisioning on the new NPLs", 0, 100, None),
    ("Shock 2", "shock2_impact_on_rwa_capital", 115, "%",
     "Impact on RWA / impact on capital", 0, 100, None),

    # --- Shock 3: Sectoral shocks to NPLs (rows 117-133) ---
    ("Shock 3", "shock3_agriculture", 120, "%", "Agriculture sector shock", 0, 100, None),
    ("Shock 3", "shock3_mining", 121, "%", "Mining sector shock", 0, 100, None),
    ("Shock 3", "shock3_manufacturing", 122, "%", "Manufacturing sector shock", 0, 100, None),
    # Named "Construction" on the assumptions sheet but "Real Estate &
    # Construction" in the Data sheet and on the Credit Risk sheet; BoT has
    # confirmed the wider bucket is meant, so the label follows the model.
    ("Shock 3", "shock3_construction", 123, "%",
     "Real Estate & Construction sector shock", 0, 100, None),
    ("Shock 3", "shock3_trade", 124, "%", "Trade sector shock", 0, 100, None),
    ("Shock 3", "shock3_tourism", 125, "%", "Tourism sector shock", 0, 100, None),
    ("Shock 3", "shock3_nbfi", 126, "%",
     "Non-Bank Financial Institutions shock", 0, 100, None),
    ("Shock 3", "shock3_transport_communication", 127, "%",
     "Transport & Communication sector shock", 0, 100, None),
    ("Shock 3", "shock3_personal", 128, "%", "Personal (Private) sector shock", 0, 100, None),
    ("Shock 3", "shock3_electricity_gas", 129, "%", "Electricity & Gas sector shock", 0, 100, None),
    ("Shock 3", "shock3_other", 130, "%", "Other sectors shock", 0, 100, None),
    ("Shock 3", "shock3_provisioning_rate", 132, "%",
     "Assumed provisioning rate on new NPLs", 0, 100, None),
    ("Shock 3", "shock3_impact_on_rwa_capital", 133, "%",
     "Change in RWA / change in capital", 0, 100, None),

    # --- Shock 4: Large exposures (rows 135-141) ---
    ("Shock 4", "shock4_num_exposures", 138, "",
     "Number of large exposures becoming NPLs (1-5)", 1, 5, None),
    ("Shock 4", "shock4_credit_support_recovery", 139, "%",
     "Credit support realised (collateral recovery)", 0, 100, None),
    ("Shock 4", "shock4_provisioning_rate", 140, "%",
     "Assumed provisioning rate", 0, 100, None),
    ("Shock 4", "shock4_impact_on_rwa_capital", 141, "%",
     "Change in RWA / change in capital", 0, 100, None),
]

# --- Interest rate risk (rows 151-178). Its own column layout: the rates sit
# in C, the parallel shift in E and the levelled curve in H, so these entries
# carry the column explicitly.
# (group, name, excel_row, column, unit, description, min, max, options)
SPEC_COLUMNS = [
    # The capital-basis switch, straight from the sheet's own C9 - the cell the
    # risk sheets' formulas ignore (BOT_QUESTIONS A1). 0 = Tier 1, 1 = Tier 1&2.
    ("Capital", "capital_basis_tier1_and_2", 9, 3, "",
     "Test capital against Tier 1 (0) or Tier 1 & 2 (1)",
     0, 1, "0=Tier 1;1=Tier 1 & 2"),

    # Bond durations, for the mark-to-market section. The section stays off,
    # exactly as the model has it, but the sheet's bond rows still read these
    # six durations so they remain editable inputs.
    ("Bond Inputs", "ir_bond1_duration", 165, 10, "",
     "Bond 1 duration", 0, 100, None),
    ("Bond Inputs", "ir_bond2_duration", 166, 10, "",
     "Bond 2 duration", 0, 100, None),
    ("Bond Inputs", "ir_bond3_duration", 167, 10, "",
     "Bond 3 duration", 0, 100, None),
    ("Bond Inputs", "ir_bond4_duration", 168, 10, "",
     "Bond 4 duration", 0, 100, None),
    ("Bond Inputs", "ir_bond5_duration", 169, 10, "",
     "Bond 5 duration", 0, 100, None),
    ("Bond Inputs", "ir_bond6_duration", 170, 10, "",
     "Bond 6 duration", 0, 100, None),

    # Shock 1's indirect leg. Its six parallel shifts are the Interest Rate
    # Risk sheet's own cells, read in load() below.
    ("Shock 1 — Indirect Impact", "ir_parallel_npl_increase", 176, 3, "%",
     "Loans becoming NPLs", 0, 100, None),
    ("Shock 1 — Indirect Impact", "ir_parallel_provisioning_rate", 177, 3, "%",
     "Provisioning rate on new NPLs", 0, 100, None),
    ("Shock 1 — Indirect Impact", "ir_parallel_rwa_impact", 178, 3, "%",
     "Impact on RWA / impact on capital", 0, 100, None),

    # Shock 2, the change in the shape of the curve. Only the three buckets the
    # sheet reads straight from the assumptions are stored; the engine
    # interpolates the rest exactly as the sheet does.
    ("Shock 2 — Curve Shape", "ir_shape_shift_lt_3m", 155, 8, "%",
     "Levelled curve: < 3 months", 0, 100, None),
    ("Shock 2 — Curve Shape", "ir_shape_shift_6_12m", 157, 8, "%",
     "Levelled curve: 6–12 months", 0, 100, None),
    ("Shock 2 — Curve Shape", "ir_shape_shift_gt_3y", 160, 8, "%",
     "Levelled curve: > 3 years", 0, 100, None),
    ("Shock 2 — Curve Shape", "ir_shape_npl_increase", 176, 5, "%",
     "Loans becoming NPLs", 0, 100, None),
    ("Shock 2 — Curve Shape", "ir_shape_provisioning_rate", 177, 5, "%",
     "Provisioning rate on new NPLs", 0, 100, None),
    ("Shock 2 — Curve Shape", "ir_shape_rwa_impact", 178, 5, "%",
     "Impact on RWA / impact on capital", 0, 100, None),

    # FX risk, rows 187-195 and the Scenario selector at 270. The block has its
    # own layout: the depreciation sits in column C, the appreciation in E and
    # the mixed move in G. An appreciation carries no indirect assumptions -
    # the sheet assumes it has no credit-quality effect.
    ("FX Risk 1", "fx_depreciation_usd", 187, 3, "%",
     "Assumed depreciation: net US$ position", 0, 100, None),
    ("FX Risk 1", "fx_depreciation_eur", 188, 3, "%",
     "Assumed depreciation: net Euro position", 0, 100, None),
    ("FX Risk 1", "fx_depreciation_gbp", 189, 3, "%",
     "Assumed depreciation: net GBP position", 0, 100, None),
    ("FX Risk 1", "fx_depreciation_other", 190, 3, "%",
     "Assumed depreciation: net positions in other currencies", 0, 100, None),
    ("FX Risk 1", "fx_depreciation_npl_increase", 193, 3, "%",
     "FX loans becoming NPLs after a depreciation", 0, 100, None),
    ("FX Risk 1", "fx_depreciation_provisioning_rate", 194, 3, "%",
     "Provisioning rate on the new NPLs", 0, 100, None),
    ("FX Risk 1", "fx_depreciation_rwa_impact", 195, 3, "%",
     "Impact on RWA / impact on capital", 0, 100, None),

    ("FX Risk 2", "fx_appreciation_usd", 187, 5, "%",
     "Assumed appreciation: net US$ position", 0, 100, None),
    ("FX Risk 2", "fx_appreciation_eur", 188, 5, "%",
     "Assumed appreciation: net Euro position", 0, 100, None),
    ("FX Risk 2", "fx_appreciation_gbp", 189, 5, "%",
     "Assumed appreciation: net GBP position", 0, 100, None),
    ("FX Risk 2", "fx_appreciation_other", 190, 5, "%",
     "Assumed appreciation: net positions in other currencies", 0, 100, None),

    # The mixed column is signed on the sheet (a depreciation in some
    # currencies, an appreciation in others), so its bounds span zero.
    ("FX Risk 3", "fx_mixed_usd", 187, 7, "%",
     "Assumed move: net US$ position", -100, 100, None),
    ("FX Risk 3", "fx_mixed_eur", 188, 7, "%",
     "Assumed move: net Euro position", -100, 100, None),
    ("FX Risk 3", "fx_mixed_gbp", 189, 7, "%",
     "Assumed move: net GBP position", -100, 100, None),
    ("FX Risk 3", "fx_mixed_other", 190, 7, "%",
     "Assumed move: net positions in other currencies", -100, 100, None),
    ("FX Risk 3", "fx_mixed_npl_increase", 193, 7, "%",
     "FX loans becoming NPLs after a mixed move", 0, 100, None),
    ("FX Risk 3", "fx_mixed_provisioning_rate", 194, 7, "%",
     "Provisioning rate on the new NPLs", 0, 100, None),
    ("FX Risk 3", "fx_mixed_rwa_impact", 195, 7, "%",
     "Impact on RWA / impact on capital", 0, 100, None),

    # Income risk (PART F): the rate the lost income on new NPLs is valued at,
    # from row 202 under '"Income Risk" Sheet Assumptions'.
    ("Income Risk", "income_average_lending_rate", 202, 3, "%",
     "Average rate on net loans and advances, used to value lost income",
     0, 100, None),

    # Liquidity risk, rows 212-242 and the Shock selector at 280. Two blocks:
    # the simple run's flat withdrawal rates and the selective run's min/max
    # pair, which the comparative safety index interpolates between.
    ("Liquidity", "liquidity_demand_domestic", 212, 3, "%",
     "Simple run: demand (domestic) deposits withdrawn per day", 0, 100, None),
    ("Liquidity", "liquidity_demand_foreign", 213, 3, "%",
     "Simple run: demand (foreign) deposits withdrawn per day", 0, 100, None),
    ("Liquidity", "liquidity_savings_domestic", 214, 3, "%",
     "Simple run: savings (domestic) deposits withdrawn per day", 0, 100, None),
    ("Liquidity", "liquidity_savings_foreign", 215, 3, "%",
     "Simple run: savings (foreign) deposits withdrawn per day", 0, 100, None),
    ("Liquidity", "liquidity_time_domestic", 216, 3, "%",
     "Simple run: time (domestic) deposits withdrawn per day", 0, 100, None),
    ("Liquidity", "liquidity_time_foreign", 217, 3, "%",
     "Simple run: time (foreign) deposits withdrawn per day", 0, 100, None),
    ("Liquidity", "liquidity_liquid_available_day", 219, 3, "%",
     "Simple run: liquid assets available in a day", 0, 100, None),
    ("Liquidity", "liquidity_other_available_day", 220, 3, "%",
     "Simple run: other assets available in a day", 0, 100, None),
    ("Liquidity", "liquidity_safety_premium", 230, 3, "%",
     "Selective run: premium for the criteria applied", 0, 100, None),
    ("Liquidity", "liquidity_demand_domestic_max", 233, 3, "%",
     "Selective run: demand (domestic) withdrawn per day - least safe bank", 0, 100, None),
    ("Liquidity", "liquidity_demand_domestic_min", 233, 4, "%",
     "Selective run: demand (domestic) withdrawn per day - safest bank", 0, 100, None),
    ("Liquidity", "liquidity_demand_foreign_max", 234, 3, "%",
     "Selective run: demand (foreign) withdrawn per day - least safe bank", 0, 100, None),
    ("Liquidity", "liquidity_demand_foreign_min", 234, 4, "%",
     "Selective run: demand (foreign) withdrawn per day - safest bank", 0, 100, None),
    ("Liquidity", "liquidity_savings_domestic_max", 235, 3, "%",
     "Selective run: savings (domestic) withdrawn per day - least safe bank", 0, 100, None),
    ("Liquidity", "liquidity_savings_domestic_min", 235, 4, "%",
     "Selective run: savings (domestic) withdrawn per day - safest bank", 0, 100, None),
    ("Liquidity", "liquidity_savings_foreign_max", 236, 3, "%",
     "Selective run: savings (foreign) withdrawn per day - least safe bank", 0, 100, None),
    ("Liquidity", "liquidity_savings_foreign_min", 236, 4, "%",
     "Selective run: savings (foreign) withdrawn per day - safest bank", 0, 100, None),
    ("Liquidity", "liquidity_time_domestic_max", 237, 3, "%",
     "Selective run: time (domestic) withdrawn per day - least safe bank", 0, 100, None),
    ("Liquidity", "liquidity_time_domestic_min", 237, 4, "%",
     "Selective run: time (domestic) withdrawn per day - safest bank", 0, 100, None),
    ("Liquidity", "liquidity_time_foreign_max", 238, 3, "%",
     "Selective run: time (foreign) withdrawn per day - least safe bank", 0, 100, None),
    ("Liquidity", "liquidity_time_foreign_min", 238, 4, "%",
     "Selective run: time (foreign) withdrawn per day - safest bank", 0, 100, None),
    ("Liquidity", "liquidity_selective_liquid_available_day", 241, 3, "%",
     "Selective run: liquid assets available in a day", 0, 100, None),
    ("Liquidity", "liquidity_selective_other_available_day", 242, 3, "%",
     "Selective run: other assets available in a day", 0, 100, None),
    ("Liquidity", "liquidity_shock_selected", 280, 3, "",
     "Liquidity shock carried over to the combined stress test", 1, 2,
     "1=Simple run;2=Selective run"),
    ("Liquidity", "liquidity_days", 281, 3, "",
     "The liquidity test is evaluated after this many days", 1, 5, None),

    # The Interbank sheet's single assumption (row 289), which the Scenario
    # sheet's contagion iterations apply: RWA moves by this share of each
    # iteration's capital change.
    ("Contagion", "contagion_impact_ratio", 289, 3, "%",
     "Impact on RWA / impact on capital in the contagion test", 0, 100, None),

    # The Scenario sheet's own P&L assumptions (rows 274-284). "Include opening
    # P&L items" brings the bank's reported income and expenses into the
    # calculation rather than counting only the shocks.
    ("Scenario", "scenario_include_opening_pnl", 274, 3, "",
     "Include the opening P&L items in the capital calculation", 0, 1,
     "0=No;1=Yes"),
    ("Scenario", "scenario_nii_shock", 275, 3, "%",
     "Autonomous net interest income shock (negative)", -100, 100, None),
    ("Scenario", "scenario_non_interest_income_shock", 276, 3, "%",
     "Autonomous non-interest income shock (negative)", -100, 100, None),
    ("Scenario", "scenario_non_interest_expense_shock", 277, 3, "%",
     "Autonomous non-interest expense shock (positive)", -100, 100, None),
    ("Scenario", "scenario_profit_in_car", 278, 3, "%",
     "Percentage of profit included in the CAR calculation", 0, 100, None),
    ("Scenario", "scenario_include_liquidity_bs", 283, 3, "",
     "Show the balance sheet after the liquidity test", 0, 1, "0=No;1=Yes"),
    ("Scenario", "scenario_margin_lost", 284, 3, "%",
     "Lost margin applied to the shrinking balance sheet", 0, 100, None),

    # The Scenario sheet's wiring: which shock each risk sheet carries over
    # (Assumptions S rows 265-270, "Calculated in ... sheet"). The platform
    # shows every shock and marks the selected one; the income sheet's
    # carried-over block consumes them.
    ("Scenario", "cr_scenario_shock", 265, 3, "",
     "Credit shock carried over to the combined stress test", 1, 4,
     "1=Underprovisioning;2=General NPL increase;3=Sectoral NPLs;4=Large exposures"),
    ("Scenario", "cr_add_large_exposure", 266, 3, "",
     "Add the large-exposure shock to credit shock 2 or 3", 0, 1,
     "0=No;1=Yes"),
    ("Scenario", "ir_scenario_shock", 268, 3, "",
     "Interest rate shock carried over to the combined stress test", 1, 2,
     "1=Parallel shift;2=Change in the yield curve"),
    ("Scenario", "fx_scenario_shock", 270, 3, "",
     "FX shock carried over to the combined stress test", 1, 3,
     "1=Depreciation;2=Appreciation;3=Mixed"),

    # The ratings policy's scalars: the regime selector and the
    # probability-of-default scale (Assumptions S row 334, "Probability of
    # failure" for ratings 5..1). The policy's 22 ratio rows - thresholds,
    # weights and flags - live in their own `ratings_policy` table, seeded by
    # seed_ratings_policy.py and edited on the Ratings page.
    ("Ratings", "ratings_regime", 296, 3, "",
     "Which indicator set grades the banks: BOT CAEL, Core FSI, or both",
     0, 2, "0=BOT CAEL;1=Core FSI;2=Both"),
    ("Ratings", "ratings_pd_rating_5", 334, 3, "%",
     "Probability of default for a rating of 5 (riskiest)", 0, 100, None),
    ("Ratings", "ratings_pd_rating_4", 334, 4, "%",
     "Probability of default for a rating of 4", 0, 100, None),
    ("Ratings", "ratings_pd_rating_3", 334, 5, "%",
     "Probability of default for a rating of 3", 0, 100, None),
    ("Ratings", "ratings_pd_rating_2", 334, 6, "%",
     "Probability of default for a rating of 2", 0, 100, None),
    ("Ratings", "ratings_pd_rating_1", 334, 7, "%",
     "Probability of default for a rating of 1 (safest)", 0, 100, None),
]

# Cells that hold a word where the platform stores a number. 'Include
# revaluation of bonds?' is answered Yes/No on the assumptions sheet; the
# engine reads it as a flag.
TEXT_AS_NUMBER = {"No": 0.0, "Yes": 1.0, "no": 0.0, "yes": 1.0,
                  "Tier 1": 0.0, "Tier 1&2": 1.0, "Tier 1 & 2": 1.0,
                  # The ratings regime selector (Assumptions S!C296).
                  "BOT CAEL": 0.0, "Core FSI": 1.0, "Both": 2.0}


def all_spec():
    """SPEC and SPEC_COLUMNS normalised to one shape, with the column filled."""
    for group, name, row, unit, desc, lo, hi, options in SPEC:
        yield group, name, row, 3, unit, desc, lo, hi, options
    yield from SPEC_COLUMNS

# Where BoT's workbooks disagree, the Bank rules which governs. Recorded here,
# applied after the sheet is read, and printed by the seeder, so an overridden
# value never looks like it came straight from the model.
#
# This table used to force shock1_pass_provisioning to 3%, because
# CREDIT_RISK.xlsx row 11 carried 3% against a blank in ASSUMPTIONS.xlsx row
# 102. ST_Model.xlsm - the workbook the platform now follows - leaves that
# cell blank in both places, so the ruling has no remaining basis and the
# model's blank (0%) governs. It needs BoT's confirmation: reinstating the
# entry restores the old behaviour.
BOT_RULINGS = {}

# Values the 2024 round fixes regardless of the sheet cell. The risk tests
# reproduce the workbook's Tier 1 basis, which is also what C9 says; pinning it
# keeps that decision from drifting if the cell is edited later.
FIXED_VALUES = {'capital_basis_tier1_and_2': 0.0}


# Settings the platform models itself: decisions the workbook has no cell for.
# They seed a default and are edited on the Assumptions tab like any other
# assumption. (group, name, default, unit, description, min, max, options)
#
# The 2024 round reproduces the workbook. The per-round fidelity switches that
# used to sit here - period factor, interest-rate shifts, the >3yr liability
# row, FX pairing and the Shock 4 assumption - were removed once those choices
# became fixed. Liquidity's next-bank columns remain a setting because the
# reproduction is deliberately incomplete: the model's own shift is followed,
# but the two rows it reads from their own columns stay with their own bank.
PLATFORM_SETTINGS = [
    ("Liquidity", "sheet_liquidity_columns", 1.0, "",
     "Read the six shifted bank columns from the next bank's figures, as the "
     "model does (fixed for this round)",
     0, 1, "0=Each bank's own figures;1=Model's next-bank columns"),
]

# The Interest Rate Risk sheet's own parallel-shift cells, F16:F21: bucket 1
# links to Assumptions S, the other five are hardcoded at 5.74 (BOT_QUESTIONS
# A3). The 2024 round reproduces the sheet, so these are now the only parallel
# shifts the engine reads.
#
# The third element is the repricing bucket each cell shifts. It gives each of
# the six inputs a label that says which bucket it fills instead of leaving six
# identical boxes distinguished only by a cell address.
IR_SHEET_NAME = 'Interest Rate Risk'
IR_SHIFT_GROUP = 'Shock 1 — Parallel Shift Values'
IR_SHEET_SHIFTS = [
    ('ir_sheet_shift_lt_3m', 16, '< 3 months'),
    ('ir_sheet_shift_3_6m', 17, '3-6 months'),
    ('ir_sheet_shift_6_12m', 18, '6-12 months'),
    ('ir_sheet_shift_1_2y', 19, '1-2 years'),
    ('ir_sheet_shift_2_3y', 20, '2-3 years'),
    ('ir_sheet_shift_gt_3y', 21, '> 3 years'),
]


def ir_shift_description(bucket):
    """The label the six parallel-shift inputs carry on screen."""
    return f"Parallel shift: {bucket}"


def load(workbook_path=None, reporting_date=None):
    """Load one round's assumptions. Idempotent per reporting date."""
    wb = model_workbook.open_model(workbook_path)
    ws = wb[model_workbook.ASSUMPTIONS_SHEET]
    if reporting_date is None:
        reporting_date = date.fromisoformat(
            model_workbook.reporting_date(wb[model_workbook.DATA_SHEET]))

    rows = []
    applied_rulings = []
    for order, spec in enumerate(all_spec(), start=1):
        group, name, excel_row, column, unit, desc, lo, hi, options = spec
        raw = ws.cell(excel_row, column).value
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            value = None         # blank in the sheet stays blank here
        elif isinstance(raw, (int, float)):
            value = float(raw)
        elif isinstance(raw, str) and raw.strip() in TEXT_AS_NUMBER:
            value = TEXT_AS_NUMBER[raw.strip()]
        else:
            raise SystemExit(
                f"{name}: row {excel_row} column "
                f"{get_column_letter(column)} is not numeric ({raw!r})")

        if name in BOT_RULINGS:
            ruled, note = BOT_RULINGS[name]
            applied_rulings.append((name, value, ruled, note))
            value = ruled
        if name in FIXED_VALUES:
            value = FIXED_VALUES[name]

        if value is not None and not (lo <= value <= hi):
            raise SystemExit(
                f"{name}: value {value} is outside bounds [{lo}, {hi}]")
        rows.append({
            "shock_group": group, "assumption_name": name,
            "assumption_value": value, "unit": unit, "description": desc,
            "min_value": float(lo), "max_value": float(hi),
            "display_order": order, "excel_row": excel_row, "options": options,
            "reporting_date": reporting_date,
        })

    # The sheet's own parallel-shift cells (see IR_SHEET_SHIFTS).
    ws_ir = wb[IR_SHEET_NAME]
    for name, sheet_row, bucket in IR_SHEET_SHIFTS:
        raw = ws_ir.cell(sheet_row, 6).value          # column F
        value = float(raw) if isinstance(raw, (int, float)) else None
        rows.append({
            "shock_group": IR_SHIFT_GROUP, "assumption_name": name,
            "assumption_value": value, "unit": "%",
            "description": ir_shift_description(bucket),
            "min_value": -100.0, "max_value": 100.0,
            "display_order": len(rows) + 1, "excel_row": sheet_row,
            "options": None, "reporting_date": reporting_date,
        })

    # Settings with no workbook cell: seeded with their default, then edited
    # like any other assumption.
    for group, name, value, unit, desc, lo, hi, options in PLATFORM_SETTINGS:
        rows.append({
            "shock_group": group, "assumption_name": name,
            "assumption_value": float(value), "unit": unit, "description": desc,
            "min_value": float(lo), "max_value": float(hi),
            "display_order": len(rows) + 1, "excel_row": None, "options": options,
            "reporting_date": reporting_date,
        })

    # A fresh round starts with all three scenario columns equal to the
    # workbook's value. The Bank differentiates them on the Assumptions page;
    # starting them blank would make the report's Adverse and Severe columns
    # read as zero.
    for row in rows:
        row["adverse_value"] = row["assumption_value"]
        row["severe_value"] = row["assumption_value"]

    # The table's shape (round column, unique key) is rounds.ensure_schema's
    # job; this loader only replaces its own round's rows.
    rounds.ensure_schema()
    with engine.begin() as conn:
        deleted = conn.execute(
            text("DELETE FROM credit_risk_assumptions WHERE reporting_date = :d"),
            {"d": reporting_date}).rowcount
        conn.execute(text("""
            INSERT INTO credit_risk_assumptions
                (shock_group, assumption_name, assumption_value,
                 adverse_value, severe_value, unit, description,
                 min_value, max_value, display_order, excel_row, options,
                 reporting_date)
            VALUES
                (:shock_group, :assumption_name, :assumption_value,
                 :adverse_value, :severe_value, :unit, :description,
                 :min_value, :max_value, :display_order, :excel_row, :options,
                 :reporting_date)
        """), rows)

    blanks = sum(1 for r in rows if r["assumption_value"] is None)
    source = os.path.basename(workbook_path or model_workbook.MODEL_FILE)
    print(f"Seeded credit_risk_assumptions: {len(rows)} assumptions for round "
          f"{reporting_date} from {source} ({model_workbook.ASSUMPTIONS_SHEET}) "
          f"rows 10-195 and 270 ({blanks} left blank)"
          + (f" (replaced {deleted} rows)" if deleted else ""))
    for name, sheet_value, ruled, note in applied_rulings:
        shown = "(blank)" if sheet_value is None else sheet_value
        print(f"   BoT ruling applied: {name} {shown} -> {ruled}")
        print(f"      {note}")
    for group in dict.fromkeys(r["shock_group"] for r in rows):
        items = [r for r in rows if r["shock_group"] == group]
        print(f"   {group:10} {len(items):2} assumptions")
        for r in items:
            shown = "(blank)" if r["assumption_value"] is None else \
                f"{r['assumption_value']}{r['unit']}"
            row_ref = f"{r['excel_row']:>3}" if r["excel_row"] is not None else "  -"
            print(f"      row {row_ref}  {r['assumption_name']:36} = {shown:>9}")
    return {"reporting_date": reporting_date, "assumptions": len(rows),
            "blanks": blanks, "replaced": int(deleted)}


def main():
    load(sys.argv[1] if len(sys.argv) > 1 else None)


if __name__ == "__main__":
    main()
