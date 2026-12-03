# API Docs Snapshot

`openapi.yaml` in this folder is a JSON-formatted API schema snapshot, with the pending reporting-reliability contract changes applied locally on December 2. It is not evidence that those changes are deployed. See [the release record](../release_2026_12_02_reporting_reliability.md).

## Refresh command

```bash
curl -sS https://api.validanalytics.io/openapi.json | jq . > docs/api/openapi.yaml
```

Notes:

- The file is stored in JSON-formatted OpenAPI (valid YAML) for deterministic updates.
- Treat `https://api.validanalytics.io/openapi.json` as the canonical source of truth for deployed routes.
