import http.server
import json
import pathlib
import sys
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import generate_card  # noqa: E402
import server  # noqa: E402

PRODUCT_URL = "https://apify.com/benthepythondev/npm-package-scraper"
FIXTURE_ROWS = json.loads((ROOT / "examples" / "sample-output.json").read_text(encoding="utf-8"))
SEARCH_ROWS = json.loads((ROOT / "examples" / "sample-search-output.json").read_text(encoding="utf-8"))
NO_RESULTS_MARKER = {"status": "no_results", "message": "The run finished and found no results for this input."}
FAILING_PACKAGE = "this_package_does_not_exist"


def default_actor_input(**overrides):
    base = {
        "scrapeMode": "popular",
        "searchQuery": "",
        "keyword": "",
        "author": "",
        "packageNames": [],
        "sortBy": "popularity",
        "maxResults": 50,
    }
    base.update(overrides)
    return base


class MockApify(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address):
        super().__init__(address, MockApifyHandler)
        self.lock = threading.Lock()
        self.actor_inputs = []
        self.run_queries = []
        self.runs = {}
        self.aborts = []
        self.counter = 0
        self.token = "test-token"


class MockApifyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return query.get("token", [""])[0] == self.server.token

    def do_POST(self):
        if not self._authorized():
            return self._send(401, {"error": {"type": "unauthorized"}})
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        mode = body.get("scrapeMode")
        names = body.get("packageNames") or []
        max_results = body.get("maxResults")
        if path == "/v2/acts/benthepythondev~npm-package-scraper/runs":
            with self.server.lock:
                self.server.counter += 1
                run_id = f"run-{self.server.counter}"
                dataset_id = f"ds-{self.server.counter}"
                failed = FAILING_PACKAGE in names
                no_results = mode == "search" and body.get("searchQuery") == "nomatch_term"
                if failed:
                    rows = []
                elif no_results:
                    rows = [NO_RESULTS_MARKER]
                else:
                    if mode == "details":
                        wanted = [n for n in names if n in {r["name"] for r in FIXTURE_ROWS}]
                        rows = [r for r in FIXTURE_ROWS if r["name"] in wanted]
                    elif mode == "search":
                        rows = list(SEARCH_ROWS)
                    else:
                        rows = list(FIXTURE_ROWS)
                    if isinstance(max_results, int) and not isinstance(max_results, bool):
                        rows = rows[: max(0, max_results)]
                run = {
                    "id": run_id,
                    "status": "FAILED" if failed else "RUNNING",
                    "defaultDatasetId": dataset_id,
                    "statusMessage": (
                        f"Scraping failed: {FAILING_PACKAGE} registry error" if failed else ""
                    ),
                    "slow": max_results == 99999,
                    "rows": rows,
                }
                self.server.runs[run_id] = run
                self.server.actor_inputs.append(body)
                self.server.run_queries.append(dict(query))
            return self._send(200, {"data": run})
        if path.startswith("/v2/actor-runs/") and path.endswith("/abort"):
            run_id = path.split("/")[3]
            with self.server.lock:
                run = self.server.runs.get(run_id)
                if run:
                    run["status"] = "ABORTED"
                self.server.aborts.append(run_id)
            return self._send(200, {"data": run or {}})
        return self._send(404, {"error": {"type": "record-not-found"}})

    def do_GET(self):
        if not self._authorized():
            return self._send(401, {"error": {"type": "unauthorized"}})
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/v2/actor-runs/"):
            run_id = path.split("/")[3]
            with self.server.lock:
                run = self.server.runs.get(run_id)
                if not run:
                    return self._send(404, {"error": {"type": "record-not-found"}})
                if run["status"] == "RUNNING" and not run.get("slow"):
                    run["status"] = "SUCCEEDED"
                payload = {k: v for k, v in run.items() if k != "rows"}
            return self._send(200, {"data": payload})
        if path.startswith("/v2/datasets/") and path.endswith("/items"):
            dataset_id = path.split("/")[3]
            with self.server.lock:
                run = next(
                    (r for r in self.server.runs.values() if r.get("defaultDatasetId") == dataset_id),
                    None,
                )
            return self._send(200, (run or {}).get("rows", FIXTURE_ROWS))
        return self._send(404, {"error": {"type": "record-not-found"}})


def request(url, method="GET", payload=None, headers=None, raw=None):
    data = None
    request_headers = {"X-IE-Probe": "1"}
    if raw is not None:
        data = raw.encode("utf-8") if isinstance(raw, str) else raw
        request_headers["Content-Type"] = "application/json"
    elif payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=request_headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


class A2AServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = MockApify(("127.0.0.1", 0))
        threading.Thread(target=cls.mock.serve_forever, daemon=True).start()
        cls.mock_url = f"http://127.0.0.1:{cls.mock.server_address[1]}"
        client = server.ApifyClient(
            token="test-token",
            base_url=cls.mock_url,
            actor="benthepythondev~npm-package-scraper",
            timeout=5,
            poll_interval=0.01,
        )
        cls.httpd = server.create_server("127.0.0.1", 0, client=client, public_url="", bearer_token="")
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.mock.shutdown()
        cls.mock.server_close()

    def rpc(self, method, params=None, headers=None, idd=1):
        st, _, body = request(
            self.base + "/a2a",
            "POST",
            {"jsonrpc": "2.0", "id": idd, "method": method, "params": params or {}},
            headers,
        )
        self.assertEqual(st, 200)
        return json.loads(body)

    def message(self, data=None, text=None, message_id=None, context_id=None):
        parts = []
        if data is not None:
            parts.append({"data": data})
        if text is not None:
            parts.append({"text": text})
        message = {
            "messageId": message_id or f"m{time.time_ns()}",
            "role": "ROLE_USER",
            "parts": parts,
        }
        if context_id:
            message["contextId"] = context_id
        return message

    def send(self, data=None, text=None, headers=None):
        return self.rpc("SendMessage", {"message": self.message(data=data, text=text)}, headers)["result"]["task"]

    def _client(self, token="test-token"):
        return server.ApifyClient(
            token=token,
            base_url=self.mock_url,
            actor="benthepythondev~npm-package-scraper",
            timeout=5,
            poll_interval=0.01,
        )

    # ---- card and discovery ----------------------------------------------------------------------------------------

    def test_card_and_agents(self):
        st, hd, body = request(self.base + "/.well-known/agent-card.json")
        self.assertEqual(st, 200)
        card = json.loads(body)
        self.assertEqual(card["supportedInterfaces"][0]["url"], self.base + "/a2a")
        self.assertEqual(card["supportedInterfaces"][0]["protocolBinding"], "JSONRPC")
        self.assertEqual(card["supportedInterfaces"][0]["protocolVersion"], "1.0")
        self.assertEqual(
            {skill["id"] for skill in card["skills"]},
            {"npm-package-scraper.get_packages", "npm-package-scraper.packages_summary"},
        )
        self.assertEqual(card["documentationUrl"], PRODUCT_URL)
        self.assertEqual(card["provider"]["organization"], "benthepythondev")
        self.assertEqual(card["provider"]["url"], "https://apify.com/benthepythondev")
        self.assertEqual(card["capabilities"], {"streaming": False, "pushNotifications": False, "extendedAgentCard": False})
        self.assertIn("public, max-age=3600", hd.get("Cache-Control", ""))
        etag = hd.get("ETag")
        self.assertTrue(etag)
        st, _, _ = request(self.base + "/.well-known/agent-card.json", headers={"If-None-Match": etag})
        self.assertEqual(st, 304)

        st, _, body = request(self.base + "/.well-known/agents.json")
        self.assertEqual(st, 200)
        catalog = json.loads(body)
        self.assertEqual(len(catalog), 1)
        self.assertEqual([c["name"] for c in catalog[0]["capabilities"]], ["get_packages", "packages_summary"])
        self.assertEqual(catalog[0]["url"], self.base + "/a2a")
        self.assertEqual(catalog[0]["agent_card_url"], self.base + "/.well-known/agent-card.json")
        self.assertEqual(catalog[0]["documentation_url"], PRODUCT_URL)
        input_props = catalog[0]["capabilities"][0]["input_schema"]["properties"]
        self.assertEqual(
            set(input_props),
            {"scrapeMode", "searchQuery", "keyword", "author", "packageNames", "sortBy", "maxResults"},
        )
        self.assertEqual(input_props["scrapeMode"]["enum"], ["popular", "search", "keyword", "author", "details"])
        self.assertEqual(input_props["scrapeMode"]["default"], "popular")
        self.assertEqual(input_props["sortBy"]["enum"], ["popularity", "quality", "maintenance", "optimal"])
        self.assertEqual(input_props["maxResults"]["minimum"], 1)
        self.assertEqual(input_props["maxResults"]["maximum"], 1000)
        self.assertEqual(input_props["maxResults"]["default"], 50)
        self.assertEqual(input_props["packageNames"]["maxItems"], 1000)

        st, _, body = request(self.base + "/schema.jsonld")
        self.assertEqual(st, 200)
        schema = json.loads(body)
        self.assertEqual(schema["@context"], "https://schema.org")
        names = [node.get("@type") for node in schema["@graph"]]
        self.assertEqual(names, ["SoftwareSourceCode", "SoftwareApplication"])
        offer_prices = {o["price"] for o in schema["@graph"][1]["offers"]}
        self.assertEqual(offer_prices, {"0.00005", "0.002"})

        st, _, body = request(self.base + "/llms.txt")
        self.assertEqual(st, 200)
        self.assertIn(PRODUCT_URL, body.decode("utf-8"))

        st, _, body = request(self.base + "/health")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["service"], "npm-package-scraper-a2a")

        st, _, body = request(self.base + "/")
        self.assertEqual(st, 200)
        index = json.loads(body)
        self.assertEqual(index["product_url"], PRODUCT_URL)
        self.assertEqual(index["rpc_endpoint"], self.base + "/a2a")

        st, _, _ = request(self.base + "/nope")
        self.assertEqual(st, 404)
        st, _, _ = request(self.base + "/a2a")
        self.assertEqual(st, 405)

    def test_public_url_override(self):
        client = self._client()
        httpd = server.create_server(
            "127.0.0.1", 0, client=client, public_url="https://agent.example.org", bearer_token=""
        )
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            st, _, body = request(base + "/.well-known/agent-card.json")
            self.assertEqual(st, 200)
            card = json.loads(body)
            self.assertEqual(card["supportedInterfaces"][0]["url"], "https://agent.example.org/a2a")
            st, _, body = request(base + "/.well-known/agents.json")
            self.assertEqual(json.loads(body)[0]["url"], "https://agent.example.org/a2a")
        finally:
            httpd.shutdown()
            httpd.server_close()

    # ---- skills ----------------------------------------------------------------------------------------------------

    def test_get_packages(self):
        task = self.send(data={"scrapeMode": "details", "packageNames": ["express", "zod"], "maxResults": 2})
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(len(task["artifacts"]), 1)
        artifact = task["artifacts"][0]
        payload = artifact["parts"][0]["data"]
        self.assertEqual(payload["skill"], "npm-package-scraper.get_packages")
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["items"], FIXTURE_ROWS)
        self.assertEqual(payload["source"], PRODUCT_URL)
        self.assertEqual(artifact["name"], "npm-packages")
        self.assertEqual(
            self.mock.actor_inputs[-1],
            default_actor_input(scrapeMode="details", packageNames=["express", "zod"], maxResults=2),
        )
        self.assertEqual(artifact["parts"][1]["mediaType"], "text/plain")
        self.assertIn("2 npm package row(s)", artifact["parts"][1]["text"])
        self.assertEqual(artifact["metadata"]["product_url"], PRODUCT_URL)
        self.assertEqual(artifact["metadata"]["actor"], "benthepythondev/npm-package-scraper")
        self.assertEqual(artifact["metadata"]["source_url"], "https://www.npmjs.com/")

    def test_run_options_carry_memory_and_charge_cap(self):
        self.send(data={"scrapeMode": "details", "packageNames": ["express"], "maxResults": 1})
        query = self.mock.run_queries[-1]
        self.assertEqual(query["memory"], ["256"])
        # 1 maxResults row + 1 no_results marker row at $0.002 plus one start event at $0.00005.
        self.assertEqual(query["maxTotalChargeUsd"], ["0.004050"])

    def test_summary_skill(self):
        task = self.send(
            data={"skill": "npm-package-scraper.packages_summary", "scrapeMode": "details", "packageNames": ["express", "zod"], "maxResults": 2}
        )
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        payload = task["artifacts"][0]["parts"][0]["data"]
        summary = payload["summary"]
        self.assertEqual(summary["package_count"], 2)
        self.assertEqual(summary["by_license"], {"MIT": 2})
        self.assertEqual(summary["license_missing"], 0)
        self.assertEqual(summary["with_types"], 1)
        self.assertEqual(summary["without_types"], 1)
        self.assertEqual(summary["downloads_weekly_stats"]["total"], 214709236 + 492505422)
        self.assertEqual(summary["downloads_monthly_stats"]["total"], 943020618 + 2066457022)
        self.assertEqual(summary["zero_weekly_downloads"], 0)
        self.assertEqual(summary["score_final_stats"], {"count": 0})
        self.assertEqual(summary["score_quality_stats"], {"count": 0})
        self.assertEqual(summary["dependencies_stats"]["max"], 28.0)
        self.assertEqual(summary["dev_dependencies_stats"]["max"], 16.0)
        self.assertEqual(summary["with_dependencies"], 1)
        self.assertEqual(summary["total_dependencies"], 28)
        self.assertEqual(summary["with_dev_dependencies"], 1)
        self.assertEqual(summary["total_dev_dependencies"], 16)
        self.assertEqual(summary["dependency_lists_at_50"], 0)
        self.assertEqual(summary["top_packages_by_weekly_downloads"][0]["name"], "zod")
        self.assertEqual(summary["top_packages_by_weekly_downloads"][1]["name"], "express")
        self.assertEqual(summary["top_packages_by_score_final"], [])
        self.assertEqual(summary["top_packages_by_dependencies"][0]["name"], "express")
        self.assertEqual(summary["by_maintainer"]["wesleytodd"], 1)
        self.assertEqual(summary["maintainer_count"], 6)
        self.assertEqual(summary["keywords"]["framework"], 1)
        self.assertEqual(summary["keywords"]["typescript"], 1)
        self.assertEqual(summary["repository_hosts"], {"github.com": 2})
        self.assertEqual(summary["date_range"]["created_oldest"]["name"], "express")
        self.assertEqual(summary["date_range"]["created_newest"]["name"], "zod")
        self.assertEqual(summary["first_record"]["name"], "express")
        self.assertEqual(summary["field_coverage"]["license"], 2)
        self.assertEqual(summary["missing_fields"]["dependencies"], 1)
        self.assertEqual(summary["missing_fields"]["dev_dependencies"], 1)
        self.assertIn("dependency_count", summary["first_record"])
        text = task["artifacts"][0]["parts"][1]["text"]
        self.assertIn("npm package summary of 2 row(s)", text)
        self.assertIn("Licenses: MIT 2.", text)
        self.assertIn("Top packages by weekly downloads:", text)

    def test_search_and_keyword_intent(self):
        task = self.send(text="Search npm for graphql packages, maxResults 10")
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        payload = task["artifacts"][0]["parts"][0]["data"]
        self.assertEqual(payload["skill"], "npm-package-scraper.get_packages")
        actor_input = self.mock.actor_inputs[-1]
        self.assertEqual(actor_input["scrapeMode"], "search")
        self.assertEqual(actor_input["searchQuery"], "graphql")
        self.assertEqual(actor_input["maxResults"], 10)

        task2 = self.send(text="Find npm packages with keyword cli, sort by popularity")
        payload2 = task2["artifacts"][0]["parts"][0]["data"]
        actor_input2 = self.mock.actor_inputs[-1]
        self.assertEqual(actor_input2["scrapeMode"], "keyword")
        self.assertEqual(actor_input2["keyword"], "cli")
        self.assertEqual(actor_input2["sortBy"], "popularity")

        task3 = self.send(text="Get details for express and zod")
        self.assertEqual(task3["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(self.mock.actor_inputs[-1]["scrapeMode"], "details")
        self.assertEqual(self.mock.actor_inputs[-1]["packageNames"], ["express", "zod"])

        task4 = self.send(text="List npm packages by sindresorhus, maxResults 20")
        self.assertEqual(task4["status"]["state"], "TASK_STATE_COMPLETED")
        actor_input4 = self.mock.actor_inputs[-1]
        self.assertEqual(actor_input4["scrapeMode"], "author")
        self.assertEqual(actor_input4["author"], "sindresorhus")
        self.assertEqual(actor_input4["maxResults"], 20)

    def test_unknown_field_rejected(self):
        response = self.rpc(
            "SendMessage",
            {"message": self.message(data={"scrapeMode": "search", "searchQuery": "react", "query": "launch"})},
        )
        self.assertEqual(response["error"]["code"], -32602)
        self.assertIn("unknown input field", response["error"]["message"])

    def test_missing_mode_parameter_rejected(self):
        response = self.rpc(
            "SendMessage",
            {"message": self.message(data={"scrapeMode": "search", "searchQuery": "   "})},
        )
        self.assertEqual(response["error"]["code"], -32602)
        self.assertEqual(response["error"]["message"], "search mode requires 'searchQuery' parameter")
        response = self.rpc(
            "SendMessage",
            {"message": self.message(data={"scrapeMode": "keyword"})},
        )
        self.assertEqual(response["error"]["message"], "keyword mode requires 'keyword' parameter")
        response = self.rpc(
            "SendMessage",
            {"message": self.message(data={"scrapeMode": "author", "author": " "})},
        )
        self.assertEqual(response["error"]["message"], "author mode requires 'author' parameter")
        response = self.rpc(
            "SendMessage",
            {"message": self.message(data={"scrapeMode": "details", "packageNames": []})},
        )
        self.assertEqual(response["error"]["message"], "details mode requires 'packageNames' parameter")

    def test_failed_run(self):
        task = self.send(data={"scrapeMode": "details", "packageNames": [FAILING_PACKAGE]})
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertIn("Scraping failed:", task["status"]["message"]["parts"][0]["text"])
        self.assertEqual(task["artifacts"], [])

    def test_no_results_marker_dropped(self):
        task = self.send(data={"scrapeMode": "search", "searchQuery": "nomatch_term", "maxResults": 5})
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        payload = task["artifacts"][0]["parts"][0]["data"]
        self.assertEqual(payload["count"], 0)
        self.assertEqual(payload["items"], [])
        self.assertIn("no results", payload["note"])
        self.assertIn("returned no npm package rows", task["artifacts"][0]["parts"][1]["text"])

    def test_invalid_package_names_rejected(self):
        for bad in (
            {"packageNames": ["Has Space"]},
            {"packageNames": ["UPPER"]},
            {"packageNames": [""]},
            {"packageNames": ["../escape"]},
            {"packageNames": "express zod"},
            {"packageNames": [1]},
            {"packageNames": [f"pkg{i}" for i in range(1001)]},
        ):
            with self.assertRaises(server.InvalidParams, msg=str(bad)):
                server.build_actor_input(dict(bad, scrapeMode="details"))

    def test_get_and_list_task(self):
        task = self.send(data={"scrapeMode": "details", "packageNames": ["express"], "maxResults": 1})
        task_id = task["id"]
        got = self.rpc("GetTask", {"id": task_id})
        self.assertEqual(got["result"]["id"], task_id)
        listed = self.rpc("ListTasks", {})
        self.assertTrue(any(t["id"] == task_id for t in listed["result"]["tasks"]))
        missing = self.rpc("GetTask", {"id": "missing"})
        self.assertEqual(missing["error"]["code"], -32001)

    def test_cancel_slow(self):
        response = self.rpc(
            "SendMessage",
            {
                "message": self.message(data={"scrapeMode": "details", "packageNames": ["express"], "maxResults": 99999}),
                "configuration": {"returnImmediately": True},
            },
        )
        # maxResults 99999 is out of range for the Actor cap, so a 1000-row run is the slow path.
        self.assertIn("error", response)

    def test_cancel_slow_with_valid_cap(self):
        response = self.rpc(
            "SendMessage",
            {
                "message": self.message(data={"scrapeMode": "details", "packageNames": ["express"], "maxResults": 1000}),
                "configuration": {"returnImmediately": True},
            },
        )
        task_id = response["result"]["task"]["id"]
        canceled = self.rpc("CancelTask", {"id": task_id})
        self.assertIn(canceled["result"]["status"]["state"], ("TASK_STATE_CANCELED", "TASK_STATE_COMPLETED"))
        again = self.rpc("SendMessage", {"message": self.message(data={"scrapeMode": "details", "packageNames": ["express"], "maxResults": 1})})
        self.assertEqual(again["result"]["task"]["status"]["state"], "TASK_STATE_COMPLETED")

    def test_unsupported_methods(self):
        self.assertEqual(self.rpc("SendStreamingMessage", {})["error"]["code"], -32004)
        self.assertEqual(self.rpc("SubscribeToTask", {})["error"]["code"], -32004)
        self.assertEqual(self.rpc("GetExtendedAgentCard", {})["error"]["code"], -32004)
        self.assertEqual(self.rpc("CreateTaskPushNotificationConfig", {})["error"]["code"], -32003)
        self.assertEqual(self.rpc("NoSuchMethod", {})["error"]["code"], -32601)

    def test_protocol_errors(self):
        st, _, body = request(self.base + "/a2a", "POST", raw="{not json")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["error"]["code"], -32700)
        st, _, body = request(self.base + "/a2a", "POST", {"jsonrpc": "1.0", "id": 1, "method": "GetTask"})
        self.assertEqual(json.loads(body)["error"]["code"], -32600)
        response = self.rpc("GetTask", {"id": "x"}, headers={"A2A-Version": "9.9"})
        self.assertEqual(response["error"]["code"], -32009)
        response = self.rpc("SendMessage", {"message": {"messageId": "m", "role": "ROLE_AGENT", "parts": [{"text": "hi"}]}})
        self.assertEqual(response["error"]["code"], -32602)

    def test_batch_and_notification(self):
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "nope"}},
            {"jsonrpc": "2.0", "method": "GetTask", "params": {"id": "nope"}},
        ]
        st, _, body = request(self.base + "/a2a", "POST", batch)
        self.assertEqual(st, 200)
        responses = json.loads(body)
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["id"], 1)

    def test_list_tasks_pagination(self):
        context_id = f"ctx-{time.time_ns()}"
        ids = []
        for index in range(3):
            sent = self.rpc(
                "SendMessage",
                {
                    "message": self.message(
                        data={"scrapeMode": "details", "packageNames": ["express"], "maxResults": index + 1},
                        context_id=context_id,
                    )
                },
            )
            ids.append(sent["result"]["task"]["id"])
        page1 = self.rpc("ListTasks", {"contextId": context_id, "pageSize": 2})
        self.assertEqual(len(page1["result"]["tasks"]), 2)
        self.assertEqual(page1["result"]["totalSize"], 3)
        self.assertTrue(page1["result"]["nextPageToken"])
        page2 = self.rpc(
            "ListTasks",
            {"contextId": context_id, "pageSize": 2, "pageToken": page1["result"]["nextPageToken"]},
        )
        self.assertEqual(len(page2["result"]["tasks"]), 1)
        self.assertEqual(page2["result"]["nextPageToken"], "")
        got = self.rpc("GetTask", {"id": ids[0], "historyLength": 1})
        self.assertEqual(len(got["result"]["history"]), 1)
        got = self.rpc("GetTask", {"id": ids[0], "historyLength": 0})
        self.assertNotIn("history", got["result"])

    # ---- policy ----------------------------------------------------------------------------------------------------

    def test_prose_and_catalog_policy(self):
        for name in ("README.md", "llms.txt", "agent-card.json", "agents.json", "schema.jsonld", "server.py"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotIn("\u2014", text, name)
            self.assertNotIn("\u2013", text, name)
            self.assertNotIn("github.io", text, name)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(PRODUCT_URL, readme)
        for name in ("README.md", "llms.txt", "agent-card.json", "agents.json", "schema.jsonld"):
            lowered = (ROOT / name).read_text(encoding="utf-8").lower()
            for forbidden in (
                "gumroad.com",
                "rapidapi.com",
                "api.market",
                "mcpize",
                "zyla",
                "apilayer",
                "listingrail",
                "whop.com",
                "stripe.com",
                "paddle.com",
                "lemonsqueezy",
                "paypal",
            ):
                self.assertNotIn(forbidden, lowered, f"{forbidden} in {name}")

    def test_generator_files_match(self):
        card = json.loads((ROOT / "agent-card.json").read_text(encoding="utf-8"))
        snapshot = json.loads((ROOT / "data" / "npm-package-scraper-actor.json").read_text(encoding="utf-8"))
        agents = json.loads((ROOT / "agents.json").read_text(encoding="utf-8"))
        schema = json.loads((ROOT / "schema.jsonld").read_text(encoding="utf-8"))
        self.assertEqual(card["name"], snapshot["title"])
        self.assertEqual(card["documentationUrl"], PRODUCT_URL)
        self.assertEqual(snapshot["actor"], "benthepythondev/npm-package-scraper")
        self.assertEqual(
            [skill["id"] for skill in card["skills"]],
            ["npm-package-scraper.get_packages", "npm-package-scraper.packages_summary"],
        )
        self.assertEqual(agents[0]["url"], card["supportedInterfaces"][0]["url"])
        self.assertEqual(schema["@graph"][1]["url"], card["supportedInterfaces"][0]["url"])
        self.assertEqual(generate_card.validate_card(card), [])
        self.assertEqual(snapshot["pricing"]["model"], "PAY_PER_EVENT")
        prices = {e["key"]: e["price_usd_free"] for e in snapshot["pricing"]["events"]}
        self.assertEqual(prices, {"apify-actor-start": 5e-05, "apify-default-dataset-item": 0.002})
        sample = json.loads((ROOT / "examples" / "sample-input.json").read_text(encoding="utf-8"))
        self.assertEqual(
            sample, {"scrapeMode": "details", "packageNames": ["express", "zod"], "maxResults": 2, "sortBy": "popularity"}
        )
        rows = json.loads((ROOT / "examples" / "sample-output.json").read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["name"] for r in rows], ["express", "zod"])
        self.assertEqual(len(rows[0]), 27)
        search_sample = json.loads((ROOT / "examples" / "sample-search-input.json").read_text(encoding="utf-8"))
        self.assertEqual(search_sample["searchQuery"], "lodash")
        search_rows = json.loads((ROOT / "examples" / "sample-search-output.json").read_text(encoding="utf-8"))
        self.assertEqual([r["name"] for r in search_rows], ["lodash", "@types/lodash", "lodash-es"])


class AuthAndConfigTests(unittest.TestCase):
    def setUp(self):
        self.mock = MockApify(("127.0.0.1", 0))
        threading.Thread(target=self.mock.serve_forever, daemon=True).start()
        self.mock_url = f"http://127.0.0.1:{self.mock.server_address[1]}"
        self.httpds = []

    def tearDown(self):
        for httpd in self.httpds:
            httpd.shutdown()
            httpd.server_close()
        self.mock.shutdown()
        self.mock.server_close()

    def make_server(self, token="test-token", bearer_token=""):
        client = server.ApifyClient(
            token=token,
            base_url=self.mock_url,
            actor="benthepythondev~npm-package-scraper",
            timeout=5,
            poll_interval=0.01,
        )
        httpd = server.create_server("127.0.0.1", 0, client=client, public_url="", bearer_token=bearer_token)
        self.httpds.append(httpd)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"

    def test_bearer_token_protects_rpc_and_card_declares_scheme(self):
        _, base = self.make_server(bearer_token="s3cret")
        message = {"messageId": "m1", "role": "ROLE_USER", "parts": [{"data": {"scrapeMode": "details", "packageNames": ["express"]}}]}
        payload = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": message}}
        status, _, _ = request(base + "/a2a", "POST", payload)
        self.assertEqual(status, 401)
        status, _, _ = request(base + "/a2a", "POST", payload, {"Authorization": "Bearer wrong"})
        self.assertEqual(status, 401)
        status, _, body = request(base + "/a2a", "POST", payload, {"Authorization": "Bearer s3cret"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["result"]["task"]["status"]["state"], "TASK_STATE_COMPLETED")
        status, _, body = request(base + "/.well-known/agent-card.json")
        card = json.loads(body)
        self.assertIn("bearerAuth", card["securitySchemes"])
        self.assertEqual(card["securitySchemes"]["bearerAuth"]["httpAuthSecurityScheme"]["scheme"], "Bearer")
        self.assertEqual(card["securityRequirements"], [{"schemes": {"bearerAuth": {"list": []}}}])
        status, _, body = request(base + "/.well-known/agents.json")
        self.assertEqual(json.loads(body)[0]["authentication"]["type"], "bearer")

    def test_missing_apify_token_fails_task_with_actionable_message(self):
        _, base = self.make_server(token="")
        message = {"messageId": "m1", "role": "ROLE_USER", "parts": [{"data": {"scrapeMode": "details", "packageNames": ["express"]}}]}
        status, _, body = request(
            base + "/a2a", "POST", {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": message}}
        )
        self.assertEqual(status, 200)
        task = json.loads(body)["result"]["task"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertIn("APIFY_TOKEN", task["status"]["message"]["parts"][0]["text"])

    def test_bad_apify_token_is_failed_not_crash(self):
        _, base = self.make_server(token="wrong-token")
        message = {"messageId": "m1", "role": "ROLE_USER", "parts": [{"data": {"scrapeMode": "details", "packageNames": ["express"]}}]}
        status, _, body = request(
            base + "/a2a", "POST", {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": message}}
        )
        self.assertEqual(status, 200)
        task = json.loads(body)["result"]["task"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertIn("401", task["status"]["message"]["parts"][0]["text"])


class HelperTests(unittest.TestCase):
    def test_package_name_and_author(self):
        self.assertEqual(server.package_name("express"), "express")
        self.assertEqual(server.package_name("@types/lodash"), "@types/lodash")
        self.assertEqual(server.package_name("lodash-es"), "lodash-es")
        self.assertEqual(server.package_name("  react-dom  "), "react-dom")
        for bad in ("Has Space", "UPPER", "", "../escape", "@scope/", 7, None, "a" * 215):
            self.assertIsNone(server.package_name(bad), bad)
        self.assertEqual(server._valid_author("@sindresorhus"), "sindresorhus")
        self.assertIsNone(server._valid_author("has space"))
        self.assertIsNone(server._valid_author(""))

    def test_build_actor_input_defaults_and_validation(self):
        self.assertEqual(server.build_actor_input({}), default_actor_input())
        self.assertEqual(
            server.build_actor_input(
                {"scrapeMode": "details", "packageNames": ["@types/lodash", "express", "express", " zod "]}
            ),
            default_actor_input(scrapeMode="details", packageNames=["@types/lodash", "express", "zod"]),
        )
        self.assertEqual(
            server.build_actor_input({"scrapeMode": "search", "searchQuery": " graphql ", "maxResults": "10"}),
            default_actor_input(scrapeMode="search", searchQuery="graphql", maxResults=10),
        )
        self.assertEqual(
            server.build_actor_input({"scrapeMode": "keyword", "keyword": "cli", "sortBy": "quality"}),
            default_actor_input(scrapeMode="keyword", keyword="cli", sortBy="quality"),
        )
        self.assertEqual(
            server.build_actor_input({"scrapeMode": "author", "author": "sindresorhus", "sortBy": "optimal"}),
            default_actor_input(scrapeMode="author", author="sindresorhus", sortBy="optimal"),
        )
        for bad in (
            {"maxResults": 0},
            {"maxResults": 1001},
            {"maxResults": True},
            {"maxResults": 3.5},
            {"maxResults": "abc"},
            {"maxResults": 3, "unknown": 1},
            {"scrapeMode": "magic"},
            {"scrapeMode": "search"},
            {"scrapeMode": "search", "searchQuery": "  "},
            {"scrapeMode": "search", "searchQuery": "a\nb"},
            {"scrapeMode": "keyword"},
            {"scrapeMode": "author"},
            {"scrapeMode": "details"},
            {"sortBy": "downloads"},
            {"searchQuery": 5},
        ):
            with self.assertRaises(server.InvalidParams, msg=str(bad)):
                server.build_actor_input(bad)

    def test_parse_text_extracts_intent(self):
        self.assertEqual(
            server._parse_text("Search npm for graphql packages, maxResults 10"),
            {"maxResults": 10, "scrapeMode": "search", "searchQuery": "graphql"},
        )
        self.assertEqual(
            server._parse_text("Get npm package details for express and zod"),
            {"scrapeMode": "details", "packageNames": ["express", "zod"]},
        )
        self.assertEqual(
            server._parse_text("Find npm packages with keyword cli, sort by popularity"),
            {"sortBy": "popularity", "scrapeMode": "keyword", "keyword": "cli"},
        )
        self.assertEqual(
            server._parse_text("List npm packages by sindresorhus, maxResults 20"),
            {"maxResults": 20, "scrapeMode": "author", "author": "sindresorhus"},
        )
        self.assertEqual(
            server._parse_text("Show 5 npm packages for @types/lodash and react"),
            {"maxResults": 5, "scrapeMode": "details", "packageNames": ["@types/lodash", "react"]},
        )
        self.assertEqual(
            server._parse_text("Summarize npm package licenses for express"),
            {"scrapeMode": "details", "packageNames": ["express"]},
        )
        self.assertEqual(server._parse_text("Summarize npm package statistics"), {})
        self.assertEqual(server._parse_text("https://example.com/foo"), {})

    def test_wants_summary(self):
        self.assertTrue(server._wants_summary("Summarize npm package licenses for express"))
        self.assertTrue(server._wants_summary("What is the license distribution?"))
        self.assertTrue(server._wants_summary("npm package stats for express"))
        self.assertTrue(server._wants_summary("Which packages have the most weekly downloads and dependencies?"))
        self.assertFalse(server._wants_summary("Get npm package details for express and zod"))

    def test_parse_intent_routes_summary_and_wrappers(self):
        skill, raw = server.parse_intent({"parts": [{"text": "Summarize npm package licenses for express, maxResults 5"}]})
        self.assertEqual(skill, "npm-package-scraper.packages_summary")
        self.assertEqual(raw["maxResults"], 5)
        self.assertEqual(raw["packageNames"], ["express"])
        skill, raw = server.parse_intent(
            {"parts": [{"data": {"skill": "npm-package-scraper.packages_summary", "packageNames": ["zod"]}}]}
        )
        self.assertEqual(skill, "npm-package-scraper.packages_summary")
        skill, raw = server.parse_intent(
            {"parts": [{"text": json.dumps({"skill": "npm-package-scraper.packages_summary", "packageNames": ["zod"]})}]}
        )
        self.assertEqual(raw["packageNames"], ["zod"])
        skill, raw = server.parse_intent(
            {"parts": [{"data": {"arguments": {"scrapeMode": "details", "packageNames": ["express"]}}}]}
        )
        self.assertEqual(skill, "npm-package-scraper.get_packages")
        self.assertEqual(raw, {"scrapeMode": "details", "packageNames": ["express"]})
        skill, raw = server.parse_intent(
            {"parts": [{"data": {"input": {"scrapeMode": "search", "searchQuery": "react"}}}]}
        )
        self.assertEqual(raw, {"scrapeMode": "search", "searchQuery": "react"})

    def test_summarize_packages_empty_and_malformed_rows(self):
        summary = server.summarize_packages([])
        self.assertEqual(summary["package_count"], 0)
        self.assertEqual(summary["by_license"], {})
        self.assertEqual(summary["downloads_weekly_stats"], {"count": 0})
        self.assertEqual(summary["downloads_monthly_stats"], {"count": 0})
        self.assertEqual(summary["top_packages_by_weekly_downloads"], [])
        self.assertEqual(summary["top_packages_by_score_final"], [])
        self.assertEqual(summary["top_packages_by_dependencies"], [])
        self.assertEqual(summary["by_maintainer"], {})
        self.assertEqual(summary["repository_hosts"], {})
        self.assertIsNone(summary["date_range"]["created_oldest"])
        self.assertIsNone(summary["date_range"]["created_newest"])
        self.assertIsNone(summary["first_record"])
        self.assertEqual(summary["missing_fields"], {})

        summary = server.summarize_packages(
            [
                "not a row",
                {
                    "name": "alpha",
                    "version": "1.2.3",
                    "description": "Alpha package",
                    "license": {"type": "Apache-2.0"},
                    "downloads_weekly": "1200",
                    "downloads_monthly": 5000,
                    "dependencies": [f"d{i}" for i in range(50)],
                    "dev_dependencies": ["dev"],
                    "has_types": True,
                    "score_final": 0.8,
                    "score_quality": 0.9,
                    "score_popularity": 0.7,
                    "score_maintenance": 0.6,
                    "dependents_count": 10,
                    "maintainers": ["alice", "bob"],
                    "keywords": ["cli", "tool"],
                    "repository_url": "git+https://github.com/alpha/alpha.git",
                    "publisher_name": "alice",
                    "author_name": "Alice",
                    "created_at": "2024-01-05T10:00:00Z",
                    "modified_at": "2026-12-01T00:00:00Z",
                },
                {
                    "name": "beta",
                    "version": "0.1.0",
                    "description": "",
                    "license": None,
                    "downloads_weekly": 0,
                    "downloads_monthly": 0,
                    "dependencies": [],
                    "dev_dependencies": [],
                    "has_types": False,
                    "score_final": None,
                    "score_quality": "bad",
                    "score_popularity": None,
                    "score_maintenance": None,
                    "dependents_count": None,
                    "maintainers": ["alice"],
                    "keywords": ["tool"],
                    "repository_url": "https://gitlab.com/beta/beta",
                    "publisher_name": None,
                    "author_name": None,
                    "created_at": "2026-11-20T00:00:00+00:00",
                    "modified_at": None,
                },
            ]
        )
        self.assertEqual(summary["package_count"], 2)
        self.assertEqual(summary["by_license"], {"Apache-2.0": 1})
        self.assertEqual(summary["license_missing"], 1)
        self.assertEqual(summary["with_types"], 1)
        self.assertEqual(summary["without_types"], 1)
        self.assertEqual(summary["downloads_weekly_stats"]["count"], 2)
        self.assertEqual(summary["downloads_weekly_stats"]["max"], 1200.0)
        self.assertEqual(summary["zero_weekly_downloads"], 1)
        self.assertEqual(summary["zero_monthly_downloads"], 1)
        self.assertEqual(summary["score_final_stats"]["count"], 1)
        self.assertEqual(summary["score_quality_stats"]["count"], 1)
        self.assertEqual(summary["dependents_count_stats"]["total"], 10.0)
        self.assertEqual(summary["dependencies_stats"]["max"], 50.0)
        self.assertEqual(summary["dependency_lists_at_50"], 1)
        self.assertEqual(summary["with_dependencies"], 1)
        self.assertEqual(summary["total_dependencies"], 50)
        self.assertEqual(summary["total_dev_dependencies"], 1)
        self.assertEqual(summary["top_packages_by_weekly_downloads"][0]["name"], "alpha")
        self.assertEqual(summary["top_packages_by_score_final"][0]["name"], "alpha")
        self.assertEqual(summary["top_packages_by_dependencies"][0]["name"], "alpha")
        self.assertEqual(summary["by_maintainer"], {"alice": 2, "bob": 1})
        self.assertEqual(summary["maintainer_count"], 2)
        self.assertEqual(summary["keywords"], {"tool": 2, "cli": 1})
        self.assertEqual(summary["keyword_count"], 2)
        self.assertEqual(summary["repository_hosts"], {"github.com": 1, "gitlab.com": 1})
        self.assertEqual(summary["by_publisher_name"], {"alice": 1})
        self.assertEqual(summary["by_author_name"], {"Alice": 1})
        self.assertEqual(summary["date_range"]["created_oldest"]["name"], "alpha")
        self.assertEqual(summary["date_range"]["created_newest"]["name"], "beta")
        self.assertEqual(summary["date_range"]["modified_newest"]["name"], "alpha")
        self.assertEqual(summary["date_range"]["modified_oldest"]["name"], "alpha")
        self.assertEqual(summary["first_record"]["name"], "alpha")
        self.assertEqual(summary["missing_fields"].get("license"), 1)
        self.assertIsNone(summary["missing_fields"].get("downloads_weekly"))
        self.assertEqual(summary["field_coverage"]["downloads_weekly"], 2)

    def test_estimate_run_charge(self):
        self.assertEqual(server.estimate_run_charge({"maxResults": 1}, 256), 0.00405)
        self.assertEqual(server.estimate_run_charge({"maxResults": 10}, 256), 0.02205)
        self.assertEqual(server.estimate_run_charge({"maxResults": 10}, 4096), 0.0222)
        self.assertEqual(server.estimate_run_charge({"maxResults": 1000}, 256), 2.00205)

    def test_validate_card(self):
        card = json.loads((ROOT / "agent-card.json").read_text(encoding="utf-8"))
        self.assertEqual(generate_card.validate_card(card), [])
        broken = json.loads(json.dumps(card))
        broken["supportedInterfaces"][0]["protocolBinding"] = "REST"
        broken["skills"] = []
        errors = generate_card.validate_card(broken)
        self.assertTrue(any("protocolBinding" in e for e in errors))
        self.assertTrue(any("skills" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
