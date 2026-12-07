describe("Reporting reliability", () => {
  function stubReports(forecastState = "stale", comparisonState = "ready", missingDays: string[] = []) {
    cy.clock(Date.UTC(2026, 11, 2, 18), ["Date"]);
    cy.intercept("**/api/**", (req) => {
      const url = new URL(req.url);
      const path = url.pathname;
      if (path === "/api/auth/status") return req.reply({ enabled: false });
      if (path === "/api/sites") return req.reply({ sites: [{ site_id: "reliability", site_name: "Reporting test", plan: "standard" }] });
      if (path === "/api/site-settings") return req.reply({ site_id: "reliability", site_name: "Reporting test", timezone: "UTC" });
      if (path === "/api/site-goals") return req.reply({ site_id: "reliability", goals: [] });
      if (path === "/api/notes") return req.reply({ notes: [] });
      if (path === "/api/insights") return req.reply({ insights: [] });
      if (path === "/api/metrics") return req.reply({ metrics: [] });
      if (path === "/api/aggregate/segment-capabilities") return req.reply({
        version: "segments-v2", combinations: [["channel"]], aliases: { goal: "conversion_type" },
      });
      if (path.startsWith("/api/forecast/")) return req.reply({
        status: forecastState, forecast: [], mape: null, has_anomaly: false, z_score: 0,
        trained_at: "2026-11-28T12:00:00Z", observed_days: 80, missing_days: 3,
      });
      if (path === "/api/aggregate") {
        const windows = Array.from({ length: 62 }, (_, index) => {
          const day = new Date(Date.UTC(2026, 9, 2 + index)).toISOString();
          return { window_start: day, window_end: day, value: 100, variance: 0,
            ci80: { low: 100, high: 100 }, ci95: { low: 100, high: 100 } };
        }).filter((row) => !missingDays.includes(row.window_start.slice(0, 10)));
        return req.reply({ windows });
      }
      if (path === "/api/breakdown") {
        const dimension = url.searchParams.get("dimension");
        const labels = url.searchParams.getAll("label");
        if (labels.length && dimension === "channels") {
          req.alias = "channelComparison";
          expect(labels).to.include("Direct");
          if (comparisonState === "failed") return req.reply(503, { detail: "Unavailable" });
        }
        const rows = dimension === "channels" ? [
          { label: "Direct", value: 42, metrics: { uniques: labels.length ? 25 : 30, sessions: 42 } },
          { label: "Organic Search", value: 58, metrics: { uniques: 40, sessions: 58 } },
        ] : [];
        return req.reply({ site_id: "reliability", dimension, total: 100, primary_metric: "sessions",
          metric_keys: ["uniques", "sessions"], totals: { uniques: 70, sessions: 100 }, rows,
          truncated: false, matched_labels: labels.length ? labels : null,
          coverage_complete: comparisonState !== "partial" });
      }
      return req.reply(404, { detail: "Not used by this fixture" });
    });
  }

  function visit(dark = false) {
    cy.visit("/site/reliability?range=Last%207&cmp=1", {
      onBeforeLoad(win) { win.localStorage.setItem("valid.theme", dark ? "dark" : "light"); },
    });
    cy.get('button[aria-label="Expand Traffic Sources"]').parent().parent().as("sources");
  }

  it("uses literal share widths and exact prior rows on hover/focus", () => {
    cy.viewport(1440, 1000);
    stubReports();
    visit();
    cy.wait("@channelComparison");
    cy.contains("Forecast out of date").should("be.visible");
    cy.get("@sources").within(() => {
      cy.get('[style*="width: 42%"] ').should("exist");
      cy.contains("button", "Direct").focus();
      cy.contains("25 visitors").should("be.visible");
      cy.contains("Nov 19 - Nov 25, 2026").should("be.visible");
      cy.contains("New").should("not.exist");
    });
    cy.screenshot("reporting-comparison-desktop");
  });

  it("keeps failed comparisons unavailable without replacing current counts", () => {
    stubReports("failed", "failed");
    visit();
    cy.wait("@channelComparison");
    cy.contains("Forecast refresh failed").should("be.visible");
    cy.get("@sources").within(() => {
      cy.contains("button", "Direct").focus();
      cy.contains("Comparison unavailable").should("be.visible");
      cy.contains("New").should("not.exist");
      cy.contains("30 visitors").should("be.visible");
    });
  });

  it("renders partial comparisons on a narrow dark screen without overflow", () => {
    cy.viewport(390, 844);
    stubReports("awaiting_data", "partial");
    visit(true);
    cy.wait("@channelComparison");
    cy.get("@sources").within(() => {
      cy.contains("button", "Direct").focus();
      cy.contains("Incomplete comparison data").should("be.visible");
      cy.contains("New").should("not.exist");
    });
    cy.document().then((doc) => expect(doc.documentElement.scrollWidth).to.be.at.most(390));
    cy.screenshot("reporting-comparison-mobile-dark");
  });

  it("leaves unknown days as gaps in actual and date-aligned comparison lines", () => {
    stubReports("awaiting_data", "partial", ["2026-11-22", "2026-11-29"]);
    visit();
    cy.get('path.recharts-line-curve[stroke="#4f46e5"]').first().should(($path) => {
      expect(($path.attr("d")?.match(/M/g) ?? []).length).to.equal(2);
    });
    cy.get('path.recharts-line-curve[stroke="#9CA3AF"]').should(($path) => {
      expect(($path.attr("d")?.match(/M/g) ?? []).length).to.equal(2);
    });
  });

  it("keeps a requested comparison period outside available history unchanged", () => {
    stubReports("pending", "partial");
    cy.visit("/site/reliability?range=Last%207&cmp=1&cmpMode=custom&cmpStart=2026-09-01&cmpEnd=2026-09-07");
    cy.wait("@channelComparison").then(({ request }) => {
      const url = new URL(request.url);
      expect(url.searchParams.get("start")).to.equal("2026-09-01");
      expect(url.searchParams.get("end")).to.equal("2026-09-07");
    });
    cy.get('input[aria-label="Comparison start date"]').should("have.value", "2026-09-01");
    cy.get('input[aria-label="Comparison end date"]').should("have.value", "2026-09-07");
  });
});
