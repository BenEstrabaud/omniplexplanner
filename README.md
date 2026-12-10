# Unofficial Omniplex planner

A faster way to pick a film at an [Omniplex](https://www.omniplex.ie/) cinema,
For any Omniplex cinema in Ireland or the UK, it shows at a glance:

- **What's leaving soonest.** Films are sorted by their last scheduled showing,
  so when two films appeal, you can see which one will be gone first. Omniplex
  publishes its full programme about a week ahead. A film whose last showing
  falls before that point is flagged as leaving. One that runs right up to it
  is shown as "until at least …", because it may simply not be scheduled
  further yet.
- **Scores**: IMDb rating and vote count, Rotten Tomatoes and Metacritic, plus
  Letterboxd. Each one links to the film's page on that site.
- **How full each showing is**: % of seats taken, seats taken out of capacity,
  and the screen ("Screen 7", "MAXX 2"), with tags such as Audio Description,
  Subtitled, Sensory Friendly and Kids Club.
- Two views: **Films** (one card per film with all its showings) and **By
  day** (every showing that day, in time order). Each showing links straight
  to its Omniplex seat-selection page.
- **Mark seen**, so the films you've already watched fade out or can be hidden
  (stored in your browser, and with your email subscription if you have one, so
  seen films aren't emailed about).

- **Email notifications** (optional). Get an email when a film matching your
  rules is on at your cinemas: IMDb / Metacritic thresholds, genres to include
  or exclude, and country of production ("anything made in Ireland"). Films
  on your IMDb watchlist always count. You also get a "last chance" reminder
  a few days before a matching film leaves. See below.

## Light on Omniplex

Only the server talks to Omniplex. Browsers only ever read the server's
cached copy, so the load on omniplex.ie is the same however many people use
the page:

| What | How often | Requests |
|---|---|---|
| Cinema list | daily | 1 |
| Full schedule (one page per date with showings) | every 3 h per cinema | ~40 |
| Seat map, one per showing in the next 3 days | every 15 min if it starts within 3 h, 45 min within a day, 3 h within 3 days | ~100–150/h for a big cinema |
| Seat map, one per showing further ahead (up to 180 days) | by how it's selling: 2 h after it first appears, then doubling while nothing changes, up to 8 h within a week and 24 h beyond; never more often than every 3 h | at most 120/h per Omniplex website (.ie, .co.uk), shared by its cinemas; ~40/h per cinema once settled |
| Posters | once per film, then served from the server | 1 each |

Requests to each host are at least 2 s apart. If Omniplex answers with 403,
429 or 5xx, the server stops for 15 minutes. All of this is configurable (see
`.env.example`). Every result is kept in the `state` volume, so a restart
serves at once and only fetches what's due.

## How it works

```
omniplex.ie ─────────┐
omniplexcinemas.co.uk┤                 ┌─ /                       the page (web/public)
IMDb suggestions ────┤                 ├─ /api/cinemas.json       cinema list
                     │                 ├─ /api/notify/...         email sign-up / manage
IMDb ratings dataset ┼─ builder/ ───── ├─ /api/cinema/OMP_XXXX.json   one cinema's programme
Wikidata ────────────┤ (30 s ticks)    ├─ /img/...                cached posters
RT / Metacritic ─────┤                 └─ /healthz
OMDb (optional) ─────┘                   ──> SMTP: notification emails
```

Omniplex has no public API. Its pages are rendered on the server, and a
`sitecode` cookie chooses the cinema (`builder/omniplex.py`):

- `/cinema/showtimes?action=processFilters&filterDate=YYYY-MM-DD` lists every
  film and showing at that cinema on that day: certificate, genres, runtime,
  synopsis, trailer, start/end, screen, price and tags. The page's date picker
  also lists every date that has showings.
- `/booking/seats/<cinema>/<id>` contains the seat plan as a JavaScript array
  with each seat's status. Seats marked `X` are counted as taken. Broken seats
  and seats that are never sold don't count towards capacity.

`builder/planner.py` decides what's due on each tick. `builder/enrich.py`
adds the scores:

| What | From |
|---|---|
| Omniplex film → IMDb ID | `builder/imdb_ids.json` (hand-checked) first, otherwise IMDb's search suggestions: an exact title match from the last two years, the year in the title for classics ("Die Hard (1988)"), or IMDb's most popular exact match for re-releases |
| IMDb rating + votes | IMDb's daily dataset `title.ratings.tsv.gz` |
| RT / Metacritic / Letterboxd page IDs, director, year, countries of origin | Wikidata's API (not the SPARQL endpoint, which often times out), by IMDb ID; at most one call a second |
| RT + Metacritic scores | the film's own RT / Metacritic page (schema.org JSON-LD), same approach as corkfilmfestcalendar |
| Fallback RT / Metacritic scores | OMDb, if `OMDB_API_KEY` is set |

Omniplex listings have no year or director, so automatic IMDb matches are
occasionally wrong. Re-release matches are marked "check match" in the page.
To fix a match, add the film's Omniplex slug (the end of its omniplex.ie URL)
to `builder/imdb_ids.json`:

```json
{
  "the-muppets-christmas-carol-omniplex-classics--": {"imdb": "tt0104940", "note": "listed as 'Muppets'"},
  "some-live-event": {"imdb": null}
}
```

## Cinemas

`CINEMAS` (default `OMP_MAHO`, Cork) are always followed. With `ON_DEMAND=1`
(the default), choosing another cinema in the page starts following it. Its
programme appears a minute or two later. It's dropped again after
`IDLE_DAYS` (14) without a visit, and at most `MAX_CINEMAS` (6) are followed
at once. Set `ON_DEMAND=0` to serve only `CINEMAS`.

## Email notifications

Set `SMTP_HOST` (and the other `SMTP_*` / `MAIL_FROM` / `PUBLIC_URL`
settings in `.env.example`) and a **Notify me** button appears in the page.
Subscribers choose:

- up to 5 cinemas (each stays followed while it has subscribers);
- **rules**, up to 10. A film is worth an email if it matches any rule. Each
  rule combines any of:
  - IMDb ≥ X (with a minimum vote count, so early hype doesn't count) or
    Metacritic ≥ Y;
  - genres, any of (from Omniplex's listing), and genres to exclude;
  - countries of production, any of. These come from Wikidata, so
    co-productions count: Kneecap is Irish *and* British.

  For example, "IMDb 7.5+, not Horror", plus "anything made in Ireland", plus
  "Horror with IMDb 6.5+". A rule needs a rating, a genre or a country.
- a "leaving soon" reminder: never, or 1 / 2 (default) / 3 / 5 days before a
  matching film's last showing. It only fires when the film is really leaving,
  i.e. Omniplex has published the rest of its programme past that date;
- optionally their IMDb watchlist. IMDb doesn't let other programs read
  watchlists, so people upload IMDb's own export (watchlist page, **⋯** menu,
  **Export**). The browser extracts the IMDb IDs and sends only those.
  People re-upload whenever they like.

Every `NOTIFY_EVERY` (30 min), `builder/notify.py` checks the cached
programme. This adds no requests to Omniplex. Each subscriber gets one email
with a "Leaving soon" section and a "Now showing" section (watchlist films
first). Each film is announced once and reminded once per person; a new film
that's already about to leave is announced with its last showing and not
reminded again. The first email after signing up lists what already matches.

Sign-up uses double opt-in: nothing is sent until the address is confirmed.
Every email has a "change what you get" link and a one-click unsubscribe
(`List-Unsubscribe`, RFC 8058). Links in emails open a page with a button
rather than acting immediately, so mail scanners that follow links can't
confirm or unsubscribe anyone. Sign-ups are rate-limited per IP and capped
at `MAX_SUBSCRIPTIONS`. To keep a personal instance to yourself, set
`NOTIFY_ALLOW` to your address(es) or `@domain`s. For development,
`MAIL_OUTBOX=/state/outbox` writes `.eml` files instead of sending.

## Running locally

```
docker compose up -d --build
open http://127.0.0.1:8084/
```

Or without Docker:

```
python3 -m venv .venv && .venv/bin/pip install -r builder/requirements.txt
cd builder && STATE_DIR=../state ../.venv/bin/uvicorn app:app --port 8084
```

The first start fetches the cinema list, the whole schedule and the first
seat maps, which takes 2–3 minutes for a big cinema. After that the page
fills in.

## Deployment

Any host with Docker will do. The container only listens on
`127.0.0.1:8084`, so put a reverse proxy in front of it that terminates TLS.
`nginx/example.conf` is a starting point. To update, pull the new code and
run `docker compose up -d --build` again.

```
curl -s 127.0.0.1:8084/healthz      # followed cinemas, requests made, last error
docker compose logs --tail 50
```

Set `USER_AGENT` to something with a way to reach you, such as your fork's
URL. Wikidata rate-limits clients that look anonymous, and the planner then
backs off and retries later, so countries and directors fill in more slowly.

## Licence and attribution

Unofficial and not affiliated with Omniplex Cinemas. Programme data belongs
to Omniplex. Always check the booking page before relying on times or
availability. IMDb data: information courtesy of IMDb
(<https://www.imdb.com>), used with permission, for personal and
non-commercial use.
