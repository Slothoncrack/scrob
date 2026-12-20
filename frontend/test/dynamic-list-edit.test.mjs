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

test("collecting an edit preserves API-only filters", async () => {
  const lib = await read("src", "lib", "dynamicListForm.ts");
  // base filters are spread first, form fields override them
  assert.match(lib, /\.\.\.base,\n    media_type:/);
  // FastAPI validation detail arrays are surfaced, not swallowed
  assert.match(lib, /Array\.isArray\(detail\)/);
});
