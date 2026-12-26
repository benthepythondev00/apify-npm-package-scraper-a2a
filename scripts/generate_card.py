#!/usr/bin/env python3
"""Generate the A2A v1.0 Agent Card, agents.json catalog, schema.jsonld and Actor snapshot for npm Package Scraper.

Reads the public Apify Store API (no key required):
    GET https://api.apify.com/v2/acts/benthepythondev~npm-package-scraper

Usage:
    python3 scripts/generate_card.py --write
    python3 scripts/generate_card.py --check

--write regenerates data/npm-package-scraper-actor.json, agent-card.json, agents.json and schema.jsonld.
--check compares live Store metadata with the committed files and exits non-zero on drift.
Use --base-url (or A2A_PUBLIC_URL) to change the deployment origin baked into the files.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import pathlib
import sys
import urllib.request
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = ROOT / "data" / "npm-package-scraper-actor.json"
CARD_PATH = ROOT / "agent-card.json"
AGENTS_PATH = ROOT / "agents.json"
SCHEMA_PATH = ROOT / "schema.jsonld"

ACTOR_OWNER = "benthepythondev"
ACTOR_NAME = "npm-package-scraper"
ACTOR_API_URL = f"https://api.apify.com/v2/acts/{ACTOR_OWNER}~{ACTOR_NAME}"
ACTOR_PRODUCT_URL = f"https://apify.com/{ACTOR_OWNER}/{ACTOR_NAME}"
PROVIDER_ORG = "benthepythondev"
PROVIDER_URL = f"https://apify.com/{ACTOR_OWNER}"
REPO_URL = "https://github.com/benthepythondev00/apify-npm-package-scraper-a2a"
DEFAULT_BASE_URL = "https://apify-npm-package-scraper-a2a.example.com"
A2A_PATH = "/a2a"
CARD_VERSION = "1.0.0"
PUBLISHED_DATE = "2026-12-26"

SKILL_PACKAGES_ID = "npm-package-scraper.get_packages"
SKILL_SUMMARY_ID = "npm-package-scraper.packages_summary"

MODES = ("popular", "search", "keyword", "author", "details")
SORT_OPTIONS = ("popularity", "quality", "maintenance", "optimal")
MAX_PACKAGE_NAMES = 1000
MIN_MAX_RESULTS = 1
MAX_MAX_RESULTS = 1000
DEFAULT_MAX_RESULTS = 50
MAX_PACKAGE_NAME_LENGTH = 214

ROW_FIELDS = (
    "name, version, description, keywords, author_name, author_email, publisher_name, "
    "maintainers, license, homepage, repository_url, bugs_url, npm_url, downloads_weekly, "
    "downloads_monthly, dependents_count, dependencies, dev_dependencies, created_at, "
    "modified_at, has_types, node_version, score_final, score_quality, score_popularity, "
    "score_maintenance, scraped_at"
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fetch_json(url: str) -> dict:
    request = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Accept": "application/json",
            "User-Agent": "npm-package-scraper-a2a-generator/1.0",
            "X-IE-Probe": "1",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_actor() -> dict:
    payload = _fetch_json(ACTOR_API_URL)
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or data.get("name") != ACTOR_NAME:
        raise RuntimeError(f"unexpected Apify Store response for {ACTOR_API_URL}")
    return data


def _current_pricing(actor: dict) -> dict:
    infos = actor.get("pricingInfos") or []
    if not infos:
        return {"model": "UNKNOWN", "events": []}
    current = infos[-1]
    events = []
    for key, event in (current.get("pricingPerEvent") or {}).get("actorChargeEvents", {}).items():
        tiered = event.get("eventTieredPricingUsd") or {}
        tiers = {}
        for tier, info in tiered.items():
            if isinstance(info, dict) and info.get("tieredEventPriceUsd") is not None:
                tiers[tier] = info["tieredEventPriceUsd"]
        free_tier = tiered.get("FREE") or {}
        price = free_tier.get("tieredEventPriceUsd")
        if price is None:
            price = event.get("eventPriceUsd")
        events.append(
            {
                "key": key,
                "title": event.get("eventTitle") or key,
                "description": event.get("eventDescription") or "",
                "price_usd_free": price,
                "tier_prices_usd": tiers,
                "primary": bool(event.get("isPrimaryEvent")),
                "one_time": bool(event.get("isOneTimeEvent")),
            }
        )
    events.sort(key=lambda e: (not e["one_time"], e["key"]))
    return {
        "model": current.get("pricingModel") or "UNKNOWN",
        "started_at": current.get("startedAt") or "",
        "events": events,
    }


def _latest_version(actor: dict) -> str:
    latest = (actor.get("taggedBuilds") or {}).get("latest") or {}
    build = str(latest.get("buildNumber") or "").strip()
    if build and build.count(".") == 2:
        return build
    return CARD_VERSION


def _example_input(actor: dict) -> dict:
    raw = (actor.get("exampleRunInput") or {}).get("body") or "{}"
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def snapshot_from_actor(actor: dict) -> dict:
    stats = actor.get("stats") or {}
    return {
        "actor": f"{ACTOR_OWNER}/{ACTOR_NAME}",
        "actor_id": actor.get("id"),
        "name": actor.get("name"),
        "title": actor.get("title"),
        "username": actor.get("username"),
        "description": actor.get("description"),
        "categories": actor.get("categories") or [],
        "picture_url": actor.get("pictureUrl") or "",
        "store_url": ACTOR_PRODUCT_URL,
        "version": _latest_version(actor),
        "default_run_options": {
            "build": (actor.get("defaultRunOptions") or {}).get("build"),
            "memory_mbytes": (actor.get("defaultRunOptions") or {}).get("memoryMbytes"),
            "timeout_secs": (actor.get("defaultRunOptions") or {}).get("timeoutSecs"),
        },
        "pricing": _current_pricing(actor),
        "example_input": _example_input(actor),
        "stats": {
            "total_runs": stats.get("totalRuns"),
            "total_users": stats.get("totalUsers"),
            "users_30d": stats.get("totalUsers30Days"),
            "public_run_stats_30d": stats.get("publicActorRunStats30Days") or {},
        },
        "generated_at": _now(),
    }


def _input_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "scrapeMode": {
                "type": "string",
                "enum": list(MODES),
                "default": "popular",
                "description": (
                    "What to collect: popular (broad npm searches merged and sorted by weekly downloads), "
                    "search (npm free-text search, requires searchQuery), keyword (npm keyword/tag search, "
                    "requires keyword), author (packages by a maintainer username, requires author) or "
                    "details (exact package names read from the full registry record, requires packageNames)."
                ),
            },
            "searchQuery": {
                "type": "string",
                "description": (
                    "Search term for scrapeMode search (for example react, express or typescript). Required "
                    "and non-blank for search mode."
                ),
            },
            "keyword": {
                "type": "string",
                "description": (
                    "npm keyword or tag for scrapeMode keyword (for example cli, framework or testing). Sent "
                    "to npm as keywords:<keyword>. Required and non-blank for keyword mode."
                ),
            },
            "author": {
                "type": "string",
                "description": (
                    "npm author or maintainer username for scrapeMode author (for example sindresorhus). Sent "
                    "to npm as maintainer:<author>. Required and non-blank for author mode."
                ),
            },
            "packageNames": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": MAX_PACKAGE_NAMES,
                "description": (
                    "Exact npm package names read from the full registry record (required for details mode), "
                    f"up to {MAX_PACKAGE_NAMES} names. Scoped names such as @types/lodash work. The Actor "
                    "reads the first maxResults names and skips names the registry does not know."
                ),
            },
            "sortBy": {
                "type": "string",
                "enum": list(SORT_OPTIONS),
                "default": "popularity",
                "description": (
                    "Ranking weight forwarded to npm search for search, keyword and author modes: popularity, "
                    "quality, maintenance or optimal. The Actor sends npm popularity, quality or maintenance "
                    "1.0 and nothing for optimal."
                ),
            },
            "maxResults": {
                "type": "integer",
                "minimum": MIN_MAX_RESULTS,
                "maximum": MAX_MAX_RESULTS,
                "default": DEFAULT_MAX_RESULTS,
                "description": (
                    f"Maximum package rows saved per run, {MIN_MAX_RESULTS} to {MAX_MAX_RESULTS} "
                    f"(default {DEFAULT_MAX_RESULTS}). In details mode it also caps how many packageNames are "
                    "read. popular mode stops once the first broad search fills the cap."
                ),
            },
        },
        "additionalProperties": False,
    }


def _records_output_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "skill": {"type": "string"},
            "input": {"type": "object"},
            "count": {"type": "integer"},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "description": (
                        f"One npm package row with up to {len(ROW_FIELDS.split(', '))} fields: {ROW_FIELDS}. "
                        "Fields missing in a mode stay null, false, 0 or an empty list as documented and are "
                        "not invented. Counts are npm public values at scrape time."
                    ),
                },
            },
            "runId": {"type": "string"},
            "datasetId": {"type": "string"},
            "source": {"type": "string"},
            "note": {"type": "string"},
        },
    }


def _stats_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "count": {"type": "integer"},
            "min": {"type": "number"},
            "max": {"type": "number"},
            "mean": {"type": "number"},
            "median": {"type": "number"},
            "total": {"type": "number"},
        },
    }


def _summary_output_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "skill": {"type": "string"},
            "input": {"type": "object"},
            "count": {"type": "integer"},
            "items": {"type": "array", "items": {"type": "object"}},
            "runId": {"type": "string"},
            "datasetId": {"type": "string"},
            "source": {"type": "string"},
            "note": {"type": "string"},
            "summary": {
                "type": "object",
                "properties": {
                    "package_count": {"type": "integer"},
                    "by_license": {"type": "object"},
                    "license_missing": {"type": "integer"},
                    "with_types": {"type": "integer"},
                    "without_types": {"type": "integer"},
                    "downloads_weekly_stats": _stats_schema(),
                    "downloads_monthly_stats": _stats_schema(),
                    "zero_weekly_downloads": {"type": "integer"},
                    "zero_monthly_downloads": {"type": "integer"},
                    "score_final_stats": _stats_schema(),
                    "score_quality_stats": _stats_schema(),
                    "score_popularity_stats": _stats_schema(),
                    "score_maintenance_stats": _stats_schema(),
                    "dependents_count_stats": _stats_schema(),
                    "dependencies_stats": _stats_schema(),
                    "dev_dependencies_stats": _stats_schema(),
                    "with_dependencies": {"type": "integer"},
                    "total_dependencies": {"type": "integer"},
                    "with_dev_dependencies": {"type": "integer"},
                    "total_dev_dependencies": {"type": "integer"},
                    "dependency_lists_at_50": {"type": "integer"},
                    "top_packages_by_weekly_downloads": {"type": "array", "items": {"type": "object"}},
                    "top_packages_by_score_final": {"type": "array", "items": {"type": "object"}},
                    "top_packages_by_dependencies": {"type": "array", "items": {"type": "object"}},
                    "by_maintainer": {"type": "object"},
                    "maintainer_count": {"type": "integer"},
                    "keywords": {"type": "object"},
                    "keyword_count": {"type": "integer"},
                    "repository_hosts": {"type": "object"},
                    "by_publisher_name": {"type": "object"},
                    "by_author_name": {"type": "object"},
                    "date_range": {"type": "object"},
                    "field_coverage": {"type": "object"},
                    "missing_fields": {"type": "object"},
                    "first_record": {"type": ["object", "null"]},
                    "note": {"type": "string"},
                },
            },
        },
    }


def _skills() -> list[dict]:
    return [
        {
            "id": SKILL_PACKAGES_ID,
            "name": "Fetch npm package rows",
            "description": (
                "Fetch npm registry package data through the npm Package Scraper Apify Actor and return "
                "one flat row per package. Input maps directly to the Actor input schema: scrapeMode "
                "(popular, search, keyword, author or details; default popular), searchQuery (required for "
                "search), keyword (required for keyword mode), author (required for author mode), "
                "packageNames (exact npm names, up to 1000, required for details mode), sortBy "
                "(popularity, quality, maintenance or optimal; default popularity) and maxResults (1 to "
                "1000, default 50). Every row carries 27 fields: name, version, description, keywords, "
                "author_name, author_email, publisher_name, maintainers, license, homepage, repository_url, "
                "bugs_url, npm_url, downloads_weekly, downloads_monthly, dependents_count, dependencies, "
                "dev_dependencies, created_at, modified_at, has_types, node_version, score_final, "
                "score_quality, score_popularity, score_maintenance and scraped_at. No npm account or API "
                "key is required beyond the Apify token; the Actor reads npm's public registry, search and "
                "downloads APIs."
            ),
            "tags": [
                "npm",
                "npm-registry",
                "npm-package-scraper",
                "javascript",
                "typescript",
                "package-data",
                "downloads",
                "dependencies",
                "maintainers",
                "license",
                "apify",
            ],
            "examples": [
                "Get npm package details for express and zod",
                "Search npm for graphql packages, maxResults 10",
                "Find npm packages with keyword cli, sort by popularity",
                "List npm packages by sindresorhus, maxResults 20",
                '{"scrapeMode": "details", "packageNames": ["express", "lodash"], "maxResults": 2}',
            ],
            "inputModes": ["application/json", "text/plain"],
            "outputModes": ["application/json", "text/plain"],
        },
        {
            "id": SKILL_SUMMARY_ID,
            "name": "Summarize npm package rows",
            "description": (
                "Run the same npm Package Scraper request and return deterministic findings computed only "
                "from the returned rows: package count, license distribution and missing license count, "
                "TypeScript types coverage, weekly and monthly download statistics (count, min, max, mean, "
                "median, total), zero download counts, npm score statistics, dependent counts, dependency "
                "and dev-dependency statistics and truncation flags, top packages by weekly downloads, by "
                "score_final and by dependency count, maintainer, keyword, publisher and author counts, "
                "repository hosts, created and modified date range, per-field coverage, missing field counts "
                "and a first-record digest. No figure is estimated or invented, and missing values are "
                "never treated as zero."
            ),
            "tags": [
                "npm",
                "npm-registry",
                "npm-package-scraper",
                "package-analytics",
                "dependency-analysis",
                "downloads",
                "summary",
                "statistics",
                "license",
                "apify",
            ],
            "examples": [
                "Summarize npm package licenses for express and zod",
                "Which packages have the most weekly downloads and dependencies?",
                "npm package statistics for express, zod and lodash",
                '{"skill": "npm-package-scraper.packages_summary", "scrapeMode": "details", "packageNames": ["express", "zod"], "maxResults": 2}',
            ],
            "inputModes": ["application/json", "text/plain"],
            "outputModes": ["application/json", "text/plain"],
        },
    ]


def build_card(snapshot: dict, base_url: str) -> dict:
    clean = (base_url or DEFAULT_BASE_URL).rstrip("/")
    card = {
        "name": snapshot["title"],
        "description": snapshot["description"],
        "supportedInterfaces": [
            {"url": clean + A2A_PATH, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
        "provider": {"organization": PROVIDER_ORG, "url": PROVIDER_URL},
        "version": snapshot["version"],
        "documentationUrl": snapshot["store_url"],
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        "defaultInputModes": ["application/json", "text/plain"],
        "defaultOutputModes": ["application/json", "text/plain"],
        "skills": _skills(),
    }
    if snapshot.get("picture_url"):
        card["iconUrl"] = snapshot["picture_url"]
    return card


def build_agents(snapshot: dict, base_url: str) -> list[dict]:
    clean = (base_url or DEFAULT_BASE_URL).rstrip("/")
    input_schema = _input_schema()
    return [
        {
            "name": snapshot["title"],
            "description": snapshot["description"],
            "url": clean + A2A_PATH,
            "version": snapshot["version"],
            "capabilities": [
                {
                    "name": "get_packages",
                    "description": (
                        "Fetch npm package rows and return one flat row per package with name, version, "
                        "description, keywords, author, publisher, maintainers, license, homepage, repository "
                        "and bugs links, weekly and monthly downloads, dependents count, dependencies, dev "
                        "dependencies, created and modified dates, TypeScript types flag, Node version, npm "
                        "scores and scraped_at."
                    ),
                    "input_schema": input_schema,
                    "output_schema": _records_output_schema(),
                },
                {
                    "name": "packages_summary",
                    "description": (
                        "Aggregate returned npm package rows: package count, license distribution, TypeScript "
                        "types coverage, download and score statistics, dependency statistics, top packages "
                        "by downloads, score and dependency count, maintainer, keyword, publisher and author "
                        "counts, repository hosts, date range, field coverage and missing fields."
                    ),
                    "input_schema": input_schema,
                    "output_schema": _summary_output_schema(),
                },
            ],
            "authentication": {"type": "none"},
            "logo_url": snapshot.get("picture_url", ""),
            "agent_card_url": clean + "/.well-known/agent-card.json",
            "documentation_url": snapshot["store_url"],
        }
    ]


def build_schema(snapshot: dict, base_url: str) -> dict:
    clean = (base_url or DEFAULT_BASE_URL).rstrip("/")
    offers = []
    for event in snapshot.get("pricing", {}).get("events", []):
        price = event.get("price_usd_free")
        if price is None:
            continue
        price_text = f"{price:.8f}".rstrip("0").rstrip(".")
        offers.append(
            {
                "@type": "Offer",
                "name": f"{event['title']} event (Apify Free tier)",
                "price": price_text,
                "priceCurrency": "USD",
                "description": event.get("description") or event["title"],
                "url": snapshot["store_url"],
            }
        )
    return {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "SoftwareSourceCode",
                "name": "npm Package Scraper A2A Server",
                "description": (
                    "Self-hostable A2A v1.0 Agent Card and JSON-RPC 2.0 server for the npm Package Scraper "
                    "Apify Actor. Exposes skills npm-package-scraper.get_packages and "
                    "npm-package-scraper.packages_summary over npm registry package data: downloads, "
                    "dependencies, maintainers, license and quality scores."
                ),
                "codeRepository": REPO_URL,
                "license": "https://opensource.org/licenses/MIT",
                "programmingLanguage": "Python",
                "runtimePlatform": "Python 3.9+",
                "datePublished": PUBLISHED_DATE,
                "dateModified": PUBLISHED_DATE,
                "author": {"@type": "Organization", "name": PROVIDER_ORG, "url": PROVIDER_URL},
                "about": {
                    "@type": "SoftwareApplication",
                    "name": snapshot["title"],
                    "description": snapshot["description"],
                    "applicationCategory": "DeveloperApplication",
                    "operatingSystem": "Cloud",
                    "url": snapshot["store_url"],
                    "offers": offers,
                },
            },
            {
                "@type": "SoftwareApplication",
                "name": "npm Package Scraper A2A Server",
                "description": (
                    "A2A v1.0 agent endpoint serving /.well-known/agent-card.json and JSON-RPC 2.0 at /a2a, "
                    "returning npm package rows with downloads, dependencies, maintainers, license, "
                    "TypeScript types flag and quality scores through the npm Package Scraper Apify Actor."
                ),
                "applicationCategory": "DeveloperApplication",
                "operatingSystem": "Any",
                "softwareVersion": snapshot["version"],
                "url": clean + A2A_PATH,
                "downloadUrl": REPO_URL,
                "isAccessibleForFree": True,
                "offers": offers,
                "provider": {"@type": "Organization", "name": PROVIDER_ORG, "url": PROVIDER_URL},
            },
        ],
    }


def _dump(path: pathlib.Path, payload) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _stable_snapshot(snapshot: dict) -> dict:
    data = copy.deepcopy(snapshot)
    data.pop("generated_at", None)
    data.pop("stats", None)
    return data


def _committed_base_url() -> str:
    if CARD_PATH.is_file():
        try:
            card = json.loads(CARD_PATH.read_text(encoding="utf-8"))
            url = (card.get("supportedInterfaces") or [{}])[0].get("url") or ""
            if url.endswith(A2A_PATH):
                return url[: -len(A2A_PATH)]
        except ValueError:
            pass
    return os.environ.get("A2A_PUBLIC_URL") or DEFAULT_BASE_URL


def write_all(base_url: str | None = None) -> dict:
    base = (base_url or os.environ.get("A2A_PUBLIC_URL") or _committed_base_url()).rstrip("/")
    snapshot = snapshot_from_actor(fetch_actor())
    _dump(SNAPSHOT_PATH, snapshot)
    _dump(CARD_PATH, build_card(snapshot, base))
    _dump(AGENTS_PATH, build_agents(snapshot, base))
    _dump(SCHEMA_PATH, build_schema(snapshot, base))
    return snapshot


def check(base_url: str | None = None) -> tuple[bool, str]:
    base = (base_url or _committed_base_url()).rstrip("/")
    live = snapshot_from_actor(fetch_actor())
    committed = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    card = json.loads(CARD_PATH.read_text(encoding="utf-8"))
    agents = json.loads(AGENTS_PATH.read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    problems = []
    if _stable_snapshot(live) != _stable_snapshot(committed):
        for key in sorted(set(_stable_snapshot(live)) | set(_stable_snapshot(committed))):
            if _stable_snapshot(live).get(key) != _stable_snapshot(committed).get(key):
                problems.append(f"snapshot field drift: {key}")
    if card != build_card(live, base):
        problems.append("agent-card.json does not match live Store metadata")
    if agents != build_agents(live, base):
        problems.append("agents.json does not match live Store metadata")
    if schema != build_schema(live, base):
        problems.append("schema.jsonld does not match live Store metadata")
    if problems:
        return False, "FAILED: " + "; ".join(problems)
    return True, (
        f"ok: {live['title']} v{live['version']} matches the committed snapshot, "
        f"agent-card.json, agents.json and schema.jsonld (base {base})"
    )


def validate_card(card: dict) -> list[str]:
    errors = []
    for field in ("name", "description", "version"):
        if not isinstance(card.get(field), str) or not card[field].strip():
            errors.append(f"missing required field: {field}")
    interfaces = card.get("supportedInterfaces")
    if not isinstance(interfaces, list) or not interfaces:
        errors.append("supportedInterfaces must be a non-empty array")
    else:
        first = interfaces[0]
        if not isinstance(first, dict):
            errors.append("supportedInterfaces[0] must be an object")
        else:
            if not str(first.get("url", "")).startswith("https://"):
                errors.append("supportedInterfaces[0].url must be an https URL")
            if first.get("protocolBinding") != "JSONRPC":
                errors.append("supportedInterfaces[0].protocolBinding must be JSONRPC")
            if first.get("protocolVersion") != "1.0":
                errors.append("supportedInterfaces[0].protocolVersion must be 1.0")
    provider = card.get("provider")
    if not isinstance(provider, dict) or not provider.get("organization") or not provider.get("url"):
        errors.append("provider.organization and provider.url are required")
    caps = card.get("capabilities")
    if not isinstance(caps, dict) or not all(
        isinstance(caps.get(k), bool) for k in ("streaming", "pushNotifications", "extendedAgentCard")
    ):
        errors.append("capabilities must declare streaming, pushNotifications and extendedAgentCard booleans")
    for mode_field in ("defaultInputModes", "defaultOutputModes"):
        modes = card.get(mode_field)
        if not isinstance(modes, list) or not modes:
            errors.append(f"{mode_field} must be a non-empty array")
    skills = card.get("skills")
    if not isinstance(skills, list) or not skills:
        errors.append("skills must be a non-empty array")
    else:
        for idx, skill in enumerate(skills):
            for key in ("id", "name", "description", "tags"):
                if not skill.get(key):
                    errors.append(f"skills[{idx}].{key} is required")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate A2A discovery files for npm Package Scraper")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="regenerate the committed files from the live Store API")
    mode.add_argument("--check", action="store_true", help="verify the committed files match the live Store API")
    parser.add_argument(
        "--base-url",
        default=None,
        help="public deployment origin (default from agent-card.json or A2A_PUBLIC_URL)",
    )
    args = parser.parse_args(argv)

    if args.check:
        ok, message = check(args.base_url)
        print(message)
        return 0 if ok else 1

    snapshot = write_all(args.base_url)
    card = json.loads(CARD_PATH.read_text(encoding="utf-8"))
    errors = validate_card(card)
    if errors:
        print("generated card failed validation: " + "; ".join(errors))
        return 1
    print(
        f"wrote agent-card.json, agents.json, schema.jsonld and data/npm-package-scraper-actor.json for "
        f"{snapshot['title']} (v{snapshot['version']}, {len(card['skills'])} skills)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
