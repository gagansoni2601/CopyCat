"""
scripts/build_signals.py

Combines the raw SAST disclosures + bulk/block deals into a single filtered
"signals" table -- this is where your actual rules get applied:

    1. The holder must resolve to one of the 10 tracked investors
       (via match_investor.InvestorMatcher).
    2. Drop rows where the holder resolves to a self-owned/promoter entity
       (e.g. Kela <-> MKVentures Capital) -- not a "pick".
    3. Resulting stake must be >= 5% (your rule; SAST rows already imply
       this by definition, but bulk/block deal rows don't, so this is
       enforced explicitly for those).
    4. The company's market cap must classify as small or mid
       (via market_cap.MarketCapClassifier) -- large-caps and "unknown"
       (unclassifiable) are excluded, and unknowns are logged separately
       so you can check them by hand rather than silently losing them.

Output is one row per (investor, company, disclosure_date) with everything
downstream needs to build a notification message.

A note on stake %, since the two source feeds differ:
- SAST rows carry `stake_after_pct` directly from the filing -- authoritative.
- Bulk/block deal rows do NOT include the resulting total stake (they only
  show the size of that single trade) -- so for those rows we can only
  confirm "a >=0.5% single trade happened", not "resulting stake is >=5%".
  This script tags bulk/block rows as `stake_confirmed=False` and
  `implied_large_trade=True` rather than guessing a stake percentage --
  do NOT treat these as satisfying the 5% rule on their own. Use them as
  an early "heads up, something just happened" signal, and let the SAST
  feed (which lags by up to 2 working days) provide the confirmed number.

Usage:
    python scripts/build_signals.py
    # reads today's data/sast_*.csv and data/deals_*.csv, writes
    # data/signals_YYYY-MM-DD.csv

    from build_signals import build_signals
    signals_df = build_signals(sast_df, deals_df)
"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import pandas as pd

from match_investor import InvestorMatcher
from market_cap import MarketCapClassifier

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

MIN_STAKE_PCT = 5.0  # your rule: at least 5% holding in the target company

SIGNAL_COLUMNS = [
    "disclosure_date", "source",          # "sast" or "bulk_block"
    "investor_id", "investor_display_name",
    "symbol", "company_name", "market_cap_category",
    "action",                              # "buy" / "sell" / "unknown"
    "stake_before_pct", "stake_after_pct", "stake_confirmed",
    "exchange", "raw_remarks",
]

# Fallback regex to pull a trailing percentage out of BSE's free-text
# SAST remarks when structured before/after fields come through empty
# (see caveat in fetch_sast_disclosures.py). Matches things like:
#   "...increased shareholding from 4.10% to 6.30%..."
_PCT_PATTERN = re.compile(
    r"from\s+([\d.]+)\s*%.*?to\s+([\d.]+)\s*%",
    re.IGNORECASE,
)


def _parse_pct_from_remarks(remarks: str) -> tuple[float | None, float | None]:
    if not isinstance(remarks, str):
        return None, None
    match = _PCT_PATTERN.search(remarks)
    if not match:
        return None, None
    try:
        return float(match.group(1)), float(match.group(2))
    except ValueError:
        return None, None


def _normalize_buy_sell(raw: str | None) -> str:
    if not isinstance(raw, str):
        return "unknown"
    raw = raw.strip().upper()
    if raw in ("B", "BUY", "PURCHASE", "ACQUISITION"):
        return "buy"
    if raw in ("S", "SELL", "SALE", "DISPOSAL"):
        return "sell"
    return "unknown"


def _process_sast(sast_df: pd.DataFrame, matcher: InvestorMatcher, mc: MarketCapClassifier,
                   unmatched_log: list) -> pd.DataFrame:
    rows = []
    for _, r in sast_df.iterrows():
        match = matcher.resolve(r.get("acquirer_name", ""))
        if match is None:
            continue  # not one of the 10 tracked investors
        if match.should_exclude:
            continue  # investor's own promoter/founder company -- skip

        before_pct, after_pct = r.get("stake_before_pct"), r.get("stake_after_pct")
        if pd.isna(after_pct) or after_pct is None:
            # structured field empty (common on BSE rows) -- try regex fallback
            before_pct, after_pct = _parse_pct_from_remarks(r.get("raw_remarks"))

        if after_pct is None or after_pct < MIN_STAKE_PCT:
            continue  # doesn't meet your 5% rule (or we genuinely can't tell)

        company = r.get("company_name") or r.get("symbol") or ""
        cap_category = mc.classify(company)
        if cap_category == "unknown":
            unmatched_log.append(company)
            continue  # can't verify market cap -- exclude rather than guess
        if cap_category == "large":
            continue  # excluded per your rule (small/mid only)

        action = "buy" if (before_pct or 0) < after_pct else "sell"

        rows.append({
            "disclosure_date": r.get("disclosure_date"),
            "source": "sast",
            "investor_id": match.investor_id,
            "investor_display_name": match.display_name,
            "symbol": r.get("symbol"),
            "company_name": company,
            "market_cap_category": cap_category,
            "action": action,
            "stake_before_pct": before_pct,
            "stake_after_pct": after_pct,
            "stake_confirmed": True,
            "exchange": r.get("exchange"),
            "raw_remarks": r.get("raw_remarks"),
        })
    return pd.DataFrame(rows, columns=SIGNAL_COLUMNS)


def _process_bulk_block(deals_df: pd.DataFrame, matcher: InvestorMatcher, mc: MarketCapClassifier,
                         unmatched_log: list) -> pd.DataFrame:
    rows = []
    for _, r in deals_df.iterrows():
        match = matcher.resolve(r.get("client_name", ""))
        if match is None:
            continue
        if match.should_exclude:
            continue

        company = r.get("company_name") or r.get("symbol") or ""
        cap_category = mc.classify(company)
        if cap_category == "unknown":
            unmatched_log.append(company)
            continue
        if cap_category == "large":
            continue

        # Bulk/block deals don't tell us the RESULTING total stake -- only
        # that a single large trade happened. We surface these as an early
        # heads-up but explicitly mark stake_confirmed=False so the
        # notifier (next file) can word the alert differently and NOT
        # claim this satisfies the 5% rule on its own.
        rows.append({
            "disclosure_date": r.get("deal_date"),
            "source": "bulk_block",
            "investor_id": match.investor_id,
            "investor_display_name": match.display_name,
            "symbol": r.get("symbol"),
            "company_name": company,
            "market_cap_category": cap_category,
            "action": _normalize_buy_sell(r.get("buy_sell")),
            "stake_before_pct": None,
            "stake_after_pct": None,
            "stake_confirmed": False,
            "exchange": r.get("exchange"),
            "raw_remarks": (
                f"{r.get('deal_type', 'deal').upper()} deal, "
                f"qty={r.get('quantity')}, price={r.get('trade_price')} "
                f"-- resulting stake % not disclosed at this stage"
            ),
        })
    return pd.DataFrame(rows, columns=SIGNAL_COLUMNS)


def build_signals(sast_df: pd.DataFrame, deals_df: pd.DataFrame) -> pd.DataFrame:
    matcher = InvestorMatcher()
    mc = MarketCapClassifier()
    unmatched_log: list[str] = []

    sast_signals = _process_sast(sast_df, matcher, mc, unmatched_log)
    deal_signals = _process_bulk_block(deals_df, matcher, mc, unmatched_log)

    combined = pd.concat([sast_signals, deal_signals], ignore_index=True)
    combined = combined.sort_values("disclosure_date", ascending=False)

    if unmatched_log:
        print(
            f"[build_signals] {len(unmatched_log)} company name(s) could not be "
            f"market-cap classified and were excluded -- check manually: "
            f"{sorted(set(unmatched_log))}"
        )

    return combined


if __name__ == "__main__":
    today_str = dt.date.today().isoformat()
    sast_path = DATA_DIR / f"sast_{today_str}.csv"
    deals_path = DATA_DIR / f"deals_{today_str}.csv"

    sast_df = pd.read_csv(sast_path) if sast_path.exists() else pd.DataFrame()
    deals_df = pd.read_csv(deals_path) if deals_path.exists() else pd.DataFrame()

    if sast_df.empty and deals_df.empty:
        print(f"[build_signals] No input files found for {today_str} -- run the "
              f"fetch scripts first.")

    signals = build_signals(sast_df, deals_df)
    out_path = DATA_DIR / f"signals_{today_str}.csv"
    signals.to_csv(out_path, index=False)
    print(f"[build_signals] {len(signals)} signal(s) written to {out_path}")