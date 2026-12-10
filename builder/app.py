"""Omniplex planner web app: the page, per-cinema JSON, and the refresh loop.

Visitors only ever read what the worker thread has already cached, so
however many people use the page, Omniplex sees the same few requests a
minute (see planner.py).
"""

import asyncio
import contextlib
import hashlib
import html
import json
import logging
import os
import re
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

import notify
from planner import CINEMAS, ON_DEMAND, Planner

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("omniplex.app")


class HideTokens(logging.Filter):
    """Links in emails carry the subscription token as ?t=...; keep it out of the access log."""
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) > 2 and isinstance(record.args[2], str):
            record.args = record.args[:2] + (re.sub(r"([?&]t=)[^&]+", r"\1…", record.args[2]),) + record.args[3:]
        return True


logging.getLogger("uvicorn.access").addFilter(HideTokens())

STATE = Path(os.environ.get("STATE_DIR", "/state"))
PUBLIC = Path(os.environ.get("PUBLIC_DIR", Path(__file__).resolve().parent.parent / "web" / "public"))
TICK_SECONDS = int(os.environ.get("TICK_SECONDS", "30"))
OMDB_KEY = os.environ.get("OMDB_API_KEY") or None

STATE.mkdir(parents=True, exist_ok=True)
planner = Planner(STATE, OMDB_KEY)
notifier = notify.Notifier(STATE, planner)
planner.pinned = notifier.pinned


def work():
    planner.tick()
    try:
        notifier.tick()
    except Exception:
        log.exception("notifications failed")


async def worker():
    while True:
        await asyncio.to_thread(work)
        await asyncio.sleep(TICK_SECONDS)


@contextlib.asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(worker())
    yield
    task.cancel()


def cached_json(request, body, max_age=60):
    etag = '"%s"' % hashlib.sha1(body).hexdigest()[:16]
    headers = {"ETag": etag, "Cache-Control": f"public, max-age={max_age}"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


async def cinemas(request):
    active = set(planner.active())
    out = {
        "default": CINEMAS[0] if CINEMAS else None,
        "on_demand": ON_DEMAND,
        "notify": notify.enabled(),
        "cinemas": [{"code": c["code"], "name": c["name"], "region": c["region"],
                     "active": c["code"] in active} for c in planner.cinemas["list"]],
    }
    return cached_json(request, json.dumps(out, ensure_ascii=False).encode(), max_age=300)


async def cinema(request):
    code = request.path_params["code"]
    if not re.fullmatch(r"OMP_[A-Z0-9]{2,8}", code):
        return JSONResponse({"error": "unknown cinema"}, status_code=404)
    status = planner.request(code)
    messages = {
        "unknown": (404, "unknown cinema"),
        "disabled": (403, "this server only follows " + ", ".join(CINEMAS)),
        "full": (503, "this server is already following as many cinemas as it is allowed to"),
        "warming": (202, "fetching this cinema's schedule for the first time; try again in a minute or two"),
    }
    if status in messages:
        http, msg = messages[status]
        return JSONResponse({"status": status, "error": msg}, status_code=http,
                            headers={"Cache-Control": "no-store"})
    return cached_json(request, planner.out[code])


# --- email notifications ---------------------------------------------------

def no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def notify_subscribe(request):
    if not notify.enabled():
        return no_store(JSONResponse({"error": "notifications aren't set up on this server"}, status_code=404))
    try:
        data = await request.json()
        await asyncio.to_thread(notifier.subscribe, data, request.client.host if request.client else "?")
    except notify.Invalid as e:
        return no_store(JSONResponse({"error": str(e)}, status_code=400))
    except ValueError:
        return no_store(JSONResponse({"error": "bad request"}, status_code=400))
    except Exception:
        log.exception("subscribe failed")
        return no_store(JSONResponse({"error": "couldn't send the confirmation email; try again later"}, status_code=502))
    return no_store(JSONResponse({"ok": True}))


def button_page(title, text, action=None, label=None):
    """Links in emails only show a button: mail scanners follow links, but don't submit forms."""
    form = (f'<form method="post" action="{action}"><button style="font:inherit;background:#f5c518;border:0;'
            f'padding:8px 16px;border-radius:6px;font-weight:600;cursor:pointer">{label}</button></form>') if action else ""
    return no_store(HTMLResponse(notify.page(title, f"<p>{text}</p>{form}<p><a href=\"/\">Back to the planner</a></p>")))


async def notify_confirm(request):
    token = request.query_params.get("t", "")
    if request.method == "GET":
        if token not in notifier.subs:
            return button_page("Link expired", "This confirmation link has expired or was already used to unsubscribe.")
        return button_page("Confirm notifications", f"Send film notifications to {html.escape(notifier.subs[token]['email'])}?",
                           f"/api/notify/confirm?t={token}", "Yes, confirm")
    if not notifier.confirm(token):
        return button_page("Link expired", "This confirmation link has expired; sign up again from the planner.")
    return button_page("You're subscribed",
                       "You'll get an email when a film matching your settings is showing; the first one, with what's "
                       f"showing already, should arrive within a few minutes. <a href=\"/#manage={token}\">Change settings</a>.")


def manage_token(request):
    """The planner page sends the token in a header, so it stays out of URLs and access logs;
    links in emails can only carry it in the query string."""
    return request.headers.get("x-manage-token") or request.query_params.get("t", "")


async def notify_unsubscribe(request):
    token = manage_token(request)
    if request.method == "GET":
        if token not in notifier.subs:
            return button_page("Unsubscribed", "You're not subscribed.")
        return button_page("Unsubscribe?", "Stop all emails from the Omniplex planner?",
                           f"/api/notify/unsubscribe?t={token}", "Unsubscribe")
    notifier.unsubscribe(token)   # also the RFC 8058 one-click POST from mail apps
    return button_page("Unsubscribed", "You won't get any more emails.")


async def notify_manage(request):
    token = request.headers.get("x-manage-token", "")
    if request.method == "GET":
        sub = notifier.get(token)
        return no_store(JSONResponse(sub) if sub else JSONResponse({"error": "unknown or expired link"}, status_code=404))
    try:
        ok = notifier.update(token, await request.json())
    except notify.Invalid as e:
        return no_store(JSONResponse({"error": str(e)}, status_code=400))
    except ValueError:
        return no_store(JSONResponse({"error": "bad request"}, status_code=400))
    return no_store(JSONResponse({"ok": True}) if ok else JSONResponse({"error": "unknown or expired link"}, status_code=404))


async def notify_seen(request):
    """The page's "Seen" marks, kept with the subscription so seen films aren't emailed about."""
    try:
        seen = notifier.sync_seen(request.headers.get("x-manage-token", ""), await request.json())
    except notify.Invalid as e:
        return no_store(JSONResponse({"error": str(e)}, status_code=400))
    except ValueError:
        return no_store(JSONResponse({"error": "bad request"}, status_code=400))
    return no_store(JSONResponse({"seen": seen}) if seen is not None
                    else JSONResponse({"error": "unknown or expired link"}, status_code=404))


async def healthz(request):
    st = planner.status()
    ok = any(planner.out.get(c["code"]) for c in st["active"])
    subs = list(notifier.subs.values())
    st["notify"] = {"enabled": notify.enabled(), "subscribers": sum(1 for x in subs if x.get("confirmed")),
                    "pending": sum(1 for x in subs if not x.get("confirmed"))}
    return JSONResponse({"ok": ok, **st}, status_code=200 if ok else 503)


app = Starlette(
    routes=[
        Route("/api/cinemas.json", cinemas),
        Route("/api/cinema/{code}.json", cinema),
        Route("/api/notify/subscribe", notify_subscribe, methods=["POST"]),
        Route("/api/notify/confirm", notify_confirm, methods=["GET", "POST"]),
        Route("/api/notify/unsubscribe", notify_unsubscribe, methods=["GET", "POST"]),
        Route("/api/notify/manage", notify_manage, methods=["GET", "POST"]),
        Route("/api/notify/seen", notify_seen, methods=["POST"]),
        Route("/healthz", healthz),
        Mount("/img", StaticFiles(directory=STATE / "img", check_dir=False)),
        Mount("/", StaticFiles(directory=PUBLIC, html=True)),
    ],
    middleware=[Middleware(GZipMiddleware, minimum_size=1000)],
    lifespan=lifespan,
)
