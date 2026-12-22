// Shared wiring for the dynamic-list filter form, used by the create modal
// (lists.astro, prefix "dynamic") and the edit dialog (list/[id].astro,
// prefix "edit-dynamic"). Field ids are `${prefix}-<field>` and checkbox
// groups are named `${prefix}-genre` / `${prefix}-exclude-genre` /
// `${prefix}-award`; DynamicListFilterFields.astro renders that markup.
//
// The PUT /lists/{id}/dynamic endpoint replaces the stored filters
// wholesale, so collecting an edit must start from the list's current
// filters: fields the form does not expose (crew ids, monetization types,
// TV status, ...) are API-only and would otherwise be reset to defaults
// on every save.

export const DYNAMIC_GENRES: Record<string, string[]> = {
  movie: ['Action', 'Adventure', 'Animation', 'Comedy', 'Crime', 'Documentary', 'Drama', 'Family', 'Fantasy', 'History', 'Horror', 'Music', 'Mystery', 'Romance', 'Science Fiction', 'Thriller', 'War', 'Western'],
  series: ['Action & Adventure', 'Animation', 'Comedy', 'Crime', 'Documentary', 'Drama', 'Family', 'Kids', 'Mystery', 'News', 'Reality', 'Sci-Fi & Fantasy', 'Soap', 'Talk', 'War & Politics', 'Western'],
};

// "Watchable at home" (movies only): TMDB release types digital (4),
// physical (5) and TV (6), with no region pin, so a release anywhere in
// the world counts and theater-only titles (types 1-3) are excluded.
export const WATCHABLE_AT_HOME_RELEASE_TYPES = [4, 5, 6];

export function isWatchableAtHome(releaseTypes: unknown): boolean {
  if (!Array.isArray(releaseTypes)) return false;
  const sorted = [...releaseTypes].sort((a, b) => a - b);
  return sorted.length === WATCHABLE_AT_HOME_RELEASE_TYPES.length
    && sorted.every((t, i) => t === WATCHABLE_AT_HOME_RELEASE_TYPES[i]);
}

// Toggling on sets exactly [4, 5, 6]. Toggling off clears release_types
// only when it was that exact set; any other (API-set) combination is
// preserved untouched. Series never carry release_types (movies only).
export function releaseTypesForToggle(checked: boolean, base: any = {}, mediaType = 'movie'): number[] {
  if (mediaType !== 'movie') return [];
  if (checked) return [...WATCHABLE_AT_HOME_RELEASE_TYPES];
  return isWatchableAtHome(base.release_types) ? [] : [...(base.release_types || [])];
}

export function parseIdList(value: string): number[] {
  return (value || '')
    .split(',')
    .map((v) => Number(v.trim()))
    .filter((v) => Number.isInteger(v) && v > 0);
}

function el<T extends HTMLElement = HTMLElement>(id: string): T | null {
  return document.getElementById(id) as T | null;
}

function renderGenreChips(containerId: string, mediaType: string, group: string, selected: string[] = []) {
  const container = el(containerId);
  if (!container) return;
  const genres = DYNAMIC_GENRES[mediaType] || DYNAMIC_GENRES.movie;
  container.innerHTML = genres.map((g) => `
    <label class="cursor-pointer">
      <input type="checkbox" name="${group}" value="${g}" class="sr-only peer" ${selected.includes(g) ? 'checked' : ''} />
      <span class="inline-block px-2.5 py-1 rounded-full border border-zinc-700 text-xs text-zinc-400 peer-checked:bg-blue-600 peer-checked:text-white peer-checked:border-blue-600 transition">${g}</span>
    </label>`).join('');
}

function checkedValues(group: string): string[] {
  return [...document.querySelectorAll<HTMLInputElement>(`input[name="${group}"]:checked`)].map((i) => i.value);
}

export function renderDynamicGenres(prefix: string, selected: { genres?: string[]; exclude_genres?: string[] } = {}) {
  const mediaType = el<HTMLSelectElement>(`${prefix}-media-type`)?.value || 'movie';
  renderGenreChips(`${prefix}-genres`, mediaType, `${prefix}-genre`, selected.genres || []);
  renderGenreChips(`${prefix}-exclude-genres`, mediaType, `${prefix}-exclude-genre`, selected.exclude_genres || []);
}

// Renders the genre chips for the current media type and keeps them in sync
// when it changes (TMDB has separate movie/TV genre vocabularies; selections
// that exist in both vocabularies survive the switch).
export function initDynamicFilterForm(prefix: string) {
  renderDynamicGenres(prefix);
  el<HTMLSelectElement>(`${prefix}-media-type`)?.addEventListener('change', () => {
    renderDynamicGenres(prefix, {
      genres: checkedValues(`${prefix}-genre`),
      exclude_genres: checkedValues(`${prefix}-exclude-genre`),
    });
  });
}

function setValue(id: string, value: unknown) {
  const input = el<HTMLInputElement | HTMLSelectElement>(id);
  if (input) input.value = value == null ? '' : String(value);
}

// Fills the form from a stored dynamic config (the `dynamic` object the API
// returns on a list), so the edit dialog opens with the current filters.
export function prefillDynamicFilterForm(prefix: string, config: any) {
  const f = config?.filters || {};
  setValue(`${prefix}-media-type`, f.media_type || 'movie');
  renderDynamicGenres(prefix, { genres: f.genres || [], exclude_genres: f.exclude_genres || [] });
  setValue(`${prefix}-min-rating`, f.min_rating);
  setValue(`${prefix}-min-imdb-rating`, f.min_imdb_rating);
  setValue(`${prefix}-min-rt-audience`, f.min_rt_audience);
  setValue(`${prefix}-year-from`, f.year_from);
  setValue(`${prefix}-year-to`, f.year_to);
  setValue(`${prefix}-sort`, f.sort_by || 'popularity');
  setValue(`${prefix}-limit`, f.limit ?? 50);
  setValue(`${prefix}-interval`, config?.refresh_interval_hours ?? 24);
  document.querySelectorAll<HTMLInputElement>(`input[name="${prefix}-award"]`).forEach((box) => {
    box.checked = (f.awards || []).includes(box.value);
  });
  setValue(`${prefix}-language`, f.original_language);
  setValue(`${prefix}-origin`, (f.origin_countries || [])[0]);
  setValue(`${prefix}-watch-region`, f.watch_region);
  setValue(`${prefix}-runtime-min`, f.runtime_min);
  setValue(`${prefix}-runtime-max`, f.runtime_max);
  setValue(`${prefix}-cert-country`, f.certification_country);
  setValue(`${prefix}-cert-max`, f.certification_max);
  setValue(`${prefix}-providers`, (f.watch_provider_ids || []).join(', '));
  setValue(`${prefix}-keywords`, (f.keyword_ids || []).join(', '));
  setValue(`${prefix}-cast`, (f.cast_ids || []).join(', '));
  setValue(`${prefix}-companies`, (f.company_ids || []).join(', '));
  setValue(`${prefix}-networks`, (f.network_ids || []).join(', '));
  const excludeWatched = el<HTMLInputElement>(`${prefix}-exclude-watched`);
  if (excludeWatched) excludeWatched.checked = f.exclude_watched !== false;
  const watchableAtHome = el<HTMLInputElement>(`${prefix}-watchable-at-home`);
  if (watchableAtHome) watchableAtHome.checked = isWatchableAtHome(f.release_types);
}

// Reads the form back into a filters object. `base` is the list's current
// filters when editing ({} when creating): API-only fields are carried over
// untouched, and a multi-country origin filter set via the API survives as
// long as the single-country field still shows its first entry.
export function collectDynamicFilters(prefix: string, base: any = {}) {
  const num = (id: string) => {
    const v = el<HTMLInputElement>(id)?.value;
    return v === '' || v == null ? null : Number(v);
  };
  const text = (id: string) => el<HTMLInputElement>(id)?.value.trim() || null;
  const ids = (id: string) => parseIdList(el<HTMLInputElement>(id)?.value || '');
  const origin = text(`${prefix}-origin`);
  const baseOrigins: string[] = base.origin_countries || [];
  const mediaType = el<HTMLSelectElement>(`${prefix}-media-type`)?.value || 'movie';
  return {
    ...base,
    media_type: mediaType,
    release_types: releaseTypesForToggle(
      el<HTMLInputElement>(`${prefix}-watchable-at-home`)?.checked ?? false,
      base,
      mediaType,
    ),
    genres: checkedValues(`${prefix}-genre`),
    exclude_genres: checkedValues(`${prefix}-exclude-genre`),
    min_rating: num(`${prefix}-min-rating`),
    min_imdb_rating: num(`${prefix}-min-imdb-rating`),
    min_rt_audience: num(`${prefix}-min-rt-audience`),
    year_from: num(`${prefix}-year-from`),
    year_to: num(`${prefix}-year-to`),
    awards: checkedValues(`${prefix}-award`),
    original_language: text(`${prefix}-language`),
    origin_countries: origin && origin === baseOrigins[0] && baseOrigins.length > 1
      ? baseOrigins
      : origin ? [origin] : [],
    watch_region: text(`${prefix}-watch-region`),
    watch_provider_ids: ids(`${prefix}-providers`),
    keyword_ids: ids(`${prefix}-keywords`),
    cast_ids: ids(`${prefix}-cast`),
    company_ids: ids(`${prefix}-companies`),
    network_ids: ids(`${prefix}-networks`),
    runtime_min: num(`${prefix}-runtime-min`),
    runtime_max: num(`${prefix}-runtime-max`),
    certification_country: text(`${prefix}-cert-country`),
    certification_max: text(`${prefix}-cert-max`),
    exclude_watched: el<HTMLInputElement>(`${prefix}-exclude-watched`)?.checked ?? true,
    sort_by: el<HTMLSelectElement>(`${prefix}-sort`)?.value || 'popularity',
    limit: num(`${prefix}-limit`) || 50,
  };
}

export function dynamicRefreshInterval(prefix: string): number {
  const v = el<HTMLInputElement>(`${prefix}-interval`)?.value;
  return v === '' || v == null ? 24 : Number(v) || 24;
}

// FastAPI validation errors arrive as `detail: [{loc, msg}, ...]`; surface
// the messages instead of a generic failure so the user can fix the field.
export function dynamicApiError(err: any, fallback: string): string {
  const detail = err?.detail;
  if (typeof detail === 'string' && detail) return detail;
  if (Array.isArray(detail)) {
    const messages = detail.map((d) => d?.msg).filter(Boolean);
    if (messages.length) return messages.join('; ');
  }
  return fallback;
}
