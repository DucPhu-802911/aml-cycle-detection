"""Name normalisation and tokenisation for sanctions screening.

Rules:
1. Map non-decomposable Latin letters first (Vietnamese ``đ``/``Đ`` -> ``d``,
   plus standard European Latin letters such as ``ł``, ``ø``, ``ß``).
2. Decompose Latin characters with NFKD and strip combining diacritical marks
   (``Mn``); preserve non-Latin Unicode letters and digits (Arabic, Cyrillic,
   CJK, etc.) under NFKC while stripping combining marks (such as Arabic
   harakat) and tatweel. Expose a separate ASCII Latin key via
   ``normalize_latin`` alongside the Unicode key.
3. Lowercase, drop in-word apostrophes (including U+2018 ``‘`` and U+2019
   ``’``), replace remaining punctuation with spaces, and collapse whitespace.
4. For matching only, apply entity-type-aware affix stripping:
   - ``individual``: strip unambiguous personal honorifics only; never strip
     corporate legal suffixes (preserving personal tokens like ``Ag``, ``Sa``,
     ``Co``, and initials like ``S. A.``).
   - ``entity``: strip documented corporate legal phrases (including compound
     Latin-American forms like ``S.A. DE C.V.`` and ``S. DE R.L. DE C.V.``
     before shorter forms), single-token legal suffixes, and trailing 2-letter
     / dotted legal suffixes when not adjacent to single-letter acronym tokens.
   - ``vessel`` / ``aircraft``: preserve all tokens.
   - ``None`` (unknown): strip unambiguous honorifics and unambiguous corporate
     phrases/suffixes, while preserving ambiguous short tokens (``sa``, ``co``,
     ``ag``, ``s a``, ``b v``, ``n v``).
   Never return an empty result if stripping would consume all tokens.
5. Tokenise and expose sorted token forms so token order (e.g., Vietnamese
   family-name-first vs Western given-name-first) does not affect matching.
"""

from __future__ import annotations

import re
import unicodedata

# Characters that do not decompose to ASCII base letters under Unicode NFKD.
_SPECIAL_LATIN_MAP: dict[str, str] = {
    "đ": "d",
    "Đ": "d",
    "ð": "d",
    "Ð": "d",
    "ł": "l",
    "Ł": "l",
    "ø": "o",
    "Ø": "o",
    "ß": "ss",
    "æ": "ae",
    "Æ": "ae",
    "œ": "oe",
    "Œ": "oe",
    "þ": "th",
    "Þ": "th",
}
_SPECIAL_LATIN_TABLE = str.maketrans(_SPECIAL_LATIN_MAP)

_APOSTROPHE_RE = re.compile(r"['’‘`ʼ]")
_ASCII_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_ASCII_TOKEN_RE = re.compile(r"^[a-z0-9]+$")
_LATIN_CHAR_THRESHOLD = 0x0370  # Basic Latin + Latin-1/Extended-A/B + IPA/Modifiers
_LATIN_EXT_ADDITIONAL_LO = 0x1E00  # Vietnamese precomposed Latin Extended Additional
_LATIN_EXT_ADDITIONAL_HI = 0x1EFF

# Unambiguous multi-word legal phrases stripped for entities (and unknown entity_type).
# Ordered longest-first so compound forms (e.g. S.A. DE C.V.) match before shorter forms.
MULTI_WORD_LEGAL_SUFFIXES: tuple[tuple[str, ...], ...] = (
    ("cong", "ty", "trach", "nhiem", "huu", "han"),
    ("s", "de", "r", "l", "de", "c", "v"),
    ("s", "a", "p", "i", "de", "c", "v"),
    ("s", "a", "de", "c", "v"),
    ("cong", "ty", "co", "phan"),
    ("cong", "ty", "tnhh", "mtv"),
    ("s", "a", "s", "e", "u"),
    ("s", "de", "r", "l"),
    ("s", "a", "r", "l"),
    ("p", "j", "s", "c"),
    ("cong", "ty", "tnhh"),
    ("limited", "liability", "company"),
    ("joint", "stock", "company"),
    ("sa", "de", "cv"),
    ("p", "l", "c"),
    ("l", "l", "c"),
    ("j", "s", "c"),
    ("cong", "ty"),
    ("joint", "stock"),
    ("co", "phan"),
    ("tnhh", "mtv"),
    ("co", "ltd"),
    ("pte", "ltd"),
    ("sdn", "bhd"),
)

# Dotted corporate suffixes stripped ONLY for entity_type="entity", ONLY at the
# trailing position, and ONLY when not immediately preceded by another 1-letter
# acronym token (so M.A.T.S.A. is never corrupted while AVIANDINA S.A.C. strips cleanly).
TRAILING_DOTTED_LEGAL_SUFFIXES: tuple[tuple[str, ...], ...] = (
    ("s", "a", "s"),
    ("s", "a", "c"),
    ("s", "a", "l"),
    ("s", "r", "l"),
    ("s", "a"),
    ("b", "v"),
    ("n", "v"),
)

# Unambiguous single-token corporate legal suffixes stripped for entities (and unknown type).
LEGAL_SUFFIXES: frozenset[str] = frozenset(
    {
        "tnhh",
        "jsc",
        "cty",
        "ltd",
        "limited",
        "llc",
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "plc",
        "company",
        "gmbh",
        "sarl",
        "pjsc",
        "ojsc",
        "fzco",
        "fze",
        "dmcc",
        "bhd",
        "ooo",
        "zao",
    }
)

# Short 2-letter legal suffixes stripped ONLY for entity_type="entity" at trailing
# position (when >1 token remains and not preceded by a 1-letter acronym token).
TRAILING_SHORT_LEGAL_SUFFIXES: frozenset[str] = frozenset(
    {
        "co",
        "sa",
        "ag",
        "bv",
        "nv",
        "lp",
        "kk",
        "ao",
    }
)

# Small, documented list of unambiguous personal honorifics stripped for matching.
HONORIFICS: frozenset[str] = frozenset(
    {
        "mr",
        "mrs",
        "ms",
        "miss",
        "dr",
        "prof",
        "sir",
        "madam",
        "sheikh",
        "shaikh",
        "shaykh",
        "haji",
        "hajji",
    }
)


def _is_latin_codepoint(cp: int) -> bool:
    return cp < _LATIN_CHAR_THRESHOLD or (
        _LATIN_EXT_ADDITIONAL_LO <= cp <= _LATIN_EXT_ADDITIONAL_HI
    )


def strip_diacritics(text: str) -> str:
    """Fold Vietnamese ``đ``/``Đ`` (and similar Latin strokes) and strip combining marks.

    Latin characters are NFKD-decomposed so diacritics are stripped cleanly,
    while non-Latin scripts (Arabic, Cyrillic, CJK, Hangul) are NFKC-normalised
    with combining marks (``Mn``) and Arabic tatweel removed so original-script
    characters remain intact. The text is composed (NFC) first, so canonically equivalent encodings of a
    name (Cyrillic ``й`` as one code point or as ``и`` + breve) give the same result.
    """
    if not text:
        return ""
    folded = unicodedata.normalize("NFC", text).translate(_SPECIAL_LATIN_TABLE)
    out: list[str] = []
    for ch in folded:
        if ch == "\u0640":  # Arabic tatweel
            continue
        cp = ord(ch)
        if cp < 128:
            out.append(ch)
        elif _is_latin_codepoint(cp):
            for dec in unicodedata.normalize("NFKD", ch):
                if unicodedata.category(dec) != "Mn":
                    out.append(dec)
        else:
            for norm_ch in unicodedata.normalize("NFKC", ch):
                if unicodedata.category(norm_ch) != "Mn":
                    out.append(norm_ch)
    return "".join(out)


def has_non_latin(text: str) -> bool:
    """Return True if ``text`` contains any non-ASCII alphabetic character after diacritic folding."""
    for ch in strip_diacritics(text):
        if ord(ch) >= 128 and ch.isalpha():
            return True
    return False


def normalize_basic(text: str) -> str:
    """Normalise text preserving Unicode letters & digits without removing affixes."""
    return _normalize_basic_folded(strip_diacritics(text))


def _normalize_basic_folded(folded: str) -> str:
    """``normalize_basic`` of text already passed through ``strip_diacritics``."""
    cleaned = folded.lower()
    cleaned = _APOSTROPHE_RE.sub("", cleaned)
    # Replace non-alphanumeric punctuation/symbols with spaces while keeping all Unicode letters/digits.
    chars = [ch if ch.isalnum() else " " for ch in cleaned]
    return " ".join("".join(chars).split())


def normalize_basic_latin(text: str) -> str:
    """Normalise text keeping only ASCII Latin letters and digits (no affix removal)."""
    cleaned = strip_diacritics(text).lower()
    cleaned = _APOSTROPHE_RE.sub("", cleaned)
    cleaned = _ASCII_NON_ALNUM_RE.sub(" ", cleaned)
    return " ".join(cleaned.split())


def _strip_multi_word_phrases(
    tokens: list[str],
    phrases: tuple[tuple[str, ...], ...],
) -> list[str]:
    result = list(tokens)
    for phrase in phrases:
        plen = len(phrase)
        if len(result) < plen:
            continue
        out: list[str] = []
        i = 0
        while i < len(result):
            if tuple(result[i : i + plen]) == phrase:
                i += plen
            else:
                out.append(result[i])
                i += 1
        result = out
    return result


def _strip_trailing_dotted_suffixes(tokens: list[str]) -> list[str]:
    """Strip trailing dotted legal suffixes when not adjacent to another 1-letter acronym token."""
    result = list(tokens)
    changed = True
    while changed and len(result) > 1:
        changed = False
        for phrase in TRAILING_DOTTED_LEGAL_SUFFIXES:
            plen = len(phrase)
            if len(result) <= plen:
                continue
            if tuple(result[-plen:]) == phrase:
                prev_tok = result[-(plen + 1)]
                # Do not strip if immediately preceded by a 1-letter acronym token (e.g. M.A.T.S.A.)
                if len(prev_tok) == 1:
                    continue
                result = result[:-plen]
                changed = True
                break
    return result


def _strip_leading_honorifics(tokens: list[str]) -> list[str]:
    """Drop honorifics only where they are titles: at the start of the name ("Sheikh Ali ...").

    Inside a name the same word can be a name part ("Al Sheikh"), so it is kept there; removing it
    anywhere made unrelated people collapse to one key.
    """
    i = 0
    while i < len(tokens) - 1 and tokens[i] in HONORIFICS:
        i += 1
    return list(tokens[i:])


def strip_affixes_from_tokens(
    tokens: list[str],
    *,
    entity_type: str | None = None,
) -> list[str]:
    """Remove documented honorifics and/or legal suffixes according to ``entity_type``.

    If stripping would remove every token, the original tokens are preserved.
    """
    if not tokens:
        return []

    etype = entity_type.strip().lower() if entity_type else None

    if etype in ("vessel", "aircraft"):
        return list(tokens)

    if etype == "individual":
        filtered = _strip_leading_honorifics(tokens)
        return filtered if filtered else list(tokens)

    if etype == "entity":
        filtered = _strip_multi_word_phrases(tokens, MULTI_WORD_LEGAL_SUFFIXES)
        filtered = [tok for tok in filtered if tok not in LEGAL_SUFFIXES]
        # Iteratively strip trailing dotted & short 2-letter legal suffixes with acronym guard
        changed = True
        while changed and len(filtered) > 1:
            changed = False
            before = len(filtered)
            filtered = _strip_trailing_dotted_suffixes(filtered)
            if len(filtered) != before:
                changed = True
                continue
            if (
                len(filtered) > 1
                and filtered[-1] in TRAILING_SHORT_LEGAL_SUFFIXES
                and len(filtered[-2]) > 1
            ):
                filtered.pop()
                changed = True
        return filtered if filtered else list(tokens)

    # Unknown entity_type (None): strip unambiguous honorifics & unambiguous corporate suffixes,
    # never ambiguous 2-letter trailing suffixes ("sa", "co", "ag", ...) or bare "s a"/"b v"/"n v".
    filtered = _strip_multi_word_phrases(tokens, MULTI_WORD_LEGAL_SUFFIXES)
    filtered = _strip_leading_honorifics([tok for tok in filtered if tok not in LEGAL_SUFFIXES])
    return filtered if filtered else list(tokens)


def _surname_comma_tokens(text: str, basic_fn, entity_type: str | None) -> list[str]:
    """OFAC writes individuals as "SURNAME, Title Given": a title right after the comma is a title too."""
    surname, _, rest = text.partition(",")
    head = [t for t in basic_fn(surname).split(" ") if t]
    tail = [t for t in basic_fn(rest).split(" ") if t]
    tail = _strip_leading_honorifics(tail) if tail else tail
    tokens = head + tail
    if not tokens:
        return []
    return strip_affixes_from_tokens(tokens, entity_type=entity_type)


def tokenize(
    text: str,
    *,
    strip_affixes: bool = True,
    entity_type: str | None = None,
) -> list[str]:
    """Normalise ``text`` (preserving Unicode letters/digits) and split into tokens."""
    if strip_affixes and "," in text and (entity_type or "individual") == "individual":
        return _surname_comma_tokens(text, normalize_basic, entity_type)
    basic = normalize_basic(text)
    if not basic:
        return []
    tokens = basic.split(" ")
    if strip_affixes:
        return strip_affixes_from_tokens(tokens, entity_type=entity_type)
    return tokens


def tokenize_entity_types(
    text: str,
    entity_types: tuple[str | None, ...],
    *,
    folded: str | None = None,
) -> dict[str | None, list[str]]:
    """``tokenize(text, strip_affixes=True, entity_type=t)`` for each ``t``, normalising ``text`` once.

    The entity types differ only in affix stripping (and the surname-comma form for individuals), so the
    Unicode normalisation is shared. ``folded`` may pass ``strip_diacritics(text)`` already computed by the
    caller. Results are identical to calling ``tokenize`` per type.
    """
    basic_cache: dict[str, str] = {}

    def basic(s: str) -> str:
        v = basic_cache.get(s)
        if v is None:
            v = _normalize_basic_folded(folded) if (s is text and folded is not None) else normalize_basic(s)
            basic_cache[s] = v
        return v

    has_comma = "," in text
    out: dict[str | None, list[str]] = {}
    for etype in entity_types:
        if has_comma and (etype or "individual") == "individual":
            out[etype] = _surname_comma_tokens(text, basic, etype)
            continue
        b = basic(text)
        out[etype] = strip_affixes_from_tokens(b.split(" "), entity_type=etype) if b else []
    return out


def tokenize_latin(
    text: str,
    *,
    strip_affixes: bool = True,
    entity_type: str | None = None,
) -> list[str]:
    """Normalise ``text`` into ASCII Latin tokens only."""
    if strip_affixes and "," in text and (entity_type or "individual") == "individual":
        return _surname_comma_tokens(text, normalize_basic_latin, entity_type)
    basic = normalize_basic_latin(text)
    if not basic:
        return []
    tokens = basic.split(" ")
    if strip_affixes:
        return strip_affixes_from_tokens(tokens, entity_type=entity_type)
    return tokens


def normalize_name(
    text: str,
    *,
    strip_affixes: bool = True,
    entity_type: str | None = None,
) -> str:
    """Normalise a personal, company, vessel, or aircraft name for matching."""
    return " ".join(tokenize(text, strip_affixes=strip_affixes, entity_type=entity_type))


def normalize_latin(
    text: str,
    *,
    strip_affixes: bool = True,
    entity_type: str | None = None,
) -> str:
    """Return the ASCII Latin normalised key for ``text`` (empty for pure non-Latin scripts)."""
    return " ".join(tokenize_latin(text, strip_affixes=strip_affixes, entity_type=entity_type))


def canonical_sorted_name(
    text: str,
    *,
    strip_affixes: bool = True,
    entity_type: str | None = None,
) -> str:
    """Return a token-order-invariant normalised form (tokens sorted alphabetically)."""
    tokens = tokenize(text, strip_affixes=strip_affixes, entity_type=entity_type)
    if not tokens:
        return ""
    return " ".join(sorted(tokens))


_MONTH_MAP: dict[str, str] = {
    "jan": "01",
    "january": "01",
    "feb": "02",
    "february": "02",
    "mar": "03",
    "march": "03",
    "apr": "04",
    "april": "04",
    "may": "05",
    "jun": "06",
    "june": "06",
    "jul": "07",
    "july": "07",
    "aug": "08",
    "august": "08",
    "sep": "09",
    "sept": "09",
    "september": "09",
    "oct": "10",
    "october": "10",
    "nov": "11",
    "november": "11",
    "dec": "12",
    "december": "12",
}
_DMY_RE = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(\d{4})\b")
_MY_RE = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{4})\b")
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_ISO_YM_RE = re.compile(r"\b(1[89]\d{2}|20\d{2})-(0[1-9]|1[0-2])\b")
_YEAR_RE = re.compile(r"\b(1[89]\d{2}|20\d{2})\b")
_RANGE_TO_RE = re.compile(r"\s+(?:to|through|thru)\s+", re.IGNORECASE)
_RANGE_BETWEEN_RE = re.compile(r"\bbetween\s+(.+?)\s+and\s+(.+)", re.IGNORECASE)
_RANGE_DOTDOT_RE = re.compile(r"\s*\.\.\s*")
_YEAR_RANGE_HYPHEN_RE = re.compile(r"\b(1[89]\d{2}|20\d{2})\s*[-–]\s*(1[89]\d{2}|20\d{2})\b")


def _normalize_single_date(text: str) -> str | None:
    text = text.strip()
    if not text:
        return None
    iso_m = _ISO_DATE_RE.search(text)
    if iso_m:
        return f"{iso_m.group(1)}-{iso_m.group(2)}-{iso_m.group(3)}"
    dmy_m = _DMY_RE.search(text)
    if dmy_m:
        day = int(dmy_m.group(1))
        month = _MONTH_MAP.get(dmy_m.group(2).lower())
        year = dmy_m.group(3)
        if month and 1 <= day <= 31:
            return f"{year}-{month}-{day:02d}"
    my_m = _MY_RE.search(text)
    if my_m:
        month = _MONTH_MAP.get(my_m.group(1).lower())
        year = my_m.group(2)
        if month:
            return f"{year}-{month}"
    iso_ym_m = _ISO_YM_RE.search(text)
    if iso_ym_m:
        return f"{iso_ym_m.group(1)}-{iso_ym_m.group(2)}"
    y_m = _YEAR_RE.search(text)
    if y_m:
        return y_m.group(1)
    return None


def normalize_date_text(raw: str) -> str | None:
    """Normalise a date or date range into ``YYYY-MM-DD``, ``YYYY-MM``, ``YYYY``, or ``start..end``."""
    text = raw.strip()
    if not text:
        return None

    if ".." in text:
        parts = _RANGE_DOTDOT_RE.split(text, maxsplit=1)
        if len(parts) == 2:
            start = _normalize_single_date(parts[0])
            end = _normalize_single_date(parts[1])
            if start and end:
                return f"{start}..{end}" if start != end else start

    between_m = _RANGE_BETWEEN_RE.search(text)
    if between_m:
        start = _normalize_single_date(between_m.group(1))
        end = _normalize_single_date(between_m.group(2))
        if start and end:
            return f"{start}..{end}" if start != end else start

    to_parts = _RANGE_TO_RE.split(text, maxsplit=1)
    if len(to_parts) == 2:
        start = _normalize_single_date(to_parts[0])
        end = _normalize_single_date(to_parts[1])
        if start and end:
            return f"{start}..{end}" if start != end else start

    yr_m = _YEAR_RANGE_HYPHEN_RE.search(text)
    if yr_m:
        y1, y2 = yr_m.group(1), yr_m.group(2)
        return f"{y1}..{y2}" if y1 != y2 else y1

    return _normalize_single_date(text)
