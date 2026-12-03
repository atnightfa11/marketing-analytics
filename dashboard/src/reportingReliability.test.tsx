import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { TableBlock } from "./components/TableBlock";
import type { BreakdownComparisonContext } from "./types";
import { alignComparisonDays, breakdownShare, comparisonMetricValue, forecastPresentation } from "./utils/reporting";

const comparison: BreakdownComparisonContext = {
  rows: [{ label: "Organic Search", metrics: { sessions: 30, uniques: 20 } }],
  total: 100, totalsByMetric: { sessions: 100, uniques: 80 }, status: "ready",
  matchedLabels: ["Organic Search", "Direct"], comparisonLabel: "Previous period",
};

describe("Reporting shares and comparisons", () => {
  it("uses the full metric denominator, including rows outside the top N", () => {
    expect(breakdownShare(42, 100)).toBe(0.42);
    expect(breakdownShare(0, 100)).toBe(0);
    expect(breakdownShare(1, undefined)).toBeNaN();
    expect(breakdownShare(1, 0)).toBeNaN();
    expect(breakdownShare(20, 10)).toBeNaN();
  });

  it("renders the same share in the bar and percentage, not a full-width largest row", () => {
    const html = renderToStaticMarkup(<TableBlock title="Traffic sources"
      rows={[{ label: "Direct", metrics: { uniques: 20, sessions: 42 } }]}
      primaryMetric="sessions" metricKeys={["uniques", "sessions"]}
      total={100} totalsByMetric={{ uniques: 80, sessions: 100 }} rowDimension="channel" />);
    expect(html).toContain("42%");
    expect(html).toContain("width:42%");
    expect(html).toContain("Share of sessions");
  });

  it("only treats a missing row as zero after a covered, explicit lookup", () => {
    expect(comparisonMetricValue(comparison, "Organic Search", "sessions")).toBe(30);
    expect(comparisonMetricValue(comparison, "Direct", "sessions")).toBe(0);
    expect(comparisonMetricValue(comparison, "Outside top 50", "sessions")).toBeNaN();
    expect(comparisonMetricValue({ ...comparison, truncated: true }, "Direct", "sessions")).toBeNaN();
    expect(comparisonMetricValue({ ...comparison, status: "partial" }, "Direct", "sessions")).toBeNaN();
    expect(comparisonMetricValue({ ...comparison, status: "unavailable" }, "Organic Search", "sessions")).toBeNaN();
    expect(comparisonMetricValue({ ...comparison, status: "loading" }, "Organic Search", "sessions")).toBeNaN();
  });

  it("aligns comparison dates by calendar offset without moving observations across gaps", () => {
    const aligned = alignComparisonDays(["2026-03-07", "2026-03-08", "2026-03-09"], [
      { day: "2026-02-07", value: 10 }, { day: "2026-02-09", value: 30 },
    ], "2026-03-07", "2026-02-07");
    expect(aligned.get("2026-03-07")?.value).toBe(10);
    expect(aligned.has("2026-03-08")).toBe(false);
    expect(aligned.get("2026-03-09")?.value).toBe(30);
  });

  it.each(["unavailable", "loading", "partial"] as const)("never calls a %s comparison New", (status) => {
    const html = renderToStaticMarkup(<TableBlock title="Traffic sources"
      rows={[{ label: "Direct", metrics: { sessions: 42 } }]}
      primaryMetric="sessions" metricKeys={["sessions"]} total={100} rowDimension="channel"
      comparison={{ ...comparison, status }} />);
    expect(html).not.toContain("New");
    expect(html).toContain(status === "partial" ? "Incomplete comparison data"
      : status === "loading" ? "Loading comparison..." : "Comparison unavailable");
  });
});

describe("Forecast states", () => {
  it.each(["stale", "failed", "awaiting_data", "pending"] as const)("does not describe %s as needing history", (state) => {
    const copy = forecastPresentation(state);
    expect(copy.detail).not.toContain("60");
    expect(copy.label).not.toBe("Forecast building");
  });
  it("distinguishes history from signal", () => {
    expect(forecastPresentation("insufficient_history").detail).toContain("60 observed, completed days");
    expect(forecastPresentation("insufficient_signal").detail).toContain("not enough signal");
  });
});
