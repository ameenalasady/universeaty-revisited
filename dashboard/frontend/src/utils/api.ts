export const API_BASE =
  import.meta.env.DEV && import.meta.env.VITE_DASHBOARD_API_URL
    ? import.meta.env.VITE_DASHBOARD_API_URL
    : import.meta.env.DEV
      ? "http://192.168.0.43:8085"
      : "";

/** "term_ended" is a pending watch whose term is over, so its seats aren't checked */
export type WatchStatus = "pending" | "term_ended" | "notified" | "error" | "cancelled";

/** What an alert goes to. "both" is an email address and a phone number. */
export type WatchContact = "email" | "phone" | "both";

export interface DailyPoint {
  date: string;
  snapshots: number;
  open_snapshots: number;
  created: number;
  notified: number;
}

export interface DbOverview {
  total_watches: number;
  status_counts: Record<WatchStatus, number>;
  pending_contacts: Record<WatchContact, number>;
  watched_courses: number;
  unique_users: number;
  phone_only_users: number;
  terms_with_watches: number;
  course_offerings: number;
  total_snapshots: number;
  snapshots_24h: number;
  openings_7d: number;
  notified_24h: number;
  created_24h: number;
  auth_tokens_24h: number;
  auth_tokens_7d: number;
  oldest_pending_at: string | null;
  daily_series: DailyPoint[];
}

export interface TopCourse {
  course_code: string;
  watch_count: number;
  users: number;
  notified: number;
  pending: number;
}

export interface TopOpening {
  course_code: string;
  openings: number;
}

export interface TopUser {
  /** null for someone with only a phone number, who phone_id then tells apart */
  email: string | null;
  phone_id: string | null;
  phone_digits: string | null;
  watch_count: number;
  notified: number;
}

export interface TermStat {
  term_id: string;
  name: string;
  finished: boolean;
  watch_count: number;
}

export interface DbTop {
  top_courses: TopCourse[];
  top_openings: TopOpening[];
  top_users: TopUser[];
  terms: TermStat[];
}

export interface WatchRow {
  id: number;
  term_id: string;
  term_name: string;
  course_code: string;
  section_key: string;
  section_display: string;
  email: string | null;
  /** The last two digits. The number is deleted when the watch is over. */
  phone_digits: string | null;
  contact: WatchContact;
  status: WatchStatus;
  created_at: string;
  last_checked_at: string | null;
  notified_at: string | null;
  notify_fail_count: number;
  last_notify_attempt_at: string | null;
}

export interface WatchPage {
  watches: WatchRow[];
  total: number;
  page: number;
  pages: number;
  limit: number;
}

export interface ServiceInfo {
  active_state: string;
  sub_state: string;
  pid: number;
  memory_mb: number;
  uptime: string;
  uptime_seconds: number | null;
}

export interface UsageInfo {
  total_mb: number;
  used_mb: number;
  free_mb: number;
  percent: number;
}

export interface StatusPayload {
  timestamp: string;
  cpu_temp: number;
  cpu_load: string;
  pi_uptime: string;
  ram: UsageInfo;
  disk: UsageInfo;
  service: ServiceInfo;
  dashboard_service: ServiceInfo;
  db_size_mb: number;
  log_size_mb: number;
}

export interface LogStats {
  requests: {
    total: number;
    statuses: Record<string, number>;
    errors_4xx: number;
    errors_5xx: number;
    p95_ms: number | null;
  };
  lines_per_hour: { start: number; lines: number }[];
}

export type HealthLevel = "ok" | "warning" | "error" | "off";

export interface SeatChecks {
  level: HealthLevel;
  reason: "late" | "many_missed" | "some_missed" | "missed_earlier" | null;
  last: {
    at: number;
    seconds: number;
    failed: boolean;
    groups: number;
    groups_fetched: number;
    courses: number;
    courses_covered: number;
  } | null;
  average_seconds: number | null;
  longest_seconds: number | null;
  windows: {
    hours: number;
    checks: number;
    ended_early: number;
    groups: number;
    groups_missed: number;
    courses_missed_share: number | null;
  }[];
  by_hour: { start: number; checks: number; courses_missed_share: number | null }[];
}

export interface EmailHealth {
  level: HealthLevel;
  /** No provider takes emails now */
  stopped: boolean;
  /** How many of the providers alerts skip now. If it is all of them, the backup is left. */
  passed: number;
  /** In the order of use, without the backup */
  providers: {
    name: string | null;
    limit: number;
    alert_limit: number;
    used: number;
    alerts: number;
    codes: number;
    resets_at: number;
    paused_until: number | null;
    /** Why alerts don't go through it now, or null if they can */
    skipped: "daily_share_used" | "paused" | "last_email" | null;
  }[];
  backup: { name: string; alerts: number; codes: number; paused_until: number | null };
  last_sent_at: number | null;
  alerts_not_sent: number;
  problem_count: number;
  problems: { at: number; text: string }[];
}

export interface TextHealth {
  state: "on" | "paused" | "used_up" | "daily_limit" | "off";
  level: HealthLevel;
  off_reason: string | null;
  paused_until: number | null;
  nearly_out: boolean;
  balance: { dollars: number; at: number } | null;
  min_balance: number;
  budget: number;
  spent: number;
  texts_left: number;
  days_left: number | null;
  last_24h: { alerts: number; alert_limit: number };
  /** Codes are for signing in by phone, which ended in January 2027 */
  per_day: { date: string; alerts: number; codes: number }[];
  /** Pending watches that a text is the only alert for */
  only_by_text: number;
  problem_count: number;
  problems: {
    at: number;
    kind: "alert" | "removed";
    to: string | null;
    reason: string;
  }[];
}

export interface TextsNotSetUp {
  state: "not_set_up";
  level: HealthLevel;
  off_reason: string | null;
}

export interface Health {
  seat_checks: SeatChecks;
  /** These two are null if the database can't be read, and then there is an error */
  email: EmailHealth | null;
  texts: TextHealth | TextsNotSetUp | null;
  error: string | null;
}

async function getJson<T>(path: string): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`);
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new Error(body?.error ?? `Request failed with status ${res.status}`);
  }
  return res.json() as Promise<T>;
}

export function fetchStatus(): Promise<StatusPayload> {
  return getJson<StatusPayload>("/api/status");
}

export function fetchDbOverview(): Promise<DbOverview> {
  return getJson<DbOverview>("/api/db/overview");
}

export function fetchDbTop(): Promise<DbTop> {
  return getJson<DbTop>("/api/db/top");
}

export function fetchLogStats(): Promise<LogStats> {
  return getJson<LogStats>("/api/logs/stats");
}

export function fetchHealth(): Promise<Health> {
  return getJson<Health>("/api/health");
}

export interface WatchQuery {
  page?: number;
  limit?: number;
  search?: string;
  status?: WatchStatus | "";
  contact?: WatchContact | "";
  term?: string;
}

export function fetchWatches(query: WatchQuery): Promise<WatchPage> {
  const params = new URLSearchParams();
  params.set("page", String(query.page ?? 1));
  params.set("limit", String(query.limit ?? 25));
  if (query.search) params.set("search", query.search);
  if (query.status) params.set("status", query.status);
  if (query.contact) params.set("contact", query.contact);
  if (query.term) params.set("term", query.term);
  return getJson<WatchPage>(`/api/db/watches?${params.toString()}`);
}

export async function restartScraperService(): Promise<void> {
  const res = await fetch(`${API_BASE}/api/service/restart`, { method: "POST" });
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new Error(body?.message ?? `Restart failed with status ${res.status}`);
  }
}

export function getLogsStreamUrl(): string {
  return `${API_BASE}/api/logs/stream`;
}
