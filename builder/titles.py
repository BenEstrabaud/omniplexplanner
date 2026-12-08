"""Title helpers for matching cinema listings to IMDb, Rotten Tomatoes and Metacritic.

Cinema listings mix English and original-language titles and add
programme prefixes, e.g.

    "If Pigeons Turned to Gold (Kdyby Se Holubi Proměnili Ve Zlato)"
    "On the Mat Outside My Door / Vor meiner Tür auf einer Matte"
    "Special Screening: The Cat in the Hat"
    "Awards Gala: Paper Tiger"

IMDb's primary title may be either the English or the original one, so
we generate every plausible variant and compare them in normalised form.
"""

import difflib
import re
import unicodedata

# "Opening Gala: X", "Special Screening: X", "aemi Presents: X", ...
PREFIX_RE = re.compile(
    r"^\s*(?:(?:opening|closing|awards?|family|animation|documentary|irish|special)"
    r"\s+(?:gala|screening|presentation)|special screening|[\w@.]+\s+presents)\s*:\s*",
    re.I,
)
# Trailing extras: "Congo Boy (+ musical performance by Chris Kabs)"
EXTRA_RE = re.compile(r"\s*\(\s*\+[^)]*\)\s*$")
PAREN_RE = re.compile(r"^(?P<main>.+?)\s*\((?P<alt>[^()]+)\)\s*$")


def normalize(title):
    """Lowercase, strip accents and punctuation, '&' -> 'and'."""
    t = unicodedata.normalize("NFKD", title or "")
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.lower().replace("&", " and ")
    t = re.sub(r"[’'`]", "", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


def strip_article(norm):
    for art in ("the ", "a ", "an ", "le ", "la ", "les ", "l "):
        if norm.startswith(art):
            return norm[len(art):]
    return norm


def title_variants(name):
    """All plausible raw titles for one listing title, most likely first."""
    base = EXTRA_RE.sub("", name or "").strip()
    out = [base]
    stripped = PREFIX_RE.sub("", base).strip()
    if stripped != base:
        out.append(stripped)
    for t in list(out):
        m = PAREN_RE.match(t)
        if m:
            out += [m.group("main"), m.group("alt")]
        if " / " in t:
            out += [p for p in t.split(" / ") if p.strip()]
        # "Dr. Strangelove or: How I Learned ..." -> also try the short title
        if ": " in t:
            out.append(t.split(": ", 1)[0])
    seen, uniq = set(), []
    for t in out:
        t = t.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            uniq.append(t)
    return uniq


def normalized_variants(name):
    """Normalised keys used for exact lookups (with and without articles)."""
    keys = []
    for v in title_variants(name):
        n = normalize(v)
        for k in (n, strip_article(n)):
            if k and k not in keys:
                keys.append(k)
    return keys


def parse_year(value):
    m = re.search(r"(18|19|20)\d\d", str(value or ""))
    return int(m.group(0)) if m else None


def parse_runtime(value):
    m = re.search(r"\d+", str(value or ""))
    return int(m.group(0)) if m else None


def director_names(value):
    """'Ben Nicholas, David Tryhorn' -> ['ben nicholas', 'david tryhorn']."""
    if not value or normalize(value) in ("", "various"):
        return []
    parts = re.split(r",|&| and ", value)
    return [normalize(p) for p in parts if normalize(p)]


def name_match(want, have):
    """Director match tolerant of middle names, name order and romanisation
    ("Andrei" vs "Andrey Zvyagintsev", "Oshii Mamoru" vs "Mamoru Oshii").
    Both arguments are normalize()d names."""
    if not want or not have:
        return False
    a, b = set(want.split()), set(have.split())
    if want == have or len(a & b) >= 2 or a == b:
        return True
    return difflib.SequenceMatcher(None, want, have).ratio() >= 0.85
