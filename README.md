# npm Package Scraper A2A Agent

> A2A v1.0 Agent Card and JSON-RPC 2.0 server for the npm Package Scraper Apify Actor, returning npm registry rows (weekly and monthly downloads, dependencies, maintainers, license, TypeScript types flag, Node version and quality scores) and deterministic package summaries.

## What is it?

npm Package Scraper A2A is a self-hostable [Agent-to-Agent (A2A) protocol v1.0](https://a2a-protocol.org/latest/) agent for npm package data. It wraps the public Apify Actor at https://apify.com/benthepythondev/npm-package-scraper. AI agents discover it at `/.well-known/agent-card.json`, read its two skills, and send tasks to `POST /a2a` with JSON-RPC 2.0.

The Actor reads npm's public registry, search and downloads APIs with no npm account, login or API key beyond your Apify token. It has five modes: `popular`, `search`, `keyword`, `author` and `details`. Every row carries 27 fields. Everything here uses the Python standard library (Python 3.9 or newer).

## What is in this repository?

| File | Purpose |
| --- | --- |
| `server.py` | A2A v1.0 HTTP server: `GET /.well-known/agent-card.json`, `GET /.well-known/agents.json`, `GET /schema.jsonld`, `GET /llms.txt`, `POST /a2a` (JSON-RPC 2.0), `GET /health`. Runs the Apify Actor via the Apify REST API. |
| `agent-card.json` | Committed A2A v1.0 Agent Card for the npm Package Scraper agent. |
| `agents.json` | `agents.json` catalog entry (array format) with both capabilities and full JSON Schemas. |
| `schema.jsonld` | Schema.org JSON-LD for the server and the live Actor offers (Free tier event prices). |
| `llms.txt` | Plain-text machine-readable map of the card, skills and live product link. |
| `data/npm-package-scraper-actor.json` | Snapshot of the live Apify Store metadata used to build the card (version 1.0.12, pricing, example input, stats). |
| `scripts/generate_card.py` | Regenerates the card, catalog, schema and snapshot from the public Apify Store API (`--write`, `--check`). |
| `tests/test_server.py` | Offline test suite: card schema, catalog consistency, prose policy, JSON-RPC methods, task lifecycle, cancellation, auth, input validation, text intent parsing, summary math, malformed rows and a local mock of the Apify API. |
| `examples/sample-input.json`, `examples/sample-output.json` | Live details run input and the 2 real rows (express, zod) returned by run `QO8AdsMUtKCUQT2lU` (dataset `DhucFLYcNL4G62P5x`). |
| `examples/sample-search-input.json`, `examples/sample-search-output.json` | Live search run input and the 3 real rows (lodash, @types/lodash, lodash-es) returned by run `9nCahb38fcLspYLOT` (dataset `HPZBRWJAPh8D0hV7N`). |
| `Dockerfile`, `LICENSE`, `.github/workflows/tests.yml` | Container entry point, MIT license and CI. |

## Quick start

```bash
git clone https://github.com/benthepythondev00/apify-npm-package-scraper-a2a.git
cd apify-npm-package-scraper-a2a
python3 -m unittest discover -s tests -v

export APIFY_TOKEN=<your Apify API token>
export A2A_PUBLIC_URL=https://your-agent-host.example
python3 server.py --host 127.0.0.1 --port 8787
```

`GET /health` returns `{"status": "healthy"}`. The Agent Card is served at `http://127.0.0.1:8787/.well-known/agent-card.json`.

Environment variables:

| Variable | Required | Purpose |
| --- | --- | --- |
| `APIFY_TOKEN` | yes for requests | Apify API token used to run `benthepythondev/npm-package-scraper`. |
| `A2A_PUBLIC_URL` | recommended | Public HTTPS origin baked into the served card and catalog URLs. |
| `A2A_BEARER_TOKEN` | when exposed publicly | When set, `POST /a2a` requires `Authorization: Bearer <token>` and the served card declares the bearer scheme. |
| `APIFY_BASE_URL` | no | Override the Apify API base (default `https://api.apify.com`). |
| `A2A_ACTOR_ID` | no | Override the Actor id (default `benthepythondev~npm-package-scraper`). |
| `A2A_ACTOR_MEMORY` | no | Actor memory in MiB per run (default `256`, the cheapest one start event). Runs at 4096 MB bill four start events. |
| `A2A_MAX_CHARGE_USD` | no | Fixed `maxTotalChargeUsd` cap per run (default: `(maxResults + 1) * $0.002 + start events * $0.00005` on Free list prices). |
| `A2A_RUN_TIMEOUT` | no | Seconds to wait for one Actor run (default `240`). |

The committed `agent-card.json`, `agents.json` and `schema.jsonld` use the RFC 2606 reserved host `https://apify-npm-package-scraper-a2a.example.com` as the deployment placeholder. The server replaces that origin at request time with `A2A_PUBLIC_URL` (or the request `Host` header), so the card served at `/.well-known/agent-card.json` always advertises the real endpoint. If you deploy the server at `https://agent.example.org`, set `A2A_PUBLIC_URL=https://agent.example.org` and the served interface URL becomes `https://agent.example.org/a2a`.

## Agent Card

The card at `GET /.well-known/agent-card.json` follows the A2A v1.0 AgentCard shape:

- `supportedInterfaces`: one JSON-RPC interface (`protocolBinding: "JSONRPC"`, `protocolVersion: "1.0"`) at `/a2a`.
- `provider`: `benthepythondev`, `https://apify.com/benthepythondev`.
- `documentationUrl`: the live product page on apify.com.
- `capabilities`: `streaming`, `pushNotifications` and `extendedAgentCard` are `false`.
- `skills`: `npm-package-scraper.get_packages` and `npm-package-scraper.packages_summary`.
- Caching headers: `Cache-Control: public, max-age=3600` and an `ETag` (conditional `If-None-Match` returns 304).

The same server serves `GET /.well-known/agents.json`, an array-based multi-agent catalog entry with each capability's `input_schema` and `output_schema` (see the [agents.json spec](https://www.a2a-registry.org/resources/agents-json-spec)).

## What can the agent fetch?

Both skills map directly to the Actor input schema:

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `scrapeMode` | string | no | `popular`, `search`, `keyword`, `author` or `details`, default `popular`. |
| `searchQuery` | string | for `search` | npm free-text search term, for example `react`, `express` or `graphql`. |
| `keyword` | string | for `keyword` | npm keyword or tag, sent to npm as `keywords:<keyword>` (for example `cli`, `framework`). |
| `author` | string | for `author` | npm author or maintainer username, sent to npm as `maintainer:<author>` (for example `sindresorhus`). |
| `packageNames` | array of strings | for `details` | Exact npm package names, up to 1000, scoped names such as `@types/lodash` allowed. The Actor reads the first `maxResults` names and silently skips names the registry does not know. |
| `sortBy` | string | no | `popularity`, `quality`, `maintenance` or `optimal`, default `popularity`. Forwarded to npm search for `search`, `keyword` and `author`. |
| `maxResults` | integer | no | 1 to 1000, default 50. In `details` mode it also caps how many `packageNames` are read. |

The wrapper fills the Actor defaults for omitted fields (`scrapeMode: "popular"`, empty strings, `packageNames: []`, `sortBy: "popularity"`, `maxResults: 50`). It rejects unknown fields, an invalid `scrapeMode`, a missing or blank mode parameter (`searchQuery`, `keyword`, `author`, `packageNames`), an invalid npm package name (uppercase, spaces, traversal), more than 1000 package names, an invalid `sortBy` and out-of-range numbers with JSON-RPC `-32602 INVALID_PARAMS`.

### `npm-package-scraper.get_packages`

Runs the Actor for the normalized input and returns its rows. Output artifact: JSON with `skill`, `input`, `count`, `items` (the returned rows), `runId`, `datasetId`, `source` (the apify.com product page) and optional `note`, plus a plain-text summary part.

Every package row carries up to 27 fields:

| Group | Fields |
| --- | --- |
| Identity | `name`, `version`, `npm_url`, `scraped_at` |
| Text | `description`, `keywords` |
| People | `author_name`, `author_email`, `publisher_name`, `maintainers` |
| Links and license | `homepage`, `repository_url`, `bugs_url`, `license` |
| Downloads | `downloads_weekly`, `downloads_monthly`, `dependents_count` |
| Dependencies | `dependencies`, `dev_dependencies` |
| Dates and runtime | `created_at`, `modified_at`, `has_types`, `node_version` |
| Scores | `score_final`, `score_quality`, `score_popularity`, `score_maintenance` |

Fields that do not belong to a mode stay null, false, 0 or an empty list as documented and are not invented.

### `npm-package-scraper.packages_summary`

Runs the same request and computes findings from the returned rows only:

- `package_count`, `by_license`, `license_missing`, `with_types`, `without_types`: package and license coverage.
- `downloads_weekly_stats` and `downloads_monthly_stats`: `count`, `min`, `max`, `mean`, `median` and `total` rounded to four decimals over rows whose value parses as a number, plus `zero_weekly_downloads` and `zero_monthly_downloads`.
- `score_final_stats`, `score_quality_stats`, `score_popularity_stats`, `score_maintenance_stats`, `dependents_count_stats`: statistics over rows whose value parses as a number.
- `dependencies_stats`, `dev_dependencies_stats`, `with_dependencies`, `total_dependencies`, `with_dev_dependencies`, `total_dev_dependencies`, `dependency_lists_at_50`: dependency coverage and the Actor's 50-entry truncation cap.
- `top_packages_by_weekly_downloads`, `top_packages_by_score_final`, `top_packages_by_dependencies`: up to five package digests each, with ties broken by row order.
- `by_maintainer`, `maintainer_count`, `keywords`, `keyword_count`, `repository_hosts`, `by_publisher_name`, `by_author_name`: counts over the returned rows.
- `date_range`: oldest and newest `created_at` and `modified_at` rows.
- `field_coverage`, `missing_fields`, `first_record`, `note`: per-field coverage over 12 core fields, missing value counts, a digest of the first row and the aggregation rules.

No figure is estimated or invented. Missing values are reported in `missing_fields` and never treated as zero unless the row holds a numeric zero.

## Mode differences and limits verified on 2026-12-26

- **Search modes return zero downloads.** In `popular`, `search`, `keyword` and `author` modes `downloads_weekly` and `downloads_monthly` were `0` on every live row (runs `W7HpkTpV6hn5Hv2Wh`, `9nCahb38fcLspYLOT`). The Actor batches up to 128 names into one npm bulk downloads call, and npm rejects any batch containing a scoped package name. Use `details` mode for real download counts (run `QO8AdsMUtKCUQT2lU`: express `214709236` weekly and `943020618` monthly).
- **Search modes return `license: null` and `has_types: false`.** Use `details` mode for licenses and TypeScript flags; `details` sets `has_types: true` when the latest version has `types`, `typings`, or the name starts with `@types/`.
- **`dependents_count` was `0` on every live row**, including `details` mode; the npm search query behind it returned `total: 0` on 2026-12-26.
- **`details` mode truncates dependency lists at 50 each** and honors `maxResults` as a slice over `packageNames`.
- **`score_final` in search modes is npm's unbounded search score**, not a 0 to 1 value (lodash `2890.845` on run `9nCahb38fcLspYLOT`). `details` mode leaves all four score fields `null`.
- **`popular` mode is effectively a `react` search in practice**: it runs broad npm searches and stops once the first term filled `maxResults`; live run `W7HpkTpV6hn5Hv2Wh` with `maxResults: 10` returned ten react-ecosystem packages.
- **Zero-row runs** end `SUCCEEDED` with one marker row `{"status": "no_results", "message": "The run finished and found no results for this input."}` (run `A2xOzc3RfVfMz7aBh`, dataset `Vnh5teMusKUhgIQOq`). The server drops that marker row and completes the task with `count: 0`, `items: []` and the message in `note`.
- **Start events scale with memory.** One `apify-actor-start` event is billed per GB of run memory, minimum one. The server requests `memory=256` by default so a run bills one start event, and passes a `maxTotalChargeUsd` cap of `(maxResults + 1) * $0.002 + start events * $0.00005` on Free list prices.

## JSON-RPC endpoint

Send JSON-RPC 2.0 requests to `POST /a2a` with the `A2A-Version: 1.0` header. Methods implemented: `SendMessage`, `GetTask`, `ListTasks`, `CancelTask`. Unsupported capabilities return the A2A error codes: `-32004` for streaming and extended card requests, `-32003` for push notification configuration, `-32001` for unknown tasks, `-32002` for canceling a finished task, `-32009` for an unsupported `A2A-Version`.

Catalog example:

```bash
curl -s -X POST http://127.0.0.1:8787/a2a \
  -H 'Content-Type: application/json' \
  -H 'A2A-Version: 1.0' \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "SendMessage",
    "params": {
      "message": {
        "messageId": "msg-1",
        "role": "ROLE_USER",
        "parts": [
          {"data": {"scrapeMode": "details", "packageNames": ["express", "zod"], "maxResults": 2}}
        ]
      }
    }
  }'
```

Plain-text messages are parsed deterministically: `Search npm for graphql packages, maxResults 10` maps to `scrapeMode: "search"`, `keyword cli` maps to `scrapeMode: "keyword"`, `by sindresorhus` maps to `scrapeMode: "author"`, package names map to `scrapeMode: "details"`, and summary phrases such as `Summarize npm package licenses` route to `npm-package-scraper.packages_summary`.

## Pricing

The underlying Apify Actor is pay-per-event: `$0.00005` per Actor Start event (one per GB of run memory, minimum one) and `$0.002` per saved dataset row on the Free tier, with lower event prices on paid plans (`$0.000045`/`$0.0018` Bronze, `$0.0000425`/`$0.0017` Silver, `$0.00004`/`$0.0016` Gold). Expected Free-plan total is `rows * $0.002 + start_events * $0.00005`: `$0.00605` for 3 rows at 256 MB, `$0.02005` for 10 rows at 256 MB, `$0.11605` for 10 rows at the Actor's 4096 MB default. The server's default cap adds one marker row of headroom. Live prices and terms: https://apify.com/benthepythondev/npm-package-scraper

## Independent project

This is an independent wrapper around the public Apify Actor. It is not endorsed by Apify or npm. The Actor page on apify.com is the authoritative source for pricing and terms. npm registry data is governed by the [npm terms of use](https://docs.npmjs.com/policies/terms/).
