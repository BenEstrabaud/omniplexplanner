"""IMDb / Rotten Tomatoes / Metacritic / Letterboxd for each film.

Adapted from corkfilmfestcalendar. Omniplex listings give only a title (no
year, no director), so:

  * Film -> IMDb ID: builder/imdb_ids.json (hand-checked overrides, keyed by
    the film's Omniplex slug) first, otherwise IMDb's search suggestions:
    an exact (normalised) title match released within the last couple of
    years, or the title's year when the listing has one ("Die Hard (1988)
    (Omniplex Classics)"). Re-releases without a year fall back to IMDb's
    most popular exact-title match. Automatic matches are flagged in the
    page so a wrong one is easy to spot and override.
  * IMDb rating + votes: IMDb's daily non-commercial dataset
    title.ratings.tsv.gz (current, unlike OMDb).
  * Wikidata (by IMDb ID): exact RT / Metacritic / Letterboxd page IDs, the
    director(s) and release year (which critics.py needs to verify a Rotten
    Tomatoes / Metacritic page it finds by search), and the countries of
    origin as ISO codes (for "Irish films" notifications).
  * critics.py: current RT / Metacritic scores from the sites' own pages.
  * OMDb (optional, OMDB_API_KEY) as a fallback for those scores.

All results are cached in the state directory, keyed by IMDb ID, and
shared by every cinema.
"""

import csv
import gzip
import json
import logging
import re
import time
import urllib.parse
from datetime import date
from pathlib import Path

import requests

from critics import UA, Critics
from titles import normalize, normalized_variants, title_variants

log = logging.getLogger("omniplex.enrich")

HERE = Path(__file__).resolve().parent
IMDB_RATINGS_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
WIKIDATA_VERSION = 2          # bump to re-fetch every cached entry
RATINGS_MAX_AGE = 12 * 3600
WIKIDATA_MAX_AGE = 24 * 3600
OMDB_MAX_AGE = 24 * 3600
OMDB_MISS_MAX_AGE = 6 * 3600
MATCH_MISS_MAX_AGE = 24 * 3600
MATCH_MAX_AGE = 14 * 24 * 3600   # re-check automatic matches now and then

# Listing decorations that aren't part of the film's title.
PREFIX_RE = re.compile(
    r"^\s*(?:omniplex\s+classics|kids\s*club|mini\s+mornings|parent\s*(?:&|and)\s*baby|"
    r"senior(?:s)?\s+screening|sensory\s+friendly|autism\s+friendly|preview|sneak\s+peek|"
    r"early\s+access|fan\s+(?:event|screening)|mystery\s+movie)\s*[:\-]\s*", re.I)
PAREN_ANY_RE = re.compile(r"\s*\([^()]*\)")
YEAR_RE = re.compile(r"\((19\d\d|20\d\d)\)")
REISSUE_RE = re.compile(r"classics|re-?release|anniversary|remaster|restor|encore|\b4k\b|reissue", re.I)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    tmp.replace(path)


def clean_title(title):
    """'Spider-Man: (Brand New) Brand New Day (Re-release)' ->
    ('Spider-Man: Brand New Day', None, True)  = (title, year hint, reissue?)"""
    year = YEAR_RE.search(title)
    reissue = bool(REISSUE_RE.search(title))
    t = PREFIX_RE.sub("", title)
    t = " ".join(PAREN_ANY_RE.sub("", t).split()).strip(" -:")
    return t or title, int(year.group(1)) if year else None, reissue


class Enricher:
    def __init__(self, state: Path, omdb_key=None):
        self.state = state
        self.omdb_key = omdb_key
        self.manual = read_json(HERE / "imdb_ids.json", {})
        self.auto = read_json(state / "imdb_auto.json", {})
        self.ratings = read_json(state / "imdb_ratings.json", {})
        self.wikidata = read_json(state / "wikidata.json", {})
        self.omdb = read_json(state / "omdb.json", {})
        self.critics = Critics(read_json(state / "critics.json", {}))
        self.wd_last = 0.0
        self.wd_blocked_until = 0.0

    def save(self):
        write_json(self.state / "imdb_auto.json", self.auto)
        write_json(self.state / "imdb_ratings.json", self.ratings)
        write_json(self.state / "wikidata.json", self.wikidata)
        write_json(self.state / "omdb.json", self.omdb)
        write_json(self.state / "critics.json", self.critics.cache)

    # --- film -> IMDb id -------------------------------------------------

    def imdb_id(self, slug, title):
        """-> (tt or None, how) with how in manual / auto / auto-popular."""
        if slug in self.manual:
            return self.manual[slug].get("imdb"), "manual"
        hit = self.auto.get(slug)
        if hit:
            age = time.time() - hit.get("at", 0)
            if age < (MATCH_MAX_AGE if hit.get("imdb") else MATCH_MISS_MAX_AGE):
                return hit.get("imdb"), hit.get("how", "auto")
        tt, how = self._suggest(title)
        self.auto[slug] = {"title": title, "imdb": tt, "how": how, "at": int(time.time())}
        if tt:
            log.info("matched %r -> %s (%s, unreviewed)", title, tt, how)
        else:
            log.info("no IMDb match for %r", title)
        return tt, how

    def cached_id(self, slug):
        """Like imdb_id, but only from what's already known (no network)."""
        if slug in self.manual:
            return self.manual[slug].get("imdb"), "manual"
        hit = self.auto.get(slug) or {}
        return hit.get("imdb"), hit.get("how", "auto")

    def _suggest(self, title):
        clean, year, reissue = clean_title(title)
        keys = set(normalized_variants(clean))
        this_year = date.today().year
        popular = None
        for variant in title_variants(clean)[:3]:
            q = urllib.parse.quote(variant.lower()[:60])
            try:
                r = requests.get(f"https://v3.sg.media-imdb.com/suggestion/x/{q}.json",
                                 headers=UA, timeout=15)
                items = r.json().get("d", [])
            except (requests.RequestException, ValueError):
                continue
            for item in items:
                if item.get("qid") not in ("movie", "tvMovie", "video", "tvSpecial", "short"):
                    continue
                if normalize(item.get("l", "")) not in keys:
                    continue
                y = item.get("y")
                if year:
                    if y and abs(y - year) <= 1:
                        return item["id"], "auto"
                    continue
                popular = popular or item["id"]
                # A re-release ("80th Anniversary") of an old film may share its
                # title with something recent: then popularity wins (below).
                if not reissue and y and this_year - 2 <= y <= this_year + 1:
                    return item["id"], "auto"
            time.sleep(0.3)
        # A re-release with no year in its title ("Dune"): IMDb's most popular
        # exact-title match is almost always the one cinemas bring back.
        if popular and (reissue or not year):
            return popular, "auto-popular"
        return None, "auto"

    # --- IMDb ratings (official daily dataset) ---------------------------

    def refresh_ratings(self, wanted):
        path = self.state / "title.ratings.tsv.gz"
        stale = not path.exists() or time.time() - path.stat().st_mtime > RATINGS_MAX_AGE
        missing = any(tt not in self.ratings for tt in wanted)
        if stale:
            log.info("downloading IMDb ratings dataset")
            with requests.get(IMDB_RATINGS_URL, headers=UA, timeout=300, stream=True) as r:
                r.raise_for_status()
                tmp = path.with_suffix(".tmp")
                with open(tmp, "wb") as fh:
                    for chunk in r.iter_content(1 << 16):
                        fh.write(chunk)
                tmp.replace(path)
        if stale or missing:
            found = {}
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                for row in csv.reader(fh, delimiter="\t", quoting=csv.QUOTE_NONE):
                    if row[0] in wanted:
                        found[row[0]] = [float(row[1]), int(row[2])]
            self.ratings = found
            log.info("IMDb ratings: %d of %d titles rated", len(found), len(wanted))

    # --- Wikidata: page ids, director(s), year, countries ----------------

    def _wd(self, **params):
        """One Wikidata API call: at most one a second, and none while we're asked to back off."""
        now = time.time()
        if now < self.wd_blocked_until:
            raise requests.RequestException(f"backing off Wikidata until {time.ctime(self.wd_blocked_until)}")
        if now - self.wd_last < 1:
            time.sleep(1 - (now - self.wd_last))
        self.wd_last = time.time()
        r = requests.get(WIKIDATA_API, params={**params, "format": "json", "maxlag": 5}, headers=UA, timeout=30)
        if r.status_code == 429 or r.status_code >= 500:
            try:
                wait = int(r.headers.get("Retry-After", ""))
            except ValueError:
                wait = 600
            self.wd_blocked_until = time.time() + max(wait, 60)
        r.raise_for_status()
        return r.json()

    def refresh_wikidata(self, wanted):
        """IMDb ID -> Wikidata item (search on P345), then its claims.

        Uses the regular Wikidata API rather than the SPARQL endpoint, which
        often times out. Country QIDs are mapped to ISO 3166 codes (P297),
        director QIDs to English names; both cached.
        """
        now = time.time()
        todo = [tt for tt in wanted
                if self.wikidata.get(tt, {}).get("v") != WIKIDATA_VERSION
                or now - self.wikidata[tt].get("at", 0) > WIKIDATA_MAX_AGE]
        labels = self.wikidata.setdefault("_labels", {})   # QID -> name / ISO code
        for i in range(0, len(todo), 40):
            chunk = todo[i:i + 40]
            try:
                hits = self._wd(action="query", list="search", srlimit=50,
                                srsearch="haswbstatement:" + "|".join(f"P345={tt}" for tt in chunk))
                qids = [h["title"] for h in hits["query"]["search"]]
                ents = self._wd(action="wbgetentities", ids="|".join(qids), props="claims")["entities"] if qids else {}
            except (requests.RequestException, ValueError, KeyError) as e:
                log.warning("wikidata lookup failed: %s", e)
                return
            stamp = int(time.time())
            for tt in chunk:
                self.wikidata[tt] = {"at": stamp, "v": WIKIDATA_VERSION, "dirs": [], "countries": []}
            refs = {}   # tt -> (director qids, country qids)
            # (A country QID already in `labels` but missing from _countries was
            # cached before names were kept; drop it so it's looked up again.)
            names = self.wikidata.setdefault("_countries", {})
            for q in [q for q, v in labels.items() if re.fullmatch(r"[A-Z]{2}", v or "") and v not in names]:
                del labels[q]
            for ent in ents.values():
                claims = ent.get("claims", {})
                val = lambda prop: [c["mainsnak"].get("datavalue", {}).get("value")
                                    for c in claims.get(prop, []) if c.get("rank") != "deprecated"]
                for tt in (v for v in val("P345") if v in self.wikidata and v in chunk):
                    entry = self.wikidata[tt]
                    for key, prop in (("rt", "P1258"), ("mc", "P1712"), ("lb", "P6127")):
                        ids = [v for v in val(prop) if isinstance(v, str)]
                        if ids:
                            entry[key] = ids[0]
                    years = [int(v["time"][1:5]) for v in val("P577") if isinstance(v, dict) and v.get("time")]
                    if years:
                        entry["year"] = min(years)
                    refs[tt] = ([v["id"] for v in val("P57") if isinstance(v, dict)],
                                [v["id"] for v in val("P495") if isinstance(v, dict)])
            missing = sorted({q for d, c in refs.values() for q in d + c if q not in labels})
            failed = False
            for j in range(0, len(missing), 50):
                try:
                    more = self._wd(action="wbgetentities", ids="|".join(missing[j:j + 50]),
                                    props="labels|claims", languages="en|mul")["entities"]
                except (requests.RequestException, ValueError, KeyError) as e:
                    log.warning("wikidata labels failed: %s", e)
                    failed = True
                    break
                for q, ent in more.items():
                    iso = [c["mainsnak"].get("datavalue", {}).get("value")
                           for c in ent.get("claims", {}).get("P297", [])]
                    # People's names are often only under the language-neutral "mul" label.
                    lab = ent.get("labels", {})
                    name = (lab.get("en") or lab.get("mul") or {}).get("value")
                    if (iso and iso[0]) or name:
                        labels[q] = iso[0] if iso and iso[0] else name
                    if iso and iso[0] and name:
                        self.wikidata.setdefault("_countries", {})[iso[0]] = name
            for tt, (dirs, countries) in refs.items():
                entry = self.wikidata[tt]
                if failed:
                    entry["at"] = 0     # names / countries incomplete: retry next pass
                entry["dirs"] = [labels[q] for q in dirs if labels.get(q)]
                # Only real ISO codes: historical states (USSR, ...) have none.
                entry["countries"] = list(dict.fromkeys(
                    labels[q] for q in countries if labels.get(q) and re.fullmatch(r"[A-Z]{2}", labels[q])))
            if failed:
                return

    # --- OMDb: fallback RT + Metacritic scores ---------------------------

    def refresh_omdb(self, wanted):
        if not self.omdb_key:
            return
        for tt in wanted:
            cached = self.omdb.get(tt)
            age = time.time() - (cached or {}).get("at", 0)
            if cached and age < (OMDB_MAX_AGE if cached.get("found") else OMDB_MISS_MAX_AGE):
                continue
            try:
                d = requests.get("https://www.omdbapi.com/", params={"apikey": self.omdb_key, "i": tt},
                                 headers=UA, timeout=20).json()
            except (requests.RequestException, ValueError) as e:
                log.warning("omdb %s failed: %s", tt, e)
                continue
            if d.get("Error") in ("Request limit reached!", "Invalid API key!"):
                log.warning("omdb: %s", d["Error"])
                return
            entry = {"at": int(time.time()), "found": d.get("Response") == "True"}
            for r in d.get("Ratings") or []:
                if r.get("Source") == "Rotten Tomatoes":
                    entry["rt"] = r["Value"]
            if d.get("Metascore") not in (None, "", "N/A"):
                entry["mc"] = d["Metascore"]
            self.omdb[tt] = entry
            time.sleep(0.1)

    # --- RT / Metacritic from their own pages ----------------------------

    def refresh_critics(self, films):
        """films: {tt: title}"""
        specs = []
        for tt, title in films.items():
            wd = self.wikidata.get(tt, {})
            clean, year, _ = clean_title(title)
            specs.append({"tt": tt, "name": clean, "keys": set(normalized_variants(clean)),
                          "directors": [normalize(d) for d in wd.get("dirs", [])],
                          "year": wd.get("year") or year})
        self.critics.refresh(specs, {tt: {k: v for k, v in w.items() if k in ("rt", "mc")}
                                     for tt, w in self.wikidata.items() if tt.startswith("tt")})

    def ensure_country_names(self, codes):
        """Look up names for ISO codes used in notification rules but not seen in a film yet."""
        names = self.wikidata.setdefault("_countries", {})
        todo = sorted(c for c in codes if c not in names)[:40]
        if not todo:
            return
        try:
            hits = self._wd(action="query", list="search", srlimit=50,
                            srsearch="haswbstatement:" + "|".join(f"P297={c}" for c in todo))
            qids = [h["title"] for h in hits["query"]["search"]]
            ents = self._wd(action="wbgetentities", ids="|".join(qids), props="labels|claims",
                            languages="en|mul")["entities"] if qids else {}
        except (requests.RequestException, ValueError, KeyError) as e:
            log.warning("wikidata country names failed: %s", e)
            return
        for ent in ents.values():
            lab = ent.get("labels", {})
            name = (lab.get("en") or lab.get("mul") or {}).get("value")
            for c in ent.get("claims", {}).get("P297", []):
                iso = c["mainsnak"].get("datavalue", {}).get("value")
                if iso in todo and name:
                    names[iso] = name
        for c in todo:
            names.setdefault(c, c)   # unknown code: don't ask again
        write_json(self.state / "wikidata.json", self.wikidata)

    def country_name(self, iso):
        return self.wikidata.get("_countries", {}).get(iso, iso)

    def refresh(self, films):
        """films: {tt: title} for every matched film at every active cinema."""
        wanted = set(films)
        for step, fn in (("ratings", lambda: self.refresh_ratings(wanted)),
                         ("wikidata", lambda: self.refresh_wikidata(wanted)),
                         ("omdb", lambda: self.refresh_omdb(wanted)),
                         ("critics", lambda: self.refresh_critics(films))):
            try:
                fn()
            except Exception:  # one source failing shouldn't stop the others
                log.exception("enrichment step %s failed", step)
        self.save()

    # --- per-film block for data.json ------------------------------------

    def ratings_for(self, tt, title, how):
        if not tt:
            return None
        out = {"id": tt, "url": f"https://www.imdb.com/title/{tt}/"}
        if how != "manual":
            out["auto"] = how
        if tt in self.ratings:
            out["r"], out["v"] = self.ratings[tt]
        wd, om, cr = self.wikidata.get(tt, {}), self.omdb.get(tt, {}), self.critics.get(tt)
        if wd.get("year"):
            out["year"] = wd["year"]
        if wd.get("dirs"):
            out["dir"] = ", ".join(wd["dirs"])
        if wd.get("countries"):
            out["countries"] = wd["countries"]
        q = urllib.parse.quote(clean_title(title)[0])
        # Prefer the score read from the site's own page (current); OMDb lags.
        rt, mc = cr.get("rt") or {}, cr.get("mc") or {}
        rt_slug, mc_slug = rt.get("slug") or wd.get("rt"), mc.get("slug") or wd.get("mc")
        rt_score = f"{rt['s']}%" if rt.get("s") is not None else (None if rt.get("at") else om.get("rt"))
        mc_score = str(mc["s"]) if mc.get("s") is not None else (None if mc.get("at") else om.get("mc"))
        out["rt"] = {"s": rt_score,
                     "url": f"https://www.rottentomatoes.com/{rt_slug}" if rt_slug
                     else f"https://www.rottentomatoes.com/search?search={q}"}
        if rt.get("s") is not None:
            out["rt"]["cert"] = rt.get("cert", False)
        out["mc"] = {"s": mc_score,
                     "url": f"https://www.metacritic.com/{mc_slug}/" if mc_slug
                     else f"https://www.metacritic.com/search/{q}/?category=2"}
        out["lb"] = (f"https://letterboxd.com/film/{wd['lb']}/" if wd.get("lb")
                     else f"https://letterboxd.com/imdb/{tt}/")
        return out
