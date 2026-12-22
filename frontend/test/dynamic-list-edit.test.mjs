import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (...parts) => readFile(path.join(frontendRoot, ...parts), "utf8");

// Editing a dynamic list must expose its filters pre-filled and save them
// through PUT /lists/{id}/dynamic, without resetting API-only filter fields
// (the endpoint replaces the stored filters wholesale).
test("edit dialog wires dynamic filter editing", async () => {
  const page = await read("src", "pages", "list", "[id].astro");
  assert.match(page, /<DynamicListFilterFields prefix="edit-dynamic" \/>/);
  assert.match(page, /data-dynamic-config=\{JSON\.stringify\(list\.dynamic\)\}/);
  assert.match(page, /prefillDynamicFilterForm\('edit-dynamic', editDynamicConfig\)/);
  assert.match(page, /method: 'PUT'/);
  assert.match(page, /collectDynamicFilters\('edit-dynamic', editDynamicConfig\.filters \|\| \{\}\)/);
  // name/description/privacy editing still goes through the PATCH first
  assert.ok(page.indexOf("method: 'PATCH'") < page.indexOf("method: 'PUT'"));
});

test("create modal and edit dialog share the filter fields", async () => {
  const lists = await read("src", "pages", "lists.astro");
  assert.match(lists, /<DynamicListFilterFields prefix="dynamic" \/>/);
  assert.match(lists, /collectDynamicFilters\('dynamic'\)/);
  const fields = await read("src", "components", "DynamicListFilterFields.astro");
  for (const field of ["media-type", "genres", "exclude-genres", "min-rating", "sort", "limit", "interval", "exclude-watched"]) {
    assert.ok(fields.includes(`\${prefix}-${field}`), `field ${field} is prefix-namespaced`);
  }
});

test("watchable-at-home toggle maps to release types 4/5/6", async () => {
  const fields = await read("src", "components", "DynamicListFilterFields.astro");
  assert.ok(fields.includes("${prefix}-watchable-at-home"), "toggle is prefix-namespaced");
  assert.match(fields, /list_dynamic_watchable_at_home/);
  const lib = await read("src", "lib", "dynamicListForm.ts");
  assert.match(lib, /WATCHABLE_AT_HOME_RELEASE_TYPES = \[4, 5, 6\]/);
  // prefill: toggle on only for the exact [4,5,6] set (any order)
  assert.match(lib, /watchableAtHome\.checked = isWatchableAtHome\(f\.release_types\)/);
  // collect goes through releaseTypesForToggle with the stored base filters,
  // so an API-set release_types combination survives an untouched toggle
  assert.match(lib, /release_types: releaseTypesForToggle\(/);
  assert.match(lib, /isWatchableAtHome\(base\.release_types\) \? \[\] : \[\.\.\.\(base\.release_types \|\| \[\]\)\]/);
  // movies only: series never carry release_types
  assert.match(lib, /if \(mediaType !== 'movie'\) return \[\];/);
  for (const locale of ["en.json", "es-ES.json", "fr.json", "pt-PT.json"]) {
    const messages = JSON.parse(await read("messages", locale));
    assert.ok(messages.list_dynamic_watchable_at_home, `${locale} has watchable-at-home label`);
    assert.ok(messages.list_dynamic_watchable_at_home_hint, `${locale} has watchable-at-home hint`);
  }
});

test("collecting an edit preserves API-only filters", async () => {
  const lib = await read("src", "lib", "dynamicListForm.ts");
  // base filters are spread first, form fields override them
  assert.match(lib, /\.\.\.base,\n    media_type:/);
  // FastAPI validation detail arrays are surfaced, not swallowed
  assert.match(lib, /Array\.isArray\(detail\)/);
});

test("external rating minimums are wired through prefill and collect", async () => {
  const fields = await read("src", "components", "DynamicListFilterFields.astro");
  assert.ok(fields.includes("${prefix}-min-imdb-rating"), "IMDb minimum field is prefix-namespaced");
  assert.ok(fields.includes("${prefix}-min-rt-audience"), "RT audience minimum field is prefix-namespaced");
  assert.match(fields, /list_dynamic_external_ratings_hint/);
  const lib = await read("src", "lib", "dynamicListForm.ts");
  assert.match(lib, /setValue\(`\$\{prefix\}-min-imdb-rating`, f\.min_imdb_rating\)/);
  assert.match(lib, /setValue\(`\$\{prefix\}-min-rt-audience`, f\.min_rt_audience\)/);
  assert.match(lib, /min_imdb_rating: num\(`\$\{prefix\}-min-imdb-rating`\)/);
  assert.match(lib, /min_rt_audience: num\(`\$\{prefix\}-min-rt-audience`\)/);
  for (const locale of ["en.json", "es-ES.json", "fr.json", "pt-PT.json"]) {
    const messages = JSON.parse(await read("messages", locale));
    assert.ok(messages.list_dynamic_min_imdb_rating, `${locale} has IMDb minimum label`);
    assert.ok(messages.list_dynamic_min_rt_audience, `${locale} has RT audience minimum label`);
    assert.ok(messages.list_dynamic_external_ratings_hint, `${locale} has external ratings hint`);
  }
});
