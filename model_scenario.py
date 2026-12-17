"""The model's MF Scenario sheet (PART I) - the combined scenario result.

Everything the other sheets compute meets here. The sheet takes one selected
shock from each risk sheet, adds them up, and reports what the banking system
looks like afterwards:

    Step 1  capital, RWA and CAR after the macro shocks
    Step 2  the P&L, including the autonomous shocks and the lost income
    Balance sheet   assets, liabilities and equity after the shocks
    Reg capital     capital and RWA after every adjustment, with the top-up
    Step 3  the liquidity test re-run from the post-shock balance sheet
    Step 4  the interbank contagion test - who fails when a counterparty does

Each risk sheet publishes a "carried over to Scenario sheet" block for exactly
this purpose - credit rows 317-320, interest rate 271-278, FX 140-147 and
income 126-139 - and this module reads those rather than re-deriving them, so
the selection logic lives in one place per risk. Step 3 reads the Liquidity
Risk (Post) sheet's carried-over block instead (model_liquidity.post_carryover).

This is a *seventh* engine, alongside the six already in the project:
    app.py           rows = institutions, from the 2019 supervisory returns
    model_shocks     credit risk (PART C)
    model_ir         interest rate risk (PART D)
    model_fx         foreign exchange risk (PART E)
    model_income     income risk (PART F)
    model_liquidity  liquidity risk (PART G)
    this module      the combined scenario (PART I), which consumes C-G

Steps 3 and 4 need their own workbook caveats:

* Step 3's carried-over block selects one liquidity shock and day
  (`Assumptions S!C280`/`C281`); the workbook's own workings mispoint two of
  the unselected days (BOT_QUESTIONS B16) and its "pre-shock" ratio row reads
  Data!499, a row that exists in neither workbook's Data sheet (B15).  The
  engine computes the intended rows.
* Step 4's failure vectors are hand-typed on the VersionControl sheet in a
  bank order that differs from the exposure matrix's, and the workbook's
  cached iteration results do not match its own current vectors - the block
  cannot be reproduced from the file at all (BOT_QUESTIONS B14).  The engine
  iterates the sheet's evident rule itself, pairing counterparties by name.

The sheet's summary metrics and ratings are likewise not built yet.

Differences from the sheet, all deliberate:
    * the part-period factors use the real month count, not Data!$P$1 - the
      same correction already applied to the interest rate and income sheets
    * `Assumptions S!C283` ("Shocked B/S to show Liquidity Test impacts") is
      set to "No", so the balance sheet rows are the pre-shock figures; the
      live branch would need the Post-shock liquidity sheet
"""
import numpy as np
import pandas as pd

import model_contagion
import model_fx
import model_income
import model_ir
import model_liquidity
import model_ratios
import model_shocks

# --- Data sheet source rows ---------------------------------------------
D_TOTAL_ASSETS = 19
D_LIQUID_ASSETS = 332          # "Short Term Assets"
D_TOTAL_LIABILITIES = 28
D_TOTAL_EQUITY = 34
D_GROSS_INTEREST_INCOME = 38
D_NET_INTEREST_INCOME = 40
D_NON_INTEREST_INCOME = 45
D_NON_INTEREST_EXPENSE = 49
D_PROVISIONS = 52
D_NPAT = 58
D_TOTAL_CAPITAL = 74
D_RWA = 86
D_PROFITS_3YR = [358, 359, 360]
D_PROFITS_5YR = 361

# The balance-sheet comparisons block (MF rows 160-188) reads its own set.
D_GROSS_LOANS = 89             # credit block's "Gross Loans & Advances"
D_NPL = 93                     # "Non performing loans (NPLs), gross"
D_PROVISIONS_HELD = 99         # "Loss Provisions (by Loan Category)"
D_INTEREST_IN_SUSPENSE = 130   # the sheet subtracts this in "net loans"
D_NET_LOANS = 131              # "Net Loans & Advances"
D_TOTAL_DEPOSITS = 232         # "Customer Deposits"
D_EARNING_ASSET_ROWS = (7, 8, 10, 11, 17)   # T Bills, Govt bonds, due from
                               # banks, gross loans, other assets
D_LARGEST_EXPOSURES = (212, 216)   # the five largest exposures (BOT_QUESTIONS C2)
D_FX_LOANS = 353               # "FX loans (Net)" for the FX-loans ratio
D_ROA_STDEV = 370              # 5-year ROA standard deviation (Z-score)

# The rows the P&L and balance-sheet blocks need, zero-filled when a round's
# Data sheet does not carry them (Excel reads an absent cell as zero).
_REQUIRED_ROWS = ((D_TOTAL_ASSETS, D_LIQUID_ASSETS, D_TOTAL_LIABILITIES,
                   D_TOTAL_EQUITY, D_GROSS_INTEREST_INCOME, D_NET_INTEREST_INCOME,
                   D_NON_INTEREST_INCOME, D_NON_INTEREST_EXPENSE, D_PROVISIONS,
                   D_NPAT, D_TOTAL_CAPITAL, D_RWA, D_GROSS_LOANS, D_NPL,
                   D_PROVISIONS_HELD, D_INTEREST_IN_SUSPENSE, D_NET_LOANS,
                   D_TOTAL_DEPOSITS, D_FX_LOANS, D_ROA_STDEV)
                  + tuple(D_PROFITS_3YR) + (D_PROFITS_5YR,)
                  + tuple(D_EARNING_ASSET_ROWS)
                  + tuple(range(D_LARGEST_EXPOSURES[0], D_LARGEST_EXPOSURES[1] + 1)))

# --- The interbank exposure block (step 4 and the Contagion tab) ----------
# The counterparty list and the contagion rule live in model_contagion, so
# the Scenario sheet's step 4 and the Contagion Risk sheet's engine share one
# implementation.  Data rows 379-438: one counterparty per row, in the
# sheet's own order, columns = the lender institutions; only negative cells
# become losses.  The four peer-group rows and BOT/TMRC/FIRSTHOUSING carry no
# exposures at all (every cell zero), so in practice the counterparties are
# the 40-odd banks with interbank positions.

# The reporting period, as on the Data sheet's banner. The sheet multiplies by
# Data!$P$1 (16) in the part-period terms; see the module docstring.
MONTH_COUNT = 6
SHEET_PERIOD_REF = 'Data!$P$1'

# The sheet holds GDP as a typed-in constant in its own D30.
GDP = 107657.40490829543

# Unlike the risk sheets, the MF Scenario sheet reads its pre-shock capital
# from row 74 (Total capital / Tier 1 & 2) whatever Assumptions S!C9 says -
# one more place the workbook contradicts itself (BOT_QUESTIONS A1). The
# platform mirrors the sheet: the `capital_basis_tier1_and_2` setting applies
# to the risk sheets and deliberately does NOT reach this engine.

TZS = 'TZS Billions'
PCT = '%'


def pct(assumptions, name):
    """A percentage assumption, where a blank cell counts as zero."""
    value = assumptions.get(name)
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return 0.0
    return float(value)


def car(capital, rwa):
    """The sheet guards every CAR with IF(rwa=0, 0, capital/rwa*100)."""
    return np.where(pd.isna(rwa), np.nan,
                    np.where(rwa == 0, 0.0, capital / rwa.replace(0, np.nan) * 100))


def ratio(numerator, denominator):
    """A percentage ratio, guarded as the sheet guards every one."""
    result = numerator / denominator.replace(0, np.nan) * 100
    return pd.Series(np.where(denominator == 0, 0.0, result), index=denominator.index)


def inputs(wide, assumptions, min_car, months):
    """The four selected shocks, as the risk sheets hand them over."""
    credit = {row: series for row, _l, _u, series
              in model_shocks.carryover(wide, assumptions, min_car)}
    interest = {row: series for row, _l, _u, series
                in model_ir.carryover(wide, assumptions, min_car, months)}
    choice = int(pct(assumptions, 'fx_scenario_shock')) or 1
    if choice not in model_fx.FUNCTIONS:
        choice = 1
    fx = model_fx.FUNCTIONS[choice](wide, assumptions, min_car)[3]
    income = model_income.carryover_series(wide, assumptions, min_car, months)
    return credit, interest, fx, income


def _ensure(wide):
    """Zero-fill the Data rows the scenario blocks need (in place)."""
    for row in _REQUIRED_ROWS:
        if row not in wide.columns:
            wide[row] = 0.0


def pnl(wide, assumptions, lost_income, credit_prov, fx_prov, ir_prov,
        ir_direct, fx_direct, months, period_months):
    """The combined P&L (sheet rows 107-143), exactly as the sheet builds it.

    Returns every series the step-2 rows show; rows 139 (share of NPAT
    included in retained earnings) and 141 (net cash losses) are also what
    the Post-shock liquidity sheet reads back as its rows 63/64.
    """
    opening = pct(assumptions, 'scenario_include_opening_pnl') != 0
    npat = wide[D_NPAT]
    profits_3yr = sum(wide[r] for r in D_PROFITS_3YR)
    three_year = pd.Series(np.where(profits_3yr == 0, 0.0, profits_3yr / 3),
                           index=wide.index)
    nii = wide[D_NET_INTEREST_INCOME]
    non_interest = wide[D_NON_INTEREST_INCOME]
    expenses = wide[D_NON_INTEREST_EXPENSE]

    current_nii = nii if opening else pd.Series(0.0, index=wide.index)
    lost_margin = pd.Series(0.0, index=wide.index)   # only when C283 is "Yes"
    nii_shock = nii * months / 12 * pct(assumptions, 'scenario_nii_shock') / 100
    adjusted_nii = current_nii + lost_income + lost_margin + nii_shock

    current_non_interest = non_interest if opening else pd.Series(0.0, index=wide.index)
    non_interest_shock = (non_interest * months / 12
                          * pct(assumptions, 'scenario_non_interest_income_shock') / 100)
    expense_base = -expenses * months / 12 if opening else pd.Series(0.0, index=wide.index)
    expense_allowed = -expenses if opening else pd.Series(0.0, index=wide.index)
    expense_shock = (-expenses * 12 / months
                     * pct(assumptions, 'scenario_non_interest_expense_shock') / 100)
    current_provisions = (-wide[D_PROVISIONS] * 12 / months if opening
                          else pd.Series(0.0, index=wide.index))
    new_provisions = credit_prov + fx_prov + ir_prov

    npbt = (adjusted_nii + current_non_interest + non_interest_shock + ir_direct
            + fx_direct + expense_allowed + expense_shock + current_provisions
            + new_provisions)
    tax = pd.Series(np.where(npbt <= 0, 0.0, -npbt * pct(assumptions, 'applicable_tax_rate') / 100),
                    index=wide.index)
    return {
        'npat': npat,
        'three_year': three_year,
        'current_nii': current_nii,
        'lost_margin': lost_margin,
        'nii_shock': nii_shock,
        'adjusted_nii': adjusted_nii,
        'current_non_interest': current_non_interest,
        'non_interest_shock': non_interest_shock,
        'expense_base': expense_base,
        'expense_allowed': expense_allowed,
        'expense_shock': expense_shock,
        'current_provisions': current_provisions,
        'new_provisions': new_provisions,
        'npbt': npbt,
        'tax': tax,
        'npat_after': npbt + tax,
        'net_cash_losses': (adjusted_nii + current_non_interest + non_interest_shock
                            + ir_direct + fx_direct + expense_allowed + expense_shock
                            + expense_base + current_provisions),
        'non_cash_losses': current_provisions + new_provisions,
    }


def build(wide, assumptions, min_car, months=None, period_months=None, banks=None,
          policy=None):
    """Run the combined scenario and return one payload per MF Scenario block.

    `months` is the period factor for the part-period terms; `period_months` is
    the round's real month count, which the sheet's NPAT gross-up row (113)
    divides by whatever the factor is - its bank columns read `Data!$D$2`
    there while their other period terms read `$P$1`. Defaults keep the two
    the same, which is what a normal round wants.  `banks` lists the column
    keys that are individual banks, which the post-shock liquidity test's
    safety index scales over.  `policy` is the round's ratings policy
    (model_ratios.load_policy); without it the summary-metrics/ratings blocks
    are omitted, which keeps callers that predate the ratings chain working.
    """
    return build_blocks(wide, assumptions, min_car, months=months,
                        period_months=period_months, banks=banks,
                        policy=policy)[0]


def build_part_j(wide, assumptions, min_car, months=None, period_months=None,
                 banks=None, policy=None):
    """The Ratios sheet (Part J): the scenario's tail restated per bank as
    baseline / shocked / difference.  Verified against the `Ratios` sheet."""
    return build_blocks(wide, assumptions, min_car, months=months,
                        period_months=period_months, banks=banks,
                        policy=policy)[1]


def build_blocks(wide, assumptions, min_car, months=None, period_months=None,
                 banks=None, policy=None):
    """(MF Scenario payloads, Ratios payloads); see build() for the rest."""
    months = MONTH_COUNT if months is None else months
    period_months = months if period_months is None else period_months
    no_data = sorted(wide.index[wide[D_TOTAL_CAPITAL].isna() | wide[D_RWA].isna()].tolist())
    wide = wide.fillna(0)
    _ensure(wide)

    credit, interest, fx, income = inputs(wide, assumptions, min_car, months)

    def emit(series):
        return {k: (None if k in no_data or pd.isna(v) else float(v))
                for k, v in pd.Series(series, index=wide.index).items()}

    capital = wide[D_TOTAL_CAPITAL]
    rwa = wide[D_RWA]

    # --- Step 1: capital, RWA and CAR after the macro shocks (37-104) -----
    credit_prov = -credit[318]
    credit_rwa = -credit[319]
    fx_direct = fx['direct']
    fx_prov = -fx['provisions']
    ir_direct = interest[271]
    ir_prov = -interest[276]
    lost_income = -income['total']

    capital_post = capital + credit_prov + fx_direct + fx_prov + ir_direct + ir_prov + lost_income
    fx_rwa_direct = fx['rwa_direct']
    fx_rwa_indirect = fx['rwa_indirect']
    rwa_post = (rwa + credit_rwa + fx_rwa_direct + fx_rwa_indirect
                + interest[272] + interest[277] + lost_income)
    car_pre = pd.Series(car(capital, rwa), index=wide.index)
    car_post = pd.Series(car(capital_post, rwa_post), index=wide.index)

    def over_pre(series):
        return ratio(series, capital)

    def over_rwa(series):
        return ratio(series, rwa)

    step1 = [
        (40, 'Pre-shock capital', TZS, capital),
        (41, 'Credit - New Provisions on New NPLs', TZS, credit_prov),
        (42, 'FX - Rate change (direct)', TZS, fx_direct),
        (43, 'FX - New Provisions (indirect)', TZS, fx_prov),
        (44, 'Interest - Rate Change (direct)', TZS, ir_direct),
        (45, 'Interest - New Provisions (indirect)', TZS, ir_prov),
        (46, 'Credit, Interest & FX - Lost Income on NPLs', TZS, lost_income),
        (47, 'Post-shock capital', TZS, capital_post),
        (50, 'Credit - New Provisions on New NPLs', PCT, over_pre(credit_prov)),
        (51, 'FX - Rate change (direct)', PCT, over_pre(fx_direct)),
        (52, 'FX - New Provisions (indirect)', PCT, over_pre(fx_prov)),
        (53, 'Interest - Rate Change (direct)', PCT, over_pre(ir_direct)),
        (54, 'Interest - New Provisions (indirect)', PCT, over_pre(ir_prov)),
        (55, 'Credit, Interest & FX - Lost Income on NPLs', PCT, over_pre(lost_income)),
        (56, 'Post-shock capital (as % of pre shock capital)', PCT, over_pre(capital_post)),
        (82, 'Pre-shock RWA', TZS, rwa),
        (83, 'Credit 2, 3 and/or 4 - New Provisions on New NPLs', TZS, credit_rwa),
        (84, 'FX 1, 2 or 3 - Rate change (direct)', TZS, fx_rwa_direct),
        (85, 'FX 1, 2 or 3 - New Provisions (indirect)', TZS, fx_rwa_indirect),
        (86, 'Interest 1 or 2 - Rate Change (direct)', TZS, interest[272]),
        (87, 'Interest 1 or 2 - New Provisions (indirect)', TZS, interest[277]),
        (88, 'Credit, Interest, FX selections - Lost Income on NPLs', TZS, lost_income),
        (89, 'Post-shock RWA', TZS, rwa_post),
        (90, 'Change in Capital', TZS, rwa_post - rwa),
        (94, 'Pre-shock CAR', PCT, car_pre),
        (95, 'Post-shock CAR', PCT, car_post),
        (96, 'Change in CAR (combined shocks)', PCT, car_post - car_pre),
        (99, 'Credit 2, 3 or 4 - New Provisions', PCT, over_rwa(credit_prov)),
        (100, 'FX 1, 2 or 3 - Rate change (direct)', PCT, over_rwa(fx_direct)),
        (101, 'FX 1, 2 or 3 - New Provisioning (indirect)', PCT, over_rwa(fx_prov)),
        (102, 'Interest 1 or 2 - Rate Change (direct)', PCT, over_rwa(ir_direct)),
        (103, 'Interest 1 or 2 - New Provisioning (indirect)', PCT, over_rwa(ir_prov)),
        (104, 'Credit, Interest, FX selections - Lost Income on NPLs', PCT,
              over_rwa(lost_income)),
    ]

    # --- Step 2: the P&L (107-143) ---------------------------------------
    p = pnl(wide, assumptions, lost_income, credit_prov, fx_prov, ir_prov,
            ir_direct, fx_direct, months, period_months)
    npat_after = p['npat_after']
    net_cash_losses = p['net_cash_losses']

    step2 = [
        (112, 'Actual NPAT (part year)', TZS, p['npat']),
        (113, 'Gross up of NPAT to a full year', TZS, p['npat'] * 12 / period_months),
        (114, 'Profits (5-year average)', TZS, wide[D_PROFITS_5YR]),
        (115, 'Profits (3-year average)', TZS, p['three_year']),
        (118, 'Gross Interest Income', TZS,
         wide[D_GROSS_INTEREST_INCOME] * period_months / 12),
        (121, 'Current Net Interest Income', TZS, p['current_nii']),
        (122, 'Lost Income on New NPLs', TZS, lost_income),
        (123, 'Lost Margin on liquidated assets', TZS, p['lost_margin']),
        (124, 'NII (autonomous shock)', TZS, p['nii_shock']),
        (125, 'Adjusted NII', TZS, p['adjusted_nii']),
        (128, 'Current Non Interest Income allowed for Capital calc', TZS,
         p['current_non_interest']),
        (129, 'Non Interest Income (autonomous shock)', TZS, p['non_interest_shock']),
        (130, 'Direct Interest Rate Shock', TZS, ir_direct),
        (131, 'Direct FX Shock (immediate impact)', TZS, fx_direct),
        (132, 'Non Interest Expense - Base', TZS, p['expense_base']),
        (133, 'Non Interest Expense allowed for Capital calc', TZS, p['expense_allowed']),
        (134, 'Non Interest Expense (autonomous shock)', TZS, p['expense_shock']),
        (135, 'Current Provisioning', TZS, p['current_provisions']),
        (136, 'New Provisioning', TZS, p['new_provisions']),
        (137, 'NPBT', TZS, p['npbt']),
        (138, 'Tax', TZS, p['tax']),
        (139, 'Share of NPAT included in Retained Earnings', TZS, npat_after),
        (141, 'Net Cash Losses', TZS, net_cash_losses),
        (142, 'Non Cash Losses (ie Provisions)', TZS, p['non_cash_losses']),
        (143, 'Total Losses', TZS, net_cash_losses + p['non_cash_losses']),
    ]

    # --- the balance sheet (145-158) --------------------------------------
    # `Assumptions S!C283` is "No", which makes the post-shock assets the
    # pre-shock figure plus the retained profit; the "Yes" branch would add the
    # Post-shock liquidity sheet's change in customer liabilities as well.
    total_assets = wide[D_TOTAL_ASSETS]
    total_liabilities = wide[D_TOTAL_LIABILITIES]
    equity = wide[D_TOTAL_EQUITY]
    capital_all = capital + npat_after                      # row 196
    rwa_all = rwa + npat_after                              # row 197
    car_all = pd.Series(car(capital_all, rwa_all), index=wide.index)
    equity_post = capital_all + equity - capital
    assets_post = total_assets + npat_after

    balance = [
        (147, 'Pre Shock Total Assets', TZS, total_assets),
        (148, 'Post Shock Total Assets', TZS, assets_post),
        (149, 'Change', TZS, assets_post - total_assets),
        (151, 'Pre Shock Total Liabilities', TZS, total_liabilities),
        (152, 'Post Shock Total Liabilities', TZS, total_liabilities),
        (153, 'Change', TZS, total_liabilities - total_liabilities),
        (155, 'Pre Shock Equity', TZS, equity),
        (156, 'Post Shock Equity', TZS, equity_post),
        (157, 'Change in Equity', TZS, equity_post - equity),
        (158, 'Check (should equal 0)', TZS,
         assets_post - total_liabilities - equity_post),
    ]

    # --- Balance sheet comparisons (160-188) ------------------------------
    # The sheet's own pre/post pairs, which everything below reads.  Two
    # deviations, both deliberate:
    #   * row 176's "Yes" branch (C283) adds the pre-shock liquidity sheet's
    #     carried-over change; C283 is "No" in both rounds, so like the
    #     balance-sheet block above the engine implements the "No" branch.
    #   * row 183 reads the Post sheet's day-1 closing balances in the wrong
    #     range (210:213 where the four core classes are 209:212), and even
    #     the corrected range would not match the sheet's own pre-core basis
    #     that its "change in core deposits" (Post!G320 = Data!236+239,
    #     savings + term subtotals) is measured from.  The engine reads the
    #     intended pre-shock core - post_carryover's `pre_core_deposits` -
    #     so rows 183/184 reconcile with the selected day's core deposits
    #     (BOT_QUESTIONS B19).
    post_bs = model_liquidity.post_carryover(
        wide, assumptions, banks,
        total_assets=assets_post,
        liquid_assets=wide[D_LIQUID_ASSETS] + net_cash_losses)

    gross_loans = wide[D_GROSS_LOANS]
    pre_npl = wide[D_NPL]
    post_npl = pre_npl + credit[317] + interest[275] + fx['new_npl']
    pre_prov = wide[D_PROVISIONS_HELD]
    post_prov = pre_prov - (credit_prov + fx_prov + ir_prov)
    net_loans = wide[D_NET_LOANS]
    post_net_loans = (net_loans - (post_prov - pre_prov)
                      - wide[D_INTEREST_IN_SUSPENSE])
    g118 = wide[D_GROSS_INTEREST_INCOME] * period_months / 12
    earning_pre = sum(wide[row] for row in D_EARNING_ASSET_ROWS)
    earning_pre = pd.Series(np.where(g118 == 0, 0.0, earning_pre),
                            index=wide.index)
    earning_post = earning_pre - (post_npl - pre_npl)
    deposits = wide[D_TOTAL_DEPOSITS]
    core_pre = post_bs['pre_core_deposits']
    core_post = core_pre + post_bs['change_core_deposits']
    # The sheet's ROE row omits the x100 its ROA row carries, so it reads as
    # a fraction; the engine reproduces the cell and documents the slip.
    roa = ratio(p['npbt'], assets_post)
    roe = pd.Series(np.where(equity_post <= 0, 0.0, p['npbt'] / equity_post),
                    index=wide.index)

    bs = [
        (161, 'Pre & Post Shock Gross Loans & Advances', TZS, gross_loans),
        (163, 'Pre Shock NPLs', TZS, pre_npl),
        (164, 'Post Shock NPLs', TZS, post_npl),
        (165, 'Change ', TZS, post_npl - pre_npl),
        (167, 'Pre Shock Provisions', TZS, pre_prov),
        (168, 'Post Shock Provisions', TZS, post_prov),
        (169, 'Change ', TZS, post_prov - pre_prov),
        (171, 'Pre Shock Net Loans & Advances', TZS, net_loans),
        (172, 'Post Shock Net Loans & Advances', TZS, post_net_loans),
        (173, 'Change ', TZS, post_net_loans - net_loans),
        (175, 'Pre Shock Interest Earning Assets', TZS, earning_pre),
        (176, 'Post Shock Interest Earning Assets', TZS, earning_post),
        (177, 'Change ', TZS, earning_post - earning_pre),
        (179, 'Pre Shock Total Deposits', TZS, deposits),
        (180, 'Post Shock Total Deposits', TZS, deposits),
        (181, 'Change', TZS, pd.Series(0.0, index=wide.index)),
        (183, 'Pre Shock Core Deposits', TZS, core_pre),
        (184, 'Post Shock Core Deposits', TZS, core_post),
        (185, 'Change', TZS, core_post - core_pre),
        (187, 'Post-shock ROA', PCT, roa),
        (188, 'Post-shock ROE ', PCT, roe),
    ]

    # --- regulatory capital after every adjustment (190-206) --------------
    required = rwa_all * min_car / 100
    excess = capital_all - required
    top_up = (-excess).clip(lower=0)
    top_up_pct = ratio(top_up, capital_all)
    # Row 205 divides by the ALL column's top-up, not by the sum of the
    # columns shown; the ALL column is the system total.
    system_top_up = float(top_up['ALL']) if 'ALL' in top_up.index else float(top_up.sum())
    top_up_share = (top_up / system_top_up * 100 if system_top_up
                    else pd.Series(0.0, index=wide.index))

    reg = [
        (196, 'Capital after all adjustments', TZS, capital_all),
        (197, 'RWA after all adjustments', TZS, rwa_all),
        (198, 'CAR after all adjustments %', PCT, car_all),
        (199, 'Change in CAR %', PCT, car_all - car_pre),
        (201, 'Assumed Regulatory Minimum Capital', TZS, required),
        (202, 'Capital held in excess of minimum', TZS, excess),
        (203, 'Top up required to meet minimum Capital', TZS, top_up),
        (204, 'Top up as % of Post Shock Capital', PCT, top_up_pct),
        (205, 'Top up share per bank %', PCT, top_up_share),
        (206, 'Top up as a % of GDP', PCT, top_up / GDP * 100),
    ]

    # --- Step 3: the liquidity test after the combined impact (209-232) ---
    # The Post-shock liquidity sheet runs the same five-day test from the
    # post-shock balance sheet (its rows 63/64 are Data rows 19/332 plus this
    # sheet's rows 139/141) and publishes the selected shock and day.  The
    # carryover was computed with the balance-sheet comparisons above, which
    # read its core-deposit figures.
    post = post_bs

    pre_liq_ratio = ratio(wide[D_LIQUID_ASSETS], post['pre_liabilities'])
    post_liq_ratio = ratio(post['liquid_assets'], post['liabilities'])
    pre_lar = ratio(wide[D_LIQUID_ASSETS], total_assets)
    post_lar = ratio(post['liquid_assets'], assets_post)

    step3 = [
        (214, 'Day 1', '', post['able'][0]),
        (215, 'Day 2', '', post['able'][1]),
        (216, 'Day 3', '', post['able'][2]),
        (217, 'Day 4', '', post['able'][3]),
        (218, 'Day 5', '', post['able'][4]),
        (220, 'Post-shock (including run on bank) short-term liabilities', TZS,
         post['liabilities']),
        (221, 'Post-Shock (including run on bank) liquid assets', TZS,
         post['liquid_assets']),
        (225, 'Pre-shock', PCT, pre_liq_ratio),
        (226, 'Post-shock, Post Liquidity Test', PCT, post_liq_ratio),
        (227, 'Change', PCT, post_liq_ratio - pre_liq_ratio),
        (230, 'Pre-shock', PCT, pre_lar),
        (231, 'Post-shock, Post Liquidity Test', PCT, post_lar),
        (232, 'Change', PCT, post_lar - pre_lar),
    ]
    meet = 'Able to meet current day withdrawals ? (1=No)'
    step3_parts = {row: meet for row in (214, 215, 216, 217, 218)}
    step3_parts.update({row: 'Liquid assets/short-term liabilities %'
                        for row in (225, 226, 227)})
    step3_parts.update({row: 'Liquid assets/total assets (Liquid Asset Ratio) %'
                        for row in (230, 231, 232)})

    # --- Step 4: the interbank contagion test (235-269) -------------------
    # Four iterations of the shared contagion rule (model_contagion.iterate,
    # the same implementation the Contagion tab runs): every counterparty that
    # newly failed writes off the net amounts it owes each lender, and RWA
    # moves by the impact ratio.  The rule stops when nothing new fails; the
    # remaining iteration blocks repeat the settled position.
    exposure = model_contagion.exposure_matrix(wide)
    impact = pct(assumptions, 'contagion_impact_ratio')
    base_failures = (capital_all < 0).astype(float)
    history = model_contagion.iterate(exposure, capital_all, rwa_all, impact)
    while len(history) < 4:
        history.append(history[-1])

    def counts(series):
        # The flag rows sum across members like every other aggregate column
        # (the sheet's C244 = SUM(D244,E244,F244,BK244) and so on).
        return model_liquidity.aggregate_columns(pd.Series(series, index=wide.index))

    step4 = [
        (241, 'Capital', TZS, capital_all),
        (242, 'RWA', TZS, rwa_all),
        (243, 'CAR', PCT, car_all),
        (244, 'Have the shocks caused a bank to fail (1=Yes)', '1=Yes',
         counts(base_failures)),
    ]
    step4_parts = {row: 'Position after Macro shocks' for row in (241, 242, 243, 244)}
    for (first_row, word), h in zip(((248, 'first'), (254, 'second'),
                                     (260, 'third'), (266, 'fourth')), history):
        step4.extend([
            (first_row, f'Capital after the {word} iteration', TZS, h['capital']),
            (first_row + 1, f'RWA after the {word} iteration', TZS, h['rwa']),
            (first_row + 2, f'CAR after the {word} iteration', PCT, h['car']),
            (first_row + 3, f'New failures in the {word} iteration?', '1=Yes',
             counts(h['new_failures'])),
        ])
        part = f'{word.capitalize()} iteration'
        for row in range(first_row, first_row + 4):
            step4_parts[row] = part

    payloads = [
        _payload('step1', 'Step 1. Impact of macro shocks (capital, RWA, CAR)',
                 step1, 95, no_data, emit, assumptions, months),
        _payload('step2', 'Step 2. Combined impact of macro & P&L shocks', step2,
                 None, no_data, emit, assumptions, months),
        _payload('balance', 'Balance sheet showing combined impacts', balance,
                 None, no_data, emit, assumptions, months),
        _payload('bs', 'Balance sheet comparisons', bs,
                 None, no_data, emit, assumptions, months),
        _payload('regcap', 'Regulatory capital after all adjustments', reg, 198,
                 no_data, emit, assumptions, months),
        _payload('step3', 'Step 3. Liquidity test after combined impact',
                 step3, None, no_data, emit, assumptions, months,
                 parts=step3_parts,
                 extra_names=('liquidity_shock_selected', 'liquidity_days')),
        _payload('step4', 'Step 4. Contagion test after all shocks and liquidity test',
                 step4, None, no_data, emit, assumptions, months,
                 parts=step4_parts,
                 extra_names=('contagion_impact_ratio',)),
    ]

    # --- the tail: summary metrics, ratios, ratings and PDs (272-401) -----
    # Everything below reads the series the blocks above emit, exactly as the
    # sheet reads its own rows; the ratings policy comes from the round.
    part_j = []
    if policy is not None:
        tail = model_ratios.build_tail(
            rows={
                40: capital, 47: capital_post, 82: rwa, 94: car_pre,
                118: g118, 121: p['current_nii'], 125: p['adjusted_nii'],
                132: p['expense_base'], 134: p['expense_shock'],
                137: p['npbt'], 147: total_assets, 148: assets_post,
                152: total_liabilities, 161: gross_loans, 163: pre_npl,
                164: post_npl, 167: pre_prov, 168: post_prov, 171: net_loans,
                175: earning_pre, 176: earning_post, 179: deposits,
                183: core_pre, 184: core_post, 187: roa, 188: roe,
                196: capital_all, 197: rwa_all, 198: car_all, 203: top_up,
                225: pre_liq_ratio, 226: post_liq_ratio, 230: pre_lar,
                231: post_lar,
            },
            wide=wide, values=assumptions, policy=policy, gdp=GDP, banks=banks,
            exposures=tuple(D_LARGEST_EXPOSURES), fx_loans=D_FX_LOANS,
            stdev=D_ROA_STDEV,
            fx_position=wide[model_fx.OPEN_POSITION_ROW],
            net_open_position=wide[model_fx.OPEN_POSITION_ROW])
        for block in tail['blocks']:
            payload = _payload(block['key'], block['title'], block['rows'],
                               None, no_data, emit, assumptions, months,
                               parts=block['parts'],
                               extra_names=('ratings_regime',))
            payload['diagnostics'] = tail['counts'] if block['key'] == 'ratings' else {}
            payloads.append(payload)
        # Part J: the Ratios sheet, a restatement of the tail per bank, with
        # its own column map (the sheet repeats bank names across sections).
        for block in model_ratios.build_part_j(tail, pd.Index(wide.index)):
            payload = _payload(block['key'], block['title'], block['rows'],
                               None, no_data, emit, assumptions, months,
                               parts=block['parts'],
                               extra_names=('ratings_regime',))
            payload['column_letters'] = block['column_letters']
            part_j.append(payload)

    return payloads, part_j


def build_post_liquidity(wide, assumptions, min_car, months=None, period_months=None,
                         banks=None):
    """The Liquidity Risk (Post) sheet, as its own engine - for the harness.

    The Post sheet reads this sheet's rows 139/141 to move total and liquid
    assets onto the post-shock balance sheet, so this runs the same P&L the
    scenario does and hands the two deltas to model_liquidity's post build.
    """
    months = MONTH_COUNT if months is None else months
    period_months = months if period_months is None else period_months
    wide = wide.fillna(0)
    _ensure(wide)
    credit, interest, fx, income = inputs(wide, assumptions, min_car, months)
    p = pnl(wide, assumptions, -income['total'], -credit[318],
            -fx['provisions'], -interest[276], interest[271], fx['direct'],
            months, period_months)
    return model_liquidity.build(
        wide, assumptions, banks=banks, post=True,
        total_assets=wide[D_TOTAL_ASSETS] + p['npat_after'],
        liquid_assets=wide[D_LIQUID_ASSETS] + p['net_cash_losses'])


def _payload(key, title, rows, car_row, no_data, emit, assumptions, months,
             parts=None, extra_names=()):
    parts = parts or {}
    line_items = []
    for row_number, label, unit, series in rows:
        line_items.append({
            "row_number": int(row_number),
            "label": label,
            "unit": unit,
            "is_car": row_number == car_row,
            "part": parts.get(row_number),
            "values": emit(series),
        })
    return {
        "shock": key,
        "title": title,
        "car_row": car_row,
        "no_capital_data": no_data,
        "month_count": months,
        "assumptions_used": {
            name: assumptions.get(name)
            for name in ('cr_scenario_shock', 'ir_scenario_shock',
                         'fx_scenario_shock', 'income_average_lending_rate',
                         'scenario_include_opening_pnl', 'scenario_nii_shock',
                         'scenario_non_interest_income_shock',
                         'scenario_non_interest_expense_shock',
                         'scenario_include_liquidity_bs',
                         'applicable_tax_rate') + tuple(extra_names)
            if name in assumptions
        },
        "rows": line_items,
    }
