"""Decides what to fetch from Omniplex and when, and assembles each cinema's JSON.

One worker thread calls Planner.tick() every TICK_SECONDS. Each tick does a
bounded amount of work, most urgent first:

  1. The cinema list, once a day.
  2. Each active cinema's full schedule every SCHEDULE_TTL: today's page,
     whose date picker lists every date with showings, then one page per
     remaining date (~30-40 pages for a big cinema).
  3. Seat maps, one page per showing, refreshed more often as the showing
     gets closer (see seat_ttl) and only for the next SEAT_DAYS days. At
     most SEAT_BATCH per tick.
  4. Posters, once per film, served from our own /img/ afterwards.
  5. IMDb / RT / Metacritic enrichment (enrich.py), at most every
     ENRICH_EVERY; it never touches Omniplex.

Active cinemas are the ones in CINEMAS, those with email subscribers, plus
(if ON_DEMAND) any cinema someone opened in the page within IDLE_DAYS, up to
MAX_CINEMAS in total.

Every result is saved in the state directory, so a restart serves at once
and re-fetches only what's due. A failed fetch keeps the previous data.
"""

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import omniplex
from enrich import Enricher, read_json, write_json

log = logging.getLogger("omniplex.planner")


def env_int(name, default):
    return int(os.environ.get(name, default))


CINEMAS = [c.strip() for c in os.environ.get("CINEMAS", "OMP_MAHO").split(",") if c.strip()]
ON_DEMAND = os.environ.get("ON_DEMAND", "1").lower() not in ("0", "false", "no", "")
MAX_CINEMAS = env_int("MAX_CINEMAS", 6)
IDLE_DAYS = env_int("IDLE_DAYS", 14)
SCHEDULE_TTL = env_int("SCHEDULE_TTL", 3 * 3600)
SEAT_DAYS = env_int("SEAT_DAYS", 7)
SEAT_BATCH = env_int("SEAT_BATCH", 10)
SEAT_TTL_SCALE = float(os.environ.get("SEAT_TTL_SCALE", "1"))
ENRICH_EVERY = env_int("ENRICH_EVERY", 1800)
CINEMA_LIST_TTL = 24 * 3600
RETRY_AFTER = 10 * 60


def seat_ttl(minutes_to_start):
    """How stale a showing's seat count may get, by how soon it starts.

    Roughly 100-150 seat pages an hour for a 15-screen cinema, i.e. about
    two a minute: less than one person clicking through showtimes.
    """
    if minutes_to_start <= 3 * 60:
        ttl = 15 * 60
    elif minutes_to_start <= 24 * 60:
        ttl = 45 * 60
    elif minutes_to_start <= 72 * 60:
        ttl = 3 * 3600
    else:
        ttl = 8 * 3600
    return ttl * SEAT_TTL_SCALE


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def schedule_horizon(shows, tz):
    """Last date of the fully published schedule.

    Omniplex publishes the full programme about a week ahead (to the next
    Thursday or so); beyond that only a few big releases and events are on
    sale. The horizon is the last date showing at least half as many films
    as the busiest day. A film whose last showing is before it is leaving;
    one showing up to it may simply not be scheduled further yet.
    """
    per_day = {}
    for show in shows:
        day = datetime.fromisoformat(show["s"]).astimezone(tz).date().isoformat()
        per_day.setdefault(day, set()).add(show["f"])
    if not per_day:
        return None
    busiest = max(len(f) for f in per_day.values())
    return max(d for d, f in per_day.items() if len(f) >= busiest / 2)


class Planner:
    def __init__(self, state: Path, omdb_key=None):
        self.state = state
        (state / "img").mkdir(parents=True, exist_ok=True)
        (state / "cinemas").mkdir(parents=True, exist_ok=True)
        self.fetcher = omniplex.Fetcher()
        self.enricher = Enricher(state, omdb_key)
        self.lock = threading.Lock()
        self.cinemas = read_json(state / "cinemas.json", {"at": 0, "list": []})
        self.requested = read_json(state / "requested.json", {})   # code -> last time opened
        self.sched = {}       # code -> {"at", "fail_at", "dates", "films", "shows"}
        self.seats = {}       # code -> {perf id: {"cap", "taken", "at"}}
        self.posters = read_json(state / "posters.json", {})       # omniplex url -> local file
        self.enriched_at = 0
        self.out = {}         # code -> bytes of the cinema's JSON (what the app serves)
        self.dirty = set()
        self.last_error = None
        self.pinned = lambda: set()   # cinemas with email subscribers (set by notify.Notifier)
        for code in self.active():
            self._load(code)

    # --- persistence -----------------------------------------------------

    def _dir(self, code):
        d = self.state / "cinemas" / code
        d.mkdir(exist_ok=True)
        return d

    def _load(self, code):
        if code in self.sched:
            return
        d = self._dir(code)
        self.sched[code] = read_json(d / "schedule.json", {"at": 0, "films": {}, "shows": [], "dates": []})
        self.seats[code] = read_json(d / "seats.json", {})
        cached = d / "data.json"
        if cached.exists():
            self.out[code] = cached.read_bytes()
        elif self.sched[code]["at"]:
            self._publish(code)
        self.dirty.add(code)

    # --- which cinemas ---------------------------------------------------

    def cinema(self, code):
        return next((c for c in self.cinemas["list"] if c["code"] == code), None)

    def active(self):
        now = time.time()
        codes = list(CINEMAS) + sorted(c for c in self.pinned() if c not in CINEMAS)
        if ON_DEMAND:
            recent = sorted((t, c) for c, t in self.requested.items()
                            if now - t < IDLE_DAYS * 86400 and c not in codes)
            for _, c in reversed(recent):
                if len(codes) >= max(MAX_CINEMAS, len(CINEMAS)):
                    break
                codes.append(c)
        return codes

    def request(self, code):
        """The page asked for a cinema. -> 'ready' | 'warming' | 'unknown' | 'disabled' | 'full'."""
        if self.cinemas["list"] and not self.cinema(code):
            return "unknown"
        with self.lock:
            if code not in CINEMAS:
                if not ON_DEMAND:
                    return "disabled"
                if code not in self.active() and len(self.active()) >= max(MAX_CINEMAS, len(CINEMAS)):
                    return "full"
                if time.time() - self.requested.get(code, 0) > 3600:
                    self.requested[code] = time.time()
                    write_json(self.state / "requested.json", self.requested)
        return "ready" if code in self.out else "warming"

    # --- the work loop ---------------------------------------------------

    def tick(self):
        try:
            self._tick()
            self.last_error = None
        except omniplex.Blocked as e:
            self.last_error = str(e)
            log.warning("omniplex: %s", e)
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            log.exception("tick failed")
        for code in list(self.dirty):
            try:
                self._publish(code)
            except Exception:
                log.exception("publishing %s failed", code)
            self.dirty.discard(code)

    def _tick(self):
        now = time.time()
        if now - self.cinemas["at"] > CINEMA_LIST_TTL or not self.cinemas["list"]:
            try:
                self.cinemas = {"at": int(now), "list": omniplex.fetch_cinemas(self.fetcher)}
                write_json(self.state / "cinemas.json", self.cinemas)
            except ValueError as e:
                log.error("%s", e)
        active = [c for c in self.active() if self.cinema(c)]
        for code in active:
            self._load(code)
        # Schedules first: everything else hangs off them.
        for code in active:
            s = self.sched[code]
            if now - s["at"] > SCHEDULE_TTL and now - s.get("fail_at", 0) > RETRY_AFTER:
                self._refresh_schedule(code)
        self._refresh_seats(active)
        self._fetch_posters(active)
        if time.time() - self.enriched_at > ENRICH_EVERY:
            self._enrich(active)

    def _refresh_schedule(self, code):
        cinema = self.cinema(code)
        log.info("%s: refreshing schedule", cinema["name"])
        try:
            dates, today, films, shows = omniplex.fetch_day(self.fetcher, cinema)
            for day in dates:
                if day <= today:
                    continue
                _, _, f, s = omniplex.fetch_day(self.fetcher, cinema, day)
                films.update(f)
                shows += s
        except Exception:
            self.sched[code]["fail_at"] = time.time()
            raise
        uniq = {s["id"]: s for s in shows}
        sched = {"at": int(time.time()), "dates": [d.isoformat() for d in dates], "films": films,
                 "shows": sorted(uniq.values(), key=lambda s: s["start"])}
        self.sched[code] = sched
        write_json(self._dir(code) / "schedule.json", sched)
        # New films get matched on the next enrichment pass, which we bring forward.
        known = {slug for slug in self.enricher.auto} | set(self.enricher.manual)
        if any(f["slug"] not in known for f in films.values()):
            self.enriched_at = 0
        log.info("%s: %d films, %d showings over %d days", cinema["name"], len(films), len(uniq), len(dates))
        self._publish(code)   # now, rather than after this tick's seat maps and enrichment
        self.dirty.add(code)

    def _refresh_seats(self, active):
        now = time.time()
        due = []
        for code in active:
            seats = self.seats[code]
            for show in self.sched[code]["shows"]:
                start = datetime.fromisoformat(show["start"]).timestamp()
                mins = (start - now) / 60
                if mins < -5 or mins > SEAT_DAYS * 1440:
                    continue
                age = now - (seats.get(show["id"]) or {}).get("at", 0)
                overdue = age - seat_ttl(mins)
                if overdue > 0:
                    due.append((-overdue, code, show))
        due.sort(key=lambda d: d[0])
        touched = set()
        try:
            for _, code, show in due[:SEAT_BATCH]:
                info = omniplex.fetch_seats(self.fetcher, show)
                self.seats[code][show["id"]] = ({"cap": info["cap"], "taken": info["taken"], "at": int(time.time())}
                                                if info else {"at": int(time.time()), "none": True})
                touched.add(code)
        finally:
            for code in touched:
                live = {s["id"] for s in self.sched[code]["shows"]}
                self.seats[code] = {k: v for k, v in self.seats[code].items() if k in live}
                write_json(self._dir(code) / "seats.json", self.seats[code])
                self.dirty.add(code)

    def _fetch_posters(self, active, budget=15):
        for code in active:
            for film in self.sched[code]["films"].values():
                url = film.get("poster")
                if not url or url in self.posters:
                    continue
                if budget <= 0:
                    return
                budget -= 1
                resp, _ = self.fetcher.get(url)
                if not resp.headers.get("content-type", "").startswith("image/"):
                    self.posters[url] = None   # placeholder page, not a poster; don't retry
                    continue
                ext = os.path.splitext(url.split("?")[0])[1].lower()[:5] or ".img"
                name = hashlib.sha1(url.encode()).hexdigest()[:16] + ext
                (self.state / "img" / name).write_bytes(resp.content)
                self.posters[url] = name
                write_json(self.state / "posters.json", self.posters)
                self.dirty.add(code)

    def _enrich(self, active):
        self.enriched_at = time.time()
        wanted = {}
        for code in active:
            for film in self.sched[code]["films"].values():
                tt, _ = self.enricher.imdb_id(film["slug"], film["title"])
                if tt:
                    wanted[tt] = film["title"]
        self.enricher.refresh(wanted)
        self.dirty.update(active)

    # --- output ----------------------------------------------------------

    def _publish(self, code):
        cinema = self.cinema(code)
        s = self.sched.get(code)
        if not cinema or not s or not s["at"]:
            return
        now = time.time()
        seats = self.seats.get(code, {})
        shows, per_film = [], {}
        for show in s["shows"]:
            if datetime.fromisoformat(show["end"]).timestamp() < now:
                continue
            seat = seats.get(show["id"])
            out = {"id": show["id"], "f": show["film"], "s": show["start"], "e": show["end"],
                   "screen": show["screen"], "price": show["price"], "tags": show["tags"], "book": show["book"]}
            if seat and not seat.get("none"):
                out["seats"] = {"cap": seat["cap"], "taken": seat["taken"], "at": iso(seat["at"])}
            shows.append(out)
            per_film.setdefault(show["film"], []).append(show["start"])
        tz = ZoneInfo(cinema["tz"])
        horizon = schedule_horizon(shows, tz)
        films = []
        for fcode, film in s["films"].items():
            starts = per_film.get(fcode)
            if not starts:
                continue
            tt, how = self.enricher.cached_id(film["slug"])
            days = sorted({datetime.fromisoformat(x).astimezone(tz).date().isoformat() for x in starts})
            poster = self.posters.get(film.get("poster"))
            films.append({
                **{k: film[k] for k in ("code", "slug", "title", "url", "cert", "genres", "runtime", "synopsis", "trailer")},
                # Never hotlink Omniplex: the page shows a placeholder until we have a copy.
                "poster": f"img/{poster}" if poster else None,
                "imdb": self.enricher.ratings_for(tt, film["title"], how),
                "next": starts[0], "last": starts[-1], "left": len(starts), "days": len(days),
                # Shown up to the end of the published schedule: it may well carry on.
                "open": bool(horizon) and days[-1] >= horizon,
            })
        data = {
            "cinema": {k: cinema[k] for k in ("code", "name", "region", "currency", "tz", "base")},
            "generated": iso(now),
            "schedule_at": iso(s["at"]),
            "horizon": horizon,
            "films": films,
            "shows": shows,
        }
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        self.out[code] = body
        tmp = self._dir(code) / "data.json.tmp"
        tmp.write_bytes(body)
        tmp.replace(self._dir(code) / "data.json")

    def status(self):
        return {
            "active": [{"code": c, "name": (self.cinema(c) or {}).get("name"),
                        "schedule_at": iso(self.sched.get(c, {}).get("at")),
                        "shows": len(self.sched.get(c, {}).get("shows", [])),
                        "seat_maps": len(self.seats.get(c, {}))} for c in self.active()],
            "omniplex_requests": self.fetcher.count,
            "last_error": self.last_error,
        }
