"""Read Omniplex's public website: cinema list, daily schedules, seat maps.

Omniplex has no public API; its pages are rendered server-side and the
cinema is chosen by a `sitecode` cookie. Three page types carry everything
the planner needs, and none of them need a session:

  * Home page: the list of cinemas (site code, name, region).
  * /cinema/showtimes?action=processFilters&filterDate=YYYY-MM-DD with
    `Cookie: sitecode=OMP_XXXX`: every film and showing at that cinema on
    that day (poster, certificate, genres, runtime, synopsis, trailer; per
    showing: start/end, screen, price, hall type, accessibility tags and the
    booking link). Its date picker also lists every date that has showings.
  * /booking/seats/<cinema>/<perf id>: the seat map for one showing as a
    JavaScript array, one entry per seat with its status.

Republic of Ireland cinemas live on omniplex.ie; Northern Ireland, England
and Scotland on omniplexcinemas.co.uk (same software).

Every request goes through Fetcher, which spaces requests to each host and
backs off when the site pushes back, so the load stays similar to one
person browsing.
"""

import ast
import html
import logging
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("omniplex.site")

IE = "https://www.omniplex.ie"
UK = "https://www.omniplexcinemas.co.uk"
UA = os.environ.get("USER_AGENT", "omniplexplanner/0.1 (personal cinema planner)")
REQUEST_DELAY = float(os.environ.get("REQUEST_DELAY", "2"))   # seconds between requests to one host
BACKOFF_SECONDS = 15 * 60                                       # after a 429 / 5xx / block

REGIONS = {
    "Rep. of Ireland": {"base": IE, "tz": "Europe/Dublin", "currency": "EUR"},
    "Northern Ireland": {"base": UK, "tz": "Europe/London", "currency": "GBP"},
    "England": {"base": UK, "tz": "Europe/London", "currency": "GBP"},
    "Scotland": {"base": UK, "tz": "Europe/London", "currency": "GBP"},
}


class Blocked(Exception):
    """The site refused us (rate limited, error page, Cloudflare): stop for a while."""


class Fetcher:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = UA
        self.lock = threading.Lock()
        self.last = {}            # host -> time of last request
        self.blocked_until = 0.0
        self.count = 0            # requests made since start (for /healthz)

    def get(self, url, *, sitecode=None, params=None):
        if time.time() < self.blocked_until:
            raise Blocked(f"backing off until {time.ctime(self.blocked_until)}")
        host = url.split("/")[2]
        with self.lock:
            wait = self.last.get(host, 0) + REQUEST_DELAY - time.time()
            if wait > 0:
                time.sleep(wait)
            self.last[host] = time.time()
            self.count += 1
        cookies = {"sitecode": sitecode} if sitecode else None
        try:
            r = self.session.get(url, params=params, cookies=cookies, timeout=30)
        except requests.RequestException as e:
            raise Blocked(f"{url}: {e}") from e
        if r.status_code in (403, 429) or r.status_code >= 500:
            self.blocked_until = time.time() + BACKOFF_SECONDS
            raise Blocked(f"{url}: HTTP {r.status_code}, pausing {BACKOFF_SECONDS // 60} min")
        r.raise_for_status()
        return r, decode(r.content)


def decode(raw):
    """Pages declare both UTF-8 and ISO-8859-1 and mix them; prefer UTF-8."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def text(fragment):
    s = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment or "")).split())
    # Omniplex's CMS turns curly apostrophes into '?': "don?t", "Rieu?s".
    return re.sub(r"(?<=[A-Za-z])\?(?=[a-z])", "\u2019", s)


# --------------------------------------------------------------------------
# cinemas

REGION_RE = re.compile(r'<div class="region-group[^"]*">.*?<p class="[^"]*">([^<]+)</p>(.*?)(?=<div class="region-group|</form>)', re.S)
SITE_RE = re.compile(r'<p class="[^"]*">([^<]+)</p></div><div><input type="checkbox" value="(OMP_[A-Z0-9]+)" name="cinema_item"')


def fetch_cinemas(fetcher):
    """[{code, name, region, base, tz, currency}] from the site-picker on the home page."""
    _, page = fetcher.get(IE + "/cinema/site")
    out = []
    for region, body in REGION_RE.findall(page):
        region = html.unescape(region).strip()
        info = REGIONS.get(region, REGIONS["Rep. of Ireland"])
        for name, code in SITE_RE.findall(body):
            out.append({"code": code, "name": html.unescape(name).strip(), "region": region, **info})
    if not out:
        raise ValueError("no cinemas found on the site picker; has the page layout changed?")
    return out


# --------------------------------------------------------------------------
# daily schedule

FILM_SPLIT = 'bg-ompYellow-light/5 shadow-lg'
SHOW_RE = re.compile(r'<a aria-label="([^"]*)" href="([^"]*/booking/seats/([a-z0-9-]+)/(\d+))"[^>]*>(.*?)</a>', re.S)
DATES_RE = re.compile(r"allowedDatesTimestamps\s*=\s*\[([^\]]*)\]")
RUNTIME_RE = re.compile(r"<p>\s*(?:(\d+)hrs?)?\s*(?:(\d+)min)?\s*</p>")


def schedule_dates(page, tz):
    """Every date with showings, from the date picker (midnight timestamps, ms)."""
    m = DATES_RE.search(page)
    if not m:
        return []
    days = set()
    for ts in re.findall(r"\d+", m.group(1)):
        # Timestamps are local midnight sent as UTC; noon avoids any DST edge.
        days.add(datetime.fromtimestamp(int(ts) / 1000 + 12 * 3600, ZoneInfo(tz)).date())
    return sorted(days)


def _hhmm(day, hhmm, tz, after=None):
    h, m = map(int, hhmm.split(":"))
    dt = datetime(day.year, day.month, day.day, h, m, tzinfo=ZoneInfo(tz))
    # Listings run past midnight: 00:30 on the 12th's page means the 13th.
    if after is None and h < 5:
        dt += timedelta(days=1)
    if after is not None and dt <= after:
        dt += timedelta(days=1)
    return dt


def parse_day(page, day, tz, base):
    """-> (films {code: {...}}, shows [{...}]) for one day's showtimes page."""
    films, shows = {}, []
    for block in page.split(FILM_SPLIT)[1:]:
        link = re.search(r'<a href="/cinema/movie/([^"]+)">\s*([^<]+?)\s*</a>', block)
        code = re.search(r'data-eventCode="([^"]+)"', block)
        if not link or not code:
            continue
        code = code.group(1)
        poster = re.search(r'<img\s+src="([^"]+)"\s+alt="[^"]*poster"', block)
        cert = re.search(r'/images/ratings/[A-Z]+_([^".]+)\.png', block)
        genres = re.search(r'/images/ratings/[^"]+"[^>]*/>\s*<p[^>]*>([^<]*)</p>', block)
        rt = RUNTIME_RE.search(block)
        synopsis = re.search(r'<span class="synopsis-short">(.*?)</span>', block, re.S)
        trailer = re.search(r"playYoutubeVideo\('([^']+)'\)", block)
        film = {
            "code": code,
            "slug": link.group(1),
            "title": text(link.group(2)),
            "url": f"{base}/cinema/movie/{link.group(1)}",
            "poster": f"{base}{poster.group(1)}".replace(" ", "%20") if poster else None,
            "cert": cert.group(1) if cert else None,
            "genres": [g.strip() for g in text(genres.group(1)).split(",") if g.strip()] if genres else [],
            "runtime": (int(rt.group(1) or 0) * 60 + int(rt.group(2) or 0)) if rt and (rt.group(1) or rt.group(2)) else None,
            "synopsis": text(synopsis.group(1)) if synopsis else "",
            "trailer": f"https://www.youtube.com/watch?v={trailer.group(1)}" if trailer else None,
        }
        films[code] = film
        for label, href, cinema_slug, perf, box in SHOW_RE.findall(block):
            times = re.search(r"starts at (\d\d:\d\d) and ends at (\d\d:\d\d)", box)
            screen = re.search(r'bottomSection.*?<p class="smallText">\s*([^<]+?)\s*</p>', box, re.S)
            price = re.search(r'aria-label="Cost starting from ([^"]+)"', box)
            mid = re.search(r'class="midSection[^"]*">(.*?)<div class="bottomSection', box, re.S)
            tags = [t for t in [text(mid.group(1))] if t] if mid else []
            tags += [m.replace("-", " ") for m in re.findall(r'svgs_([a-z0-9-]+)\.svg"[^>]*alt="Hall Type Icon"', box)]
            screen_name = text(screen.group(1)) if screen else ""
            tags = [t for t in tags if t.lower() not in screen_name.lower()]   # "maxx" in "MAXX 2"
            if not times:
                continue
            start = _hhmm(day, times.group(1), tz)
            end = _hhmm(start.date(), times.group(2), tz, after=start)
            shows.append({
                "id": perf,
                "film": code,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "screen": screen_name or None,
                "price": html.unescape(price.group(1)) if price else None,
                "tags": sorted(set(tags)),
                "book": href,
                "site": cinema_slug,
            })
    return films, shows



def fetch_day(fetcher, cinema, day=None):
    """One day's schedule (today's page if day is None). Returns (dates, films, shows)."""
    params = {"action": "processFilters", "filterDate": day.isoformat()} if day else None
    _, page = fetcher.get(cinema["base"] + "/cinema/showtimes", sitecode=cinema["code"], params=params)
    tz = cinema["tz"]
    if day is None:
        m = re.search(r'var defaultDate = "(\d{4}-\d\d-\d\d)"', page)
        day = date.fromisoformat(m.group(1)) if m else datetime.now(ZoneInfo(tz)).date()
    films, shows = parse_day(page, day, tz, cinema["base"])
    return schedule_dates(page, tz), day, films, shows


# --------------------------------------------------------------------------
# seat maps

COLUMN_RE = re.compile(r"var columnData\s*=\s*(\[.*?\]);\s*$", re.M)
SCREEN_RE = re.compile(r"var screen\s*=\s*'([^']*)'")


def parse_seats(page):
    """{cap, taken} from a seat-plan page, or None if it has no plan.

    Each seat is [index, label, status, id, seat type, ..., broken flag].
    Status 'O' is free, 'X' is taken or blocked, 'M' is in our own basket;
    seat type 20 and broken seats are never sellable, so they don't count
    towards capacity. Empty cells ('') are aisles.
    """
    m = COLUMN_RE.search(page)
    if not m:
        return None
    rows = ast.literal_eval(m.group(1))
    cap = taken = 0
    for row in rows:
        for seat in row:
            if len(seat) < 5 or seat[2] not in ("O", "X", "M"):
                continue
            broken = len(seat) > 9 and seat[9] and int(seat[9]) > 0
            if broken or str(seat[4]) == "20":
                continue
            cap += 1
            if seat[2] == "X":
                taken += 1
    screen = SCREEN_RE.search(page)
    return {"cap": cap, "taken": taken, "screen": screen.group(1) if screen else None}


def fetch_seats(fetcher, show):
    _, page = fetcher.get(show["book"])
    return parse_seats(page)
