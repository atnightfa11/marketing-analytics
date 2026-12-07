import axios from "axios";

export interface MetricStatistic {
  metric: string;
  value: number;
  variance: number;
  standard_error: number;
  ci80: { low: number; high: number };
  ci95: { low: number; high: number };
  has_anomaly: boolean;
}

export interface InsightItem {
  type: string;
  severity: "info" | "warning" | "success";
  label: string;
  text: string;
  metric?: string | null;
  dimension?: string | null;
  driver?: string | null;
  contribution_share?: number | null;
}

export interface InsightsResponse {
  site_id: string;
  start: string;
  end: string;
  compare_start: string;
  compare_end: string;
  metric: string;
  insights: InsightItem[];
}

export interface ForecastEntry {
  day: string;
  yhat: number;
  yhat_lower: number;
  yhat_upper: number;
}

export interface ForecastResponse {
  forecast: ForecastEntry[];
  status?: "ready" | "pending" | "insufficient_history" | "insufficient_signal" | "awaiting_data" | "stale" | "failed";
  observed_days?: number | null;
  missing_days?: number | null;
  data_through?: string | null;
  attempted_at?: string | null;
  mape: number | null;
  has_anomaly: boolean;
  z_score: number;
  anomaly_day?: string | null;
  anomaly_actual?: number | null;
  anomaly_expected?: number | null;
  trained_at?: string | null;
}

export interface AggregateWindow {
  window_start: string;
  window_end: string;
  value: number;
  variance: number;
  ci80: { low: number; high: number };
  ci95: { low: number; high: number };
}

export interface SegmentAggregateFilter {
  dimension: string;
  value: string;
}

export interface SegmentAggregateResponse {
  windows: AggregateWindow[];
  coverage_complete: boolean;
  unavailable_days: string[];
  provisional_days: string[];
  segment_version: string;
}

export interface SegmentCapabilities {
  version: string;
  combinations: string[][];
  aliases: Record<string, string>;
}

export interface BreakdownRow {
  label: string;
  value: number;
  metrics: Record<string, number>;
}

export type BreakdownMetricKey = "uniques" | "sessions" | "pageviews" | "conversions" | "revenue";

export interface BreakdownResponse {
  site_id: string;
  dimension: BreakdownDimension;
  total: number;
  primary_metric: BreakdownMetricKey;
  metric_keys: BreakdownMetricKey[];
  totals: Partial<Record<BreakdownMetricKey, number>>;
  rows: BreakdownRow[];
  truncated?: boolean;
  matched_labels?: string[] | null;
  coverage_complete?: boolean;
  status?: "complete" | "partial" | "unavailable" | "unsupported";
  unavailable_days?: string[];
  provisional_days?: string[];
  reason?: string | null;
}

export type BreakdownDimension =
  | "pages"
  | "channels"
  | "sources"
  | "source_medium"
  | "campaign"
  | "content"
  | "term"
  | "devices"
  | "countries"
  | "conversions"
  | "hour_of_day"
  | "day_of_week"
  | "hostnames";

export type TimePartingDayType = "all" | "weekday" | "weekend";

export interface SiteSettings {
  site_id: string;
  site_name: string;
  timezone: string;
  reporting_timezone?: string;
  reporting_timezone_effective_at?: string | null;
}

export interface BillingStatus {
  collection_active: boolean;
  site_id: string;
  plan: "free" | "standard" | "pro";
  display_plan: string;
  has_subscription: boolean;
  subscription_status?: string | null;
  payment_status: "ok" | "grace" | "past_due" | "downgraded";
  billing_grace_ends_at?: string | null;
  stripe_current_period_end?: string | null;
  cancel_at_period_end: boolean;
  can_manage_billing: boolean;
  is_billing_owner: boolean;
  included_sites: number;
  owned_site_count: number;
  additional_site_count: number;
  extra_site_quantity: number;
  extra_site_price_usd?: number | null;
  aggregate_retention_days?: number | null;
  can_import_historical_data: boolean;
  can_manage_anomaly_alerts: boolean;
  can_manage_site_access: boolean;
  forecast_metrics: string[];
}

export interface CheckoutSessionResponse {
  checkout_url: string;
  session_id: string;
}

export interface CapacityRequest {
  request_id: string;
  additional_millions: number;
  monthly_price_usd: number;
  status: "pending" | "completed" | "declined";
  created_at: string;
}

export interface BillingUsage {
  plan: "free" | "standard" | "pro";
  total_pageview_capacity: number | null;
  included_pageviews: number | null;
  purchased_additional_millions: number;
  additional_million_price_usd: number;
  can_request_capacity: boolean;
  ambiguous_subscriptions: boolean;
  automatic_billing: false;
  current_period: {
    period_start: string;
    period_end: string;
    period_basis: string;
    accepted_pageviews: number;
    first_recorded_at: string;
  } | null;
  pending_request: CapacityRequest | null;
}

export async function fetchBillingUsage(siteId: string, token?: string): Promise<BillingUsage> {
  return (await api.get("/api/billing/usage", { params: { site_id: siteId }, headers: authHeaders(token) })).data;
}

export async function requestPageviewCapacity(siteId: string, additionalMillions: number, token?: string): Promise<CapacityRequest> {
  return (await api.post("/api/billing/capacity-request", {
    site_id: siteId, additional_millions: additionalMillions,
  }, { headers: authHeaders(token) })).data;
}

export interface BillingPortalSessionResponse {
  portal_url: string;
  session_id: string;
}

export interface HistoricalImportResponse {
  site_id: string;
  imported_rows: number;
  reduced_days: number;
  batch_id?: number | null;
}

export interface HistoricalImportPreviewOverlap {
  day: string;
  metric: string;
  source: "live" | "historical_import";
  count: number;
}

export interface HistoricalImportPreviewResponse {
  site_id: string;
  valid: boolean;
  row_count: number;
  day_count: number;
  start_day?: string | null;
  end_day?: string | null;
  metrics: string[];
  errors: string[];
  warnings: string[];
  live_overlaps: HistoricalImportPreviewOverlap[];
  replaceable_import_overlaps: HistoricalImportPreviewOverlap[];
}

export interface HistoricalImportBatch {
  id: number;
  site_id: string;
  source: string;
  status: string;
  imported_rows: number;
  reduced_days: number;
  start_day?: string | null;
  end_day?: string | null;
  metrics: string[];
  created_by?: string | null;
  created_at: string;
  completed_at?: string | null;
  rolled_back_at?: string | null;
  error?: string | null;
  rollback_available: boolean;
}

export interface HistoricalImportHistoryResponse {
  site_id: string;
  batches: HistoricalImportBatch[];
}

export interface HistoricalImportRollbackResponse {
  site_id: string;
  batch_id: number;
  status: string;
  deleted_rows: number;
  reduced_days: number;
}

export interface SiteAccessMember {
  username: string;
  role: "owner" | "member";
  created_by?: string | null;
  created_at?: string | null;
}

export interface SiteAccessListResponse {
  site_id: string;
  members: SiteAccessMember[];
}

export interface SiteIpBlock {
  id: number;
  site_id: string;
  cidr: string;
  label?: string | null;
  created_by?: string | null;
  created_at: string;
}

export interface SiteIpBlockListResponse {
  site_id: string;
  blocks: SiteIpBlock[];
}

export interface SiteAlertSettings {
  site_id: string;
  anomaly_alerts_enabled: boolean;
  slack_enabled: boolean;
  slack_webhook_url_set: boolean;
  email_enabled: boolean;
  email_recipients: string[];
  email_delivery_configured: boolean;
  updated_at?: string | null;
}

export interface SiteAlertSettingsUpdate {
  anomaly_alerts_enabled: boolean;
  slack_enabled: boolean;
  slack_webhook_url?: string | null;
  email_enabled: boolean;
  email_recipients: string[];
}

export interface SiteGoal {
  site_id: string;
  metric: "revenue" | "conversions" | "pageviews" | "sessions" | "uniques";
  conversion_type?: string | null;
  target: number;
  period_days: number;
  repeat: "monthly";
  created_by?: string | null;
  updated_by?: string | null;
  created_at: string;
  updated_at: string;
}

export interface SiteGoalsResponse {
  site_id: string;
  goals: SiteGoal[];
}

export interface SiteHealthCheck {
  key: string;
  label: string;
  status: "ok" | "warning" | "error";
  detail: string;
  action?: string | null;
}

export interface SiteHealthResponse {
  site_id: string;
  plan: "free" | "standard" | "pro";
  overall_status: "ok" | "warning" | "error";
  lookback_minutes: number;
  recent_reports: number;
  counts_by_kind: Record<string, number>;
  last_report_at?: string | null;
  active_site_keys: number;
  detected_hostnames: string[];
  latest_reducer_status?: string | null;
  latest_reducer_day?: string | null;
  latest_reduced_at?: string | null;
  latest_standard_window_start?: string | null;
  latest_standard_published_at?: string | null;
  forecast_metrics_ready: string[];
  forecast_metrics_building: string[];
  forecast_states?: Record<string, ForecastResponse["status"]>;
  checks: SiteHealthCheck[];
}

export interface SdkInstallVerifyResponse {
  site_id: string;
  lookback_minutes: number;
  has_recent_activity: boolean;
  recent_reports: number;
  counts_by_kind: Record<string, number>;
  last_report_at?: string | null;
}

export interface DashboardSiteSummary {
  site_id: string;
  site_name: string;
  allowed_origin: string;
  plan: "free" | "standard" | "pro";
}

export interface DashboardNote {
  id: number;
  site_id: string;
  day: string;
  body: string;
  metric?: string | null;
  created_by?: string | null;
  created_at: string;
  updated_at: string;
}

const fallbackApiBase =
  typeof window !== "undefined" && window.location.hostname.endsWith("validanalytics.io")
    ? "https://api.validanalytics.io"
    : typeof window !== "undefined" && ["localhost", "127.0.0.1"].includes(window.location.hostname)
      ? `${window.location.protocol}//${window.location.hostname}:8000`
      : "http://localhost:8000";
const COOKIE_SESSION_TOKEN = "cookie-session";

const api = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL ?? fallbackApiBase,
  withCredentials: true,
});

export async function requestPasswordReset(email: string): Promise<{ message: string }> {
  return (await api.post("/api/auth/password-reset/request", { email })).data;
}

export async function confirmPasswordReset(token: string, password: string): Promise<{ message: string }> {
  return (await api.post("/api/auth/password-reset/confirm", { token, password })).data;
}

export interface SiteProvisioning {
  request_id: string;
  site_id: string;
  site_name: string;
  site_domain: string;
  status: "pending" | "complete";
  site_key?: string;
}

export async function pendingSiteSetup(): Promise<SiteProvisioning | null> {
  return (await api.get("/api/sites/provisioning")).data;
}

export async function addWebsite(payload: {
  request_id: string; site_name: string; site_domain: string; approved_monthly_increase_usd: number;
}): Promise<SiteProvisioning> {
  return (await api.post("/api/sites", payload)).data;
}

const defaultSiteId = import.meta.env.VITE_SITE_ID ?? "demo";

export function resolveActiveSiteId(explicitSiteId?: string): string {
  if (explicitSiteId?.trim()) {
    return explicitSiteId.trim();
  }
  if (typeof window !== "undefined") {
    const querySiteId = new URLSearchParams(window.location.search).get("site_id")?.trim();
    if (querySiteId) {
      return querySiteId;
    }
    const pathMatch = window.location.pathname.match(/^\/site\/([^/?#]+)/);
    if (pathMatch?.[1]) {
      return decodeURIComponent(pathMatch[1]).trim();
    }
  }
  return defaultSiteId;
}

api.interceptors.response.use(
  (res) => res,
  (err) => {
    if (err.response?.status === 401) {
      localStorage.removeItem("ma_token");
      if (typeof window !== "undefined") {
        window.dispatchEvent(new Event("valid-auth-expired"));
      }
    }
    return Promise.reject(err);
  }
);

function authHeaders(token?: string): Record<string, string> | undefined {
  if (!token || token === COOKIE_SESSION_TOKEN) return undefined;
  return { Authorization: `Bearer ${token}` };
}

export async function fetchMetrics(token?: string, siteId?: string): Promise<MetricStatistic[]> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/metrics", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data.metrics;
}

export async function fetchInsights(
  token: string | undefined,
  siteId: string | undefined,
  metric: string,
  start?: string,
  end?: string,
  compareStart?: string,
  compareEnd?: string
): Promise<InsightsResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/insights", {
    headers: authHeaders(token),
    params: {
      site_id: resolvedSiteId,
      metric,
      start,
      end,
      compare_start: compareStart,
      compare_end: compareEnd,
    },
  });
  return response.data;
}

export async function fetchForecast(token: string | undefined, metric: string, siteId?: string): Promise<ForecastResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get(`/api/forecast/${metric}`, {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  if (response.status === 204) {
    return {
      forecast: [],
      status: "pending",
      mape: Number.NaN,
      has_anomaly: false,
      z_score: 0,
      anomaly_day: null,
      anomaly_actual: null,
      anomaly_expected: null,
      trained_at: null,
    };
  }
  return response.data;
}

export async function fetchAggregate(
  metric: string,
  window: "live" | "standard",
  token?: string,
  siteId?: string,
  hostname?: string,
  start?: string,
  end?: string
): Promise<AggregateWindow[]> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/aggregate", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId, metric, window, hostname, start, end },
  });
  return response.data.windows ?? [];
}

export async function fetchSegmentAggregate(
  metric: string,
  window: "live" | "standard",
  filters: SegmentAggregateFilter[],
  token?: string,
  siteId?: string,
  start?: string,
  end?: string
): Promise<SegmentAggregateResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const params = new URLSearchParams();
  params.set("site_id", resolvedSiteId);
  params.set("metric", metric);
  params.set("window", window);
  if (start) params.set("start", start);
  if (end) params.set("end", end);
  filters.forEach((filter) => {
    params.append("filter", `${filter.dimension}:${filter.value}`);
  });
  const response = await api.get("/api/aggregate/segments", {
    headers: authHeaders(token),
    params,
  });
  return response.data;
}

export async function fetchSegmentCapabilities(token?: string, siteId?: string): Promise<SegmentCapabilities> {
  const response = await api.get("/api/aggregate/segment-capabilities", {
    headers: authHeaders(token), params: { site_id: resolveActiveSiteId(siteId) },
  });
  return response.data;
}

export async function fetchSiteSettings(token?: string, siteId?: string): Promise<SiteSettings> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/site-settings", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data;
}

export async function fetchDashboardSites(token?: string): Promise<DashboardSiteSummary[]> {
  const response = await api.get("/api/sites", {
    headers: authHeaders(token),
  });
  return response.data.sites ?? [];
}

export async function fetchDashboardNotes(
  token: string | undefined,
  siteId?: string,
  start?: string,
  end?: string
): Promise<DashboardNote[]> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/notes", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId, start, end },
  });
  return response.data.notes ?? [];
}

export async function createDashboardNote(
  payload: { day: string; body: string; metric?: string | null },
  token?: string,
  siteId?: string
): Promise<DashboardNote> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.post(
    "/api/notes",
    {
      site_id: resolvedSiteId,
      day: payload.day,
      body: payload.body,
      metric: payload.metric ?? null,
    },
    { headers: authHeaders(token) }
  );
  return response.data;
}

export async function deleteDashboardNote(noteId: number, token?: string, siteId?: string): Promise<void> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  await api.delete(`/api/notes/${noteId}`, {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
}

export async function updateSiteTimezone(timezone: string, token?: string, siteId?: string): Promise<SiteSettings> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.put(
    "/api/site-settings",
    { timezone },
    {
      headers: authHeaders(token),
      params: { site_id: resolvedSiteId },
    }
  );
  return response.data;
}

export async function updateSiteName(siteName: string, token?: string, siteId?: string): Promise<SiteSettings> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.put(
    "/api/site-settings",
    { site_name: siteName },
    {
      headers: authHeaders(token),
      params: { site_id: resolvedSiteId },
    }
  );
  return response.data;
}

export async function fetchBillingStatus(token?: string, siteId?: string): Promise<BillingStatus> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/billing/status", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data;
}

export async function createCheckoutSession(
  plan: "solo" | "standard" | "early_adopter_standard" | "pro",
  token?: string,
  siteId?: string,
  successUrl?: string,
  cancelUrl?: string
): Promise<CheckoutSessionResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.post(
    "/api/checkout/session",
    {
      site_id: resolvedSiteId,
      plan,
      success_url: successUrl,
      cancel_url: cancelUrl,
    },
    { headers: authHeaders(token) }
  );
  return response.data;
}

export async function createBillingPortalSession(
  token?: string,
  siteId?: string,
  returnUrl?: string
): Promise<BillingPortalSessionResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.post(
    "/api/billing/portal",
    {
      site_id: resolvedSiteId,
      return_url: returnUrl,
    },
    { headers: authHeaders(token) }
  );
  return response.data;
}

export async function importHistoricalCsv(
  csvText: string,
  token?: string,
  siteId?: string
): Promise<HistoricalImportResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.post(
    "/api/import/historical-csv",
    {
      site_id: resolvedSiteId,
      csv_text: csvText,
    },
    { headers: authHeaders(token) }
  );
  return response.data;
}

export async function previewHistoricalCsv(
  csvText: string,
  token?: string,
  siteId?: string
): Promise<HistoricalImportPreviewResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.post(
    "/api/import/historical-csv/preview",
    {
      site_id: resolvedSiteId,
      csv_text: csvText,
    },
    { headers: authHeaders(token) }
  );
  return response.data;
}

export async function fetchImportHistory(token?: string, siteId?: string): Promise<HistoricalImportHistoryResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/import/history", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data;
}

export async function rollbackImportBatch(
  batchId: number,
  token?: string,
  siteId?: string
): Promise<HistoricalImportRollbackResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.post(
    `/api/import/batches/${batchId}/rollback`,
    null,
    {
      headers: authHeaders(token),
      params: { site_id: resolvedSiteId },
    }
  );
  return response.data;
}

export async function fetchSiteAccess(token?: string, siteId?: string): Promise<SiteAccessListResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/site-access", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data;
}

export async function grantSiteAccess(
  username: string,
  token?: string,
  siteId?: string
): Promise<SiteAccessListResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.post(
    "/api/site-access",
    {
      site_id: resolvedSiteId,
      username,
      role: "member",
    },
    { headers: authHeaders(token) }
  );
  return response.data;
}

export async function removeSiteAccess(
  username: string,
  token?: string,
  siteId?: string
): Promise<SiteAccessListResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.delete(`/api/site-access/${encodeURIComponent(username)}`, {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data;
}

export async function fetchSiteIpBlocks(token?: string, siteId?: string): Promise<SiteIpBlockListResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/site-shields/ip-blocks", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data;
}

export async function createSiteIpBlock(
  cidr: string,
  label: string | undefined,
  token?: string,
  siteId?: string
): Promise<SiteIpBlockListResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.post(
    "/api/site-shields/ip-blocks",
    {
      site_id: resolvedSiteId,
      cidr,
      label,
    },
    { headers: authHeaders(token) }
  );
  return response.data;
}

export async function deleteSiteIpBlock(
  blockId: number,
  token?: string,
  siteId?: string
): Promise<SiteIpBlockListResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.delete(`/api/site-shields/ip-blocks/${blockId}`, {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data;
}

export async function fetchSiteAlertSettings(token?: string, siteId?: string): Promise<SiteAlertSettings> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/site-alerts", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data;
}

export async function updateSiteAlertSettings(
  payload: SiteAlertSettingsUpdate,
  token?: string,
  siteId?: string
): Promise<SiteAlertSettings> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.put(
    "/api/site-alerts",
    {
      site_id: resolvedSiteId,
      ...payload,
    },
    { headers: authHeaders(token) }
  );
  return response.data;
}

export async function fetchSiteGoals(token?: string, siteId?: string): Promise<SiteGoalsResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/site-goals", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data;
}

export async function upsertSiteGoal(
  metric: SiteGoal["metric"],
  target: number,
  periodDays: number,
  conversionType?: string | null,
  token?: string,
  siteId?: string
): Promise<SiteGoalsResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.put(
    "/api/site-goals",
    {
      site_id: resolvedSiteId,
      metric,
      conversion_type: conversionType || null,
      target,
      period_days: periodDays,
      repeat: "monthly",
    },
    { headers: authHeaders(token) }
  );
  return response.data;
}

export async function deleteSiteGoal(
  metric: SiteGoal["metric"],
  conversionType?: string | null,
  token?: string,
  siteId?: string
): Promise<SiteGoalsResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.delete(`/api/site-goals/${metric}`, {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId, conversion_type: conversionType || undefined },
  });
  return response.data;
}

export async function fetchSiteHealth(token?: string, siteId?: string): Promise<SiteHealthResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/site-health", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId },
  });
  return response.data;
}

export async function verifySdkInstall(
  token?: string,
  siteId?: string,
  lookbackMinutes: number = 15
): Promise<SdkInstallVerifyResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/sdk/verify-install", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId, lookback_minutes: lookbackMinutes },
  });
  return response.data;
}

export async function fetchBreakdown(
  dimension: BreakdownDimension,
  token?: string,
  siteId?: string,
  start?: string,
  end?: string,
  limit: number = 10,
  hostname?: string,
  dayType?: TimePartingDayType,
  labels?: string[],
  filters?: SegmentAggregateFilter[]
): Promise<BreakdownResponse> {
  const resolvedSiteId = resolveActiveSiteId(siteId);
  const response = await api.get("/api/breakdown", {
    headers: authHeaders(token),
    params: { site_id: resolvedSiteId, dimension, start, end, limit, hostname, day_type: dayType, label: labels,
      filter: filters?.map((filter) => `${filter.dimension}:${filter.value}`) },
    paramsSerializer: { indexes: null },
  });
  return response.data;
}
