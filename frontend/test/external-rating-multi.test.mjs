import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';

const source = await readFile(new URL('../src/lib/externalRatings.ts', import.meta.url), 'utf8');
const js = stripTypeScriptTypes(source
  .replace('import { api } from "./api";', 'const api = globalThis.__ratingMultiApi;')
  .replace('import { ratingSourceIconHtml } from "./ratingSourceIcons";', 'const ratingSourceIconHtml = (s) => `<i>${s}</i>`;'));

test('multi-select sources render together in one compact badge', async () => {
  globalThis.__ratingMultiApi = { externalRatings: { map: async () => ({
    sources: ['tmdb', 'imdb', 'popcornmeter'], source: 'imdb', show_tmdb: true,
    values: { m1: 8.3 },
    values_by_source: { imdb: { m1: 8.3, m2: 7.0 }, popcornmeter: { m1: 94 } },
    stale: [], missing: [], missing_by_source: { imdb: [], popcornmeter: ['m2'] },
  }) } };
  const { ratingContext, cardBadgeHtml, selectedSources } = await import(
    'data:text/javascript;base64,' + Buffer.from(js).toString('base64'));
  try {
    assert.deepEqual(selectedSources({ rating_sources: ['popcornmeter', 'imdb'] }), ['imdb', 'popcornmeter']);
    assert.deepEqual(selectedSources({ rating_source: 'imdb', rating_show_tmdb: true }), ['tmdb', 'imdb']);
    assert.deepEqual(selectedSources({}), ['tmdb']);
    const ctx = await ratingContext({ token: 't', settings: { rating_sources: ['tmdb', 'imdb', 'popcornmeter'] } });
    const badge = cardBadgeHtml(ctx, '7.6', 'm1');
    assert.match(badge, /★/);
    assert.match(badge, /8\.3/);
    assert.match(badge, /94%/);
    // Missing popcornmeter is omitted when IMDb has a value.
    const partial = cardBadgeHtml(ctx, '7.6', 'm2');
    assert.match(partial, /7\.0/);
    assert.doesNotMatch(partial, /–/);
  } finally {
    delete globalThis.__ratingMultiApi;
  }
});

test('list page action row wraps on mobile', async () => {
  const page = await readFile(new URL('../src/pages/list/[id].astro', import.meta.url), 'utf8');
  assert.match(page, /flex flex-wrap gap-2 min-w-0 max-w-full/);
  assert.doesNotMatch(page, /<div class="flex gap-2 shrink-0">/);
});
