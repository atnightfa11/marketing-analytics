import { describe, expect, it } from "vitest";
import { comparisonFilterCoverage, missingFilterDays, supportsFilters } from "./filters";
import type { SegmentAggregateResponse } from "../api";

describe("filter capabilities and coverage", () => {
  const capabilities = { version: "segments-v2", aliases: { goal: "conversion_type" },
    combinations: [["source"], ["source", "country", "device"], ["page", "conversion_type"]] };
  const filters = (...dimensions: string[]) => dimensions.map((dimension) => ({ dimension, value: "test" }));
  it("matches exact dimension sets, including aliases, and fails closed before discovery", () => {
    expect(supportsFilters(capabilities, filters("device", "source", "country"))).toBe(true);
    expect(supportsFilters(capabilities, filters("page", "goal"))).toBe(true);
    expect(supportsFilters(capabilities, filters("page", "source"))).toBe(false);
    expect(supportsFilters(capabilities, filters("source", "source"))).toBe(false);
    expect(supportsFilters(null, filters("source"))).toBe(false);
    expect(supportsFilters(null, [])).toBe(true);
  });
  const coverage: SegmentAggregateResponse = { windows: [], coverage_complete: false,
    unavailable_days: ["2026-11-29"], provisional_days: ["2026-12-02"], segment_version: "segments-v2" };
  it("checks coverage in the selected period, not all requested history", () => {
    expect(missingFilterDays(coverage, "2026-12-01", "2026-12-02")).toBe(false);
    expect(missingFilterDays(coverage, "2026-11-29", "2026-12-02")).toBe(true);
    expect(missingFilterDays(null, "2026-12-01", "2026-12-02")).toBe(true);
    expect(comparisonFilterCoverage(coverage, "2026-12-01", "2026-12-01")).toBe(true);
    expect(comparisonFilterCoverage(coverage, "2026-12-01", "2026-12-02")).toBe(false);
  });
});
