"""
scripts/market_cap.py

Classifies stocks as large/mid/small-cap using AMFI's official semi-annual
"Average Market Capitalization" list -- the same definition SEBI-registered
mutual funds are required to use. This is the ground-truth definition:
    Rank 1-100   -> Large Cap
    Rank 101-250 -> Mid Cap
    Rank 251+    -> Small Cap

AMFI republishes this list every Jan and Jul at a fixed URL pattern. We cache
the parsed list locally (data/amfi_market_cap.json) and only refetch if the
cache is missing or older than ~90 days, so this script is safe to call from
every pipeline run without hammering AMFI's server.

Usage:
    from market_cap import MarketCapClassifier

    mc = MarketCapClassifier()
    mc.classify("ATULAUTO")          -> "small"
    mc.classify("RELIANCE")          -> "large"
    mc.is_small_or_mid("NCC")        -> True

Design notes:
- AMFI's list is keyed by company name, not by NSE ticker symbol, and company
  names in AMFI's file don't always match NSE's "Symbol" column exactly
  (punctuation, "Ltd" vs "Limited", etc). We normalize both sides before
  matching, and keep an unmatched-symbols log so gaps are visible rather than
  silently defaulting to "unknown".
- If a symbol can't be matched to the AMFI list at all (very recent IPO,
  SME-platform stock, etc.), classify() returns "unknown" rather than
  guessing -- callers should treat "unknown" as "needs manual check", not as
  a pass/fail on the small/mid filter.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import requests

CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "amfi_market_cap.json"
CACHE_MAX_AGE_DAYS = 90

# AMFI publishes this list as a PDF/Excel on their site; the URL/format has
# changed a few times historically. Point this at the current published
# location before running -- see README "Data source setup" section.
AMFI_SOURCE_URL = "https://www.amfiindia.com/Themes/Theme1/downloads/AverageMarketCapitalization30Jun2025.xlsx"

CATEGORY_LARGE = "large"
CATEGORY_MID = "mid"
CATEGORY_SMALL = "small"
CATEGORY_UNKNOWN = "unknown"


def _normalize_name(name: str) -> str:
    """Lowercase, strip common suffixes/punctuation so AMFI names and NSE
    symbols/company names can be compared on equal footing."""
    name = name.upper()
    name = re.sub(r"[.\-&,]", " ", name)
    name = re.sub(
        r"\b(LTD|LIMITED|LIMITTED|COMPANY|CO|PVT|PRIVATE|INDIA|IND)\b",
        "",
        name,
    )
    name = re.sub(r"\s+", " ", name).strip()
    return name


@dataclass
class RankedCompany:
    rank: int
    name: str
    normalized_name: str
    category: str


class MarketCapClassifier:
    def __init__(self, cache_path: Path = CACHE_PATH, force_refresh: bool = False):
        self.cache_path = cache_path
        self._by_normalized_name: dict[str, RankedCompany] = {}
        self._unmatched_log: list[str] = []
        self._load(force_refresh=force_refresh)

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    def classify(self, company_name_or_symbol: str) -> str:
        """Return 'large' | 'mid' | 'small' | 'unknown'."""
        key = _normalize_name(company_name_or_symbol)
        match = self._by_normalized_name.get(key)
        if match is None:
            match = self._fuzzy_lookup(key)
        if match is None:
            self._unmatched_log.append(company_name_or_symbol)
            return CATEGORY_UNKNOWN
        return match.category

    def is_small_or_mid(self, company_name_or_symbol: str) -> bool:
        return self.classify(company_name_or_symbol) in (CATEGORY_SMALL, CATEGORY_MID)

    def unmatched_symbols(self) -> list[str]:
        """Symbols that couldn't be classified this run -- log/alert on
        these rather than silently dropping them from your pipeline."""
        return list(self._unmatched_log)

    # ------------------------------------------------------------------ #
    # Internal: loading / caching
    # ------------------------------------------------------------------ #

    def _load(self, force_refresh: bool) -> None:
        if not force_refresh and self._cache_is_fresh():
            self._load_from_cache()
            return
        try:
            self._refresh_from_amfi()
            self._save_cache()
        except Exception as exc:  # network hiccup, AMFI URL changed, etc.
            if self.cache_path.exists():
                print(f"[market_cap] refresh failed ({exc}); falling back to stale cache")
                self._load_from_cache()
            else:
                raise RuntimeError(
                    "Could not fetch AMFI market-cap list and no cache exists. "
                    "Check AMFI_SOURCE_URL is still valid, or manually place "
                    "a cached copy at data/amfi_market_cap.json."
                ) from exc

    def _cache_is_fresh(self) -> bool:
        if not self.cache_path.exists():
            return False
        age_days = (time.time() - self.cache_path.stat().st_mtime) / 86400
        return age_days < CACHE_MAX_AGE_DAYS

    def _load_from_cache(self) -> None:
        raw = json.loads(self.cache_path.read_text())
        for row in raw["companies"]:
            rc = RankedCompany(**row)
            self._by_normalized_name[rc.normalized_name] = rc

    def _save_cache(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "companies": [rc.__dict__ for rc in self._by_normalized_name.values()],
        }
        self.cache_path.write_text(json.dumps(payload, indent=2))

    def _refresh_from_amfi(self) -> None:
        """Download and parse the current AMFI average-market-cap file.

        NOTE: AMFI publishes this as an Excel file with a header block before
        the actual data rows; the exact skiprows count has shifted between
        releases. If this starts throwing parse errors, open the downloaded
        file once manually and adjust `header_row_guess` below -- don't
        assume the previous layout still holds.
        """
        import pandas as pd
        from io import BytesIO

        resp = requests.get(AMFI_SOURCE_URL, timeout=30)
        resp.raise_for_status()

        header_row_guess = 1  # adjust if AMFI changes their template
        df = pd.read_excel(BytesIO(resp.content), header=header_row_guess)

        # Expected columns (names vary slightly release to release):
        # 'Sr No', 'Name of the Company', 'Average Market Capitalization (Rs. in Cr.)', ...
        name_col = next(c for c in df.columns if "company" in str(c).lower())
        df = df.dropna(subset=[name_col]).reset_index(drop=True)

        self._by_normalized_name.clear()
        for idx, row in df.iterrows():
            rank = idx + 1
            name = str(row[name_col]).strip()
            category = (
                CATEGORY_LARGE if rank <= 100
                else CATEGORY_MID if rank <= 250
                else CATEGORY_SMALL
            )
            norm = _normalize_name(name)
            self._by_normalized_name[norm] = RankedCompany(
                rank=rank, name=name, normalized_name=norm, category=category
            )

    def _fuzzy_lookup(self, key: str) -> Optional[RankedCompany]:
        """Last-resort fuzzy match for near-miss name formatting.
        Deliberately conservative (score >= 92) to avoid misclassifying
        one company as a similarly-named different one."""
        try:
            from rapidfuzz import process, fuzz
        except ImportError:
            return None  # rapidfuzz optional; exact-match-only is the safe default

        choices = list(self._by_normalized_name.keys())
        if not choices:
            return None
        result = process.extractOne(key, choices, scorer=fuzz.token_sort_ratio)
        if result is None:
            return None
        matched_key, score, _ = result
        if score >= 92:
            return self._by_normalized_name[matched_key]
        return None


if __name__ == "__main__":
    # Quick manual smoke test:
    #   python scripts/market_cap.py "Atul Auto" "Reliance Industries" "NCC Ltd"
    import sys

    mc = MarketCapClassifier()
    for name in sys.argv[1:] or ["Atul Auto", "Reliance Industries", "NCC Ltd", "Some Unknown Co"]:
        print(f"{name!r:35s} -> {mc.classify(name)}")
    if mc.unmatched_symbols():
        print("\nUnmatched (check manually):", mc.unmatched_symbols())