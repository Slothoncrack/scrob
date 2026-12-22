import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (...p) => readFile(path.join(root, ...p), "utf8");

// BEL-82: a client-rendered card without a TMDB score must still carry the
// .ext-rate element so external-ratings-client.js can fill in the chosen source.
for (const file of [["src", "pages", "index.astro"], ["src", "pages", "next-up.astro"], ["src", "pages", "list", "[id].astro"]]) {
  test(`${file.slice(2).join("/")} always renders .ext-rate, hidden when TMDB score is absent`, async () => {
    const src = await read(...file);
    assert.doesNotMatch(src, /\$\{rating \? `<div[^`]*ext-rate/, "ext-rate must not be conditional on rating");
    const m = src.match(/<div [^\n]*class="ext-rate \$\{rating \? '' : 'hidden '\}[^\n]*<\/div>/);
    assert.ok(m, "ext-rate div hidden only when no TMDB rating");
    assert.match(m[0], /\$\{rating \? `<span class="text-xs leading-none">★<\/span> \$\{esc\(rating\)\}` : ''\}/, "TMDB star stays escaped");
  });
}

test("client script reveals hidden badges when rendering", async () => {
  const js = await read("public", "external-ratings-client.js");
  assert.match(js, /classList\.remove\("text-yellow-400", "hidden"\)/);
});

test("rating source checkboxes use a border visible in the light theme", async () => {
  const src = await read("src", "pages", "settings.astro");
  const i = src.indexOf('id="rating-sources-group"');
  assert.ok(i >= 0, "multi-select rating sources group present");
  const tag = src.slice(i, i + 600);
  assert.match(tag, /rating-source-checkbox/);
  assert.match(tag, /border-zinc-600/);
});

test("poster rating pill reserves room for the top-right overlay button", async () => {
  // Jonas screenshot 2026-12-22: multi-source pill ran under the trash
  // button on 2-column mobile list cards. Every badge variant must cap
  // its width at calc(100% - 3rem): left offset + 28px button + gap.
  for (const file of [
    ["src", "components", "MediaCard.astro"],
    ["src", "pages", "index.astro"],
    ["src", "pages", "next-up.astro"],
    ["src", "pages", "list", "[id].astro"],
    ["public", "external-ratings-client.js"],
  ]) {
    const src = await read(...file);
    assert.match(src, /ext-rate[^"]*max-w-\[calc\(100%-3rem\)\]|max-w-\[calc\(100%-3rem\)\]/, `${file.join("/")} badge reserves button space`);
    assert.doesNotMatch(src, /max-w-\[calc\(100%-1rem\)\]/, `${file.join("/")} no full-width badge`);
  }
});
