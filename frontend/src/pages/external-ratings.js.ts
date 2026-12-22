// Bootstrap data for /external-ratings-client.js: the user's selected rating
// sources and every cached value of each. Served as a script so the browser
// can cache it (ETag -> 304) instead of every page inlining the whole map.
import type { APIRoute } from "astro";
import { api } from "../lib/api";
import { SOURCE_META, prefixHtml, type ExtSource } from "../lib/externalRatings";
import { createHash } from "node:crypto";

export const GET: APIRoute = async ({ request, locals }) => {
  const headers: Record<string, string> = {
    "Content-Type": "application/javascript; charset=utf-8",
    "Cache-Control": "private, no-cache",
  };
  if (!locals.token) return new Response("", { headers });
  let body = "";
  try {
    const m = await api.externalRatings.map(locals.token);
    const sources = (m.sources ?? []).filter((s) => s === "tmdb" || s in SOURCE_META);
    const ext = sources.filter((s): s is ExtSource => s !== "tmdb");
    if (ext.length) {
      const meta: Record<string, { name: string; fmt: string; prefix: string }> = {};
      for (const s of ext) meta[s] = { name: SOURCE_META[s].name, fmt: SOURCE_META[s].fmt, prefix: prefixHtml(s) };
      const data = {
        sources,
        showTmdb: sources.includes("tmdb"),
        valuesBySource: m.values_by_source ?? {},
        missingBySource: m.missing_by_source ?? {},
        stale: m.stale,
        meta,
      };
      body = `window.__extRatings=${JSON.stringify(data).replace(/</g, "\\u003c")};`;
    }
  } catch {
    body = "";
  }
  const etag = `W/"${createHash("sha1").update(body).digest("base64url")}"`;
  headers.ETag = etag;
  if (request.headers.get("if-none-match") === etag) return new Response(null, { status: 304, headers });
  return new Response(body, { headers });
};
