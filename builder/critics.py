"""Rotten Tomatoes and Metacritic scores, read from the films' own pages.

OMDb's copy of these scores lags well behind (it often has no Tomatometer
at all for new releases, and stale Metascores), which matters for a
cinema whose programme is mostly new releases. Both sites publish the current score in the
page's schema.org JSON-LD (the structured data meant for search engines),
so we read it from there:

  * The page is located from Wikidata's RT / Metacritic ID when it has one.
    Otherwise Rotten Tomatoes' search, or Metacritic's predictable URLs
    (movie/<title>, movie/<title>-<year>), supply candidates.
  * A discovered page is only accepted if its JSON-LD director matches the
    film's director (from Wikidata, same fuzzy rule as titles.name_match), so a
    same-titled film can't sneak in.
  * Each film's score is re-read at most every SCORE_MAX_AGE; each build
    spends at most BUDGET_SECONDS on these sites, with a pause between
    requests, so the load on them stays at a few dozen page views an hour.
"""

import json
import logging
import os
import re
import time
import urllib.parse

import requests

from titles import name_match, normalize, normalized_variants, title_variants

log = logging.getLogger("omniplex.critics")

RT = "https://www.rottentomatoes.com"
MC = "https://www.metacritic.com"
UA = {"User-Agent": os.environ.get("USER_AGENT", "omniplexplanner/0.1 (personal cinema planner)")}
SCORE_MAX_AGE = 6 * 3600     # re-read a known page this often
MISS_MAX_AGE = 24 * 3600     # retry discovery for films with no page found
BUDGET_SECONDS = 120         # per build; unfinished work carries over
DELAY = 0.5                  # between requests to the same site

LD_RE = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
RT_ROW_RE = re.compile(r"<search-page-media-row([^>]*)>(.*?)</search-page-media-row>", re.S)
RT_CERT_RE = re.compile(r'"criticsScore"\s*:\s*\{[^{}]*?"certified"\s*:\s*(true|false)')


def jsonld_movie(text):
    for m in LD_RE.finditer(text):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        for item in d if isinstance(d, list) else [d]:
            if isinstance(item, dict) and item.get("@type") == "Movie":
                return item
    return None


def ld_directors(ld):
    ds = ld.get("director") or []
    ds = ds if isinstance(ds, list) else [ds]
    return [normalize(d.get("name", "")) for d in ds if isinstance(d, dict)]


def ld_year(ld):
    m = re.match(r"(\d{4})", str(ld.get("datePublished") or ld.get("dateCreated") or ""))
    return int(m.group(1)) if m else None


def mc_slug(title):
    s = title.lower().replace("&", "and")
    s = re.sub(r"['’]", "", s)
    return re.sub(r"[^a-z0-9]+", "-", normalize(s)).strip("-")


class Critics:
    def __init__(self, cache):
        self.cache = cache        # {tt: {"rt": {...}, "mc": {...}}}, persisted by the caller
        self.deadline = 0
        self.last = 0.0

    # --- plumbing --------------------------------------------------------

    def _get(self, url):
        """GET with politeness delay; None on 404 / errors / budget exhausted."""
        if time.time() > self.deadline:
            raise TimeoutError
        wait = self.last + DELAY - time.time()
        if wait > 0:
            time.sleep(wait)
        self.last = time.time()
        try:
            r = requests.get(url, headers=UA, timeout=20)
        except requests.RequestException as e:
            log.warning("fetch %s failed: %s", url, e)
            return None
        if r.status_code != 200:
            if r.status_code not in (404, 410):
                log.warning("fetch %s: HTTP %s", url, r.status_code)
            return None
        return r.text

    @staticmethod
    def _verify(ld, film):
        """Is this RT/MC page our film? Director first, else title + year."""
        if not ld:
            return False
        dirs = ld_directors(ld)
        if film["directors"] and dirs:
            return any(name_match(w, h) for w in film["directors"] for h in dirs)
        title_ok = normalize(re.sub(r"\s*\(\d{4}\)\s*$", "", ld.get("name", ""))) in film["keys"]
        year = ld_year(ld)
        return title_ok and bool(film["year"]) and bool(year) and abs(year - film["year"]) <= 1

    # --- discovery -------------------------------------------------------

    def _discover_rt(self, film):
        seen = set()
        for variant in title_variants(film["name"])[:3]:
            text = self._get(f"{RT}/search?search={urllib.parse.quote(variant)}")
            if not text:
                continue
            for _attrs, body in RT_ROW_RE.findall(text):
                href = re.search(r'href="https://www\.rottentomatoes\.com/(m/[^"/?#]+)"', body)
                title = re.search(r'slot="title"[^>]*>\s*([^<]+)', body)
                if not href or not title or href.group(1) in seen:
                    continue
                if normalize(title.group(1)) not in film["keys"]:
                    continue
                seen.add(href.group(1))
                page = self._get(f"{RT}/{href.group(1)}")
                if page and self._verify(jsonld_movie(page), film):
                    return href.group(1), page
        return None, None

    def _discover_mc(self, film):
        slugs = []
        for variant in title_variants(film["name"])[:3]:
            base = mc_slug(variant)
            if not base:
                continue
            for s in [base] + ([f"{base}-{film['year']}", f"{base}-{film['year'] + 1}"] if film["year"] else []):
                if s not in slugs:
                    slugs.append(s)
        for s in slugs[:6]:
            page = self._get(f"{MC}/movie/{s}/")
            if page and self._verify(jsonld_movie(page), film):
                return f"movie/{s}", page
        return None, None

    # --- scores ----------------------------------------------------------

    @staticmethod
    def _parse(site, slug, page):
        ld = jsonld_movie(page) or {}
        agg = ld.get("aggregateRating") or {}
        entry = {"slug": slug, "at": int(time.time())}
        try:
            value = int(round(float(agg.get("ratingValue"))))
            entry["s"] = value
            entry["n"] = int(agg.get("reviewCount") or agg.get("ratingCount") or 0)
        except (TypeError, ValueError):
            pass  # page exists, no score yet (too few reviews)
        if site == "rt":
            m = RT_CERT_RE.search(page)
            entry["cert"] = bool(m and m.group(1) == "true")
        return entry

    def refresh(self, films, wikidata):
        """films: [{tt, name, keys, directors, year}]; wikidata: {tt: {"rt": slug, "mc": slug}}."""
        self.deadline = time.time() + BUDGET_SECONDS
        now = time.time()
        done = 0
        # Stalest first, so a tight budget still rotates through everything.
        order = sorted(films, key=lambda f: min((self.cache.get(f["tt"], {}).get(s) or {}).get("at", 0)
                                                for s in ("rt", "mc")))
        try:
            for film in order:
                entry = self.cache.setdefault(film["tt"], {})
                for site, discover, base in (("rt", self._discover_rt, RT), ("mc", self._discover_mc, MC)):
                    cur = entry.get(site) or {}
                    known = (wikidata.get(film["tt"]) or {}).get(site) or cur.get("slug")
                    if not known:
                        if cur.get("miss_at") and now - cur["miss_at"] < MISS_MAX_AGE:
                            continue
                        slug, page = discover(film)
                        if not slug:
                            entry[site] = {"miss_at": int(now)}
                            continue
                        entry[site] = self._parse(site, slug, page)
                        log.info("%s page for %s: %s", site.upper(), film["name"], slug)
                        done += 1
                        continue
                    if cur.get("slug") == known and now - cur.get("at", 0) < SCORE_MAX_AGE:
                        continue
                    page = self._get(f"{base}/{known}" + ("/" if site == "mc" else ""))
                    if page:
                        entry[site] = self._parse(site, known, page)
                        done += 1
        except TimeoutError:
            log.info("critics: time budget used after %d pages; continuing next refresh", done)
        return done

    def get(self, tt):
        return self.cache.get(tt) or {}
