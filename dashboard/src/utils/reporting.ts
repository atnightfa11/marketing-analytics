import type { BreakdownMetricKey, ForecastResponse } from "../api";
import type { BreakdownComparisonContext } from "../types";

export function breakdownShare(value: number, total: number | undefined): number {
  if (!Number.isFinite(value) || value < 0 || total === undefined || !Number.isFinite(total) || total < value || total <= 0) {
    return Number.NaN;
  }
  return value / total;
}

export function comparisonMetricValue(
  context: BreakdownComparisonContext | null | undefined, label: string, metric: BreakdownMetricKey
): number {
  if (!context || context.status === "loading" || context.status === "unavailable") return Number.NaN;
  const row = context.rows.find((entry) => entry.label === label);
  if (row) return row.metrics[metric] ?? Number.NaN;
  // Absence is zero only after an explicit lookup over a covered period.
  return context.status === "ready" && !context.truncated && context.matchedLabels?.includes(label) ? 0 : Number.NaN;
}

export function alignComparisonDays(
  primaryDays: string[], comparison: { day: string; value: number }[], primaryStart: string, comparisonStart: string
): Map<string, { day: string; value: number }> {
  const stamp = (day: string) => Date.parse(`${day}T00:00:00Z`);
  const shift = stamp(comparisonStart) - stamp(primaryStart);
  const byDay = new Map(comparison.map((point) => [point.day, point]));
  const aligned = new Map<string, { day: string; value: number }>();
  for (const day of primaryDays) {
    const previousDay = new Date(stamp(day) + shift).toISOString().slice(0, 10);
    const point = byDay.get(previousDay);
    if (point && Number.isFinite(point.value)) aligned.set(day, point);
  }
  return aligned;
}

export function forecastPresentation(status: ForecastResponse["status"]): { label: string; detail: string } {
  switch (status) {
    case "ready": return { label: "Forecast ready", detail: "Current forecast available." };
    case "insufficient_history": return { label: "Forecast building", detail: "Forecast building - needs 60 observed, completed days." };
    case "insufficient_signal": return { label: "Forecast building", detail: "Forecast building - not enough signal for a reliable projection." };
    case "awaiting_data": return { label: "Awaiting recent data", detail: "Forecast waiting for recent completed-day data." };
    case "stale": return { label: "Forecast out of date", detail: "Forecast out of date - awaiting a refresh." };
    case "failed": return { label: "Forecast refresh failed", detail: "The latest forecast refresh failed. Historical reports are still available." };
    case "pending": return { label: "Forecast pending", detail: "Forecast awaiting its next refresh." };
    default: return { label: "Loading forecast", detail: "Loading forecast..." };
  }
}
