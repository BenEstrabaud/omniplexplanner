"""Email notifications: good films and watchlist films arriving at a cinema.

People subscribe from the page (double opt-in: nothing is sent until they
click the link in the confirmation email). A subscription has:

  * cinemas: site codes to watch;
  * rules: a film is worth an email if it matches any rule. A rule has any
    of: imdb_min (with at least min_votes votes, so pre-release hype doesn't
    count) and/or mc_min (either is enough), genres (any of, from Omniplex's
    listing), not_genres (none of) and countries (any of, ISO codes of the
    countries of origin from Wikidata, so co-productions count). E.g.
    "IMDb >= 7.5, not Horror" + "anything from IE" + "Horror, IMDb >= 6.5";
  * leaving_days: also remind them when a matching film's last showing is
    this many days away (0 = off). Only for films that are really leaving,
    i.e. whose last showing is before the end of the published schedule;
  * watchlist: IMDb IDs, taken from the CSV that IMDb's watchlist "Export"
    produces (or any pasted text with IMDb links). IMDb doesn't let
    programs read watchlists, so people re-upload it when they like;
  * seen: films marked "Seen" on the page (IMDb ID, else Omniplex slug, the
    same key the page uses). A browser that holds the manage token keeps it
    in sync; seen films get no more emails, new or "last chance".

Every NOTIFY_EVERY seconds the worker checks each cinema's published data
(no extra requests to Omniplex) and sends each subscriber one email listing
the films that newly match, plus "last chance" reminders for matching films
about to leave. Each film is announced once and reminded once per subscriber.

Every email carries a manage link and a one-click unsubscribe (RFC 8058).
The links hold a random token, which is also the only credential.

Sending: SMTP_HOST etc. (see .env.example). For development, MAIL_OUTBOX=dir
writes .eml files instead.
"""

import html
import json
import logging
import os
import re
import secrets
import smtplib
import ssl
import threading
import time
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from pathlib import Path
from zoneinfo import ZoneInfo

from enrich import read_json, write_json

log = logging.getLogger("omniplex.notify")

SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_TLS = os.environ.get("SMTP_TLS", "starttls").lower()      # starttls | ssl | none
MAIL_FROM = os.environ.get("MAIL_FROM", SMTP_USER)
# Accepts "me@example.com" or "Name <me@example.com>".
FROM_NAME, FROM_ADDR = parseaddr(MAIL_FROM)
MAIL_OUTBOX = os.environ.get("MAIL_OUTBOX", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://127.0.0.1:8084").rstrip("/")
NOTIFY_EVERY = int(os.environ.get("NOTIFY_EVERY", "1800"))
# Who may subscribe: comma-separated addresses and/or @domains; empty = anyone.
NOTIFY_ALLOW = [a.strip().lower() for a in os.environ.get("NOTIFY_ALLOW", "").split(",") if a.strip()]
MAX_SUBSCRIPTIONS = int(os.environ.get("MAX_SUBSCRIPTIONS", "200"))
MAX_WATCHLIST = 20000
PENDING_TTL = 3 * 86400          # unconfirmed sign-ups are forgotten after this
RESEND_AFTER = 10 * 60           # don't re-send a confirmation sooner than this
DEFAULT_LEAVING_DAYS = 2         # remind this many days before a matching film's last showing

EMAIL_RE = re.compile(r"^[^@\s<>\"',;]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
TT_RE = re.compile(r"^tt\d{7,10}$")
ISO_RE = re.compile(r"^[A-Z]{2}$")
MAX_RULES = 10
MAX_SEEN = 5000
SEEN_RE = re.compile(r"^\S{1,120}$")   # IMDb ID or Omniplex slug; only stored and compared


def enabled():
    return bool(SMTP_HOST or MAIL_OUTBOX)


class Invalid(ValueError):
    """Bad input from the page; the message is shown to the user."""


# --------------------------------------------------------------------------
# sending

def send(to, subject, text, html_body, unsubscribe=None):
    # Long lines rather than folding/encoding: List-Unsubscribe must stay a plain <URL>.
    msg = EmailMessage(policy=policy.default.clone(max_line_length=998))
    msg["From"] = formataddr((FROM_NAME or "Omniplex planner", FROM_ADDR)) if FROM_ADDR else "omniplexplanner@localhost"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=(FROM_ADDR.split("@")[-1] if "@" in FROM_ADDR else None))
    if unsubscribe:
        msg["List-Unsubscribe"] = f"<{unsubscribe}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    if MAIL_OUTBOX:
        out = Path(MAIL_OUTBOX)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{int(time.time() * 1000)}-{secrets.token_hex(3)}.eml").write_bytes(bytes(msg))
        log.info("wrote email to %s for %s: %s", out, to, subject)
        return
    if SMTP_TLS == "ssl":
        server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ssl.create_default_context(), timeout=30)
    else:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30)
    with server:
        if SMTP_TLS == "starttls":
            server.starttls(context=ssl.create_default_context())
        if SMTP_USER:
            server.login(SMTP_USER, SMTP_PASSWORD)
        refused = server.send_message(msg, from_addr=FROM_ADDR or None)
    if refused:
        raise smtplib.SMTPRecipientsRefused(refused)
    log.info("sent email to %s: %s", to, subject)


def page(title, body_html):
    return (f"<!DOCTYPE html><html><body style=\"font-family:system-ui,sans-serif;max-width:640px;"
            f"margin:auto;padding:16px;color:#222\"><h2 style=\"margin-top:0\">{html.escape(title)}</h2>"
            f"{body_html}</body></html>")


# --------------------------------------------------------------------------
# subscriptions

class Notifier:
    def __init__(self, state: Path, planner):
        self.path = state / "subscriptions.json"
        self.planner = planner
        self.lock = threading.Lock()
        self.subs = read_json(self.path, {})       # token -> subscription
        for sub in self.subs.values():
            for target in [sub] + ([sub["pending"]] if sub.get("pending") else []):
                if "rules" not in target:
                    target["rules"] = legacy_rules(target)
                for k in ("imdb_min", "mc_min", "min_votes"):
                    target.pop(k, None)
        self.checked_at = 0
        self.ip_hits = {}                           # ip -> [timestamps], sign-up rate limit

    def _save(self):
        write_json(self.path, self.subs)

    def pinned(self):
        """Cinemas that confirmed subscribers watch: the planner keeps these followed."""
        with self.lock:
            return {c for s in self.subs.values() if s.get("confirmed") for c in s["cinemas"]}

    @staticmethod
    def _number(data, key, lo, hi, default=None, integer=True):
        v = data.get(key)
        if v in (None, "", "off"):
            return default
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise Invalid(f"{key} must be a number.")
        if not lo <= v <= hi:
            raise Invalid(f"{key} must be between {lo} and {hi}.")
        return int(v) if integer else round(v, 1)

    @classmethod
    def _rule(cls, r):
        if not isinstance(r, dict):
            raise Invalid("Bad rule.")
        words = lambda key: list(dict.fromkeys(
            str(g).strip()[:30] for g in (r.get(key) or [])[:40] if str(g).strip()))
        rule = {
            "imdb_min": cls._number(r, "imdb_min", 1, 10, integer=False),
            "min_votes": cls._number(r, "min_votes", 0, 1_000_000, default=1000),
            "mc_min": cls._number(r, "mc_min", 1, 100),
            "genres": words("genres"),
            "not_genres": words("not_genres"),
            "countries": [c for c in words("countries") if ISO_RE.match(c)],
        }
        if not (rule["imdb_min"] or rule["mc_min"] or rule["genres"] or rule["countries"]):
            raise Invalid("Each rule needs a rating, a genre or a country "
                          "(otherwise it would match every film).")
        return rule

    def _clean(self, data, partial=False):
        out = {}
        if not partial or "cinemas" in data:
            cinemas = [c for c in data.get("cinemas") or [] if isinstance(c, str)]
            cinemas = list(dict.fromkeys(c for c in cinemas if self.planner.cinema(c)))[:5]
            if not cinemas:
                raise Invalid("Choose at least one cinema.")
            out["cinemas"] = cinemas
        if "rules" in data:
            rules = data["rules"] if isinstance(data["rules"], list) else []
            if len(rules) > MAX_RULES:
                raise Invalid(f"At most {MAX_RULES} rules.")
            out["rules"] = [self._rule(r) for r in rules]
        elif not partial:
            out["rules"] = legacy_rules(data)
        if not partial or "leaving_days" in data:
            out["leaving_days"] = self._number(data, "leaving_days", 0, 14,
                                               default=DEFAULT_LEAVING_DAYS if "leaving_days" not in data else 0)
        if "watchlist" in data and data["watchlist"] is not None:
            ids = [t for t in data["watchlist"] if isinstance(t, str) and TT_RE.match(t)]
            out["watchlist"] = list(dict.fromkeys(ids))[:MAX_WATCHLIST]
            out["watchlist_at"] = int(time.time())
        return out

    def _check_cinemas_allowed(self, cinemas):
        """Watching a cinema keeps it followed, so the server's cinema cap applies."""
        for c in cinemas:
            status = self.planner.request(c)
            if status in ("disabled", "full", "unknown"):
                name = (self.planner.cinema(c) or {}).get("name", c)
                raise Invalid(f"This server can't follow {name} right now ({status}).")

    def subscribe(self, data, ip):
        """Create (or refresh) a pending subscription and email the confirmation link."""
        now = time.time()
        hits = [t for t in self.ip_hits.get(ip, []) if now - t < 3600]
        if len(hits) >= 5:
            raise Invalid("Too many sign-ups from here; try again in an hour.")
        self.ip_hits[ip] = hits + [now]
        email = str(data.get("email") or "").strip()
        if not EMAIL_RE.match(email):
            raise Invalid("That doesn't look like an email address.")
        low = email.lower()
        if NOTIFY_ALLOW and low not in NOTIFY_ALLOW and "@" + low.split("@")[1] not in NOTIFY_ALLOW:
            raise Invalid("This server only sends notifications to a fixed list of addresses.")
        fields = self._clean(data)
        if not (fields["rules"] or fields.get("watchlist")):
            raise Invalid("Add a rule or upload a watchlist, or there'd be nothing to send.")
        self._check_cinemas_allowed(fields["cinemas"])
        with self.lock:
            self.subs = {t: s for t, s in self.subs.items()
                         if s.get("confirmed") or now - s["created"] < PENDING_TTL}
            existing = next(((t, s) for t, s in self.subs.items() if s["email"].lower() == low), None)
            if existing:
                token, sub = existing
                if now - sub.get("confirm_sent", 0) < RESEND_AFTER:
                    raise Invalid("A confirmation email was sent a few minutes ago; check your inbox (and spam).")
                # Changes only apply once confirmed from the inbox, so nobody can
                # alter someone else's settings just by knowing their address.
                sub["pending"] = fields
            else:
                if len(self.subs) >= MAX_SUBSCRIPTIONS:
                    raise Invalid("This server has reached its subscription limit.")
                token = secrets.token_urlsafe(24)
                sub = {"email": email, "created": int(now), "confirmed": False, "notified": {},
                       "watchlist": [], **fields}
                self.subs[token] = sub
            sub["confirm_sent"] = int(now)
            self._save()
        link = f"{PUBLIC_URL}/api/notify/confirm?t={token}"
        names = ", ".join(self.planner.cinema(c)["name"] for c in fields["cinemas"])
        text = (f"Confirm that you'd like emails from the Omniplex planner about films at {names}:\n\n"
                f"{link}\n\nIf you didn't ask for this, ignore this email and nothing will be sent.")
        body = (f"<p>Confirm that you'd like emails from the Omniplex planner about films at "
                f"<b>{html.escape(names)}</b>:</p><p><a href=\"{link}\" style=\"background:#f5c518;color:#111;"
                f"padding:8px 14px;border-radius:6px;text-decoration:none;font-weight:600\">Confirm</a></p>"
                f"<p style=\"color:#666\">If you didn't ask for this, ignore this email and nothing will be sent.</p>")
        send(email, "Confirm your Omniplex planner notifications", text, page("One more step", body))

    def confirm(self, token):
        with self.lock:
            sub = self.subs.get(token)
            if not sub:
                return False
            sub.update(sub.pop("pending", {}))
            sub["confirmed"] = True
            self._save()
        self.checked_at = 0      # send what already matches on the next tick
        return True

    def get(self, token):
        sub = self.subs.get(token)
        if not sub or not sub.get("confirmed"):
            return None
        return {k: sub.get(k) for k in ("email", "cinemas", "rules", "watchlist_at")} | {
            "leaving_days": sub.get("leaving_days", DEFAULT_LEAVING_DAYS),
            "watchlist_count": len(sub.get("watchlist", []))}

    def update(self, token, data):
        fields = self._clean(data, partial=True)
        if "cinemas" in fields:
            self._check_cinemas_allowed(fields["cinemas"])
        with self.lock:
            sub = self.subs.get(token)
            if not sub or not sub.get("confirmed"):
                return False
            sub.update(fields)
            self._save()
        self.checked_at = 0
        return True

    def sync_seen(self, token, data):
        """Apply a browser's Seen changes; returns the full list, or None for a bad token.

        add: the browser's whole local list on load (so a first sync uploads
        everything), or one film when marked; remove: one film when unmarked.
        """
        def keys(k):
            v = data.get(k) if isinstance(data, dict) else None
            if v is not None and not isinstance(v, list):
                raise Invalid(f"{k} must be a list.")
            return [x for x in (v or [])[:MAX_SEEN] if isinstance(x, str) and SEEN_RE.match(x)]
        add, remove = keys("add"), set(keys("remove"))
        with self.lock:
            sub = self.subs.get(token)
            if not sub or not sub.get("confirmed"):
                return None
            old = sub.get("seen", [])
            seen = [k for k in dict.fromkeys(old + add) if k not in remove][-MAX_SEEN:]
            if seen != old:
                sub["seen"] = seen
                self._save()
            return list(seen)

    def unsubscribe(self, token):
        with self.lock:
            gone = self.subs.pop(token, None)
            self._save()
        if gone:
            log.info("unsubscribed a subscriber")
        return bool(gone)

    # --- the periodic check ----------------------------------------------

    def tick(self):
        if not enabled() or time.time() - self.checked_at < NOTIFY_EVERY:
            return
        self.checked_at = time.time()
        data = {}
        for code in self.pinned():
            body = self.planner.out.get(code)
            if body:
                data[code] = json.loads(body)
        with self.lock:
            todo = [(t, s) for t, s in self.subs.items() if s.get("confirmed")]
        self.planner.enricher.ensure_country_names(
            {c for _, s in todo for r in s.get("rules") or [] for c in r.get("countries") or []})
        for token, sub in todo:
            try:
                self._notify(token, sub, data)
            except Exception:
                log.exception("notifying a subscriber failed")

    def _notify(self, token, sub, data):
        watch = set(sub.get("watchlist") or [])
        seen = set(sub.get("seen") or [])
        leaving_days = sub.get("leaving_days", DEFAULT_LEAVING_DAYS)
        new, leaving = [], []     # (cinema data, film, reasons, key)
        for code in sub["cinemas"]:
            d = data.get(code)
            if not d:
                continue
            tz = d["cinema"]["tz"]
            notified = set(sub["notified"].get(code, []))
            reminded = set(sub.get("reminded", {}).get(code, []))
            for film in d["films"]:
                key = (film.get("imdb") or {}).get("id") or film["slug"]
                if key in seen:
                    continue
                reasons = match(film, sub, watch, self.planner.enricher.country_name)
                if not reasons:
                    continue
                if key not in notified:
                    new.append((d, film, reasons, key))
                elif leaving_days and key not in reminded and is_leaving(film, leaving_days, tz):
                    leaving.append((d, film, reasons, key))
        if not new and not leaving:
            return
        # Watchlist films first, then best rated; leaving: soonest gone first.
        new.sort(key=lambda x: ("on your watchlist" not in x[2], -((x[1].get("imdb") or {}).get("r") or 0)))
        leaving.sort(key=lambda x: x[1]["last"])
        manage = f"{PUBLIC_URL}/#manage={token}"
        unsub = f"{PUBLIC_URL}/api/notify/unsubscribe?t={token}"
        subject, text, body = render_email(new, leaving, manage, unsub)
        send(sub["email"], subject, text, body, unsubscribe=unsub)
        with self.lock:
            live = self.subs.get(token)
            if live:
                reminded = live.setdefault("reminded", {})
                for d, film, _, key in new:
                    code = d["cinema"]["code"]
                    live["notified"].setdefault(code, []).append(key)
                    # A new film that's already leaving says so; no separate reminder later.
                    if leaving_days and is_leaving(film, leaving_days, d["cinema"]["tz"]):
                        reminded.setdefault(code, []).append(key)
                for d, _, _, key in leaving:
                    reminded.setdefault(d["cinema"]["code"], []).append(key)
                live["last_sent"] = int(time.time())
                self._save()


def last_day(film, tz):
    return datetime.fromisoformat(film["last"]).astimezone(ZoneInfo(tz)).date()


def days_left(film, tz):
    return (last_day(film, tz) - datetime.now(ZoneInfo(tz)).date()).days


def is_leaving(film, days, tz):
    """Last showing within `days` days, and not just the end of the published schedule."""
    return not film.get("open") and 0 <= days_left(film, tz) <= days


def legacy_rules(d):
    """Pre-rules subscriptions had one IMDb / Metacritic threshold."""
    if not (d.get("imdb_min") or d.get("mc_min")):
        return []
    return [{"imdb_min": d.get("imdb_min"), "min_votes": d.get("min_votes") or 1000, "mc_min": d.get("mc_min"),
             "genres": [], "not_genres": [], "countries": []}]


def rule_reasons(film, rule, country_name=lambda c: c):
    """Why `film` matches `rule` (a list of short phrases), or None if it doesn't."""
    i = film.get("imdb") or {}
    genres = set(film.get("genres") or [])
    countries = set(i.get("countries") or [])
    if rule.get("genres") and not genres & set(rule["genres"]):
        return None
    if rule.get("not_genres") and genres & set(rule["not_genres"]):
        return None
    if rule.get("countries") and not countries & set(rule["countries"]):
        return None
    reasons = []
    if rule.get("imdb_min") or rule.get("mc_min"):
        mc = (i.get("mc") or {}).get("s")
        imdb_ok = bool(rule.get("imdb_min") and i.get("r") and i["r"] >= rule["imdb_min"]
                       and (i.get("v") or 0) >= (rule.get("min_votes") or 0))
        mc_ok = bool(rule.get("mc_min") and mc and str(mc).isdigit() and int(mc) >= rule["mc_min"])
        if not (imdb_ok or mc_ok):
            return None
        if imdb_ok:
            reasons.append(f"IMDb {i['r']:.1f}")
        if mc_ok:
            reasons.append(f"Metascore {mc}")
    if rule.get("countries"):
        reasons.append("from " + " / ".join(country_name(c) for c in sorted(countries & set(rule["countries"]))))
    if rule.get("genres"):
        reasons.append(" / ".join(sorted(genres & set(rule["genres"]))))
    return reasons


def match(film, sub, watch, country_name=lambda c: c):
    """Why this film is worth an email to this subscriber ([] = it isn't)."""
    reasons = []
    if (film.get("imdb") or {}).get("id") in watch:
        reasons.append("on your watchlist")
    for rule in sub.get("rules") or []:
        reasons += rule_reasons(film, rule, country_name) or []
    return list(dict.fromkeys(reasons))


def render_email(new, leaving, manage, unsub):
    names = list(dict.fromkeys(d["cinema"]["name"] for d, *_ in new + leaving))
    where = "Omniplex " + " and ".join(names)
    if new and leaving:
        subject = f"{len(new)} new and {len(leaving)} leaving soon at {where}"
    elif len(new) == 1:
        subject = f"{new[0][1]['title']} is showing at {where}"
    elif new:
        subject = f"{len(new)} films for you at {where}"
    elif len(leaving) == 1:
        film, tz = leaving[0][1], leaving[0][0]["cinema"]["tz"]
        subject = f"Last chance: {film['title']} leaves {where} {when_rel(days_left(film, tz), last_day(film, tz))}"
    else:
        subject = f"Last chance: {len(leaving)} of your films are leaving {where}"
    text, body = [], []
    both = bool(new and leaving)
    for heading, items, is_leaving_section in (("Leaving soon", leaving, True), ("Now showing", new, False)):
        if not items:
            continue
        if both:
            text.append(f"== {heading} ==\n")
            body.append(f"<h3 style=\"margin:20px 0 4px;border-bottom:1px solid #ddd\">{heading}</h3>")
        by_cinema = {}
        for d, film, reasons, _ in items:
            by_cinema.setdefault(d["cinema"]["code"], (d, []))[1].append((film, reasons))
        for code, (d, films) in by_cinema.items():
            t, b = cinema_section(code, d, films, is_leaving_section)
            text += t
            body += b
    footer_t = f"\nChange what you get: {manage}\nUnsubscribe: {unsub}\n"
    footer_h = (f"<p style=\"color:#777;font-size:13px;margin-top:24px\"><a href=\"{manage}\">Change what you get</a>"
                f" · <a href=\"{unsub}\">Unsubscribe</a><br>Unofficial; not affiliated with Omniplex Cinemas.</p>")
    return subject, "\n".join(text) + footer_t, page(subject, "".join(body) + footer_h)


def when_rel(n, day):
    return "today" if n == 0 else "tomorrow" if n == 1 else day.strftime("%A")


def cinema_section(code, d, films, leaving):
    tz = d["cinema"]["tz"]
    day = lambda iso: datetime.fromisoformat(iso).astimezone(ZoneInfo(tz)).strftime("%a %-d %b")
    link = f"{PUBLIC_URL}/#c={code}"
    text = [f"Omniplex {d['cinema']['name']} ({link})\n"]
    body = [f"<h4 style=\"margin:12px 0 4px\"><a href=\"{link}\">Omniplex {html.escape(d['cinema']['name'])}</a></h4>"]
    for film, reasons in films:
        i = film.get("imdb") or {}
        scores = []
        if i.get("r"):
            scores.append(f"IMDb {i['r']:.1f} ({i.get('v', 0):,} votes)")
        if (i.get("rt") or {}).get("s"):
            scores.append(f"RT {i['rt']['s']}")
        if (i.get("mc") or {}).get("s"):
            scores.append(f"Metacritic {i['mc']['s']}")
        n = days_left(film, tz)
        rel = "today" if n == 0 else "tomorrow" if n == 1 else f"in {n} days"
        count = f"{film['left']} showing{'s' if film['left'] != 1 else ''}"
        if leaving:
            when = f"Last showing {day(film['last'])} ({rel}); {count} left"
        else:
            when = (f"{count}, {day(film['next'])}" + (f" to {day(film['last'])}" if film["left"] > 1 else "")
                    + ("" if film.get("open") else f" (last showing, {rel})"))
        why = ", ".join(reasons)
        text.append(f"* {film['title']}: {why}\n  {' · '.join(scores)}\n  {when}\n  {film['url']}\n")
        imdb_link = f" · <a href=\"{i['url']}\">IMDb</a>" if i.get("url") else ""
        colour = "#c0392b" if leaving or (not film.get("open") and n <= 2) else "#555"
        body.append(
            f"<p style=\"margin:10px 0\"><a href=\"{html.escape(film['url'])}\"><b>{html.escape(film['title'])}</b></a>"
            f" <span style=\"color:#a36b00\">{html.escape(why)}</span><br>"
            f"<span style=\"color:#555\">{html.escape(' · '.join(scores))}{imdb_link}</span><br>"
            f"<span style=\"color:{colour}\">{html.escape(when)}</span></p>")
    return text, body
