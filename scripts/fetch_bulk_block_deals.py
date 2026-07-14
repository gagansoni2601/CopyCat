"""
scripts/fetch_bulk_block_deals.py

Fetches today's Bulk Deal and Block Deal reports from NSE and BSE and
normalizes them into one common schema. This is the fastest "not quarterly"
signal available -- deals are published same-day, end-of-day, whenever a
single trade crosses the exchange's bulk/block size threshold.

IMPORTANT LIMITATION (read before relying on this):
Bulk/block deals only catch large ONE-SHOT trades. An investor who builds a
5%+ stake gradually over many small trades across several days won't show up
here at all -- that kind of accumulation only becomes visible via:
  (a) the SAST filing once the 5% (or 2% incremental) threshold is crossed
      (see scripts/fetch_sast_disclosures.py), or
  (b) the next quarterly shareholding disclosure.
Treat this script as "catches big single trades fast", not as a complete
real-time feed of every position change.

NSE-specific gotcha:
nseindia.com actively blocks naive `requests.get()` calls (expects browser-
like headers AND a valid session cookie obtained by first hitting a normal
page). The `_nse_session()` helper below handles this: hit the homepage
first to pick up cookies, THEN call the data endpoint using the same
session. If NSE changes their bot-detection again, this is the first place
to look.

BSE is comparatively easier -- their bulk/block deal CSVs are served from a
plain (if oddly named) endpoint without session/cookie requirements.

Usage:
    python scripts/fetch_bulk_block_deals.py
    # writes data/deals_YYYY-MM-DD.csv

    from fetch_bulk_block_deals import fetch_all_deals
    df = fetch_all_deals()  # returns a pandas DataFrame, also used by pipeline
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pandas as pd
import requests

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

NSE_HOMEPAGE = "https://www.nseindia.com"
NSE_BULK_DEALS_API = "https://www.nseindia.com/api/historical/bulk-deals"
NSE_BLOCK_DEALS_API = "https://www.nseindia.com/api/historical/block-deals"

# BSE serves same-day bulk/block deals as CSV from these endpoints. BSE's
# exact query-param format has shifted before -- if this 404s, check
# bseindia.com -> Markets -> Bulk & Block Deals for the current live URL and
# update here (it's normally a `BhavCopy`-style dated file or a live JSON API).
BSE_BULK_DEALS_URL = "https://api.bseindia.com/BseIndiaAPI/api/BulkDealData/w"
BSE_BLOCK_DEALS_URL = "https://api.bseindia.com/BseIndiaAPI/api/BlockDealData/w"

COMMON_COLUMNS = [
    "deal_date", "exchange", "deal_type",  # deal_type: "bulk" or "block"
    "symbol", "company_name", "client_name",
    "buy_sell", "quantity", "trade_price",
]


def _nse_session() -> requests.Session:
    """NSE requires a warm session (cookies from a normal page load) before
    its data APIs will respond -- a cold `requests.get()` on the API alone
    reliably gets blocked or returns an empty/garbled response."""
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
    session.get(NSE_HOMEPAGE, timeout=15)  # picks up cookies, ignore body
    return session


def _fetch_nse_deals(deal_type: str) -> pd.DataFrame:
    """deal_type must be 'bulk' or 'block'."""
    url = NSE_BULK_DEALS_API if deal_type == "bulk" else NSE_BLOCK_DEALS_API
    today = dt.date.today()
    from_date = (today - dt.timedelta(days=1)).strftime("%d-%m-%Y")
    to_date = today.strftime("%d-%m-%Y")

    session = _nse_session()
    resp = session.get(
        url,
        params={"from": from_date, "to": to_date},
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json()

    rows = payload.get("data", [])
    if not rows:
        return pd.DataFrame(columns=COMMON_COLUMNS)

    df = pd.DataFrame(rows)
    # NSE's raw column names vary by endpoint version; normalize defensively
    # rather than assuming exact names -- log and skip a row type we don't
    # recognize instead of crashing the whole fetch.
    rename_map = {
        "BD_DT_DATE": "deal_date", "date": "deal_date",
        "BD_SYMBOL": "symbol", "symbol": "symbol",
        "BD_SCRIP_NAME": "company_name", "scripName": "company_name",
        "BD_CLIENT_NAME": "client_name", "clientName": "client_name",
        "BD_BUY_SELL": "buy_sell", "buySell": "buy_sell",
        "BD_QTY_TRD": "quantity", "quantity": "quantity",
        "BD_TP_WATP": "trade_price", "tradePrice": "trade_price",
    }
    df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns})
    df["exchange"] = "NSE"
    df["deal_type"] = deal_type
    return df.reindex(columns=COMMON_COLUMNS, fill_value=None)


def _fetch_bse_deals(deal_type: str) -> pd.DataFrame:
    """deal_type must be 'bulk' or 'block'."""
    url = BSE_BULK_DEALS_URL if deal_type == "bulk" else BSE_BLOCK_DEALS_URL
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://www.bseindia.com/",
    }
    resp = requests.get(url, headers=headers, timeout=20)
    resp.raise_for_status()
    payload = resp.json()

    rows = payload.get("Table", payload if isinstance(payload, list) else [])
    if not rows:
        return pd.DataFrame(columns=COMMON_COLUMNS)

    df = pd.DataFrame(rows)
    rename_map = {
        "DEAL_DATE": "deal_date", "TRADE_DATE": "deal_date",
        "SCRIP_CODE": "symbol", "SCRIP_ID": "symbol",
        "SCRIP_NAME": "company_name",
        "CLIENT_NAME": "client_name",
        "BUY_SELL": "buy_sell", "ORDER_TYPE": "buy_sell",
        "QTY": "quantity", "QUANTITY": "quantity",
        "TRADE_PRICE": "trade_price", "PRICE": "trade_price",
    }
    df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns})
    df["exchange"] = "BSE"
    df["deal_type"] = deal_type
    return df.reindex(columns=COMMON_COLUMNS, fill_value=None)


def fetch_all_deals() -> pd.DataFrame:
    """Fetch bulk + block deals from both exchanges, combined into one
    normalized DataFrame. Any single source failing is logged and skipped
    rather than aborting the whole run -- a stale/missing BSE feed
    shouldn't prevent NSE data (or vice versa) from reaching the pipeline."""
    frames = []
    fetchers = [
        ("NSE bulk", lambda: _fetch_nse_deals("bulk")),
        ("NSE block", lambda: _fetch_nse_deals("block")),
        ("BSE bulk", lambda: _fetch_bse_deals("bulk")),
        ("BSE block", lambda: _fetch_bse_deals("block")),
    ]
    for label, fetch_fn in fetchers:
        try:
            df = fetch_fn()
            print(f"[fetch_bulk_block_deals] {label}: {len(df)} rows")
            frames.append(df)
        except Exception as exc:
            print(f"[fetch_bulk_block_deals] {label} FAILED: {exc}")

    if not frames:
        return pd.DataFrame(columns=COMMON_COLUMNS)
    return pd.concat(frames, ignore_index=True)


if __name__ == "__main__":
    df = fetch_all_deals()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out_path = DATA_DIR / f"deals_{dt.date.today().isoformat()}.csv"
    df.to_csv(out_path, index=False)
    print(f"Saved {len(df)} deals to {out_path}")