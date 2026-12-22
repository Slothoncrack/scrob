import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

import { ratingsStatusLines } from "../src/lib/ratingsStatus.ts";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const labels = {
  rate_limited: ({ service, time }) => `${service} rate-limited — ratings retry after ${time}.`,
  daily_limit: ({ service, time }) => `${service} daily limit reached — ratings retry after ${time}.`,
  invalid_key: ({ service, time }) => `${service} API key rejected — check the key; ratings retry after ${time}.`,
};
const fmt = (iso) => iso.slice(11, 16);

test("paused services produce one line each, ok services none", () => {
  const lines = ratingsStatusLines([
    { service: "mdblist", label: "MDBList", state: "paused", reason: "daily_limit", paused_until: "2026-12-22T23:45:00Z", last_occurrence: "2026-12-22T22:45:00Z" },
    { service: "omdb", label: "OMDb", state: "ok", reason: null, paused_until: null, last_occurrence: null },
  ], labels, fmt);
  assert.deepEqual(lines, ["MDBList daily limit reached — ratings retry after 23:45."]);
});

test("invalid key and rate-limited reasons render; garbage input is empty", () => {
  assert.deepEqual(ratingsStatusLines([
    { service: "omdb", label: "OMDb", state: "paused", reason: "invalid_key", paused_until: "2026-12-22T23:45:00Z" },
  ], labels, fmt), ["OMDb API key rejected — check the key; ratings retry after 23:45."]);
  assert.deepEqual(ratingsStatusLines(null, labels, fmt), []);
  assert.deepEqual(ratingsStatusLines(undefined, labels, fmt), []);
  assert.deepEqual(ratingsStatusLines([{ state: "paused", reason: "bogus" }], labels, fmt), []);
});

test("settings page wires the status endpoint and all locales have the strings", async () => {
  const page = await readFile(path.join(frontendRoot, "src", "pages", "settings.astro"), "utf8");
  assert.match(page, /id="ratings-service-status"/);
  assert.match(page, /\/api\/proxy\/external-ratings\/status/);
  assert.match(page, /ratingsStatusLines/);
  for (const lang of ["en", "es-ES", "fr", "pt-PT"]) {
    const messages = JSON.parse(await readFile(path.join(frontendRoot, "messages", `${lang}.json`), "utf8"));
    for (const key of [
      "settings_display_ratings_status_rate_limited",
      "settings_display_ratings_status_daily_limit",
      "settings_display_ratings_status_invalid_key",
    ]) {
      assert.match(messages[key] ?? "", /\{service\}.*\{time\}/, `${lang} ${key}`);
    }
  }
});
