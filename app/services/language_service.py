"""Deterministic language and script detection supporting en, hi, hi_latn, mr, mr_latn."""

from __future__ import annotations

import re

SUPPORTED_LANGUAGE_CODES = ("en", "hi", "hi_latn", "mr", "mr_latn")

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097f]")
_SCRUB_RE = re.compile(
    r"https?://\S+|AFS-[A-Z]{3}-\d{3}|(?:[A-Z]{2,5}-)?ORD-\d+|\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?:\s*IST)?",
    re.IGNORECASE,
)
_LATIN_TOKEN_RE = re.compile(r"[a-z]+")

_DEVANAGARI_MR_STRONG = frozenset(
    {
        "पाहिजे",
        "पाहिजेत",
        "किती",
        "खुर्ची",
        "खुर्च्या",
        "सवलत",
        "आहे",
        "आहेत",
        "माहिती",
        "मला",
        "आम्हाला",
        "आम्ही",
        "तुम्ही",
        "तुमचा",
        "तुमची",
        "तुमचे",
        "तुमच्या",
        "ऑर्डरची",
        "मिळेल",
        "मिळणार",
        "सांगा",
        "घ्यायची",
        "घ्यायचे",
        "करायची",
        "करायचे",
        "हवी",
        "हवे",
        "हव्या",
        "भेट",
        "निश्चित",
        "पाठवा",
        "द्या",
        "शकता",
        "किंमत",
        "दर",
        "नग",
        "उद्या",
        "नाहीतर",
        "रद्द",
    }
)
_DEVANAGARI_MR_WEAK = frozenset({"नमस्कार", "नाही", "का", "आणि", "साठी", "वर", "दाखवा", "घ्या", "करा"})

_DEVANAGARI_HI_STRONG = frozenset(
    {
        "चाहिए",
        "चाहिये",
        "कितना",
        "कितने",
        "कितनी",
        "कुर्सी",
        "कुर्सियां",
        "कुर्सियाँ",
        "छूट",
        "डिस्काउंट",
        "है",
        "हैं",
        "मुझे",
        "हमें",
        "हमे",
        "हम",
        "आप",
        "आपका",
        "आपकी",
        "आपके",
        "क्या",
        "बताइए",
        "बताओ",
        "बताएं",
        "कीमत",
        "भाव",
        "भेज",
        "भेजो",
        "भेजें",
        "भेजिए",
        "चाहते",
        "कहाँ",
        "कहा",
        "करनी",
        "करना",
        "नमस्ते",
        "दीजिए",
        "मिलेगा",
        "मिलेगी",
        "कल",
        "वर्ना",
        "वरना",
        "कृपया",
        "के लिए",
    }
)
_DEVANAGARI_HI_WEAK = frozenset({"नहीं", "कैसे", "कब", "तक", "मेरा", "मेरी", "मेरे", "दिखाओ", "दें"})

# Roman Marathi (Latin script)
_ROMAN_MR_STRONG = frozenset(
    {
        "aahe",
        "ahe",
        "aahet",
        "ahet",
        "pahije",
        "paahije",
        "pahijet",
        "khurchi",
        "khurchya",
        "kiti",
        "mala",
        "amhala",
        "aamhala",
        "aamhi",
        "amhi",
        "tumhi",
        "tumcha",
        "tumchi",
        "tumche",
        "tumchya",
        "savalat",
        "savlat",
        "mahiti",
        "sanga",
        "pathva",
        "pathwa",
        "pathavle",
        "bhet",
        "bhetu",
        "bhetaycha",
        "dya",
        "dyal",
        "milnar",
        "milel",
        "hava",
        "havi",
        "havya",
        "kimmat",
        "kimat",
        "ghyaychi",
        "ghyayche",
        "karaychi",
        "karaycha",
        "karayche",
        "kele",
        "keli",
        "kela",
        "nahitar",
        "radd",
        "krupaya",
        "krpaya",
        "shakta",
        "shakat",
        "shakal",
        "kuthe",
        "kuth",
        "aahat",
        "dakhva",
        "dakhwa",
        "udya",
        "sathi",
        "saathi",
        "madhe",
        "kasa",
        "kashi",
        "kase",
        "amchi",
        "amcha",
        "amche",
        "naga",
        "denar",
        "deu",
        "paise",
        "bhetayla",
        "theva",
        "kara",
    }
)
_ROMAN_MR_WEAK = frozenset({"namaskar", "nahi", "dar", "aaj", "var", "ghya", "ani"})

# Roman Hinglish (Latin script)
_ROMAN_HI_STRONG = frozenset(
    {
        "chahiye",
        "chahie",
        "chaiye",
        "mujhe",
        "hume",
        "humein",
        "hame",
        "hamein",
        "aap",
        "aapka",
        "aapke",
        "aapki",
        "hai",
        "hain",
        "kitna",
        "kitne",
        "kitni",
        "batao",
        "bataiye",
        "bataye",
        "batayein",
        "bhej",
        "bhejo",
        "bhejiye",
        "kursi",
        "kursiyan",
        "kursiya",
        "chhut",
        "chhoot",
        "bhav",
        "bhaav",
        "kripya",
        "namaste",
        "bhai",
        "yaar",
        "kya",
        "kahan",
        "kaha",
        "kaise",
        "milega",
        "milegi",
        "milenge",
        "karna",
        "karni",
        "karo",
        "kardo",
        "karwa",
        "karwao",
        "dijiye",
        "dedo",
        "dikhaye",
        "dikhao",
        "dekhna",
        "warna",
        "varna",
        "mera",
        "meri",
        "mere",
        "hamara",
        "hamari",
        "hamare",
        "mein",
        "liye",
        "chahunga",
        "chahungi",
        "nahin",
        "paisa",
        "diya",
        "diye",
        "sakta",
        "sakti",
        "sakte",
        "hoga",
        "hogi",
        "wala",
        "wali",
        "wale",
        "kab",
        "tak",
        "jaayega",
        "jayega",
        "kitni",
        "lagta",
        "lagti",
        "raha",
        "rahi",
        "rahe",
        "chahiy",
        "chah",
    }
)
_ROMAN_HI_WEAK = frozenset({"ke", "ka", "ki", "ko", "kal", "aaj", "nahi", "mil", "de", "kar", "paise", "se"})


def detect_language_and_script(text: str) -> str:
    """Detect language + script bucket: `en`, `hi`, `hi_latn`, `mr`, or `mr_latn`."""
    raw = (text or "").strip()
    if not raw:
        return "en"

    if _DEVANAGARI_RE.search(raw):
        mr_score = 0
        hi_score = 0
        for kw in _DEVANAGARI_MR_STRONG:
            if kw in raw:
                mr_score += 2
        for kw in _DEVANAGARI_MR_WEAK:
            if kw in raw:
                mr_score += 1
        for kw in _DEVANAGARI_HI_STRONG:
            if kw in raw:
                hi_score += 2
        for kw in _DEVANAGARI_HI_WEAK:
            if kw in raw:
                hi_score += 1
        if mr_score > hi_score:
            return "mr"
        return "hi"

    scrubbed = _SCRUB_RE.sub(" ", raw.lower())
    tokens = _LATIN_TOKEN_RE.findall(scrubbed)
    if not tokens:
        return "en"

    token_set = set(tokens)
    mr_strong = sum(1 for t in tokens if t in _ROMAN_MR_STRONG)
    mr_weak = sum(1 for t in tokens if t in _ROMAN_MR_WEAK)
    hi_strong = sum(1 for t in tokens if t in _ROMAN_HI_STRONG)
    hi_weak = sum(1 for t in tokens if t in _ROMAN_HI_WEAK)

    # Disambiguate shared words when stronger markers exist
    if "paise" in token_set:
        if any(t in token_set for t in ("bhej", "diya", "diye", "kar", "karo", "hai", "hain")):
            hi_strong += 1
            mr_strong = max(0, mr_strong - 1)
    if "kara" in token_set and any(t in token_set for t in ("ahe", "aahe", "pahije", "mala", "tumhi", "kel", "kele", "savalat", "radd")):
        mr_strong += 1

    mr_score = 2 * mr_strong + mr_weak
    hi_score = 2 * hi_strong + hi_weak

    if max(mr_score, hi_score) < 2:
        return "en"
    if mr_score > hi_score:
        return "mr_latn"
    if hi_score > mr_score:
        return "hi_latn"
    return "mr_latn" if mr_strong > hi_strong else "hi_latn"


def crm_base_language(language_code: str) -> str:
    """Map script-aware code to Kipps-compatible base language (`en`, `hi`, `mr`)."""
    norm = (language_code or "en").strip().lower()
    if norm in ("hi", "hi_latn"):
        return "hi"
    if norm in ("mr", "mr_latn"):
        return "mr"
    return "en"


def is_roman_script(language_code: str) -> bool:
    """Return True for Latin-script buckets (`en`, `hi_latn`, `mr_latn`)."""
    return (language_code or "en").strip().lower() in ("en", "hi_latn", "mr_latn")


def contains_devanagari(text: str) -> bool:
    """Return True if text contains any Devanagari Unicode character."""
    return bool(_DEVANAGARI_RE.search(text or ""))
