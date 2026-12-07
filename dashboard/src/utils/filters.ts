import type { SegmentAggregateFilter, SegmentAggregateResponse, SegmentCapabilities } from "../api";

export function supportsFilters(capabilities: SegmentCapabilities | null, filters: SegmentAggregateFilter[]): boolean {
  if (!filters.length) return true;
  if (!capabilities) return false;
  const dimensions = filters.map(({ dimension }) => capabilities.aliases[dimension] ?? dimension);
  if (new Set(dimensions).size !== dimensions.length) return false;
  return capabilities.combinations.some((combination) =>
    combination.length === dimensions.length && dimensions.every((dimension) => combination.includes(dimension)));
}

export function missingFilterDays(coverage: SegmentAggregateResponse | null, start: string, end: string): boolean {
  if (!coverage) return true;
  return coverage.unavailable_days.some((day) => day >= start && day <= end);
}

export function comparisonFilterCoverage(coverage: SegmentAggregateResponse | null, start: string, end: string): boolean {
  return !missingFilterDays(coverage, start, end)
    && !coverage?.provisional_days.some((day) => day >= start && day <= end);
}
