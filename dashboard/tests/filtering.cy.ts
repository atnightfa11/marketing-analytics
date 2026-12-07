describe("Consistent filtered reporting", () => {
  function stubReports(missing = false) {
    cy.clock(Date.UTC(2026, 11, 2, 18), ["Date"]);
    cy.intercept("**/api/**", (req) => {
      const url = new URL(req.url);
      const path = url.pathname;
      const filters = url.searchParams.getAll("filter");
      if (path === "/api/auth/status") return req.reply({ enabled: false });
      if (path === "/api/sites") return req.reply({ sites: [{ site_id: "filtering", site_name: "Filter test", plan: "standard" }] });
      if (path === "/api/site-settings") return req.reply({ site_id: "filtering", site_name: "Filter test", timezone: "UTC" });
      if (path === "/api/site-goals") return req.reply({ goals: [] });
      if (path === "/api/notes") return req.reply({ notes: [] });
      if (path === "/api/insights") return req.reply({ insights: [] });
      if (path === "/api/metrics") return req.reply({ metrics: [] });
      if (path === "/api/aggregate/segment-capabilities") return req.reply({ version: "segments-v2", aliases: { goal: "conversion_type" },
        combinations: [["source"], ["source", "country"], ["source", "country", "device"], ["hostname", "source"]] });
      if (path.startsWith("/api/forecast/")) return req.reply({ status: "ready", forecast: [
        { day: "2026-12-03", yhat: 9999, yhat_lower: 9000, yhat_upper: 11000 },
      ], mape: 0.1, has_anomaly: false, trained_at: "2026-12-02T12:00:00Z" });
      if (path === "/api/aggregate" || path === "/api/aggregate/segments") {
        if (path.endsWith("segments")) {
          expect(filters).to.include("source:Google");
          req.alias = "filteredMetrics";
        }
        const start = url.searchParams.get("start") ?? "2026-11-01";
        const end = url.searchParams.get("end") ?? "2026-12-02";
        const windows = Array.from({ length: 40 }, (_, index) => {
          const day = new Date(Date.UTC(2026, 10, 1 + index)).toISOString();
          return { window_start: day, window_end: day, value: filters.length ? 3 : 100, variance: 0,
            ci80: { low: 3, high: 3 }, ci95: { low: 3, high: 3 } };
        }).filter((row) => row.window_start.slice(0, 10) >= start && row.window_start.slice(0, 10) <= end
          && (!missing || row.window_start.slice(0, 10) !== "2026-11-29"));
        return req.reply({ windows, coverage_complete: !missing, unavailable_days: missing ? ["2026-11-29"] : [],
          provisional_days: [], segment_version: "segments-v2" });
      }
      if (path === "/api/breakdown") {
        const dimension = url.searchParams.get("dimension") ?? "";
        const labels = url.searchParams.getAll("label");
        if (dimension === "hostnames" && !filters.length) return req.reply({ rows: [], totals: {}, metric_keys: [] });
        if (filters.length) {
          expect(filters).to.include("source:Google");
          req.alias = labels.length ? "filteredComparison" : "filteredBreakdown";
        }
        const label = ({ sources: "Google", channels: "Organic Search", countries: "US", devices: "Mobile", pages: "/pricing", conversions: "Form Submit" } as Record<string, string>)[dimension];
        const unsupported = filters.length > 0 && dimension === "hour_of_day";
        const count = filters.length ? 21 : 700;
        return req.reply({ dimension, primary_metric: "sessions", total: count,
          metric_keys: ["uniques", "sessions", "pageviews", "conversions"],
          totals: { uniques: count, sessions: count, pageviews: count, conversions: count },
          rows: label && !missing ? [{ label, value: count, metrics: { uniques: count, sessions: count, pageviews: count, conversions: count } }] : [],
          coverage_complete: !missing && !unsupported, truncated: false, matched_labels: labels.length ? labels : null,
          status: unsupported ? "unsupported" : missing ? "partial" : "complete",
          unavailable_days: missing ? ["2026-11-29"] : [], provisional_days: [],
          reason: unsupported ? "Hourly reporting is unavailable for this filter combination." : missing ? "Filtered history is unavailable for part of this period." : null });
      }
      return req.reply(404, { detail: "Not used" });
    });
  }

  it("propagates drilldowns to tables, comparisons and exports without site forecasts", () => {
    cy.viewport(1440, 1000);
    stubReports();
    cy.visit("/site/filtering?range=Last%207&cmp=1&tab=sources");
    cy.get('button[aria-label="Expand Traffic Sources"]').parent().parent().within(() => cy.contains("button", "Google").click());
    cy.wait("@filteredMetrics");
    cy.wait("@filteredBreakdown");
    cy.wait("@filteredComparison");
    cy.contains("Filtered view").should("be.visible");
    cy.contains("Site-wide targets are not evaluated for filtered views.").should("exist");
    cy.contains("Hourly reporting is unavailable for this filter combination.").should("exist");
    cy.get('button[aria-label="Expand Countries"]').parent().parent().within(() => cy.contains("button", "United States").click());
    cy.wait("@filteredMetrics");
    cy.get('button[aria-label="Expand Devices"]').parent().parent().within(() => cy.contains("button", "Mobile").click());
    cy.location("search").should("contain", "device");
    cy.get('button[aria-label="Expand Top Pages"]').parent().parent().within(() => cy.contains("button", "/pricing").should("be.disabled"));
    const csv = { text: "" };
    cy.window().then((win) => {
      cy.stub(win.URL, "createObjectURL").callsFake((blob: Blob) => {
        void blob.text().then((text) => { csv.text = text; });
        return "blob:filtered-export";
      });
      cy.stub(win.HTMLAnchorElement.prototype, "click");
    });
    cy.contains("button", /^Export$/).click();
    cy.wrap(csv).should((result) => {
      expect(result.text).to.contain("filter_coverage");
      expect(result.text).to.contain("source:Google; country:US; device:Mobile");
      expect(result.text).not.to.contain("9999");
    });
    cy.document().then((doc) => expect(doc.documentElement.scrollWidth).to.be.at.most(1440));
    cy.scrollTo("top");
    cy.screenshot("filtered-dashboard-desktop", { capture: "viewport" });
  });

  it("preserves saved hostname and custom dates and marks missing history on mobile", () => {
    cy.viewport(390, 844);
    stubReports(true);
    cy.visit("/site/filtering?range=Custom&start=2026-11-26&end=2026-12-02&hostname=example.com&filter=source:Google", {
      onBeforeLoad(win) { win.localStorage.setItem("valid.theme", "dark"); },
    });
    cy.wait("@filteredMetrics");
    cy.location("search").should("contain", "hostname=example.com").and("contain", "start=2026-11-26");
    cy.contains("Filtered history is unavailable for part of this period. Available dates remain on the chart.").should("exist");
    cy.get('button[aria-label="Expand Countries"]').parent().parent().should("contain", "Filtered history is unavailable");
    cy.document().then((doc) => expect(doc.documentElement.scrollWidth).to.be.at.most(390));
    cy.scrollTo("top");
    cy.screenshot("filtered-dashboard-mobile-dark", { capture: "viewport" });
  });
});
