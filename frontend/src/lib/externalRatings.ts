// Selectable rating sources (Settings -> Display -> Rating sources).
//
// Any combination of TMDB / IMDb / Rotten Tomatoes (audience + critics) /
// Metacritic / Letterboxd / Trakt can be shown together. External values
// come through the backend (/external-ratings), which caches one row per
// title in the external_ratings table (MDBList, or OMDb when only an OMDb
// key is set - OMDb has no RT audience score). Pages render the badges
// server-side from a per-request map of cached values, and
// /external-ratings-client.js fills in titles that aren't cached yet (and
// badges drawn by client-side scripts) as they scroll into view.
import { api } from "./api";
import { ratingSourceIconHtml } from "./ratingSourceIcons";

export type RatingSource = "tmdb" | "imdb" | "tomatometer" | "popcornmeter" | "metacritic" | "letterboxd" | "trakt";
export type ExtSource = Exclude<RatingSource, "tmdb">;
type Fmt = "pct" | "dec1" | "int";

export const SOURCE_META: Record<ExtSource, { name: string; fmt: Fmt }> = {
  imdb:         { name: "IMDb", fmt: "dec1" },
  tomatometer:  { name: "Rotten Tomatoes Tomatometer", fmt: "pct" },
  popcornmeter: { name: "Rotten Tomatoes Popcornmeter", fmt: "pct" },
  metacritic:   { name: "Metacritic", fmt: "int" },
  letterboxd:   { name: "Letterboxd", fmt: "dec1" },
  trakt:        { name: "Trakt", fmt: "pct" },
};

export const SOURCE_OPTIONS: { value: RatingSource; label: string }[] = [
  { value: "tmdb", label: "TMDB" },
  { value: "imdb", label: "IMDb" },
  { value: "tomatometer", label: "Rotten Tomatoes – Tomatometer (critics)" },
  { value: "popcornmeter", label: "Rotten Tomatoes – Popcornmeter (audience)" },
  { value: "metacritic", label: "Metacritic" },
  { value: "letterboxd", label: "Letterboxd" },
  { value: "trakt", label: "Trakt" },
];

export function formatValue(source: ExtSource, value: number): string {
  const fmt = SOURCE_META[source].fmt;
  if (fmt === "pct") return `${Math.round(value)}%`;
  if (fmt === "int") return String(Math.round(value));
  return value.toFixed(1);
}

/** Trusted inline marks shared by detail pages, SSR badges and client bootstrap. */
export function prefixHtml(source: ExtSource): string {
  return ratingSourceIconHtml(source);
}

const escapeHtml = (s: string) =>
  s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");

export const TMDB_STAR_HTML = (rating: string) =>
  `<span class="text-yellow-400 inline-flex items-center gap-1"><span class="leading-none">★</span>${escapeHtml(String(rating))}</span>`;

/** Keys are "m"/"s" + numeric TMDB id; anything else must never reach a fetch path. */
export const isValidRatingKey = (key: unknown): key is string => typeof key === "string" && /^[ms]\d{1,12}$/.test(key);
export const SEPARATOR_HTML = `<span class="ext-sep w-px h-3 bg-zinc-600 mx-0.5"></span>`;

/** Inner HTML of the external part of a badge: value, "–" when MDBList has none, "…" while loading. */
export function extPartHtml(source: ExtSource, value: number | null, pending = false): string {
  const meta = SOURCE_META[source];
  const text = pending ? "…" : value == null ? "–" : formatValue(source, value);
  const cls = pending ? "text-white/70 animate-pulse" : "text-white";
  return `<span class="ext-rt inline-flex items-center gap-1 ${cls}" title="${meta.name}"><span class="sr-only">${meta.name} </span>${prefixHtml(source)}${text}</span>`;
}

export const ALL_SOURCES: RatingSource[] = ["tmdb", "imdb", "popcornmeter", "tomatometer", "metacritic", "letterboxd", "trakt"];

/** Selected sources from settings, translating the legacy single-source pair. */
export function selectedSources(settings: any): RatingSource[] {
  const raw = settings?.rating_sources;
  if (Array.isArray(raw)) {
    const picked = new Set(raw.filter((s: string) => ALL_SOURCES.includes(s as RatingSource)));
    return ALL_SOURCES.filter((s) => picked.has(s));
  }
  const legacy = settings?.rating_source;
  if (!legacy || legacy === "tmdb" || !(legacy in SOURCE_META)) return ["tmdb"];
  return settings?.rating_show_tmdb ? ["tmdb", legacy as RatingSource] : [legacy as RatingSource];
}

export interface RatingContext {
  /** All selected sources in display order (may include "tmdb"). */
  sources: RatingSource[];
  /** Legacy single-source fields: first external source + its values. */
  source: ExtSource;
  showTmdb: boolean;
  values: Record<string, number>;
  valuesBySource: Record<string, Record<string, number>>;
  stale: string[];
  missing: Set<string>;
  missingBySource: Record<string, Set<string>>;
}

// Share one lookup across posters in a request. Never reuse user preferences
// across navigations: Settings can change the selected sources.
const mapCache = new WeakMap<App.Locals, Promise<RatingContext | null>>();

/** Null when only TMDB is selected (the default) - callers render as before. */
export function ratingContext(locals: App.Locals): Promise<RatingContext | null> {
  const sources = selectedSources(locals.settings);
  const token: string | undefined = locals.token;
  const ext = sources.filter((s): s is ExtSource => s !== "tmdb");
  if (!token || ext.length === 0) {
    // Empty selection = show no rating badge at all.
    if (token && sources.length === 0) {
      return Promise.resolve({
        sources, source: "imdb", showTmdb: false, values: {}, valuesBySource: {},
        stale: [], missing: new Set(), missingBySource: {},
      });
    }
    return Promise.resolve(null);
  }
  const hit: Promise<RatingContext | null> | undefined = mapCache.get(locals);
  if (hit) return hit;
  const ctx: Promise<RatingContext | null> = api.externalRatings.map(token)
    .then((m) => {
      const picked: RatingSource[] = Array.isArray(m.sources) && m.sources.length
        ? ALL_SOURCES.filter((s) => m.sources.includes(s)) : sources;
      const pickedExt = picked.filter((s): s is ExtSource => s !== "tmdb");
      if (pickedExt.length === 0) return null;
      const valuesBySource = m.values_by_source ?? { [pickedExt[0]]: m.values ?? {} };
      const missingBySource: Record<string, Set<string>> = {};
      for (const s of pickedExt) {
        missingBySource[s] = new Set(m.missing_by_source?.[s] ?? (s === pickedExt[0] ? m.missing ?? [] : []));
      }
      return {
        sources: picked, source: pickedExt[0], showTmdb: picked.includes("tmdb"),
        values: valuesBySource[pickedExt[0]] ?? {}, valuesBySource,
        stale: m.stale ?? [], missing: missingBySource[pickedExt[0]], missingBySource,
      };
    })
    .catch(() => null);
  mapCache.set(locals, ctx);
  return ctx;
}

/** "m123" / "s45" - the key format of the map. */
export function shortKey(kind: "movie" | "show", id: number | string): string {
  return (kind === "movie" ? "m" : "s") + id;
}

/** Which title a poster's rating belongs to: shows, seasons and episodes use the show. */
export function cardTarget(item: { type?: string; tmdb_id?: number | null; show_tmdb_id?: number | null }):
  { kind: "movie" | "show"; id: number } | null {
  if (item.type === "movie" && item.tmdb_id) return { kind: "movie", id: item.tmdb_id };
  if (item.type === "series" || item.type === "episode") {
    const id = item.show_tmdb_id || (item.type === "series" ? item.tmdb_id : null);
    return id ? { kind: "show", id } : null;
  }
  return null;
}

/**
 * Inner HTML for a poster badge, or null to keep the original TMDB badge.
 * Compact by design: icon + value per source, thin separators, and the
 * pill wraps (see MediaCard) instead of overflowing narrow posters.
 * Sources MDBList/OMDb has no value for are omitted when another source
 * has one; a lone missing source keeps the old "src –" / TMDB fallback.
 */
export function cardBadgeHtml(ctx: RatingContext, tmdbRating: string | null, key: string | null): string | null {
  if (ctx.sources.length === 0) return "";
  if (!key) return null;
  const parts: string[] = [];
  const extSources = ctx.sources.filter((s): s is ExtSource => s !== "tmdb");
  let anyValue = false;
  let anyPending = false;
  for (const source of extSources) {
    const value = ctx.valuesBySource[source]?.[key];
    if (value !== undefined) { parts.push(extPartHtml(source, value)); anyValue = true; }
    else if (!ctx.missingBySource[source]?.has(key)) { parts.push(extPartHtml(source, null, true)); anyPending = true; }
  }
  if (!anyValue && !anyPending) {
    // No external value at all: TMDB alone, or "src –" without a TMDB rating.
    if (!tmdbRating) return extPartHtml(extSources[0], null);
    return ctx.showTmdb
      ? TMDB_STAR_HTML(tmdbRating) + SEPARATOR_HTML + extPartHtml(extSources[0], null)
      : TMDB_STAR_HTML(tmdbRating);
  }
  if (ctx.showTmdb && tmdbRating) parts.unshift(TMDB_STAR_HTML(tmdbRating));
  return parts.join(SEPARATOR_HTML);
}
