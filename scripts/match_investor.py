"""
scripts/match_investor.py

Resolves a raw "holder name" / "acquirer name" string (as it appears verbatim
in an NSE/BSE shareholding, SAST, or bulk/block deal filing) against the
investor roster in config/investors.yaml.

This is the ONLY place name-matching logic should live -- every other script
(bulk/block parser, SAST parser, notifier) should import `resolve()` from
here rather than re-implementing string matching.

Usage:
    from match_investor import InvestorMatcher

    matcher = InvestorMatcher()
    matcher.resolve("VIJAY KISHANLAL KEDIA")
        -> MatchResult(investor_id="vijay_kedia", match_type="alias", ...)

    matcher.resolve("MKVENTURES CAPITAL LTD")
        -> MatchResult(investor_id="madhusudan_kela", match_type="self_owned_exclude", ...)
        # caller should DROP this row, not treat it as a buy/sell signal

    matcher.resolve("SOME RANDOM SHAREHOLDER PVT LTD")
        -> None
        # not one of the 10 tracked investors -- ignore

Design notes:
- Matching order is: (1) exact alias match, (2) exact related_entity match,
  (3) exact self_owned_exclude match, (4) fuzzy match against aliases ONLY
  (never fuzzy-matched against self_owned_exclude or related_entity -- those
  need to be unambiguous, since misclassifying a real pick as "self-owned"
  would silently hide a genuine signal, and vice versa).
- Names listed in `generic_names_require_exact_match` in the YAML are
  hard-blocked from fuzzy matching entirely, even at high scores, because
  they're common enough to collide with unrelated shareholders.
- All comparisons are done on a normalized form (uppercase, punctuation
  stripped, whitespace collapsed) so filing-to-filing formatting noise
  ("Pvt. Ltd." vs "PVT LTD" vs "Private Limited") doesn't cause misses.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "investors.yaml"

MATCH_TYPE_ALIAS = "alias"
MATCH_TYPE_RELATED_ENTITY = "related_entity"
MATCH_TYPE_SELF_OWNED = "self_owned_exclude"
MATCH_TYPE_FUZZY = "fuzzy_alias"


def _normalize(name: str) -> str:
    name = name.upper()
    name = re.sub(r"[.\-,]", " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


@dataclass
class MatchResult:
    investor_id: str
    display_name: str
    match_type: str          # one of the MATCH_TYPE_* constants above
    matched_on: str           # the raw alias/entity string that matched
    score: Optional[float] = None  # fuzzy match score, if applicable

    @property
    def should_exclude(self) -> bool:
        """True if this row represents the investor's own promoter/founder
        company rather than a genuine investment pick -- caller should drop
        it from clone signals rather than notify on it."""
        return self.match_type == MATCH_TYPE_SELF_OWNED


class InvestorMatcher:
    def __init__(self, config_path: Path = CONFIG_PATH):
        cfg = yaml.safe_load(config_path.read_text())
        self._investors = cfg["investors"]
        self._fuzzy_threshold = cfg.get("matching", {}).get("fuzzy_threshold", 90)
        self._generic_names = {
            _normalize(n)
            for n in cfg.get("matching", {}).get("generic_names_require_exact_match", [])
        }

        # Pre-build fast lookup tables, normalized once at load time.
        self._alias_index: dict[str, dict] = {}
        self._related_index: dict[str, dict] = {}
        self._self_owned_index: dict[str, dict] = {}

        for inv in self._investors:
            for alias in inv.get("aliases", []):
                self._alias_index[_normalize(alias)] = inv
            for entity in inv.get("related_entities", []):
                self._related_index[_normalize(entity)] = inv
            for entity in inv.get("self_owned_exclude", []):
                self._self_owned_index[_normalize(entity)] = inv

    def resolve(self, raw_name: str) -> Optional[MatchResult]:
        if not raw_name or not raw_name.strip():
            return None

        key = _normalize(raw_name)

        # 1. Exact alias match (most common case, e.g. shareholding filings)
        if key in self._alias_index:
            inv = self._alias_index[key]
            return MatchResult(inv["investor_id"], inv["display_name"], MATCH_TYPE_ALIAS, raw_name)

        # 2. Exact related-entity match (family/fund entities, same money)
        if key in self._related_index:
            inv = self._related_index[key]
            return MatchResult(inv["investor_id"], inv["display_name"], MATCH_TYPE_RELATED_ENTITY, raw_name)

        # 3. Exact self-owned match (promoter/founder company -- exclude)
        if key in self._self_owned_index:
            inv = self._self_owned_index[key]
            return MatchResult(inv["investor_id"], inv["display_name"], MATCH_TYPE_SELF_OWNED, raw_name)

        # 4. Fuzzy match against aliases only, and only if not a blocked
        #    generic name (on either side of the comparison).
        if key not in self._generic_names:
            fuzzy = self._fuzzy_alias_match(key)
            if fuzzy is not None:
                return fuzzy

        return None

    def _fuzzy_alias_match(self, key: str) -> Optional[MatchResult]:
        try:
            from rapidfuzz import process, fuzz
        except ImportError:
            return None  # fuzzy matching optional; exact-only still works

        candidates = [a for a in self._alias_index if a not in self._generic_names]
        if not candidates:
            return None

        result = process.extractOne(key, candidates, scorer=fuzz.token_sort_ratio)
        if result is None:
            return None
        matched_alias, score, _ = result
        if score >= self._fuzzy_threshold:
            inv = self._alias_index[matched_alias]
            return MatchResult(
                inv["investor_id"], inv["display_name"], MATCH_TYPE_FUZZY,
                matched_alias, score=score,
            )
        return None


if __name__ == "__main__":
    # Manual smoke test:
    #   python scripts/match_investor.py
    matcher = InvestorMatcher()
    test_names = [
        "VIJAY KISHANLAL KEDIA",
        "Vijay Krishanlal Kedia",       # slightly different spelling -> should still match
        "KEDIA SECURITIES PRIVATE LIMITED",
        "MKVENTURES CAPITAL LTD",        # should resolve + should_exclude=True
        "ABAKKUS GROWTH FUND-2",
        "SOME RANDOM SHAREHOLDER PVT LTD",  # should return None
    ]
    for name in test_names:
        result = matcher.resolve(name)
        if result is None:
            print(f"{name!r:40s} -> NO MATCH (not tracked)")
        else:
            flag = " [EXCLUDE - self-owned]" if result.should_exclude else ""
            print(f"{name!r:40s} -> {result.investor_id} ({result.match_type}){flag}")