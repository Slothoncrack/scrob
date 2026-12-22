// Selectable rating sources - client side.
//
// Loaded right after /external-ratings.js (which sets window.__extRatings)
// and only when the user selected an external source. It
//  - re-renders poster badges drawn by client-side scripts (Trending, Next
//    Up, lists) from the cached values, before they are painted;
//  - fetches titles that aren't cached yet (or are older than a day) when
//    their poster scrolls into view, at most 4 requests at a time.
// Badges stay compact: icon + value per selected source, thin separators,
// wrapping inside the pill on narrow posters.
(() => {
  const D = window.__extRatings;
  if (!D || window.__extRatingsStarted) return;
  window.__extRatingsStarted = true;

  // Legacy single-source bootstrap shape (cached pages/scripts).
  if (!D.sources && D.source) {
    D.sources = (D.showTmdb ? ["tmdb"] : []).concat([D.source]);
    D.valuesBySource = { [D.source]: D.values || {} };
    D.missingBySource = { [D.source]: D.missing || [] };
    D.meta = { [D.source]: D.meta };
  }
  const extSources = (D.sources || []).filter((s) => s !== "tmdb");
  if (!extSources.length) return;
  const values = {};   // source -> {key: value}
  const missing = {};  // source -> Set(key)
  for (const s of extSources) {
    values[s] = Object.assign({}, (D.valuesBySource || {})[s]);
    missing[s] = new Set((D.missingBySource || {})[s] || []);
  }
  const stale = new Set(D.stale || []);
  const inflight = new Map();
  let active = 0;
  const waiting = [];
  const slot = () => (active < 4 ? (active++, Promise.resolve()) : new Promise((r) => waiting.push(() => { active++; r(); })));
  const release = () => { active--; const next = waiting.shift(); if (next) next(); };

  const fmt = (source, v) => {
    const f = D.meta[source].fmt;
    return f === "pct" ? Math.round(v) + "%" : f === "int" ? String(Math.round(v)) : Number(v).toFixed(1);
  };
  const escHtml = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const star = (r) => '<span class="text-yellow-400 inline-flex items-center gap-1"><span class="leading-none">★</span>' + escHtml(r) + "</span>";
  const sep = '<span class="ext-sep w-px h-3 bg-zinc-600 mx-0.5"></span>';
  const ext = (source, text, pending) =>
    '<span class="ext-rt inline-flex items-center gap-1 ' + (pending ? "text-white/70 animate-pulse" : "text-white") +
    '" title="' + escHtml(D.meta[source].name) + '"><span class="sr-only">' + escHtml(D.meta[source].name) + ' </span>' + D.meta[source].prefix + text + "</span>";

  function badgeHtml(tmdb, key) {
    const parts = [];
    let anyValue = false, anyPending = false;
    for (const s of extSources) {
      if (values[s][key] !== undefined) { parts.push(ext(s, fmt(s, values[s][key]))); anyValue = true; }
      else if (!missing[s].has(key)) { parts.push(ext(s, "…", true)); anyPending = true; }
    }
    if (!anyValue && !anyPending) {
      if (!tmdb) return ext(extSources[0], "–");
      return D.showTmdb ? star(tmdb) + sep + ext(extSources[0], "–") : star(tmdb);
    }
    if (D.showTmdb && tmdb) parts.unshift(star(tmdb));
    return parts.join(sep);
  }
  const stateFor = (key) =>
    extSources.some((s) => values[s][key] === undefined && !missing[s].has(key)) ? "pending" : "done";

  function keyFor(b) {
    if (b.dataset.extKey) return b.dataset.extKey;
    if (b.dataset.extKind && b.dataset.extId) return (b.dataset.extKind === "movie" ? "m" : "s") + b.dataset.extId;
    const card = b.closest("[data-card]");
    if (!card) return "";
    const t = card.dataset.mediaType;
    if (t === "movie" && card.dataset.tmdbId) return "m" + card.dataset.tmdbId;
    if (t === "series" || t === "episode") {
      const id = card.dataset.showTmdbId || (t === "series" ? card.dataset.tmdbId : "");
      return id ? "s" + id : "";
    }
    return "";
  }

  function tmdbFor(b) {
    if (b.dataset.tmdbRating !== undefined) return b.dataset.tmdbRating;
    const m = (b.textContent || "").match(/★\s*(\d+(?:[.,]\d+)?)/);
    b.dataset.tmdbRating = m ? m[1] : "";
    return b.dataset.tmdbRating;
  }

  function render(b, key) {
    const tmdb = tmdbFor(b);
    b.classList.remove("text-yellow-400", "hidden");
    // Client-drawn badges may still carry the fixed-height single-rating pill.
    if (b.classList.add) b.classList.add("flex", "flex-wrap", "max-w-[calc(100%-1rem)]");
    b.classList.remove("h-5");
    b.innerHTML = badgeHtml(tmdb, key);
    return stateFor(key);
  }

  const validKey = (k) => typeof k === "string" && /^[ms]\d{1,12}$/.test(k);

  function fetchTitle(key) {
    if (!validKey(key)) return Promise.resolve();
    if (!inflight.has(key)) {
      const path = (key[0] === "m" ? "movie/" : "show/") + key.slice(1);
      inflight.set(key, slot().then(() =>
        fetch("/api/proxy/external-ratings/" + path, { credentials: "same-origin" })
          .then((r) => (r.ok ? r.json() : null))
          .then((d) => {
            if (!d) return;
            for (const s of extSources) {
              const entry = d.ratings && d.ratings[s];
              if (entry && entry.value != null) { values[s][key] = entry.value; missing[s].delete(key); }
              else { delete values[s][key]; missing[s].add(key); }
            }
            stale.delete(key);
          })
          .catch(() => {})
          .finally(release)));
    }
    return inflight.get(key);
  }

  const io = new IntersectionObserver((entries) => {
    for (const e of entries) {
      if (!e.isIntersecting) continue;
      const b = e.target;
      io.unobserve(b);
      const key = b.dataset.extKeyResolved;
      fetchTitle(key).then(() => {
        // Unchanged pending after a failed request: fall back rather than spin forever.
        for (const s of extSources) {
          if (values[s][key] === undefined && !missing[s].has(key)) missing[s].add(key);
        }
        render(b, key);
      });
    }
  }, { rootMargin: "400px" });

  function handle(b) {
    if (b.dataset.extSeen) return;
    b.dataset.extSeen = "1";
    const key = keyFor(b);
    if (!validKey(key)) return;
    b.dataset.extKeyResolved = key;
    // Server-rendered badges are already right; client-drawn ones (still the plain ★) are re-rendered now.
    const state = b.querySelector(".ext-rt") ? stateFor(key) : render(b, key);
    if (state === "pending" || stale.has(key) || b.dataset.extStale) io.observe(b);
  }

  const scan = () => document.querySelectorAll(".ext-rate:not([data-ext-seen])").forEach(handle);
  new MutationObserver(scan).observe(document.documentElement, { childList: true, subtree: true });
  document.addEventListener("DOMContentLoaded", scan);
  scan();
})();
