import io
import json
import os
import requests
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import metabase_snapshot.reconstruct as reconstruct  # noqa: E402
import metabase_snapshot.snapshot as snapshot  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text}")


class _MockApi:
    def __init__(self):
        self.mode = "v1"
        self.cards_created = []
        self.dashboards_created = []
        self.last_put_dashcards = None

        self.dashboard_v1 = {
            "id": 42,
            "name": "Weekly Sales Report",
            "description": "desc",
            "parameters": [
                {"id": "p1", "name": "Date", "slug": "date", "type": "date/range"}
            ],
            "dashcards": [
                {
                    "card_id": 101,
                    "row": 0,
                    "col": 0,
                    "size_x": 6,
                    "size_y": 4,
                    "parameter_mappings": [
                        {
                            "parameter_id": "p1",
                            "card_id": 101,
                            "target": ["dimension", ["template-tag", "date"]],
                        }
                    ],
                    "card": {
                        "id": 101,
                        "name": "Revenue",
                        "display": "line",
                        "query_type": "native",
                        "dataset_query": {
                            "database": 1,
                            "type": "native",
                            "native": {
                                "query": "SELECT 1 AS revenue WHERE {{date}}",
                                "template-tags": {
                                    "date": {
                                        "id": "tt1",
                                        "name": "date",
                                        "display-name": "Date",
                                        "type": "dimension",
                                    }
                                },
                            },
                        },
                        "visualization_settings": {"graph.y_axis.title_text": "Revenue"},
                    },
                    "visualization_settings": {},
                },
                {
                    "card_id": 102,
                    "row": 4,
                    "col": 0,
                    "size_x": 6,
                    "size_y": 4,
                    "parameter_mappings": [],
                    "card": {
                        "id": 102,
                        "name": "Count MBQL",
                        "display": "scalar",
                        "query_type": "query",
                        "legacy_query": json.dumps(
                            {
                                "database": 1,
                                "type": "query",
                                "query": {"source-table": 10, "aggregation": [["count"]]},
                            }
                        ),
                        "visualization_settings": {"scalar.field": "count"},
                    },
                    "visualization_settings": {},
                },
                {
                    "card_id": None,
                    "row": 0,
                    "col": 6,
                    "size_x": 6,
                    "size_y": 1,
                    "parameter_mappings": [
                        {"parameter_id": "p1", "target": ["text-tag", "date"]}
                    ],
                    "visualization_settings": {
                        "virtual_card": {"display": "heading"},
                        "text": "Header {{date}}",
                    },
                },
            ],
        }
        self.dashboard_v2 = json.loads(json.dumps(self.dashboard_v1))
        self.dashboard_v2["dashcards"][0]["card"]["dataset_query"]["native"]["query"] = (
            "SELECT 2 AS revenue WHERE {{date}}"
        )

    def get(self, url, headers=None, timeout=None):
        if url.endswith("/api/dashboard"):
            return _FakeResponse(
                200,
                [
                    {
                        "id": 42,
                        "name": "Weekly Sales Report",
                        "collection": {"name": "Ops"},
                    },
                    {
                        "id": 85,
                        "name": "Customer Retention",
                        "collection": {"name": "Growth"},
                    },
                ],
            )

        if "/api/dashboard/" in url:
            did = int(url.rsplit("/", 1)[-1])
            if did == 42:
                payload = self.dashboard_v1 if self.mode == "v1" else self.dashboard_v2
                return _FakeResponse(200, payload)
            if did == 85:
                cloned = json.loads(json.dumps(self.dashboard_v1))
                cloned["id"] = 85
                cloned["name"] = "Customer Retention"
                return _FakeResponse(200, cloned)
            return _FakeResponse(404, {"error": "not found"}, text="not found")

        if "/api/card/" in url:
            cid = int(url.rsplit("/", 1)[-1])
            if cid == 102:
                return _FakeResponse(
                    200,
                    {
                        "id": 102,
                        "dataset_query": {
                            "database": 1,
                            "stages": [
                                {
                                    "source-table": 10,
                                    "aggregation": [["count", {"lib/uuid": "u1"}]],
                                }
                            ],
                        },
                    },
                )
            return _FakeResponse(404, {"error": "not found"}, text="not found")

        return _FakeResponse(404, {"error": "unknown route"}, text="unknown route")

    def post(self, url, headers=None, json=None, timeout=None):
        if url.endswith("/api/session"):
            return _FakeResponse(200, {"id": "session-token"})
        if url.endswith("/api/card"):
            new_id = 2000 + len(self.cards_created)
            self.cards_created.append(json)
            return _FakeResponse(200, {"id": new_id})
        if url.endswith("/api/dashboard"):
            new_id = 9000 + len(self.dashboards_created)
            self.dashboards_created.append(json)
            return _FakeResponse(200, {"id": new_id})
        return _FakeResponse(404, {"error": "unknown route"}, text="unknown route")

    def put(self, url, headers=None, json=None, timeout=None):
        if "/api/dashboard/" in url:
            self.last_put_dashcards = json
            return _FakeResponse(200, {"ok": True})
        return _FakeResponse(404, {"error": "unknown route"}, text="unknown route")


class RegressionTests(unittest.TestCase):
    def test_build_dashboard_params_resolves_forward_filter_refs(self):
        yaml_params = [
            {
                "name": "A",
                "slug": "a",
                "type": "string/=",
                "filtering_parameters": ["b"],
            },
            {"name": "B", "slug": "b", "type": "string/="},
        ]

        params, slug_to_id = reconstruct._build_dashboard_params(yaml_params)

        self.assertEqual(params[0]["filteringParameters"], [slug_to_id["b"]])
        self.assertEqual(params[1]["id"], slug_to_id["b"])

    def test_compare_missing_output_dir_exits_cleanly(self):
        missing = Path(tempfile.gettempdir()) / "metabase-snapshot-missing-dir-for-test"
        if missing.exists():
            self.fail(f"Test precondition failed, path unexpectedly exists: {missing}")

        with self.assertRaises(SystemExit) as ctx:
            snapshot.compare_snapshots(missing, 1, 2)

        self.assertIn("Snapshot directory not found", str(ctx.exception))

    def test_compare_ignores_non_file_entries_under_sql(self):
        with tempfile.TemporaryDirectory(prefix="mbsnap-compare-") as td:
            root = Path(td)
            for did, slug in [(1, "a"), (2, "b")]:
                snap_dir = root / f"{did}_{slug}"
                (snap_dir / "sql").mkdir(parents=True)
                (snap_dir / "dashboard.yaml").write_text("tiles: []\n")
                (snap_dir / "sql" / "ok.sql").write_text(
                    "-- Card 1: ok\n-- Dashboard: 1\n--\nSELECT 1\n"
                )
                (snap_dir / "sql" / "nested").mkdir()

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                snapshot.compare_snapshots(root, 1, 2)

            self.assertIn("SQL files: 1 in 1, 1 in 2", stdout.getvalue())

    def test_compare_ignores_sql_filename_only_differences(self):
        with tempfile.TemporaryDirectory(prefix="mbsnap-compare-sqlname-") as td:
            root = Path(td)
            for did, slug in [(1, "a"), (2, "b")]:
                snap_dir = root / f"{did}_{slug}"
                (snap_dir / "sql").mkdir(parents=True)

            (root / "1_a" / "dashboard.yaml").write_text(
                "tiles:\n"
                "  - name: Revenue\n"
                "    query_type: native\n"
                "    position: {row: 0, col: 0, width: 6, height: 4}\n"
                "    sql_file: 101_revenue.sql\n"
            )
            (root / "2_b" / "dashboard.yaml").write_text(
                "tiles:\n"
                "  - name: Revenue\n"
                "    query_type: native\n"
                "    position: {row: 0, col: 0, width: 6, height: 4}\n"
                "    sql_file: 202_revenue.sql\n"
            )

            sql = "--\nSELECT 1 AS revenue\n"
            (root / "1_a" / "sql" / "101_revenue.sql").write_text(
                "-- Card 101: revenue\n-- Dashboard: 1\n" + sql
            )
            (root / "2_b" / "sql" / "202_revenue.sql").write_text(
                "-- Card 202: revenue\n-- Dashboard: 2\n" + sql
            )

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                snapshot.compare_snapshots(root, 1, 2)

            output = stdout.getvalue()
            self.assertIn("Identical: 1", output)
            self.assertIn("Different: 0", output)
            self.assertNotIn("Changed fields: sql_file", output)

    @patch.object(snapshot.requests, "get", side_effect=requests.Timeout)
    def test_fetch_all_dashboards_timeout_exits_cleanly(self, _mock_get):
        with self.assertRaises(SystemExit) as ctx:
            snapshot.fetch_all_dashboards("https://mock.local", {"x-api-key": "k"})
        self.assertIn("timed out", str(ctx.exception))

    @patch.object(snapshot.requests, "get", return_value=_FakeResponse(status_code=401))
    def test_fetch_all_dashboards_unauthorized_exits_cleanly(self, _mock_get):
        with self.assertRaises(SystemExit) as ctx:
            snapshot.fetch_all_dashboards("https://mock.local", {"x-api-key": "k"})
        self.assertIn("Authentication expired or invalid", str(ctx.exception))


class MockedCliFlowTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory(prefix="mbsnap-tests-")
        self.root = Path(self.tempdir.name)
        self.output_dir = self.root / "dashboards"
        self.config_path = self.root / "config.yaml"
        self.config_path.write_text(
            "dashboards:\n"
            "  - id: 42\n"
            "    slug: weekly_sales_report\n"
            "  - id: 85\n"
            "    slug: customer_retention\n"
        )

        self.env_backup = {k: os.environ.get(k) for k in ("METABASE_URL", "METABASE_API_KEY")}
        os.environ["METABASE_URL"] = "https://mock.local"
        os.environ["METABASE_API_KEY"] = "test-key"

        self.api = _MockApi()
        self.patchers = [
            patch.object(snapshot.requests, "get", side_effect=self.api.get),
            patch.object(snapshot.requests, "post", side_effect=self.api.post),
            patch.object(reconstruct.requests, "get", side_effect=self.api.get),
            patch.object(reconstruct.requests, "post", side_effect=self.api.post),
            patch.object(reconstruct.requests, "put", side_effect=self.api.put),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        for key, value in self.env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tempdir.cleanup()

    def _run_main(self, args: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        code = 0
        with patch.object(sys, "argv", ["metabase-snapshot", *args]):
            try:
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    snapshot.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return code, stdout.getvalue(), stderr.getvalue()

    def test_mocked_main_flows(self):
        code, out, _ = self._run_main(["--discover"])
        self.assertEqual(code, 0)
        self.assertIn("dashboard(s) total", out)

        code, out, _ = self._run_main(
            ["--list", "--config", str(self.config_path), "--output-dir", str(self.output_dir)]
        )
        self.assertEqual(code, 0)
        self.assertIn("Configured dashboards", out)

        code, out, _ = self._run_main(
            ["--dashboard-id", "42", "--config", str(self.config_path), "--output-dir", str(self.output_dir)]
        )
        self.assertEqual(code, 0)
        self.assertIn("Wrote", out)
        self.assertTrue((self.output_dir / "42_weekly_sales_report" / "dashboard.yaml").exists())

        code, out, _ = self._run_main(
            [
                "--dashboard-id",
                "42",
                "--config",
                str(self.config_path),
                "--output-dir",
                str(self.output_dir),
                "--diff",
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("No changes detected", out)

        self.api.mode = "v2"
        code, out, _ = self._run_main(
            [
                "--dashboard-id",
                "42",
                "--config",
                str(self.config_path),
                "--output-dir",
                str(self.output_dir),
                "--diff",
            ]
        )
        self.api.mode = "v1"
        self.assertEqual(code, 0)
        self.assertIn("change(s)", out)
        self.assertIn("SQL changed", out)

        code, _, _ = self._run_main(
            ["--dashboard-id", "85", "--config", str(self.config_path), "--output-dir", str(self.output_dir)]
        )
        self.assertEqual(code, 0)

        code, out, _ = self._run_main(["--compare", "42", "85", "--output-dir", str(self.output_dir)])
        self.assertEqual(code, 0)
        self.assertIn("Tile comparison", out)

        code, out, _ = self._run_main(["--reconstruct", "42", "--output-dir", str(self.output_dir)])
        self.assertEqual(code, 0)
        self.assertIn("Created dashboard", out)
        self.assertTrue(self.api.dashboards_created)
        self.assertIsNotNone(self.api.last_put_dashcards)


if __name__ == "__main__":
    unittest.main()
