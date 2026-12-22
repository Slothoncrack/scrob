// Rate-limit status of the external ratings services (MDBList/OMDb),
// shown in Settings -> Display. Data comes from GET /external-ratings/status.

export interface RatingsServiceStatus {
  service: string;
  label: string;
  state: "ok" | "paused";
  reason: "rate_limited" | "daily_limit" | "invalid_key" | null;
  paused_until: string | null;
  last_occurrence: string | null;
}

export interface RatingsStatusLabels {
  rate_limited: (params: { service: string; time: string }) => string;
  daily_limit: (params: { service: string; time: string }) => string;
  invalid_key: (params: { service: string; time: string }) => string;
}

/** One human line per currently-paused service; [] when everything is fine. */
export function ratingsStatusLines(
  services: RatingsServiceStatus[] | null | undefined,
  labels: RatingsStatusLabels,
  formatTime: (iso: string) => string = (iso) =>
    new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
): string[] {
  if (!Array.isArray(services)) return [];
  const lines: string[] = [];
  for (const entry of services) {
    if (!entry || entry.state !== "paused" || !entry.reason) continue;
    const label = labels[entry.reason];
    if (!label) continue;
    lines.push(label({
      service: entry.label || entry.service,
      time: entry.paused_until ? formatTime(entry.paused_until) : "",
    }));
  }
  return lines;
}
