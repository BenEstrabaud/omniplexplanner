"use strict";

// ---------------------------------------------------------------------------
// state

const $ = (sel) => document.querySelector(sel);
const LS = window.localStorage;
const st = {
  cinemas: null,         // /api/cinemas.json
  code: null,            // selected cinema
  data: null,            // /api/cinema/<code>.json
  films: {},             // film code -> film
  view: "films",
  day: null,
  seen: new Set(JSON.parse(LS.getItem("omp.seen") || "[]")),
  retry: null,
};

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ---------------------------------------------------------------------------
// dates, always in the cinema's own time zone

function tz() { return st.data?.cinema?.tz || "Europe/Dublin"; }
const fmtCache = {};
function fmt(opts) {
  const key = tz() + JSON.stringify(opts);
  return (fmtCache[key] ||= new Intl.DateTimeFormat("en-IE", { timeZone: tz(), ...opts }));
}
const dayKey = (iso) => fmt({ year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date(iso)).split("/").reverse().join("-");
const hhmm = (iso) => fmt({ hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(iso));
const dayLabel = (key) => fmt({ weekday: "short", day: "numeric", month: "short" }).format(new Date(key + "T12:00:00Z"));
const todayKey = () => dayKey(new Date().toISOString());

function daysBetween(a, b) {  // calendar days from key a to key b
  return Math.round((Date.parse(b + "T12:00:00Z") - Date.parse(a + "T12:00:00Z")) / 86400000);
}
function relDay(key) {
  const n = daysBetween(todayKey(), key);
  return n === 0 ? "today" : n === 1 ? "tomorrow" : n < 0 ? `${-n} days ago` : `in ${n} days`;
}
function ago(iso) {
  if (!iso) return "never";
  const m = Math.round((Date.now() - Date.parse(iso)) / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
}

// ---------------------------------------------------------------------------
// URL hash <-> state

function readHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  return { c: p.get("c"), v: p.get("v"), d: p.get("d") };
}
function writeHash() {
  const p = new URLSearchParams();
  if (st.code) p.set("c", st.code);
  if (st.view !== "films") p.set("v", st.view);
  if (st.view === "days" && st.day && st.day !== todayKey()) p.set("d", st.day);
  history.replaceState(null, "", "#" + p.toString());
}

// ---------------------------------------------------------------------------
// loading

async function loadCinemas() {
  const r = await fetch("api/cinemas.json");
  st.cinemas = await r.json();
  const sel = $("#cinema");
  const groups = {};
  for (const c of st.cinemas.cinemas) (groups[c.region] ||= []).push(c);
  sel.innerHTML = Object.entries(groups).map(([region, cs]) =>
    `<optgroup label="${esc(region)}">` + cs.map((c) => {
      const off = !c.active && !st.cinemas.on_demand;
      return `<option value="${c.code}"${off ? " disabled" : ""}>${esc(c.name)}${off ? " (not on this server)" : ""}</option>`;
    }).join("") + "</optgroup>").join("");
}

async function loadCinema(code, quiet) {
  clearTimeout(st.retry);
  st.code = code;
  LS.setItem("omp.cinema", code);
  $("#cinema").value = code;
  writeHash();
  if (!quiet) $("#main").innerHTML = `<p class="note">Loading…</p>`;
  let r;
  try {
    r = await fetch(`api/cinema/${code}.json`);
  } catch (e) {
    $("#main").innerHTML = `<p class="note err">Couldn't reach the server: ${esc(e.message)}</p>`;
    return;
  }
  if (code !== st.code) return;  // the user switched cinema meanwhile
  const body = await r.json();
  if (r.status === 202) {
    const name = st.cinemas.cinemas.find((c) => c.code === code)?.name || code;
    $("#main").innerHTML = `<p class="note">Fetching ${esc(name)}'s programme for the first time.
      This takes a minute or two (requests to Omniplex are spaced out); this page will update by itself.</p>`;
    st.retry = setTimeout(() => loadCinema(code, true), 20000);
    return;
  }
  if (!r.ok) {
    $("#main").innerHTML = `<p class="note err">${esc(body.error || r.statusText)}</p>`;
    return;
  }
  if (quiet && st.data && st.data.generated === body.generated && st.data.cinema.code === code) return;
  st.data = body;
  st.films = Object.fromEntries(body.films.map((f) => [f.code, f]));
  const days = [...new Set(body.shows.map((s) => dayKey(s.s)))].sort();
  if (!days.includes(st.day)) st.day = days[0];
  render();
}

// ---------------------------------------------------------------------------
// pieces

function seenKey(f) { return f.imdb?.id || f.slug; }
function isSeen(f) { return st.seen.has(seenKey(f)); }
function toggleSeen(code) {
  const k = seenKey(st.films[code]);
  const was = st.seen.has(k);
  was ? st.seen.delete(k) : st.seen.add(k);
  LS.setItem("omp.seen", JSON.stringify([...st.seen]));
  render();
  syncSeen(was ? { remove: [k] } : { add: [k] });
}

// With a subscription, "Seen" is also kept on the server, so seen films get no
// more emails and other browsers holding the same manage link pick it up.
async function syncSeen(change) {
  const token = LS.getItem("omp.manage");
  if (!token || !st.cinemas?.notify) return;
  try {
    const r = await fetch("api/notify/seen", { method: "POST",
      headers: { "Content-Type": "application/json", "X-Manage-Token": token }, body: JSON.stringify(change) });
    if (r.status === 404) { LS.removeItem("omp.manage"); return; }   // unsubscribed: forget the token
    if (!r.ok) return;
    const { seen } = await r.json();
    if (change.remove) return;    // a single unmark: the local list is already right
    st.seen = new Set(seen);
    LS.setItem("omp.seen", JSON.stringify(seen));
    render();
  } catch { /* offline: the next load merges again */ }
}

function scores(f) {
  const i = f.imdb;
  if (!i) return `<div class="scores"><span class="meta">Not on IMDb (or not matched)</span></div>`;
  const votes = i.v ? (i.v >= 1000 ? `${Math.round(i.v / 1000)}k` : i.v) : "";
  const parts = [
    `<a class="score imdb${i.r ? "" : " none"}" href="${esc(i.url)}" target="_blank" rel="noopener" title="${i.v ? i.v.toLocaleString() + " votes" : "No rating yet"}">
      <span class="src">IMDb</span><b>${i.r ? i.r.toFixed(1) : "–"}</b>${votes ? `<small class="meta">${votes}</small>` : ""}</a>`,
    `<a class="score${i.rt?.s ? "" : " none"}" href="${esc(i.rt.url)}" target="_blank" rel="noopener" title="Rotten Tomatoes Tomatometer${i.rt?.cert ? " (Certified Fresh)" : ""}">
      <span class="src">RT</span><b>${esc(i.rt?.s || "–")}</b></a>`,
    `<a class="score${i.mc?.s ? "" : " none"}" href="${esc(i.mc.url)}" target="_blank" rel="noopener" title="Metascore">
      <span class="src">MC</span><b>${esc(i.mc?.s || "–")}</b></a>`,
    `<a class="score none" href="${esc(i.lb)}" target="_blank" rel="noopener" title="Letterboxd"><span class="src">LB</span><b>↗</b></a>`,
  ];
  if (i.auto === "auto-popular") parts.push(`<span class="auto" title="No recent film with this exact title, so this is IMDb's most popular match (usually right for re-releases). If it's the wrong film, add the right IMDb ID to builder/imdb_ids.json.">check match</span>`);
  return `<div class="scores">${parts.join("")}</div>`;
}

function leaving(f) {
  const last = dayKey(f.last);
  const count = `${f.left} showing${f.left === 1 ? "" : "s"}${f.days > 1 ? ` on ${f.days} days` : ""}`;
  if (f.open) {
    const h = st.data.horizon;
    const txt = h && last > h ? `booking until ${dayLabel(last)}` : `until at least ${dayLabel(last)}`;
    return `<div class="leaving open" title="Omniplex has published its full schedule up to ${h ? dayLabel(h) : "?"}; this film is on until then and may well continue."><b>Showing ${txt}</b> · ${count}</div>`;
  }
  const n = daysBetween(todayKey(), last);
  const cls = n <= 2 ? "u1" : n <= 5 ? "u2" : "";
  return `<div class="leaving ${cls}" title="Not scheduled after this date, although the rest of the programme is published up to ${st.data.horizon ? dayLabel(st.data.horizon) : "?"}."><b>Last showing ${dayLabel(last)} (${relDay(last)})</b> · ${count}</div>`;
}

// Each film's fullest upcoming showing (whose seat map has been read), so
// "Filling up" puts the films people are booking ahead at the top.
function busiestShows() {
  const now = Date.now(), out = {};
  for (const s of st.data.shows) {
    if (!s.seats?.cap || Date.parse(s.s) < now) continue;
    const pct = s.seats.taken / s.seats.cap, b = out[s.f];
    if (!b || pct > b.pct || (pct === b.pct && s.seats.taken > b.s.seats.taken)) out[s.f] = { pct, s };
  }
  return out;
}

function busyLine(b) {
  if (!b || !b.s.seats.taken) return "";
  const pct = Math.round(100 * b.pct), s = b.s;
  const cls = s.seats.taken >= s.seats.cap ? "full" : fullness(pct);
  const what = s.seats.taken >= s.seats.cap ? "sold out" : `${pct}% booked`;
  return `<div class="busy ${cls}">Fullest showing: <b>${what}</b> · ${dayLabel(dayKey(s.s))} ${hhmm(s.s)}${s.screen ? " · " + screenLabel(s.screen) : ""}</div>`;
}

// Most showings never get past 10-25% booked, so 40% is already busy.
function fullness(pct) { return pct >= 70 ? "high" : pct >= 40 ? "mid" : ""; }

function seatBar(s) {
  if (!s.seats) {
    return `<div class="seatbar unknown" title="New showings are read within a few hours">seats not checked yet</div>`;
  }
  const { cap, taken, at } = s.seats;
  const pct = cap ? Math.round((100 * taken) / cap) : 0;
  const tip = `${taken} of ${cap} seats taken · checked ${ago(at)}`;
  if (cap && taken >= cap) return `<div class="seatbar full" title="${tip}">Sold out · ${cap} seats</div>`;
  const cls = fullness(pct);
  return `<div class="seatbar ${cls}" title="${tip}"><span>${pct}%</span><span class="track"><span class="fill" style="width:${pct}%"></span></span><span>${taken}/${cap}</span></div>`;
}

// MAXX is Omniplex's large-format room ("MAXX", or "MAXX 1" / "MAXX 2" in Cork).
function screenLabel(name) {
  if (!/^maxx\b/i.test((name || "").trim())) return esc(name || "");
  return `<span class="maxx" title="Large-format screen">${esc(name)}</span>`;
}

function showChip(s) {
  const tags = s.tags.length ? `<span class="tags">${esc(s.tags.join(" · "))}</span>` : "";
  return `<a class="show" href="${esc(s.book)}" target="_blank" rel="noopener" title="Book on Omniplex · ${esc(s.price || "")}">
    <span class="t">${hhmm(s.s)}<span class="meta">–${hhmm(s.e)}</span></span><span class="scr">${screenLabel(s.screen)}</span>
    ${seatBar(s)}${tags}</a>`;
}

function filmMeta(f) {
  const bits = [];
  if (f.runtime) bits.push(`${Math.floor(f.runtime / 60)}h ${String(f.runtime % 60).padStart(2, "0")}m`);
  if (f.genres?.length) bits.push(esc(f.genres.join(", ")));
  if (f.imdb?.year) bits.push(f.imdb.year);
  if (f.imdb?.dir) bits.push("dir. " + esc(f.imdb.dir));
  if (f.imdb?.countries?.length) bits.push(esc(f.imdb.countries.map(regionName).join(", ")));
  return `<div class="meta">${f.cert ? `<span class="cert">${esc(f.cert)}</span>` : ""}${bits.join(" · ")}</div>`;
}

// ---------------------------------------------------------------------------
// filtering and sorting

function visibleFilms() {
  const q = $("#search").value.trim().toLowerCase();
  const hideSeen = $("#hideSeen").checked;
  const hideEvents = $("#hideEvents").checked;
  return st.data.films.filter((f) =>
    (!q || f.title.toLowerCase().includes(q) || (f.imdb?.dir || "").toLowerCase().includes(q)) &&
    (!hideSeen || !isSeen(f)) &&
    (!hideEvents || f.imdb));
}

const num = (x) => (x == null || x === "" ? -1 : parseFloat(x));
const SORTS = {
  leaving: (a, b) => (a.open - b.open) || a.last.localeCompare(b.last) || a.next.localeCompare(b.next),
  imdb: (a, b) => num(b.imdb?.r) - num(a.imdb?.r),
  rt: (a, b) => num(b.imdb?.rt?.s) - num(a.imdb?.rt?.s),
  mc: (a, b) => num(b.imdb?.mc?.s) - num(a.imdb?.mc?.s),
  busy: (a, b) => (st.busy[b.code]?.pct ?? -1) - (st.busy[a.code]?.pct ?? -1) ||
    (st.busy[b.code]?.s.seats.taken ?? -1) - (st.busy[a.code]?.s.seats.taken ?? -1),
  next: (a, b) => a.next.localeCompare(b.next),
  title: (a, b) => a.title.localeCompare(b.title),
};

// ---------------------------------------------------------------------------
// views

function renderFilms() {
  st.busy = busiestShows();
  const films = visibleFilms().sort(SORTS[$("#sort").value] || SORTS.leaving);
  if (!films.length) return `<p class="note">No films match.</p>`;
  const byFilm = {};
  for (const s of st.data.shows) (byFilm[s.f] ||= []).push(s);
  return `<div class="films">` + films.map((f) => {
    const shows = byFilm[f.code] || [];
    const days = {};
    for (const s of shows) (days[dayKey(s.s)] ||= []).push(s);
    const seen = isSeen(f);
    return `<article class="film${seen ? " seen" : ""}">
      ${f.poster ? `<img class="poster" loading="lazy" src="${esc(f.poster)}" alt="">` : `<div class="poster"></div>`}
      <div>
        <h2><a href="${esc(f.url)}" target="_blank" rel="noopener">${esc(f.title)}</a></h2>
        ${filmMeta(f)}
        ${scores(f)}
        ${leaving(f)}
        ${busyLine(st.busy[f.code])}
        <div class="actions">
          <button class="btn" data-seen="${esc(f.code)}" aria-pressed="${seen}">${seen ? "✓ Seen" : "Mark seen"}</button>
          ${f.trailer ? `<a class="btn" href="${esc(f.trailer)}" target="_blank" rel="noopener">Trailer</a>` : ""}
        </div>
      </div>
      <details class="shows"${shows.length <= 4 ? " open" : ""}>
        <summary>Showings (${shows.length})</summary>
        ${Object.entries(days).map(([d, ss]) => `<div class="dayrow"><div class="d">${dayLabel(d)}</div>
          <div class="chips">${ss.map(showChip).join("")}</div></div>`).join("")}
      </details>
    </article>`;
  }).join("") + `</div>`;
}

function renderDayButtons() {
  const counts = {};
  for (const s of st.data.shows) counts[dayKey(s.s)] = (counts[dayKey(s.s)] || 0) + 1;
  $("#days").innerHTML = Object.keys(counts).sort().map((d) =>
    `<button data-day="${d}" aria-pressed="${d === st.day}">${d === todayKey() ? "Today" : dayLabel(d)}<small>${counts[d]} showings</small></button>`).join("");
  $("#days [aria-pressed=true]")?.scrollIntoView({ inline: "center", block: "nearest" });
}

function renderDay() {
  const allowed = new Set(visibleFilms().map((f) => f.code));
  const now = Date.now();
  const shows = st.data.shows.filter((s) => dayKey(s.s) === st.day && allowed.has(s.f));
  if (!shows.length) return `<p class="note">No showings match on ${dayLabel(st.day)}.</p>`;
  return `<div class="daylist">` + shows.map((s) => {
    const f = st.films[s.f];
    const last = dayKey(f.last);
    const lastNote = !f.open ? ` · <span class="leaving ${daysBetween(todayKey(), last) <= 2 ? "u1" : "u2"}"><b>last showing ${dayLabel(last)}</b></span>` : "";
    return `<div class="slot${Date.parse(s.s) < now ? " past" : ""}${isSeen(f) ? " seen" : ""}">
      <div class="when">${hhmm(s.s)}<small>to ${hhmm(s.e)}</small></div>
      <div class="what">
        <div class="title"><a href="${esc(f.url)}" target="_blank" rel="noopener">${esc(f.title)}</a></div>
        <div class="meta">${f.cert ? `<span class="cert">${esc(f.cert)}</span>` : ""}${screenLabel(s.screen)}${s.tags.length ? " · " + esc(s.tags.join(" · ")) : ""}${lastNote}</div>
        ${scores(f)}
      </div>
      <div class="seatcol">${seatBar(s)}<a class="btn" href="${esc(s.book)}" target="_blank" rel="noopener">Book · ${esc(s.price || "")}</a></div>
    </div>`;
  }).join("") + `</div>`;
}

function render() {
  if (!st.data) return;
  for (const b of document.querySelectorAll(".tabs button")) b.setAttribute("aria-selected", b.dataset.view === st.view);
  $("#days").hidden = st.view !== "days";
  $("#sortWrap").hidden = st.view !== "films";
  if (st.view === "days") renderDayButtons();
  $("#main").innerHTML = st.view === "days" ? renderDay() : renderFilms();
  const d = st.data;
  $("#fresh").textContent = `${d.cinema.name}: programme read from Omniplex ${ago(d.schedule_at)}` +
    (d.horizon ? `; full schedule published up to ${dayLabel(d.horizon)}.` : ".");
  writeHash();
}

// ---------------------------------------------------------------------------
// wiring

function bind() {
  $("#cinema").addEventListener("change", (e) => loadCinema(e.target.value));
  for (const b of document.querySelectorAll(".tabs button")) {
    b.addEventListener("click", () => { st.view = b.dataset.view; render(); });
  }
  $("#days").addEventListener("click", (e) => {
    const b = e.target.closest("[data-day]");
    if (b) { st.day = b.dataset.day; render(); }
  });
  $("#main").addEventListener("click", (e) => {
    const b = e.target.closest("[data-seen]");
    if (b) toggleSeen(b.dataset.seen);
  });
  for (const id of ["search", "sort", "hideSeen", "hideEvents"]) {
    const el = $("#" + id);
    const saved = LS.getItem("omp." + id);
    if (saved != null && id !== "search") el.type === "checkbox" ? (el.checked = saved === "1") : (el.value = saved);
    el.addEventListener("input", () => {
      if (id !== "search") LS.setItem("omp." + id, el.type === "checkbox" ? (el.checked ? "1" : "0") : el.value);
      render();
    });
  }
  // Keep the page current without hammering anything: the server answers
  // from memory (and 304s when unchanged).
  setInterval(() => { if (!document.hidden && st.code && st.data) loadCinema(st.code, true); }, 5 * 60000);
}

// ---------------------------------------------------------------------------
// email notifications

const nf = { token: null, watch: null, rules: [] };   // watch: IMDb IDs picked here (null = unchanged)

// --- rule editor ---

const GENRES = ["Action", "Adventure", "Animation", "Biography", "Comedy", "Crime", "Documentary", "Drama", "Event",
  "Family", "Fantasy", "History", "Horror", "Music", "Musical", "Mystery", "Romance", "Sci-Fi", "Sport", "Thriller",
  "War", "Western"];
const regionNames = new Intl.DisplayNames(["en"], { type: "region", fallback: "none" });
const regionName = (code) => { try { return regionNames.of(code) || code; } catch { return code; } };
let COUNTRIES = null;   // [[code, name]] for every ISO 3166 country the browser knows
function countries() {
  if (COUNTRIES) return COUNTRIES;
  const A = "ABCDEFGHIJKLMNOPQRSTUVWXYZ";
  COUNTRIES = [];
  for (const a of A) for (const b of A) {
    const code = a + b;
    if (/^(X.|Q.|EU|EZ|UN|ZZ|AA|OO)$/.test(code)) continue;   // pseudo / supranational codes
    let name;
    try { name = regionNames.of(code); } catch { continue; }
    if (name && name !== code) COUNTRIES.push([code, name]);
  }
  COUNTRIES.sort((x, y) => x[1].localeCompare(y[1]));
  return COUNTRIES;
}

const newRule = () => ({ imdb_min: 7.5, min_votes: 1000, mc_min: null, genres: [], not_genres: [], countries: [] });

function describeRule(r) {
  const bits = [];
  const rating = [];
  if (r.imdb_min) rating.push(`IMDb ${r.imdb_min}+` + (r.min_votes ? ` (${Number(r.min_votes).toLocaleString()}+ votes)` : ""));
  if (r.mc_min) rating.push(`Metacritic ${r.mc_min}+`);
  if (rating.length) bits.push(rating.join(" or "));
  if (r.genres.length) bits.push(r.genres.join(" or "));
  if (r.not_genres.length) bits.push("not " + r.not_genres.join(" or "));
  if (r.countries.length) bits.push("made in " + r.countries.map(regionName).join(" or "));
  const ok = r.imdb_min || r.mc_min || r.genres.length || r.countries.length;
  return ok ? bits.join(", ") : "Pick a rating, a genre or a country";
}

function options(values, current, labels = {}) {
  return values.map((v) => `<option value="${v}"${String(v) === String(current ?? "") ? " selected" : ""}>${labels[v] ?? (v === "" ? "off" : v)}</option>`).join("");
}

function renderRules() {
  const known = new Set([...GENRES, ...(st.data?.films || []).flatMap((f) => f.genres || []),
    ...nf.rules.flatMap((r) => [...r.genres, ...r.not_genres])]);
  const genres = [...known].sort();
  $("#rules").innerHTML = nf.rules.map((r, i) => `
    <div class="rule" data-i="${i}">
      <div class="rule-head"><b>Rule ${i + 1}</b><button type="button" class="x" data-del title="Remove this rule">×</button></div>
      <div class="summary">${esc(describeRule(r))}</div>
      <label class="row">IMDb ≥ <select data-k="imdb_min">${options(["", 6, 6.5, 7, 7.5, 8, 8.5], r.imdb_min)}</select>
        with <select data-k="min_votes">${options([0, 500, 1000, 5000, 20000], r.min_votes, { 0: "any", 1000: "1,000", 5000: "5,000", 20000: "20,000" })}</select> votes,
        or Metacritic ≥ <select data-k="mc_min">${options(["", 60, 65, 70, 75, 80, 85], r.mc_min)}</select></label>
      <div class="sub">Genres: click once to require (any of), twice to exclude, again to clear</div>
      <div class="chipset">${genres.map((g) => {
        const cls = r.genres.includes(g) ? "in" : r.not_genres.includes(g) ? "out" : "";
        return `<button type="button" class="chip ${cls}" data-genre="${esc(g)}">${esc(g)}</button>`;
      }).join("")}</div>
      <div class="sub">Made in (any of; co-productions count)</div>
      <div class="chipset">${r.countries.map((c) =>
        `<button type="button" class="chip country" data-country="${c}" title="Remove">${esc(regionName(c))}</button>`).join("")}
        <input list="countryList" placeholder="Add a country…" data-add-country aria-label="Add a country"></div>
    </div>`).join("");
}

function bindRules() {
  $("#countryList").innerHTML = countries().map(([, name]) => `<option value="${esc(name)}">`).join("");
  $("#addRule").addEventListener("click", () => {
    if (nf.rules.length >= 10) return;
    nf.rules.push({ ...newRule(), imdb_min: null });
    renderRules();
  });
  const rule = (el) => nf.rules[+el.closest(".rule").dataset.i];
  $("#rules").addEventListener("change", (e) => {
    const k = e.target.dataset.k;
    if (k) {
      const v = e.target.value;
      rule(e.target)[k] = v === "" ? null : Number(v);
      renderRules();
    } else if ("addCountry" in e.target.dataset) {
      const name = e.target.value.trim().toLowerCase();
      const hit = countries().find(([code, n]) => n.toLowerCase() === name || code.toLowerCase() === name);
      if (hit && !rule(e.target).countries.includes(hit[0])) rule(e.target).countries.push(hit[0]);
      renderRules();
    }
  });
  $("#rules").addEventListener("click", (e) => {
    const t = e.target;
    if ("del" in t.dataset) {
      nf.rules.splice(+t.closest(".rule").dataset.i, 1);
    } else if (t.dataset.genre) {
      const r = rule(t), g = t.dataset.genre;
      if (r.genres.includes(g)) { r.genres = r.genres.filter((x) => x !== g); r.not_genres.push(g); }
      else if (r.not_genres.includes(g)) r.not_genres = r.not_genres.filter((x) => x !== g);
      else r.genres.push(g);
    } else if (t.dataset.country) {
      const r = rule(t);
      r.countries = r.countries.filter((c) => c !== t.dataset.country);
    } else return;
    renderRules();
  });
}

function ttIds(text) { return [...new Set(String(text).match(/tt\d{7,10}/g) || [])]; }

function notifyMsg(text, cls = "") {
  const el = $("#notifyMsg");
  el.textContent = text;
  el.className = "note " + cls;
}

function fillCinemaList(selected) {
  const sel = document.querySelector("#notifyForm [name=cinemas]");
  sel.innerHTML = $("#cinema").innerHTML;
  for (const o of sel.options) o.selected = selected.includes(o.value);
}

function showWatchCount(n, at) {
  $("#watchCount").textContent = n == null ? "" :
    `${n} title${n === 1 ? "" : "s"} in your watchlist copy` + (at ? ` (uploaded ${ago(new Date(at * 1000).toISOString())})` : "");
}

async function openNotify(token) {
  const f = $("#notifyForm");
  f.reset();
  nf.token = token || null;
  nf.watch = null;
  notifyMsg("");
  showWatchCount(null);
  $("#emailRow").hidden = !!token;
  f.email.required = !token;
  $("#notifyUnsub").hidden = !token;
  $("#notifyTitle").textContent = token ? "Your notifications" : "Email me about films";
  $("#notifySubmit").textContent = token ? "Save" : "Send confirmation email";
  fillCinemaList([st.code]);
  nf.rules = [newRule()];
  renderRules();
  $("#notify").showModal();
  if (!token) return;
  const r = await fetch("api/notify/manage", { headers: { "X-Manage-Token": token } });
  const sub = await r.json();
  if (!r.ok) { notifyMsg(sub.error || "This link has expired.", "err"); return; }
  $("#notifyIntro").textContent = `Emails go to ${sub.email}.`;
  fillCinemaList(sub.cinemas);
  nf.rules = (sub.rules || []).map((r) => ({ ...newRule(), ...r }));
  renderRules();
  f.leaving_days.value = String(sub.leaving_days ?? 2);
  showWatchCount(sub.watchlist_count, sub.watchlist_at);
}

async function submitNotify(e) {
  e.preventDefault();
  const f = $("#notifyForm");
  const body = {
    cinemas: [...f.cinemas.selectedOptions].map((o) => o.value),
    rules: nf.rules,
    leaving_days: f.leaving_days.value,
  };
  if (nf.watch) body.watchlist = nf.watch;
  if (!nf.token) body.email = f.email.value;
  $("#notifySubmit").disabled = true;
  notifyMsg(nf.token ? "Saving…" : "Sending…");
  try {
    const headers = { "Content-Type": "application/json" };
    if (nf.token) headers["X-Manage-Token"] = nf.token;
    const r = await fetch(nf.token ? "api/notify/manage" : "api/notify/subscribe",
      { method: "POST", headers, body: JSON.stringify(body) });
    const res = await r.json();
    if (!r.ok) notifyMsg(res.error || r.statusText, "err");
    else notifyMsg(nf.token ? "Saved." : `Check ${body.email} for a confirmation link (and your spam folder).`, "ok");
  } catch (err) {
    notifyMsg("Couldn't reach the server: " + err.message, "err");
  } finally {
    $("#notifySubmit").disabled = false;
  }
}

function bindNotify() {
  bindRules();
  $("#notifyBtn").addEventListener("click", () => openNotify(LS.getItem("omp.manage")));
  $("#notifyClose").addEventListener("click", () => $("#notify").close());
  $("#notifyForm").addEventListener("submit", submitNotify);
  const f = $("#notifyForm");
  f.watchfile.addEventListener("change", async () => {
    const file = f.watchfile.files[0];
    if (!file) return;
    nf.watch = ttIds(await file.text());
    showWatchCount(nf.watch.length);
    if (!nf.watch.length) notifyMsg("No IMDb IDs found in that file: is it IMDb's watchlist export?", "err");
  });
  f.watchtext.addEventListener("input", () => {
    nf.watch = ttIds(f.watchtext.value);
    showWatchCount(nf.watch.length);
  });
  $("#notifyUnsub").addEventListener("click", async () => {
    if (!confirm("Stop all notification emails?")) return;
    await fetch("api/notify/unsubscribe", { method: "POST", headers: { "X-Manage-Token": nf.token } });
    LS.removeItem("omp.manage");
    notifyMsg("Unsubscribed. You won't get any more emails.", "ok");
    $("#notifyUnsub").hidden = true;
  });
}

async function main() {
  bind();
  bindNotify();
  try {
    await loadCinemas();
  } catch (e) {
    $("#main").innerHTML = `<p class="note err">Couldn't load the cinema list: ${esc(e.message)}</p>`;
    return;
  }
  $("#notifyBtn").hidden = !st.cinemas.notify;
  const manage = new URLSearchParams(location.hash.slice(1)).get("manage");
  if (manage) LS.setItem("omp.manage", manage);   // the "Notify me" button then opens these settings
  const h = readHash();
  if (h.v === "days") st.view = "days";
  if (h.d) st.day = h.d;
  const known = (c) => c && st.cinemas.cinemas.some((x) => x.code === c);
  const code = [h.c, LS.getItem("omp.cinema"), st.cinemas.default, "OMP_MAHO"].find(known) || st.cinemas.cinemas[0]?.code;
  await loadCinema(code);
  syncSeen({ add: [...st.seen] });
  if (manage && st.cinemas.notify) openNotify(manage);
}

main();
