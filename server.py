#!/usr/bin/env python3
"""A2A v1.0 Agent Card and JSON-RPC server for the npm Package Scraper Apify Actor.

Serves the Agent-to-Agent discovery files and a working JSON-RPC 2.0 binding that
executes the public Apify Actor benthepythondev/npm-package-scraper and returns npm
package rows (downloads, dependencies, maintainers, license, quality scores) or
deterministic summaries as A2A task artifacts.

Routes:
    GET  /.well-known/agent-card.json   A2A v1.0 AgentCard
    GET  /.well-known/agents.json       agents.json catalog (array of agents)
    GET  /schema.jsonld                 Schema.org JSON-LD for the server and Actor offers
    GET  /llms.txt                      plain-text machine-readable summary
    POST /a2a                           A2A JSON-RPC 2.0 binding
    GET  /health                        health check
    GET  /                              endpoint index

Environment:
    APIFY_TOKEN          Apify API token used to run the Actor (required for requests)
    A2A_PUBLIC_URL       public origin for advertised URLs, e.g. https://agent.example.com
    APIFY_BASE_URL       override the Apify API base (default https://api.apify.com)
    A2A_ACTOR_ID         override the Actor id (default benthepythondev~npm-package-scraper)
    A2A_ACTOR_MEMORY     Actor memory in MiB per run (default 256, the cheapest one start event)
    A2A_MAX_CHARGE_USD   fixed maxTotalChargeUsd cap per run (default: estimated from maxResults)
    A2A_BEARER_TOKEN     when set, POST /a2a requires Authorization: Bearer <token>
    A2A_RUN_TIMEOUT      seconds to wait for an Actor run (default 240)
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import hmac
import json
import math
import os
import pathlib
import re
import sys
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

ROOT = pathlib.Path(__file__).resolve().parent
CARD_PATH = ROOT / "agent-card.json"
AGENTS_PATH = ROOT / "agents.json"
SCHEMA_PATH = ROOT / "schema.jsonld"
LLMS_PATH = ROOT / "llms.txt"

PRODUCT_URL = "https://apify.com/benthepythondev/npm-package-scraper"
SOURCE_URL = "https://www.npmjs.com/"
DEFAULT_ACTOR = "benthepythondev~npm-package-scraper"
DEFAULT_APIFY_BASE = "https://api.apify.com"
A2A_VERSION = "1.0"
MAX_BODY_BYTES = 1_000_000
MAX_TASKS = 500
MAX_DATASET_ITEMS = 100_000
MODES = ("popular", "search", "keyword", "author", "details")
SORT_OPTIONS = ("popularity", "quality", "maintenance", "optimal")
MAX_PACKAGE_NAMES = 1000
MIN_MAX_RESULTS = 1
MAX_MAX_RESULTS = 1000
DEFAULT_MAX_RESULTS = 50
DEFAULT_MEMORY_MBYTES = 256
FREE_ITEM_PRICE_USD = 0.002
FREE_START_PRICE_USD = 0.00005

SKILL_PACKAGES = "npm-package-scraper.get_packages"
SKILL_SUMMARY = "npm-package-scraper.packages_summary"
SKILL_IDS = (SKILL_PACKAGES, SKILL_SUMMARY)

ALLOWED_INPUT_KEYS = ("scrapeMode", "searchQuery", "keyword", "author", "packageNames", "sortBy", "maxResults")
PAIR_KEYS = {
    "search": ("searchQuery", "search mode requires 'searchQuery' parameter"),
    "keyword": ("keyword", "keyword mode requires 'keyword' parameter"),
    "author": ("author", "author mode requires 'author' parameter"),
    "details": ("packageNames", "details mode requires 'packageNames' parameter"),
}

# npm package name rules: lowercase, optional @scope/ prefix, URL-safe characters, 1 to 214 chars.
_PACKAGE_NAME_RE = re.compile(r"^(?:@[a-z0-9-~][a-z0-9-._~]*/)?[a-z0-9-~][a-z0-9-._~]*$")

TERMINAL_STATES = {
    "TASK_STATE_COMPLETED",
    "TASK_STATE_FAILED",
    "TASK_STATE_CANCELED",
    "TASK_STATE_REJECTED",
}
TASK_STATES = {
    "TASK_STATE_SUBMITTED",
    "TASK_STATE_WORKING",
    "TASK_STATE_COMPLETED",
    "TASK_STATE_FAILED",
    "TASK_STATE_CANCELED",
    "TASK_STATE_REJECTED",
    "TASK_STATE_INPUT_REQUIRED",
    "TASK_STATE_AUTH_REQUIRED",
}

SUMMARY_WORDS = (
    "summary",
    "summarize",
    "summarise",
    "statistics",
    "stats",
    "breakdown",
    "analysis",
    "analyze",
    "analyse",
    "report",
    "overview",
    "average",
    "median",
    "mean",
    "totals",
    "total downloads",
    "total dependencies",
    "top packages",
    "top npm",
    "which packages",
    "how many packages",
    "date range",
    "license distribution",
    "package distribution",
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class A2AError(Exception):
    def __init__(self, code: int, message: str, reason: str = "", metadata: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason
        self.metadata = metadata or {}


class InvalidParams(A2AError):
    def __init__(self, message: str, metadata: dict | None = None):
        super().__init__(-32602, message, "INVALID_PARAMS", metadata)


class ConfigError(Exception):
    pass


class ApifyRunError(Exception):
    pass


class TaskCanceled(Exception):
    def __init__(self, run_id: str = ""):
        super().__init__("task canceled")
        self.run_id = run_id


def _rpc_error(rpc_id, code: int, message: str, reason: str = "", metadata: dict | None = None) -> dict:
    err: dict = {"code": code, "message": message}
    if reason:
        err["data"] = [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": reason,
                "domain": "a2a-protocol.org",
                "metadata": metadata or {},
            }
        ]
    return {"jsonrpc": "2.0", "id": rpc_id, "error": err}


def _agent_message(text: str, task_id: str, context_id: str) -> dict:
    return {
        "messageId": uuid.uuid4().hex,
        "role": "ROLE_AGENT",
        "taskId": task_id,
        "contextId": context_id,
        "parts": [{"text": text, "mediaType": "text/plain"}],
    }


# ---- Input parsing ------------------------------------------------------------------------------------------------


def _maybe_json(text: str):
    text = (text or "").strip()
    if not text or text[0] not in "[{":
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def package_name(value) -> str | None:
    """Return a trimmed npm package name when valid, else None."""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or len(name) > 214 or name in (".", ".."):
        return None
    return name if _PACKAGE_NAME_RE.fullmatch(name) else None


def _valid_author(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lstrip("@")
    if not text or len(text) > 100 or "/" in text:
        return None
    return text if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", text) else None


_QUERY_PATTERNS = (
    re.compile(r"\bmaxResults\s*[:=]?\s*(\d{1,4})\b", re.IGNORECASE),
    re.compile(
        r"\b(?:top|first|limit(?:\s+to)?|max(?:imum)?(?:\s+(?:results?|rows?|packages?|items?|records?))?)\s*[:=]?\s*(\d{1,4})\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(\d{1,4})\s+(?:(?:latest|newest|top|popular)\s+)?(?:npm\s+)?(?:packages?|rows?|items?|results?|records?)\b",
        re.IGNORECASE,
    ),
)
_KEYWORD_PHRASE = re.compile(r"\bkeyword(?:/tag)?\s*(?:[:=]\s*)?([@A-Za-z0-9][A-Za-z0-9._/-]*)", re.IGNORECASE)
_AUTHOR_PHRASE = re.compile(
    r"\b(?:by|author|maintainer)\s*(?:[:=]\s*)?@?([A-Za-z0-9][A-Za-z0-9._-]*)", re.IGNORECASE
)
_SEARCH_PHRASE = re.compile(
    r"\bsearch(?:\s+npm)?(?:\s+for)?\s+([^,;]+)",
    re.IGNORECASE,
)
_SORT_PHRASE = re.compile(r"\bsort(?:ed)?\s+by\s+(popularity|quality|maintenance|optimal)\b", re.IGNORECASE)

_STOPWORDS = {
    "npm", "npmjs", "package", "packages", "pkg", "pkgs", "scraper", "scrape", "fetch", "get", "show", "list",
    "find", "search", "detail", "details", "registry", "data", "info", "information", "metadata", "stats",
    "statistics", "summary", "summarize", "summarise", "breakdown", "analysis", "analyze", "analyse", "report",
    "overview", "license", "licenses", "dependency", "dependencies", "devdependencies", "maintainer",
    "maintainers", "author", "authors", "publisher", "keyword", "keywords", "tag", "tags", "download",
    "downloads", "weekly", "monthly", "types", "typescript", "score", "scores", "quality", "popularity",
    "maintenance", "optimal", "popular", "most", "top", "first", "latest", "newest", "recent", "limit", "max",
    "maxresults", "for", "and", "with", "by", "from", "of", "the", "a", "an", "in", "on", "to", "me", "my",
    "all", "each", "per", "what", "which", "who", "is", "are", "have", "has", "how", "many", "that", "these",
    "those", "about", "their", "this", "them", "show", "give", "need", "want", "please", "actor", "a2a",
    "json", "text", "rows", "row", "items", "item", "results", "result", "records", "record", "via", "apify",
    "sorted", "sort", "compare", "version", "versions", "name", "names", "count", "counts", "total", "totals",
}


def _parse_text(text: str) -> dict:
    """Deterministically extract the Actor input from a plain-text request."""
    raw = text or ""
    out: dict = {}
    low = raw.lower()
    working = raw

    # maxResults: the earliest match of any pattern wins.
    best_pos: int | None = None
    best_count: int | None = None
    best_span: tuple[int, int] | None = None
    for pattern in _QUERY_PATTERNS:
        match = pattern.search(working)
        if match and (best_pos is None or match.start() < best_pos):
            best_pos = match.start()
            best_count = int(match.group(1))
            best_span = match.span()
    if best_count is not None:
        out["maxResults"] = min(max(best_count, MIN_MAX_RESULTS), MAX_MAX_RESULTS)
    if best_span:
        working = working[: best_span[0]] + " " + working[best_span[1]:]

    sort_match = _SORT_PHRASE.search(working)
    if sort_match:
        out["sortBy"] = sort_match.group(1).lower()
        working = working[: sort_match.start()] + " " + working[sort_match.end():]

    keyword_match = _KEYWORD_PHRASE.search(working)
    if keyword_match and keyword_match.group(1).lower() not in _STOPWORDS:
        out["scrapeMode"] = "keyword"
        out["keyword"] = keyword_match.group(1)
        return out

    author_match = _AUTHOR_PHRASE.search(working)
    if author_match:
        candidate = _valid_author(author_match.group(1))
        if candidate and candidate.lower() not in _STOPWORDS and candidate.lower() not in SORT_OPTIONS:
            out["scrapeMode"] = "author"
            out["author"] = candidate
            return out

    search_match = _SEARCH_PHRASE.search(working)
    if search_match:
        words = [
            word
            for word in search_match.group(1).split()
            if word.lower() not in ("npm", "packages", "package", "registry")
        ]
        query = " ".join(words).strip(" .,:;-")
        if query:
            out["scrapeMode"] = "search"
            out["searchQuery"] = query
            return out

    names: list[str] = []
    without_urls = re.sub(r"https?://\S+", " ", working)
    for token in re.findall(r"@[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*|[A-Za-z0-9][A-Za-z0-9._-]*", without_urls):
        cleaned = package_name(token)
        if cleaned and cleaned not in names and cleaned.lower() not in _STOPWORDS:
            names.append(cleaned)
    if names:
        out["scrapeMode"] = "details"
        out["packageNames"] = names[:MAX_PACKAGE_NAMES]
    elif "mode" in low:
        for mode in MODES:
            if re.search(rf"\bmode\s*[:=]?\s*{mode}\b", low):
                out["scrapeMode"] = mode
                break
    return out


def _wants_summary(text: str) -> bool:
    low = (text or "").lower()
    return any(word in low for word in SUMMARY_WORDS)


def parse_intent(message: dict) -> tuple[str, dict]:
    """Return (skill_id, raw_input) from an A2A Message."""
    data: dict = {}
    texts: list[str] = []
    for part in message.get("parts") or []:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("data"), dict):
            data.update(part["data"])
        elif isinstance(part.get("text"), str):
            texts.append(part["text"])
    text = " ".join(texts).strip()

    skill = data.pop("skill", None) or data.pop("skillId", None)
    if isinstance(data.get("arguments"), dict):
        args = dict(data.pop("arguments"))
        args.pop("skill", None)
        args.update({k: v for k, v in data.items() if k != "arguments"})
        data = args
    elif isinstance(data.get("input"), dict):
        args = dict(data.pop("input"))
        args.pop("skill", None)
        args.update({k: v for k, v in data.items() if k != "input"})
        data = args

    if text:
        parsed = _maybe_json(text)
        if isinstance(parsed, dict):
            if isinstance(parsed.get("skill"), str) and not skill:
                skill = parsed.pop("skill")
            merged = dict(parsed)
            merged.update(data)
            data = merged
        else:
            for key, value in _parse_text(text).items():
                data.setdefault(key, value)

    if skill is None:
        skill = SKILL_SUMMARY if (text and _wants_summary(text)) else SKILL_PACKAGES
    if not isinstance(skill, str) or skill not in SKILL_IDS:
        raise InvalidParams(
            f"unknown skill: {skill!r}; supported skills: {', '.join(SKILL_IDS)}",
            {"skill": str(skill)},
        )
    return skill, data


def _coerce_int(value, field: str) -> int:
    if isinstance(value, bool):
        raise InvalidParams(f"{field} must be an integer", {"field": field})
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    raise InvalidParams(f"{field} must be an integer", {"field": field})


def _int_bounded(raw: dict, field: str, default: int, low: int, high: int) -> int:
    value = raw.get(field)
    if value is None or value == "":
        return default
    number = _coerce_int(value, field)
    if number < low or number > high:
        raise InvalidParams(
            f"{field} must be an integer from {low} to {high}",
            {"field": field, "min": low, "max": high, "value": number},
        )
    return number


def _as_string(raw: dict, field: str) -> str:
    value = raw.get(field)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidParams(f"{field} must be a string", {"field": field})
    text = value.strip()
    if field in ("searchQuery", "keyword") and "\n" in text:
        raise InvalidParams(f"{field} must be a single line of text", {"field": field})
    return text


def _package_list(raw: dict) -> list[str]:
    value = raw.get("packageNames")
    if value is None:
        return []
    if not isinstance(value, list):
        raise InvalidParams("packageNames must be an array of npm package names", {"field": "packageNames"})
    items = value
    if len(items) > MAX_PACKAGE_NAMES:
        raise InvalidParams(
            f"packageNames can list at most {MAX_PACKAGE_NAMES} package names",
            {"field": "packageNames", "max": MAX_PACKAGE_NAMES},
        )
    cleaned: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise InvalidParams("packageNames must contain strings", {"field": "packageNames"})
        name = package_name(item)
        if name is None:
            raise InvalidParams(
                f"invalid npm package name: {item.strip()!r}",
                {"field": "packageNames", "value": item[:80]},
            )
        if name not in cleaned:
            cleaned.append(name)
    return cleaned


def build_actor_input(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise InvalidParams("input must be a JSON object")
    unknown = [k for k in raw if k not in ALLOWED_INPUT_KEYS]
    if unknown:
        raise InvalidParams(
            f"unknown input field(s): {', '.join(sorted(map(str, unknown)))}",
            {"allowed": list(ALLOWED_INPUT_KEYS)},
        )

    mode_value = raw.get("scrapeMode")
    if mode_value is None or mode_value == "":
        mode_value = "popular"
    if not isinstance(mode_value, str) or mode_value.strip().lower() not in MODES:
        raise InvalidParams(
            f"scrapeMode must be one of {', '.join(MODES)}",
            {"field": "scrapeMode", "value": str(mode_value)[:40]},
        )
    mode = mode_value.strip().lower()

    search_query = _as_string(raw, "searchQuery")
    keyword = _as_string(raw, "keyword")
    author = _as_string(raw, "author")
    package_names = _package_list(raw)
    sort_value = raw.get("sortBy")
    if sort_value is None or sort_value == "":
        sort_value = "popularity"
    if not isinstance(sort_value, str) or sort_value.strip().lower() not in SORT_OPTIONS:
        raise InvalidParams(
            f"sortBy must be one of {', '.join(SORT_OPTIONS)}",
            {"field": "sortBy", "value": str(sort_value)[:40]},
        )
    sort_by = sort_value.strip().lower()
    max_results = _int_bounded(raw, "maxResults", DEFAULT_MAX_RESULTS, MIN_MAX_RESULTS, MAX_MAX_RESULTS)

    if mode in PAIR_KEYS:
        field, message = PAIR_KEYS[mode]
        value = {
            "searchQuery": search_query,
            "keyword": keyword,
            "author": author,
            "packageNames": package_names,
        }[field]
        if not value:
            raise InvalidParams(message, {"field": field, "scrapeMode": mode})

    return {
        "scrapeMode": mode,
        "searchQuery": search_query,
        "keyword": keyword,
        "author": author,
        "packageNames": package_names,
        "sortBy": sort_by,
        "maxResults": max_results,
    }


# ---- Deterministic aggregation over returned rows ------------------------------------------------------------------


def _num_float(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _stats(values: list[float], digits: int = 4) -> dict:
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return {
        "count": len(values),
        "min": round(min(values), digits),
        "max": round(max(values), digits),
        "mean": round(sum(values) / len(values), digits),
        "median": round(median, digits),
        "total": round(sum(values), digits),
    }


CORE_FIELDS = (
    "name",
    "version",
    "description",
    "license",
    "downloads_weekly",
    "downloads_monthly",
    "dependencies",
    "dev_dependencies",
    "maintainers",
    "has_types",
    "created_at",
    "modified_at",
)


def _is_missing(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return False


def _parse_date(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _host_of(url) -> str:
    if not isinstance(url, str) or not url.strip():
        return ""
    text = url.strip()
    if text.startswith("git+"):
        text = text[4:]
    if text.startswith("git://"):
        text = "https://" + text[6:]
    parsed = urlparse(text if "://" in text else "https://" + text)
    host = (parsed.netloc or "").lower()
    if not host:
        return ""
    host = host.split("@")[-1].split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    if "." not in host or not re.fullmatch(r"[a-z0-9.-]+", host):
        return ""
    return host


def _text_excerpt(value, limit: int = 140) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _package_digest(row: dict) -> dict:
    deps = row.get("dependencies") if isinstance(row.get("dependencies"), list) else []
    dev_deps = row.get("dev_dependencies") if isinstance(row.get("dev_dependencies"), list) else []
    return {
        "name": row.get("name"),
        "version": row.get("version"),
        "description_excerpt": _text_excerpt(row.get("description")),
        "license": row.get("license"),
        "downloads_weekly": row.get("downloads_weekly"),
        "downloads_monthly": row.get("downloads_monthly"),
        "has_types": row.get("has_types"),
        "score_final": row.get("score_final"),
        "dependency_count": len(deps),
        "dev_dependency_count": len(dev_deps),
    }


def _date_digest(row: dict | None, field: str) -> dict | None:
    if not row:
        return None
    return {"name": row.get("name"), "version": row.get("version"), field: row.get(field)}


def summarize_packages(items: list) -> dict:
    rows = [r for r in items if isinstance(r, dict)]
    package_count = len(rows)

    by_license: Counter = Counter()
    license_missing = 0
    with_types = without_types = 0
    weekly: list[float] = []
    monthly: list[float] = []
    weekly_nonzero: list[tuple[float, int, dict]] = []
    score_final: list[float] = []
    score_final_ranked: list[tuple[float, int, dict]] = []
    score_quality: list[float] = []
    score_popularity: list[float] = []
    score_maintenance: list[float] = []
    dependents: list[float] = []
    dep_lens: list[float] = []
    dev_dep_lens: list[float] = []
    dep_ranked: list[tuple[float, int, dict]] = []
    zero_weekly = zero_monthly = 0
    with_dependencies = total_dependencies = with_dev_dependencies = total_dev_dependencies = 0
    dep_lists_at_50 = 0
    by_maintainer: Counter = Counter()
    keywords: Counter = Counter()
    repo_hosts: Counter = Counter()
    by_publisher: Counter = Counter()
    by_author: Counter = Counter()
    created_dated: list[tuple[datetime, int, dict]] = []
    modified_dated: list[tuple[datetime, int, dict]] = []
    missing: Counter = Counter()
    first_record = None

    for index, row in enumerate(rows):
        if first_record is None:
            first_record = _package_digest(row)
        for field in CORE_FIELDS:
            if _is_missing(row.get(field)):
                missing[field] += 1

        license_value = row.get("license")
        if isinstance(license_value, (dict,)):
            name = license_value.get("type") if isinstance(license_value.get("type"), str) else ""
            license_value = name or None
        if isinstance(license_value, str) and license_value.strip():
            by_license[license_value.strip()] += 1
        else:
            license_missing += 1

        if row.get("has_types") is True:
            with_types += 1
        elif row.get("has_types") is False:
            without_types += 1

        week_value = _num_float(row.get("downloads_weekly"))
        if week_value is not None:
            weekly.append(week_value)
            if week_value == 0:
                zero_weekly += 1
            weekly_nonzero.append((week_value, index, row))
        month_value = _num_float(row.get("downloads_monthly"))
        if month_value is not None:
            monthly.append(month_value)
            if month_value == 0:
                zero_monthly += 1

        final_value = _num_float(row.get("score_final"))
        if final_value is not None:
            score_final.append(final_value)
            score_final_ranked.append((final_value, index, row))
        for bucket, field in (
            (score_quality, "score_quality"),
            (score_popularity, "score_popularity"),
            (score_maintenance, "score_maintenance"),
            (dependents, "dependents_count"),
        ):
            number = _num_float(row.get(field))
            if number is not None:
                bucket.append(number)

        deps = row.get("dependencies") if isinstance(row.get("dependencies"), list) else []
        dev_deps = row.get("dev_dependencies") if isinstance(row.get("dev_dependencies"), list) else []
        if isinstance(row.get("dependencies"), list):
            dep_lens.append(float(len(deps)))
            if len(deps) == 50:
                dep_lists_at_50 += 1
        if isinstance(row.get("dev_dependencies"), list):
            dev_dep_lens.append(float(len(dev_deps)))
            if len(dev_deps) == 50:
                dep_lists_at_50 += 1
        if deps:
            with_dependencies += 1
            total_dependencies += len(deps)
        if dev_deps:
            with_dev_dependencies += 1
            total_dev_dependencies += len(dev_deps)
        dep_ranked.append((float(len(deps)), index, row))

        for name in row.get("maintainers") if isinstance(row.get("maintainers"), list) else []:
            if isinstance(name, str) and name.strip():
                by_maintainer[name.strip()] += 1
        for kw in row.get("keywords") if isinstance(row.get("keywords"), list) else []:
            if isinstance(kw, str) and kw.strip():
                keywords[kw.strip()] += 1

        host = _host_of(row.get("repository_url"))
        if host:
            repo_hosts[host] += 1
        publisher = row.get("publisher_name")
        if isinstance(publisher, str) and publisher.strip():
            by_publisher[publisher.strip()] += 1
        author = row.get("author_name")
        if isinstance(author, str) and author.strip():
            by_author[author.strip()] += 1

        created = _parse_date(row.get("created_at"))
        if created is not None:
            created_dated.append((created, index, row))
        modified = _parse_date(row.get("modified_at"))
        if modified is not None:
            modified_dated.append((modified, index, row))

    weekly_nonzero.sort(key=lambda item: (-item[0], item[1]))
    score_final_ranked.sort(key=lambda item: (-item[0], item[1]))
    dep_ranked.sort(key=lambda item: (-item[0], item[1]))

    created_oldest = min(created_dated, key=lambda item: (item[0], item[1]))[2] if created_dated else None
    created_newest = max(created_dated, key=lambda item: (item[0], -item[1]))[2] if created_dated else None
    modified_oldest = min(modified_dated, key=lambda item: (item[0], item[1]))[2] if modified_dated else None
    modified_newest = max(modified_dated, key=lambda item: (item[0], -item[1]))[2] if modified_dated else None

    return {
        "package_count": package_count,
        "by_license": dict(by_license.most_common()),
        "license_missing": license_missing,
        "with_types": with_types,
        "without_types": without_types,
        "downloads_weekly_stats": _stats(weekly),
        "downloads_monthly_stats": _stats(monthly),
        "zero_weekly_downloads": zero_weekly,
        "zero_monthly_downloads": zero_monthly,
        "score_final_stats": _stats(score_final),
        "score_quality_stats": _stats(score_quality),
        "score_popularity_stats": _stats(score_popularity),
        "score_maintenance_stats": _stats(score_maintenance),
        "dependents_count_stats": _stats(dependents),
        "dependencies_stats": _stats(dep_lens),
        "dev_dependencies_stats": _stats(dev_dep_lens),
        "with_dependencies": with_dependencies,
        "total_dependencies": total_dependencies,
        "with_dev_dependencies": with_dev_dependencies,
        "total_dev_dependencies": total_dev_dependencies,
        "dependency_lists_at_50": dep_lists_at_50,
        "top_packages_by_weekly_downloads": [
            _package_digest(row) for _value, _index, row in weekly_nonzero[:5]
        ],
        "top_packages_by_score_final": [
            _package_digest(row) for _value, _index, row in score_final_ranked[:5]
        ],
        "top_packages_by_dependencies": [_package_digest(row) for _value, _index, row in dep_ranked[:5]],
        "by_maintainer": dict(by_maintainer.most_common()),
        "maintainer_count": len(by_maintainer),
        "keywords": dict(keywords.most_common()),
        "keyword_count": len(keywords),
        "repository_hosts": dict(repo_hosts.most_common()),
        "by_publisher_name": dict(by_publisher.most_common()),
        "by_author_name": dict(by_author.most_common()),
        "date_range": {
            "created_oldest": _date_digest(created_oldest, "created_at"),
            "created_newest": _date_digest(created_newest, "created_at"),
            "modified_oldest": _date_digest(modified_oldest, "modified_at"),
            "modified_newest": _date_digest(modified_newest, "modified_at"),
        },
        "field_coverage": {
            field: sum(1 for row in rows if not _is_missing(row.get(field))) for field in CORE_FIELDS
        },
        "missing_fields": {field: missing[field] for field in sorted(missing)},
        "first_record": first_record,
        "note": (
            "Computed only from the rows returned by the npm Package Scraper run. Counts are returned rows, "
            "not npm totals. Search, keyword, author and popular modes can return downloads_weekly 0, "
            "downloads_monthly 0, license null and has_types false, and details mode leaves score fields "
            "null; those values are reported in missing_fields where applicable and never treated as zero "
            "unless the row holds a numeric zero. Statistics cover rows whose value parses as a number and "
            "round to four decimals. top_packages_by_weekly_downloads ranks up to five rows by numeric "
            "downloads_weekly with ties broken by row order; top_packages_by_score_final ranks by "
            "score_final; top_packages_by_dependencies ranks by dependencies list length. "
            "dependency_lists_at_50 counts dependency or dev_dependency lists at the Actor's 50-entry "
            "truncation cap. repository_hosts counts the lowercase host of each repository_url with a leading "
            "www. removed. date_range parses ISO 8601 created_at and modified_at values."
        ),
    }


# ---- Apify API client ----------------------------------------------------------------------------------------------


def estimate_run_charge(actor_input: dict, memory_mbytes: int = DEFAULT_MEMORY_MBYTES) -> float:
    """Upper-bound Free-tier charge for one run: maxResults rows plus one no_results marker row and start events."""
    rows = int(actor_input.get("maxResults") or DEFAULT_MAX_RESULTS)
    start_events = max(1, math.ceil(memory_mbytes / 1024))
    return round((rows + 1) * FREE_ITEM_PRICE_USD + start_events * FREE_START_PRICE_USD, 6)


class ApifyClient:
    def __init__(
        self,
        token: str | None = None,
        base_url: str | None = None,
        actor: str | None = None,
        timeout: float | None = None,
        poll_interval: float = 1.0,
        memory_mbytes: int | None = None,
        max_charge_usd: float | None = None,
    ):
        self.token = (token if token is not None else os.environ.get("APIFY_TOKEN", "")).strip()
        self.base_url = (base_url or os.environ.get("APIFY_BASE_URL") or DEFAULT_APIFY_BASE).rstrip("/")
        self.actor = actor or os.environ.get("A2A_ACTOR_ID") or DEFAULT_ACTOR
        if timeout is None:
            try:
                timeout = float(os.environ.get("A2A_RUN_TIMEOUT", "240"))
            except ValueError:
                timeout = 240.0
        self.timeout = timeout
        self.poll_interval = poll_interval
        if memory_mbytes is None:
            try:
                memory_mbytes = int(os.environ.get("A2A_ACTOR_MEMORY", str(DEFAULT_MEMORY_MBYTES)))
            except ValueError:
                memory_mbytes = DEFAULT_MEMORY_MBYTES
        self.memory_mbytes = memory_mbytes if memory_mbytes and memory_mbytes > 0 else DEFAULT_MEMORY_MBYTES
        if max_charge_usd is None:
            raw_cap = (os.environ.get("A2A_MAX_CHARGE_USD") or "").strip()
            try:
                max_charge_usd = float(raw_cap) if raw_cap else None
            except ValueError:
                max_charge_usd = None
        self.max_charge_usd = max_charge_usd if max_charge_usd and max_charge_usd > 0 else None

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        if not self.token:
            raise ConfigError(
                "APIFY_TOKEN is not set on the server; add it to the environment and restart so the agent can run the Actor."
            )
        query = urlencode({"token": self.token})
        url = f"{self.base_url}{path}?{query}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json", "User-Agent": "npm-package-scraper-a2a/1.0"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, method=method, headers=headers)
        try:
            with urlopen(request, timeout=30) as response:
                body = response.read()
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise ApifyRunError(f"Apify API returned HTTP {exc.code}: {detail or exc.reason}") from None
        except (URLError, TimeoutError, OSError) as exc:
            raise ApifyRunError(f"Apify API request failed: {exc}") from None
        try:
            return json.loads(body.decode("utf-8"))
        except ValueError:
            raise ApifyRunError("Apify API returned a non-JSON response") from None

    def start_run(self, actor_input: dict) -> dict:
        if not self.token:
            raise ConfigError(
                "APIFY_TOKEN is not set on the server; add it to the environment and restart so the agent can run the Actor."
            )
        cap = self.max_charge_usd or estimate_run_charge(actor_input, self.memory_mbytes)
        query = urlencode(
            {
                "token": self.token,
                "memory": str(self.memory_mbytes),
                "maxTotalChargeUsd": f"{cap:.6f}",
            }
        )
        url = f"{self.base_url}/v2/acts/{quote(self.actor, safe='~')}/runs?{query}"
        data = json.dumps(actor_input).encode("utf-8")
        request = Request(
            url,
            data=data,
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "npm-package-scraper-a2a/1.0",
            },
        )
        try:
            with urlopen(request, timeout=30) as response:
                body = response.read()
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise ApifyRunError(f"Apify API returned HTTP {exc.code}: {detail or exc.reason}") from None
        except (URLError, TimeoutError, OSError) as exc:
            raise ApifyRunError(f"Apify API request failed: {exc}") from None
        try:
            result = json.loads(body.decode("utf-8"))
        except ValueError:
            raise ApifyRunError("Apify API returned a non-JSON response") from None
        data_obj = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data_obj, dict) or not data_obj.get("id"):
            raise ApifyRunError("Apify API did not return a run object")
        return data_obj

    def get_run(self, run_id: str) -> dict:
        result = self._request("GET", f"/v2/actor-runs/{quote(run_id)}")
        return result.get("data") or {}

    def abort_run(self, run_id: str) -> dict:
        result = self._request("POST", f"/v2/actor-runs/{quote(run_id)}/abort")
        return result.get("data") or {}

    def dataset_items(self, dataset_id: str, limit: int = MAX_DATASET_ITEMS) -> list:
        items: list = []
        offset = 0
        page_size = 1000
        while len(items) < limit:
            want = min(page_size, limit - len(items))
            query = urlencode({"token": self.token, "clean": "true", "limit": str(want), "offset": str(offset)})
            url = f"{self.base_url}/v2/datasets/{quote(dataset_id)}/items?{query}"
            request = Request(
                url,
                method="GET",
                headers={"Accept": "application/json", "User-Agent": "npm-package-scraper-a2a/1.0"},
            )
            try:
                with urlopen(request, timeout=60) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            except HTTPError as exc:
                raise ApifyRunError(f"Apify dataset request returned HTTP {exc.code}") from None
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                raise ApifyRunError(f"Apify dataset request failed: {exc}") from None
            if not isinstance(payload, list) or not payload:
                break
            items.extend(payload)
            if len(payload) < want:
                break
            offset += len(payload)
        return items[:limit]

    def run_and_collect(
        self, actor_input: dict, cancel_event: threading.Event | None = None, on_run=None
    ) -> tuple[dict, list]:
        run = self.start_run(actor_input)
        run_id = run["id"]
        if on_run:
            on_run(run)
        deadline = time.time() + self.timeout
        while True:
            if cancel_event is not None and cancel_event.is_set():
                try:
                    self.abort_run(run_id)
                except Exception:
                    pass
                raise TaskCanceled(run_id)
            status = run.get("status")
            if status == "SUCCEEDED":
                break
            if status in {"FAILED", "ABORTED", "TIMED-OUT"}:
                detail = str(run.get("statusMessage") or status)
                raise ApifyRunError(f"Actor run {run_id} ended with {status}: {detail}")
            if time.time() > deadline:
                try:
                    self.abort_run(run_id)
                except Exception:
                    pass
                raise ApifyRunError(f"Actor run {run_id} did not finish within {int(self.timeout)} seconds")
            time.sleep(self.poll_interval)
            run = self.get_run(run_id)
        dataset_id = run.get("defaultDatasetId")
        if not dataset_id:
            raise ApifyRunError(f"Actor run {run_id} succeeded without a default dataset")
        items = self.dataset_items(dataset_id, limit=MAX_DATASET_ITEMS)
        return run, items


# ---- In-memory task store ------------------------------------------------------------------------------------------


class TaskStore:
    def __init__(self, max_tasks: int = MAX_TASKS):
        self._lock = threading.Lock()
        self._tasks: dict[str, dict] = {}
        self._order: list[str] = []
        self._events: dict[str, threading.Event] = {}
        self._runs: dict[str, str] = {}
        self.max_tasks = max_tasks

    def create(self, context_id: str, message: dict) -> tuple[dict, threading.Event]:
        now = _now()
        task_id = uuid.uuid4().hex
        task = {
            "id": task_id,
            "contextId": context_id,
            "status": {"state": "TASK_STATE_SUBMITTED", "timestamp": now},
            "history": [message],
            "artifacts": [],
        }
        event = threading.Event()
        with self._lock:
            self._tasks[task_id] = task
            self._order.append(task_id)
            self._events[task_id] = event
            while len(self._order) > self.max_tasks:
                old = self._order.pop(0)
                self._tasks.pop(old, None)
                self._events.pop(old, None)
                self._runs.pop(old, None)
        return self._copy(task), event

    def _copy(self, task: dict) -> dict:
        return copy.deepcopy(task)

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            return self._copy(task) if task else None

    def event(self, task_id: str) -> threading.Event | None:
        with self._lock:
            return self._events.get(task_id)

    def set_run(self, task_id: str, run_id: str) -> None:
        with self._lock:
            self._runs[task_id] = run_id

    def set_state(
        self,
        task_id: str,
        state: str,
        message: dict | None = None,
        artifacts: list | None = None,
        record_history: bool = False,
    ) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return
            if task["status"]["state"] in TERMINAL_STATES:
                return
            task["status"]["state"] = state
            task["status"]["timestamp"] = _now()
            if message is not None:
                task["status"]["message"] = message
                if record_history:
                    task["history"].append(message)
            if artifacts is not None:
                task["artifacts"] = artifacts

    def fail(self, task_id: str, text: str) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task or task["status"]["state"] in TERMINAL_STATES:
                return
            message = _agent_message(text, task_id, task["contextId"])
            task["status"]["state"] = "TASK_STATE_FAILED"
            task["status"]["timestamp"] = _now()
            task["status"]["message"] = message
            task["history"].append(message)

    def cancel(self, task_id: str) -> tuple[dict | None, bool]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None, False
            if task["status"]["state"] in TERMINAL_STATES:
                return self._copy(task), False
            event = self._events.get(task_id)
            if event is not None:
                event.set()
            message = _agent_message("Task canceled by the client.", task_id, task["contextId"])
            task["status"]["state"] = "TASK_STATE_CANCELED"
            task["status"]["timestamp"] = _now()
            task["status"]["message"] = message
            task["history"].append(message)
            return self._copy(task), True

    def list_tasks(
        self,
        context_id: str | None,
        status: str | None,
        page_size: int,
        offset: int,
        history_length: int | None,
        include_artifacts: bool,
    ) -> dict:
        with self._lock:
            tasks = [copy.deepcopy(t) for t in self._tasks.values()]
        tasks.sort(key=lambda t: t["status"].get("timestamp") or "", reverse=True)
        if context_id:
            tasks = [t for t in tasks if t.get("contextId") == context_id]
        if status:
            tasks = [t for t in tasks if t["status"].get("state") == status]
        total = len(tasks)
        page = tasks[offset : offset + page_size]
        rendered = []
        for task in page:
            if history_length is not None:
                if history_length <= 0:
                    task.pop("history", None)
                else:
                    task["history"] = (task.get("history") or [])[-history_length:]
            if not include_artifacts:
                task.pop("artifacts", None)
            rendered.append(task)
        next_offset = offset + page_size
        token = ""
        if next_offset < total:
            token = base64.urlsafe_b64encode(str(next_offset).encode()).decode().rstrip("=")
        return {"tasks": rendered, "nextPageToken": token, "pageSize": page_size, "totalSize": total}


# ---- A2A service ---------------------------------------------------------------------------------------------------


def _clean_dataset_rows(raw_items: list) -> tuple[list[dict], str, str]:
    """Return (real rows, no_results note, no_results message) from raw dataset items."""
    rows: list[dict] = []
    no_results_note = ""
    no_results_message = ""
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        if item.get("status") == "no_results":
            message = str(item.get("message") or "").strip()
            if message:
                no_results_message = message
            continue
        rows.append(item)
    if not rows and no_results_message:
        no_results_note = no_results_message
    return rows, no_results_note, no_results_message


class A2AService:
    def __init__(self, card_template: dict, agents_template: list, client: ApifyClient, store: TaskStore):
        self.card_template = card_template
        self.agents_template = agents_template
        self.client = client
        self.store = store
        self.public_url = ""
        self.bearer_token = ""

    def card_for(self, origin: str) -> dict:
        card = copy.deepcopy(self.card_template)
        interfaces = card.get("supportedInterfaces") or []
        if interfaces:
            interfaces[0]["url"] = origin.rstrip("/") + "/a2a"
        if self.bearer_token:
            card["securitySchemes"] = {
                "bearerAuth": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}
            }
            card["securityRequirements"] = [{"schemes": {"bearerAuth": {"list": []}}}]
        return card

    def agents_for(self, origin: str) -> list:
        clean = origin.rstrip("/")
        catalog = copy.deepcopy(self.agents_template)
        for agent in catalog:
            agent["url"] = clean + "/a2a"
            if "agent_card_url" in agent:
                agent["agent_card_url"] = clean + "/.well-known/agent-card.json"
            if self.bearer_token:
                agent["authentication"] = {"type": "bearer", "header": "Authorization", "scheme": "Bearer"}
        return catalog

    def execute(self, task_id: str, context_id: str, skill: str, actor_input: dict, event: threading.Event) -> None:
        self.store.set_state(
            task_id,
            "TASK_STATE_WORKING",
            _agent_message(
                f"Running npm Package Scraper on Apify for {_params_text(actor_input)}.",
                task_id,
                context_id,
            ),
        )
        try:
            run, raw_items = self.client.run_and_collect(
                actor_input, cancel_event=event, on_run=lambda r: self.store.set_run(task_id, r.get("id", ""))
            )
        except TaskCanceled:
            return
        except ConfigError as exc:
            self.store.fail(task_id, str(exc))
            return
        except ApifyRunError as exc:
            self.store.fail(task_id, f"The npm Package Scraper run failed: {exc}")
            return
        except Exception as exc:  # keep the task machine-readable on unexpected errors
            self.store.fail(task_id, f"Unexpected server error: {exc}")
            return

        if event.is_set():
            return

        items, no_results_note, _message = _clean_dataset_rows(raw_items)
        payload = {
            "skill": skill,
            "input": actor_input,
            "count": len(items),
            "items": items,
            "runId": run.get("id"),
            "datasetId": run.get("defaultDatasetId"),
            "source": PRODUCT_URL,
        }
        if not items:
            note = str(run.get("statusMessage") or "").strip() or no_results_note
            payload["note"] = (
                note or "The run finished without returning an npm package for the supplied input."
            )
        if skill == SKILL_SUMMARY:
            summary = summarize_packages(items)
            payload["summary"] = summary
            text = _summary_text(summary, actor_input)
        else:
            text = _records_text(len(items), actor_input)
        artifact = {
            "artifactId": uuid.uuid4().hex,
            "name": "npm-packages" if skill == SKILL_PACKAGES else "npm-packages-summary",
            "description": (
                "npm package rows returned by the npm Package Scraper Apify Actor."
                if skill == SKILL_PACKAGES
                else "Deterministic summary computed from the returned npm package rows."
            ),
            "parts": [
                {"data": payload, "mediaType": "application/json"},
                {"text": text, "mediaType": "text/plain"},
            ],
            "metadata": {
                "provider": "benthepythondev",
                "actor": self.client.actor.replace("~", "/"),
                "product_url": PRODUCT_URL,
                "run_id": run.get("id"),
                "dataset_id": run.get("defaultDatasetId"),
                "source_url": SOURCE_URL,
            },
        }
        message = _agent_message(text, task_id, context_id)
        self.store.set_state(task_id, "TASK_STATE_COMPLETED", message, artifacts=[artifact], record_history=True)

    def handle_rpc(self, request: dict, headers: dict) -> dict | None:
        if not isinstance(request, dict):
            raise A2AError(-32600, "Request payload validation error", "INVALID_REQUEST")
        rpc_id = request.get("id")
        if request.get("jsonrpc") != "2.0":
            return _rpc_error(rpc_id, -32600, "Request payload validation error", "INVALID_REQUEST")
        method = request.get("method")
        if not isinstance(method, str) or not method:
            return _rpc_error(rpc_id, -32600, "Request payload validation error", "INVALID_REQUEST")
        params = request.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _rpc_error(rpc_id, -32602, "Invalid parameters", "INVALID_PARAMS")

        version = (headers.get("A2A-Version") or headers.get("a2a-version") or "").strip()
        if version and version not in (A2A_VERSION, A2A_VERSION + ".0", "1"):
            return _rpc_error(
                rpc_id,
                -32009,
                f"Unsupported A2A protocol version: {version}",
                "VERSION_NOT_SUPPORTED",
                {"version": version},
            )

        if "id" not in request:
            try:
                self.dispatch(method, params)
            except Exception:
                pass
            return None
        try:
            result = self.dispatch(method, params)
        except A2AError as exc:
            return _rpc_error(rpc_id, exc.code, exc.message, exc.reason, exc.metadata)
        except Exception as exc:
            return _rpc_error(rpc_id, -32603, "Internal error", "INTERNAL_ERROR", {"detail": str(exc)})

        return {"jsonrpc": "2.0", "id": rpc_id, "result": result}

    def dispatch(self, method: str, params: dict):
        if method == "SendMessage":
            return self.send_message(params)
        if method == "GetTask":
            return self.get_task(params)
        if method == "ListTasks":
            return self.list_tasks(params)
        if method == "CancelTask":
            return self.cancel_task(params)
        if method in ("SendStreamingMessage", "SubscribeToTask", "GetExtendedAgentCard"):
            raise A2AError(
                -32004,
                f"{method} is not supported by this agent (streaming and extended cards are disabled)",
                "UNSUPPORTED_OPERATION",
            )
        if method in (
            "CreateTaskPushNotificationConfig",
            "GetTaskPushNotificationConfig",
            "ListTaskPushNotificationConfigs",
            "DeleteTaskPushNotificationConfig",
        ):
            raise A2AError(-32003, "Push notifications are not supported by this agent", "PUSH_NOTIFICATION_NOT_SUPPORTED")
        raise A2AError(-32601, f"Method not found: {method}", "METHOD_NOT_FOUND")

    def send_message(self, params: dict) -> dict:
        message = params.get("message")
        if not isinstance(message, dict):
            raise InvalidParams("message is required", {"field": "message"})
        message_id = message.get("messageId")
        if not isinstance(message_id, str) or not message_id.strip():
            raise InvalidParams("message.messageId is required", {"field": "message.messageId"})
        role = message.get("role")
        if not isinstance(role, str) or role.lower() not in ("role_user", "user"):
            raise InvalidParams("message.role must be ROLE_USER", {"field": "message.role"})
        parts = message.get("parts")
        if not isinstance(parts, list) or not parts:
            raise InvalidParams("message.parts must be a non-empty array", {"field": "message.parts"})
        for idx, part in enumerate(parts):
            if not isinstance(part, dict) or not any(k in part for k in ("text", "raw", "url", "data")):
                raise InvalidParams(
                    f"message.parts[{idx}] must contain text, raw, url or data",
                    {"field": f"message.parts[{idx}]"},
                )

        skill, raw_input = parse_intent(message)
        actor_input = build_actor_input(raw_input)

        context_id = message.get("contextId") or uuid.uuid4().hex
        user_message = {
            "messageId": message_id,
            "role": "ROLE_USER",
            "contextId": context_id,
            "parts": parts,
        }
        if message.get("taskId"):
            user_message["taskId"] = message["taskId"]
        task, event = self.store.create(context_id, user_message)
        configuration = params.get("configuration") or {}
        if not isinstance(configuration, dict):
            raise InvalidParams("configuration must be an object", {"field": "configuration"})
        return_immediately = bool(configuration.get("returnImmediately"))

        if return_immediately:
            thread = threading.Thread(
                target=self.execute, args=(task["id"], context_id, skill, actor_input, event), daemon=True
            )
            thread.start()
            return {"task": task}

        self.execute(task["id"], context_id, skill, actor_input, event)
        return {"task": self.store.get(task["id"]) or task}

    def get_task(self, params: dict) -> dict:
        task_id = params.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise InvalidParams("id is required", {"field": "id"})
        task = self.store.get(task_id)
        if not task:
            raise A2AError(-32001, "Task not found", "TASK_NOT_FOUND", {"taskId": task_id})
        history_length = params.get("historyLength")
        if history_length is not None:
            if isinstance(history_length, bool) or not isinstance(history_length, int) or history_length < 0:
                raise InvalidParams("historyLength must be a non-negative integer", {"field": "historyLength"})
            if history_length == 0:
                task.pop("history", None)
            else:
                task["history"] = (task.get("history") or [])[-history_length:]
        return task

    def list_tasks(self, params: dict) -> dict:
        context_id = params.get("contextId")
        if context_id is not None and not isinstance(context_id, str):
            raise InvalidParams("contextId must be a string", {"field": "contextId"})
        status = params.get("status")
        if status is not None and (not isinstance(status, str) or status not in TASK_STATES):
            raise InvalidParams("status must be a valid TaskState name", {"field": "status"})
        page_size = params.get("pageSize", 20)
        if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1 or page_size > 100:
            raise InvalidParams("pageSize must be an integer from 1 to 100", {"field": "pageSize"})
        page_token = params.get("pageToken") or ""
        offset = 0
        if page_token:
            try:
                padded = page_token + "=" * (-len(page_token) % 4)
                offset = int(base64.urlsafe_b64decode(padded.encode()).decode())
            except Exception:
                raise InvalidParams("pageToken is invalid", {"field": "pageToken"}) from None
            if offset < 0:
                raise InvalidParams("pageToken is invalid", {"field": "pageToken"})
        history_length = params.get("historyLength")
        if history_length is not None and (
            isinstance(history_length, bool) or not isinstance(history_length, int) or history_length < 0
        ):
            raise InvalidParams("historyLength must be a non-negative integer", {"field": "historyLength"})
        include_artifacts = bool(params.get("includeArtifacts", False))
        return self.store.list_tasks(context_id, status, page_size, offset, history_length, include_artifacts)

    def cancel_task(self, params: dict) -> dict:
        task_id = params.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise InvalidParams("id is required", {"field": "id"})
        task, ok = self.store.cancel(task_id)
        if task is None:
            raise A2AError(-32001, "Task not found", "TASK_NOT_FOUND", {"taskId": task_id})
        if not ok:
            raise A2AError(-32002, "Task is not cancelable", "TASK_NOT_CANCELABLE", {"taskId": task_id})
        return task


def _params_text(actor_input: dict) -> str:
    mode = actor_input.get("scrapeMode", "popular")
    if mode == "search":
        target = f"searchQuery={actor_input.get('searchQuery', '')}"
    elif mode == "keyword":
        target = f"keyword={actor_input.get('keyword', '')}"
    elif mode == "author":
        target = f"author={actor_input.get('author', '')}"
    elif mode == "details":
        names = actor_input.get("packageNames") or []
        joined = ",".join(names[:5])
        if len(names) > 5:
            joined += f",+{len(names) - 5} more"
        target = f"packageNames={joined}"
    else:
        target = "popular"
    extra = ""
    if mode in ("search", "keyword", "author"):
        extra = f", sortBy={actor_input.get('sortBy', 'popularity')}"
    return f"scrapeMode={mode}, {target}, maxResults={actor_input.get('maxResults', DEFAULT_MAX_RESULTS)}{extra}"


def _records_text(count: int, actor_input: dict) -> str:
    if count == 0:
        return (
            f"npm Package Scraper returned no npm package rows for {_params_text(actor_input)}. "
            f"The mode, query or package names may match nothing on npm; the Actor writes a no_results "
            f"marker row when nothing is found. Actor page: {PRODUCT_URL}"
        )
    return (
        f"npm Package Scraper returned {count} npm package row(s) for {_params_text(actor_input)}. "
        f"Rows carry name, version, description, keywords, author_name, author_email, publisher_name, "
        f"maintainers, license, homepage, repository_url, bugs_url, npm_url, downloads_weekly, "
        f"downloads_monthly, dependents_count, dependencies, dev_dependencies, created_at, modified_at, "
        f"has_types, node_version, score_final, score_quality, score_popularity, score_maintenance and "
        f"scraped_at. Rows are in the task artifact as JSON. Actor page: {PRODUCT_URL}"
    )


def _summary_text(summary: dict, actor_input: dict) -> str:
    if not summary.get("package_count"):
        return (
            f"No npm package rows were returned for {_params_text(actor_input)}, so there is nothing to "
            f"summarize. Actor page: {PRODUCT_URL}"
        )
    parts = [f"npm package summary of {summary['package_count']} row(s) for {_params_text(actor_input)}."]
    if summary.get("by_license"):
        parts.append(
            "Licenses: "
            + ", ".join(f"{name} {count}" for name, count in summary["by_license"].items())
            + (
                f"; missing {summary['license_missing']}."
                if summary.get("license_missing")
                else "."
            )
        )
    parts.append(
        f"TypeScript types: {summary.get('with_types', 0)} with types, {summary.get('without_types', 0)} without."
    )
    weekly = summary.get("downloads_weekly_stats") or {}
    if weekly.get("count"):
        parts.append(
            f"Weekly downloads: {weekly['count']} value(s), min {weekly['min']}, max {weekly['max']}, mean "
            f"{weekly['mean']}, median {weekly['median']}, total {weekly['total']}; zero rows "
            f"{summary.get('zero_weekly_downloads', 0)}."
        )
    monthly = summary.get("downloads_monthly_stats") or {}
    if monthly.get("count"):
        parts.append(
            f"Monthly downloads: {monthly['count']} value(s), min {monthly['min']}, max {monthly['max']}, mean "
            f"{monthly['mean']}, median {monthly['median']}, total {monthly['total']}; zero rows "
            f"{summary.get('zero_monthly_downloads', 0)}."
        )
    for label, key in (
        ("score_final", "score_final_stats"),
        ("score_quality", "score_quality_stats"),
        ("score_popularity", "score_popularity_stats"),
        ("score_maintenance", "score_maintenance_stats"),
    ):
        stats = summary.get(key) or {}
        if stats.get("count"):
            parts.append(
                f"{label}: {stats['count']} value(s), min {stats['min']}, max {stats['max']}, mean "
                f"{stats['mean']}, median {stats['median']}."
            )
    dep_stats = summary.get("dependencies_stats") or {}
    if dep_stats.get("count"):
        parts.append(
            f"Dependencies: {summary.get('with_dependencies', 0)} package(s) with dependencies, "
            f"{summary.get('total_dependencies', 0)} total; per-package list max {dep_stats['max']}, mean "
            f"{dep_stats['mean']}; dev dependencies {summary.get('total_dev_dependencies', 0)} total; lists at "
            f"the 50-entry cap: {summary.get('dependency_lists_at_50', 0)}."
        )
    top = summary.get("top_packages_by_weekly_downloads") or []
    if top:
        parts.append(
            "Top packages by weekly downloads: "
            + ", ".join(f"{item.get('name')} ({item.get('downloads_weekly')})" for item in top[:5])
            + "."
        )
    top_score = summary.get("top_packages_by_score_final") or []
    if top_score:
        parts.append(
            "Top packages by score_final: "
            + ", ".join(f"{item.get('name')} ({item.get('score_final')})" for item in top_score[:5])
            + "."
        )
    top_deps = summary.get("top_packages_by_dependencies") or []
    if top_deps:
        parts.append(
            "Top packages by dependency count: "
            + ", ".join(f"{item.get('name')} ({item.get('dependency_count')})" for item in top_deps[:5])
            + "."
        )
    if summary.get("by_maintainer"):
        parts.append(
            "Top maintainers: "
            + ", ".join(f"{name} ({count})" for name, count in list(summary["by_maintainer"].items())[:5])
            + "."
        )
    if summary.get("repository_hosts"):
        parts.append(
            "Repository hosts: "
            + ", ".join(f"{name} ({count})" for name, count in list(summary["repository_hosts"].items())[:5])
            + "."
        )
    date_range = summary.get("date_range") or {}
    created_oldest = date_range.get("created_oldest")
    created_newest = date_range.get("created_newest")
    if created_oldest and created_newest:
        parts.append(
            f"Created range: {created_oldest.get('name')} ({created_oldest.get('created_at')}) to "
            f"{created_newest.get('name')} ({created_newest.get('created_at')})."
        )
    if summary.get("missing_fields"):
        fields = ", ".join(f"{key} x{value}" for key, value in summary["missing_fields"].items())
        parts.append(f"Missing values: {fields}.")
    parts.append(f"Actor page: {PRODUCT_URL}")
    return " ".join(parts)


# ---- HTTP layer ----------------------------------------------------------------------------------------------------


class A2AHandler(BaseHTTPRequestHandler):
    server_version = "NpmPackageScraperA2AServer/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # never log request paths that could carry tokens
        status = args[1] if len(args) > 1 else ""
        sys.stderr.write(f"[npm-package-scraper-a2a] {self.command} {status}\n")

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, A2A-Version, A2A-Extensions")

    def _send_json(self, status: int, payload, extra_headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _origin(self) -> str:
        public = (self.server.a2a.public_url or "").strip() if hasattr(self.server, "a2a") else ""
        if public:
            return public.rstrip("/")
        host = self.headers.get("Host") or "127.0.0.1"
        proto = self.headers.get("X-Forwarded-Proto") or (
            "http" if host.startswith(("127.0.0.1", "localhost", "[::1]")) else "https"
        )
        return f"{proto}://{host}"

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlparse(self.path).path
        service: A2AService = self.server.a2a
        if path in ("/.well-known/agent-card.json", "/agent-card.json"):
            card = service.card_for(self._origin())
            body = json.dumps(card, ensure_ascii=False, sort_keys=True).encode("utf-8")
            etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "public, max-age=3600")
                self._cors()
                self.end_headers()
                return
            self._send_json(200, card, {"Cache-Control": "public, max-age=3600", "ETag": etag})
            return
        if path in ("/.well-known/agents.json", "/agents.json"):
            catalog = service.agents_for(self._origin())
            self._send_json(200, catalog, {"Cache-Control": "public, max-age=3600"})
            return
        if path == "/schema.jsonld":
            if SCHEMA_PATH.is_file():
                self._send_json(200, load_json(SCHEMA_PATH), {"Cache-Control": "public, max-age=3600"})
            else:
                self._send_json(404, {"error": "not_found"})
            return
        if path == "/llms.txt":
            if LLMS_PATH.is_file():
                body = LLMS_PATH.read_text(encoding="utf-8").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
            else:
                self._send_json(404, {"error": "not_found"})
            return
        if path == "/health":
            self._send_json(
                200, {"status": "healthy", "service": "npm-package-scraper-a2a", "a2a_version": A2A_VERSION}
            )
            return
        if path in ("/", ""):
            origin = self._origin()
            self._send_json(
                200,
                {
                    "name": "npm Package Scraper A2A agent",
                    "protocol": "A2A 1.0 (JSON-RPC 2.0 binding)",
                    "agent_card": origin + "/.well-known/agent-card.json",
                    "agents_catalog": origin + "/.well-known/agents.json",
                    "rpc_endpoint": origin + "/a2a",
                    "product_url": PRODUCT_URL,
                },
            )
            return
        if path == "/a2a":
            self._send_json(405, {"error": "method_not_allowed", "detail": "POST JSON-RPC 2.0 to /a2a"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/a2a", "/"):
            self._send_json(404, {"error": "not_found"})
            return
        service: A2AService = self.server.a2a
        token = service.bearer_token
        if token:
            header = self.headers.get("Authorization") or ""
            expected = "Bearer " + token
            if not hmac.compare_digest(header.encode(), expected.encode()):
                self._send_json(
                    401, {"error": "unauthorized", "detail": "Bearer token required"}, {"WWW-Authenticate": "Bearer"}
                )
                return
        length_header = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_header)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413 if length > MAX_BODY_BYTES else 400, {"error": "invalid_body"})
            return
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            self._send_json(200, _rpc_error(None, -32700, "Invalid JSON payload", "JSON_PARSE_ERROR"))
            return
        headers = {k: v for k, v in self.headers.items()}
        if isinstance(payload, list):
            if not payload:
                self._send_json(200, _rpc_error(None, -32600, "Request payload validation error", "INVALID_REQUEST"))
                return
            responses = []
            for item in payload:
                try:
                    response = service.handle_rpc(item, headers)
                except A2AError as exc:
                    response = _rpc_error(
                        item.get("id") if isinstance(item, dict) else None, exc.code, exc.message, exc.reason, exc.metadata
                    )
                if response is not None:
                    responses.append(response)
            if not responses:
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self._cors()
                self.end_headers()
                return
            self._send_json(200, responses)
            return
        if not isinstance(payload, dict):
            self._send_json(200, _rpc_error(None, -32600, "Request payload validation error", "INVALID_REQUEST"))
            return
        response = service.handle_rpc(payload, headers)
        if response is None:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self._cors()
            self.end_headers()
            return
        self._send_json(200, response)


class A2AServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, service: A2AService, public_url: str = ""):
        self.a2a = service
        self.a2a.public_url = public_url
        super().__init__(address, A2AHandler)


def load_json(path: pathlib.Path):
    return json.loads(path.read_text(encoding="utf-8"))


def create_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    *,
    client: ApifyClient | None = None,
    store: TaskStore | None = None,
    card: dict | None = None,
    agents: list | None = None,
    public_url: str | None = None,
    bearer_token: str | None = None,
) -> A2AServer:
    card_template = card if card is not None else load_json(CARD_PATH)
    agents_template = agents if agents is not None else load_json(AGENTS_PATH)
    service = A2AService(
        card_template,
        agents_template,
        client or ApifyClient(),
        store or TaskStore(),
    )
    service.bearer_token = (bearer_token if bearer_token is not None else os.environ.get("A2A_BEARER_TOKEN", "")).strip()
    resolved_public = public_url if public_url is not None else os.environ.get("A2A_PUBLIC_URL", "")
    return A2AServer((host, port), service, public_url=resolved_public)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A2A v1.0 server for the npm Package Scraper Apify Actor")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--actor", default=None, help="Apify Actor id (default benthepythondev~npm-package-scraper)"
    )
    parser.add_argument("--apify-base", default=None, help="Apify API base URL (default https://api.apify.com)")
    parser.add_argument("--max-run-timeout", type=float, default=None, help="seconds to wait for one Actor run")
    args = parser.parse_args(argv)

    client = ApifyClient(actor=args.actor, base_url=args.apify_base, timeout=args.max_run_timeout)
    httpd = create_server(args.host, args.port, client=client)
    print(f"npm Package Scraper A2A server on http://{args.host}:{args.port}")
    print(f"Agent Card: http://{args.host}:{args.port}/.well-known/agent-card.json")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
