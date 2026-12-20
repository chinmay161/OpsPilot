"""Deterministic catalog matching and 1-SKU auto-resolution derived from BusinessConfig."""

from __future__ import annotations

import re
from typing import Optional, Sequence

from app.core.config import CatalogueItem

_TOKEN_RE = re.compile(r"[a-zA-Z0-9\-\u0900-\u097f]+")

_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "any",
        "are",
        "at",
        "available",
        "bulk",
        "buy",
        "can",
        "cm",
        "cost",
        "discount",
        "do",
        "estimate",
        "for",
        "from",
        "get",
        "give",
        "have",
        "hi",
        "hello",
        "how",
        "i",
        "in",
        "inr",
        "is",
        "item",
        "items",
        "kindly",
        "looking",
        "me",
        "mm",
        "model",
        "models",
        "much",
        "my",
        "need",
        "of",
        "off",
        "offer",
        "on",
        "or",
        "order",
        "our",
        "pc",
        "pcs",
        "piece",
        "pieces",
        "please",
        "price",
        "prices",
        "product",
        "products",
        "proforma",
        "purchase",
        "qty",
        "quantity",
        "quote",
        "quotation",
        "rate",
        "rates",
        "rs",
        "send",
        "share",
        "show",
        "stock",
        "tell",
        "the",
        "this",
        "to",
        "unit",
        "units",
        "us",
        "want",
        "we",
        "what",
        "which",
        "with",
        "would",
        "x",
        "you",
        "your",
    }
)

# Normalized single-token aliases -> canonical root concept(s)
_TOKEN_ALIASES: dict[str, tuple[str, ...]] = {
    "chair": ("chair",),
    "seating": ("chair", "seating"),
    "ergo": ("ergopro", "ergonomic", "chair"),
    "ergonomic": ("ergopro", "ergonomic", "chair"),
    "ergopro": ("ergopro", "chair"),
    "कुर्सी": ("chair",),
    "कुर्सियां": ("chair",),
    "खुर्ची": ("chair",),
    "खुर्च्या": ("chair",),
    "desk": ("desk",),
    "standing": ("sit-stand", "desk"),
    "stand": ("sit-stand", "desk"),
    "sit-stand": ("sit-stand", "desk"),
    "sitstand": ("sit-stand", "desk"),
    "motorized": ("motorized", "desk"),
    "height-adjustable": ("sit-stand", "desk"),
    "डेस्क": ("desk",),
    "table": ("table",),
    "conference": ("conference", "table"),
    "boardroom": ("conference", "table"),
    "meeting": ("conference", "meeting", "table"),
    "टेबल": ("table",),
    "sofa": ("sofa",),
    "couch": ("sofa",),
    "lounge": ("lounge", "sofa"),
    "reception": ("reception", "sofa"),
    "सोफा": ("sofa",),
    "workstation": ("workstation",),
    "cubicle": ("workstation",),
    "cluster": ("cluster", "workstation"),
    "modular": ("modular", "workstation"),
    "cabinet": ("cabinet",),
    "cupboard": ("cabinet",),
    "almirah": ("cabinet",),
    "locker": ("cabinet",),
    "storage": ("storage", "cabinet"),
}

# Multi-word phrase aliases -> canonical tokens
_PHRASE_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("standing desk", ("sit-stand", "desk")),
    ("sit stand", ("sit-stand", "desk")),
    ("sit-stand", ("sit-stand", "desk")),
    ("height adjustable", ("sit-stand", "desk")),
    ("adjustable desk", ("sit-stand", "desk")),
    ("motorized desk", ("motorized", "desk")),
    ("ergonomic chair", ("ergopro", "chair")),
    ("office chair", ("office", "chair")),
    ("mesh chair", ("mesh", "chair")),
    ("conference table", ("conference", "table")),
    ("meeting table", ("conference", "table")),
    ("6 seater", ("6-seater",)),
    ("6-seater", ("6-seater",)),
    ("six seater", ("6-seater",)),
    ("3 seater", ("3-seater",)),
    ("3-seater", ("3-seater",)),
    ("three seater", ("3-seater",)),
    ("4 seater", ("4-seat", "4-seater")),
    ("4-seater", ("4-seat", "4-seater")),
    ("4 seat", ("4-seat",)),
    ("4-seat", ("4-seat",)),
    ("four seat", ("4-seat",)),
    ("lounge sofa", ("lounge", "sofa")),
    ("reception sofa", ("reception", "sofa")),
    ("storage cabinet", ("storage", "cabinet")),
    ("workstation cluster", ("workstation", "cluster")),
)

# High-signal noun roots that distinguish product types when both name & category exist
_GENERIC_QUALIFIERS = frozenset({"office", "executive", "apex", "cm", "mm"})

_QTY_BEFORE_PRODUCT_RE = re.compile(
    r"(?<![\d\-])(\d{1,4})\s+(?:[a-zA-Z\-]+\s+){0,3}"
    r"(?:chair|desk|table|sofa|workstation|cabinet|cluster|unit|pc|piece)s?\b",
    re.IGNORECASE,
)


def _stem_token(raw: str) -> str:
    """Normalize singular/plural and lowercase for a single token."""
    tok = raw.strip().lower().strip("-")
    if not tok:
        return ""
    if tok.isdigit() or len(tok) <= 3:
        return tok
    if tok.endswith("ies") and len(tok) > 4:
        return tok[:-3] + "y"
    if tok.endswith(("ches", "shes", "xes", "zes")) and len(tok) > 4:
        return tok[:-2]
    if tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok


def _tokenize(text: str, *, include_hyphen_parts: bool = True) -> list[str]:
    """Extract normalized tokens while optionally splitting hyphenated words."""
    out: list[str] = []
    for raw in _TOKEN_RE.findall((text or "").lower()):
        norm = _stem_token(raw)
        if not norm:
            continue
        out.append(norm)
        if include_hyphen_parts and "-" in norm:
            for part in norm.split("-"):
                pnorm = _stem_token(part)
                if pnorm and pnorm != norm:
                    out.append(pnorm)
    return out


def _item_token_sets(item: CatalogueItem) -> tuple[set[str], set[str]]:
    """Derive normalized (name_tokens, category_tokens) dynamically from a CatalogueItem."""
    name_raw = _tokenize(item.name, include_hyphen_parts=True)
    cat_raw = _tokenize(item.category, include_hyphen_parts=True)

    name_tokens = {
        t
        for t in name_raw
        if t not in _STOP_WORDS and (not t.isdigit() or len(t) == 1)
    }
    cat_tokens = {
        t
        for t in cat_raw
        if t not in _STOP_WORDS and not t.isdigit()
    }
    # Add stemmed full hyphenated compounds like 6-seater, 3-seater, 4-seat, sit-stand
    for raw in _TOKEN_RE.findall(item.name.lower()):
        if "-" in raw:
            name_tokens.add(_stem_token(raw))
    return name_tokens, cat_tokens


def _extract_query_concepts(raw_text: str) -> tuple[set[str], set[str]]:
    """Return (primary_tokens, expanded_alias_tokens) for a customer query."""
    lower = (raw_text or "").lower().strip()
    if not lower:
        return set(), set()

    primary: set[str] = set()
    expanded: set[str] = set()

    for phrase, mapped in _PHRASE_ALIASES:
        if phrase in lower:
            for m in mapped:
                sm = _stem_token(m)
                if sm:
                    primary.add(sm)
                    expanded.add(sm)

    for tok in _tokenize(lower, include_hyphen_parts=False):
        if tok in _STOP_WORDS:
            continue
        # Ignore standalone numbers like "15" (quantity) or "150" (dimension)
        if tok.isdigit():
            continue
        primary.add(tok)
        expanded.add(tok)
        for alias in _TOKEN_ALIASES.get(tok, ()):
            expanded.add(_stem_token(alias))
        if "-" in tok:
            for part in tok.split("-"):
                p = _stem_token(part)
                if p and p not in _STOP_WORDS and not p.isdigit():
                    primary.add(p)
                    expanded.add(p)
                    for alias in _TOKEN_ALIASES.get(p, ()):
                        expanded.add(_stem_token(alias))

    return primary, expanded


def _score_catalogue(
    catalogue: Sequence[CatalogueItem], text: str
) -> list[CatalogueItem]:
    """Score catalogue items dynamically against a normalized query text."""
    raw_lower = (text or "").strip().lower()
    if not raw_lower:
        return []

    # 1. Exact SKU match anywhere in the text
    sku_hits = [item for item in catalogue if item.sku.lower() in raw_lower]
    if sku_hits:
        return sku_hits

    # 2. Full query substring match against SKU, name, or category
    if len(raw_lower) >= 3:
        direct_name_hits = [
            item
            for item in catalogue
            if raw_lower in item.sku.lower() or raw_lower in item.name.lower()
        ]
        if direct_name_hits:
            return direct_name_hits
        direct_cat_hits = [
            item for item in catalogue if raw_lower in item.category.lower()
        ]
        if direct_cat_hits:
            return direct_cat_hits

    primary, expanded = _extract_query_concepts(raw_lower)
    if not expanded:
        return []

    scored: list[tuple[int, int, CatalogueItem]] = []
    for item in catalogue:
        name_tokens, cat_tokens = _item_token_sets(item)
        # Filter out generic company/filler tokens when checking if a product actually matches
        distinct_primary_name = {
            t for t in (primary & name_tokens) if t not in _GENERIC_QUALIFIERS
        }
        distinct_expanded_name = {
            t for t in (expanded & name_tokens) if t not in _GENERIC_QUALIFIERS
        }
        generic_name = (primary & name_tokens) & _GENERIC_QUALIFIERS
        distinct_cat = {
            t for t in (expanded & cat_tokens) if t not in _GENERIC_QUALIFIERS
        }

        name_score = (
            len(distinct_primary_name) * 6
            + len(distinct_expanded_name - distinct_primary_name) * 4
            + len(generic_name) * 1
        )
        cat_score = len(distinct_cat) * 2
        if name_score == 0 and cat_score == 0:
            continue
        scored.append((name_score, cat_score, item))

    if not scored:
        return []

    # If any item matches on product name directly, exclude items that matched ONLY on category
    name_matched = [row for row in scored if row[0] > 0]
    if name_matched:
        max_name = max(row[0] for row in name_matched)
        # Keep items tied at top score (or close ties) so genuinely ambiguous models ask clarification
        top = [
            row
            for row in name_matched
            if row[0] == max_name
        ]
        if len(top) > 1:
            max_total = max(r[0] + r[1] for r in top)
            # Only break ties using category score if strictly higher
            best = [r[2] for r in top if (r[0] + r[1]) == max_total]
            return best
        return [top[0][2]]

    # Category-only match: return all matching items (e.g. 2 items -> ambiguous clarification)
    max_cat = max(row[1] for row in scored)
    return [row[2] for row in scored if row[1] == max_cat]


def match_catalogue_items(
    catalogue: Sequence[CatalogueItem],
    query: str = "",
    fallback_text: str = "",
) -> list[CatalogueItem]:
    """Return matching CatalogueItem list using dynamic normalization and alias matching."""
    cleaned_q = (query or "").strip()
    if cleaned_q:
        hits = _score_catalogue(catalogue, cleaned_q)
        if hits:
            return hits
    cleaned_fb = (fallback_text or "").strip()
    if cleaned_fb:
        return _score_catalogue(catalogue, cleaned_fb)
    return []


def resolve_single_sku(
    catalogue: Sequence[CatalogueItem],
    query: str = "",
    fallback_text: str = "",
) -> tuple[Optional[CatalogueItem], list[CatalogueItem]]:
    """Return `(item, matches)` when exactly 1 SKU matches; `(None, matches)` otherwise."""
    matches = match_catalogue_items(catalogue, query=query, fallback_text=fallback_text)
    if len(matches) == 1:
        return matches[0], matches
    return None, matches


def extract_quantity_from_text(text: str) -> Optional[int]:
    """Conservatively extract a requested item quantity while ignoring %/seat/dimension numbers."""
    raw = text or ""
    # Strip percentage expressions like "18%" and seat-count labels like "6-seater" / "6 seater"
    sanitized = re.sub(r"\b\d+(?:\.\d+)?\s*%", " ", raw)
    sanitized = re.sub(r"\b\d+\s*-?\s*seat(?:er)?s?\b", " ", sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(r"\b\d+\s*(?:cm|mm|kg|ft|in|days?)\b", " ", sanitized, flags=re.IGNORECASE)
    match = _QTY_BEFORE_PRODUCT_RE.search(sanitized)
    if match:
        qty = int(match.group(1))
        if qty > 0:
            return qty
    return None


def catalogue_item_to_dict(item: CatalogueItem) -> dict[str, object]:
    """Serialize a CatalogueItem to the BusinessActionsService inventory dict shape."""
    return {
        "sku": item.sku,
        "name": item.name,
        "category": item.category,
        "unit_price_inr": item.unit_price_inr,
        "stock_qty": item.stock_qty,
        "bulk_min_qty": item.bulk_min_qty,
        "bulk_discount_pct": item.bulk_discount_pct,
        "lead_time_days": item.lead_time_days,
        "in_stock": item.stock_qty > 0,
    }
