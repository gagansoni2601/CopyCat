"""
scripts/fetch_sast_disclosures.py

Fetches SAST (Substantial Acquisition of Shares & Takeovers, SEBI Regulation
29(1)/29(2)) disclosures from NSE and BSE. This is the single best
event-driven proxy for your "at least 5% holding" rule:

    Reg 29(1): any acquirer crossing 5% of a company's shares/voting rights
               must disclose to the company + exchange within 2 working days.
    Reg 29(2): once past 5%, every subsequent change of +/-2% must also be
               disclosed within 2 working days.

So this feed naturally surfaces:
  - a NEW 5%+ position being built (Reg 29(1) trigger)
  - an EXISTING 5%+ holder adding/trimming by 2%+ (Reg 29(2) trigger)

It will NOT surface:
  - stakes below 5% (not required to disclose under SAST at all)
  - moves smaller than 2% once already past 5% (below the incremental
    disclosure threshold -- these only show up next quarter)

This is genuinely the closest thing to "real-time" that exists for this data
short of a paid terminal (Bloomberg/Refinitiv insider-holdings feed). 2
working days old is the realistic floor.

NSE/BSE note: both exchanges publish this under slightly different names
("Insider Trading & SAST", "Corp Announcements - Acquisition/Disposal of
shares"). The exact API/report name has moved over the years -- this script
targets NSE's current JSON API and BSE's current announcement search API,
both noted inline. If either 404s, the fallback is to check the exchange's
"Corporate Filings" or "Insider Trading" section under Listing Compliance
for the current live endpoint name.

Usage:
    python scripts/fetch_sast_disclosures.py
    # writes data/sast_YYYY-MM-DD.csv

    from fetch_sast_disclosures import fetch_sast_filings
    df = fetch_sast_filings()
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pandas as pd
import requests

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

NSE_HOMEPAGE = "https://www.nseindia.com"
# NSE's SAST/insider-trading disclosure API. Same session-cookie requirement
# as the bulk/block fetcher -- see _nse_session() below.
NSE_SAST_API = "https://www.nseindia.com/api/corporates-pit"

# BSE's announcement search, filtered to the SAST/acquisition category.
# BSE's category codes for this have historically been inconsistent between
# "SAST" and "Acquisition/Disposal of Shares" -- fetch both category strings
# and de-dupe, rather than trusting a single category label.
BSE_ANNOUNCEMENTS_API = "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w"
BSE_CATEGORIES_TO_CHECK = ["SAST", "Acquisition/Disposal of Shares"]

COMMON_COLUMNS = [
    "disclosure_date", "exchange", "symbol", "company_name",
    "acquirer_name", "trigger_reg",       # "29(1)" or "29(2)" where known
    "stake_before_pct", "stake_after_pct", "shares_acquired",
    "raw_remarks",
]


def _nse_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "*/*",
        "Referer": "https://www.nseindia.com/",
    })
    session.get(NSE_HOMEPAGE, timeout=15)
    return session


def _fetch_nse_sast(lookback_days: int = 3) -> pd.DataFrame:
    """lookback_days > 1 deliberately: filings can lag the actual trade by
    up to 2 working days, and weekends/holidays widen that further, so a
    same-day-only query will miss things. Re-checking a small trailing
    window and de-duping downstream is safer than querying too narrowly."""
    today = dt.date.today()
    from_date = (today - dt.timedelta(days=lookback_days)).strftime("%d-%m-%Y")
    to_date = today.strftime("%d-%m-%Y")

    session = _nse_session()
    resp = session.get(
        NSE_SAST_API,
        params={"index": "equities", "from_date": from_date, "to_date": to_date},
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json()

    rows = payload.get("data", []) if isinstance(payload, dict) else payload
    if not rows:
        return pd.DataFrame(columns=COMMON_COLUMNS)

    df = pd.DataFrame(rows)
    rename_map = {
        "date": "disclosure_date", "brdDt": "disclosure_date",
        "symbol": "symbol",
        "company": "company_name", "companyName": "company_name",
        "acqName": "acquirer_name", "personName": "acquirer_name",
        "befAcqSharesPer": "stake_before_pct", "sharesPercentBefore": "stake_before_pct",
        "aftAcqSharesPer": "stake_after_pct", "sharesPercentAfter": "stake_after_pct",
        "secAcq": "shares_acquired", "noOfSharesAcq": "shares_acquired",
        "regulation": "trigger_reg",
        "remarks": "raw_remarks",
    }
    df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns})
    df["exchange"] = "NSE"
    return df.reindex(columns=COMMON_COLUMNS, fill_value=None)


def _fetch_bse_sast(lookback_days: int = 3) -> pd.DataFrame:
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.bseindia.com/"}
    today = dt.date.today()
    from_date = (today - dt.timedelta(days=lookback_days)).strftime("%Y%m%d")
    to_date = today.strftime("%Y%m%d")

    frames = []
    for category in BSE_CATEGORIES_TO_CHECK:
        try:
            resp = requests.get(
                BSE_ANNOUNCEMENTS_API,
                params={
                    "strCat": category,
                    "strFromDate": from_date,
                    "strToDate": to_date,
                    "strSearch": "P",
                },
                headers=headers,
                timeout=20,
            )
            resp.raise_for_status()
            payload = resp.json()
            rows = payload.get("Table", [])
            if rows:
                frames.append(pd.DataFrame(rows))
        except Exception as exc:
            print(f"[fetch_sast_disclosures] BSE category '{category}' FAILED: {exc}")

    if not frames:
        return pd.DataFrame(columns=COMMON_COLUMNS)

    df = pd.concat(frames, ignore_index=True)
    rename_map = {
        "NEWS_DT": "disclosure_date", "DissemDT": "disclosure_date",
        "SCRIP_CD": "symbol", "SCRIP_NAME": "company_name",
        "ACQUIRER_NAME": "acquirer_name", "PERSON_NAME": "acquirer_name",
        "HEADLINE": "raw_remarks", "NEWSSUB": "raw_remarks",
    }
    df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns})
    df["exchange"] = "BSE"
    # BSE's announcement feed is text-heavy and often doesn't cleanly split
    # before/after percentages into their own fields the way NSE's does --
    # those columns may come through as None here. Downstream filtering
    # should be prepared to parse stake % out of raw_remarks as a fallback
    # (see notes in scripts/build_signals.py, next file).
    return df.reindex(columns=COMMON_COLUMNS, fill_value=None)


def fetch_sast_filings() -> pd.DataFrame:
    frames = []
    for label, fetch_fn in [
        ("NSE SAST", _fetch_nse_sast),
        ("BSE SAST", _fetch_bse_sast),
    ]:
        try:
            df = fetch_fn()
            print(f"[fetch_sast_disclosures] {label}: {len(df)} rows")
            frames.append(df)
        except Exception as exc:
            print(f"[fetch_sast_disclosures] {label} FAILED: {exc}")

    if not frames:
        return pd.DataFrame(columns=COMMON_COLUMNS)

    combined = pd.concat(frames, ignore_index=True)
    # De-dupe cases where a filing legitimately appears on both exchanges
    # for a dual-listed company.
    dedup_cols = ["disclosure_date", "symbol", "acquirer_name", "stake_after_pct"]
    combined = combined.drop_duplicates(subset=[c for c in dedup_cols if c in combined.columns])
    return combined


if __name__ == "__main__":
    df = fetch_sast_filings()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out_path = DATA_DIR / f"sast_{dt.date.today().isoformat()}.csv"
    df.to_csv(out_path, index=False)
    print(f"Saved {len(df)} SAST disclosures to {out_path}")