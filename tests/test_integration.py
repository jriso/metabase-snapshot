#!/usr/bin/env python3
"""
Integration tests for metabase-snapshot CLI.

Runs every CLI command against a live Metabase instance.  All test artifacts
(Metabase objects + local files) are created in isolated locations and cleaned
up in a ``finally`` block so nothing leaks on failure.

Required environment variables (see .env.test.example):

    METABASE_URL          https://your-instance.metabaseapp.com
    METABASE_API_KEY      mb_...  (or METABASE_USERNAME + METABASE_PASSWORD)
    TEST_COLLECTION_ID    Personal/team collection for temp test assets
    TEST_DATABASE_ID      Database ID to run test SQL against
    TEST_DASHBOARD_ID     Existing dashboard for read-only snapshot tests
    TEST_SQL_QUERY        Simple SQL query the database can execute

Usage:
    python tests/test_integration.py
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

import requests
import yaml
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_ENV_FILE = Path(__file__).resolve().parents[1] / ".env.test"
if _ENV_FILE.exists():
    load_dotenv(_ENV_FILE)

METABASE_URL = os.environ.get("METABASE_URL", "").rstrip("/")
METABASE_API_KEY = os.environ.get("METABASE_API_KEY", "")
METABASE_USERNAME = os.environ.get("METABASE_USERNAME", "")
METABASE_PASSWORD = os.environ.get("METABASE_PASSWORD", "")
TEST_COLLECTION_ID = int(os.environ.get("TEST_COLLECTION_ID", "0"))
TEST_DATABASE_ID = int(os.environ.get("TEST_DATABASE_ID", "0"))
TEST_DASHBOARD_ID = int(os.environ.get("TEST_DASHBOARD_ID", "0"))
TEST_SQL_QUERY = os.environ.get(
    "TEST_SQL_QUERY", "SELECT 1 AS value, current_date AS report_date"
)

TEMP_DIR = Path(tempfile.mkdtemp(prefix="metabase_snapshot_integ_"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _require_env():
    missing = []
    if not METABASE_URL:
        missing.append("METABASE_URL")
    if not METABASE_API_KEY and not (METABASE_USERNAME and METABASE_PASSWORD):
        missing.append("METABASE_API_KEY (or METABASE_USERNAME + METABASE_PASSWORD)")
    if not TEST_COLLECTION_ID:
        missing.append("TEST_COLLECTION_ID")
    if not TEST_DATABASE_ID:
        missing.append("TEST_DATABASE_ID")
    if not TEST_DASHBOARD_ID:
        missing.append("TEST_DASHBOARD_ID")
    if missing:
        sys.exit(
            "Missing required environment variables:\n  "
            + "\n  ".join(missing)
            + "\n\nSee .env.test.example for details."
        )


def _api_headers() -> dict:
    """Return auth headers for direct Metabase API calls."""
    if METABASE_API_KEY:
        return {"x-api-key": METABASE_API_KEY}
    # Session-based auth
    resp = requests.post(
        f"{METABASE_URL}/api/session",
        json={"username": METABASE_USERNAME, "password": METABASE_PASSWORD},
        timeout=30,
    )
    resp.raise_for_status()
    token = resp.json()["id"]
    return {"X-Metabase-Session": token}


def _api_get(headers: dict, path: str) -> dict:
    r = requests.get(f"{METABASE_URL}{path}", headers=headers, timeout=30)
    r.raise_for_status()
    return r.json()


def _api_post(headers: dict, path: str, body: dict) -> dict:
    r = requests.post(
        f"{METABASE_URL}{path}", headers=headers, json=body, timeout=30
    )
    r.raise_for_status()
    return r.json()


def _api_put(headers: dict, path: str, body: dict) -> dict:
    r = requests.put(
        f"{METABASE_URL}{path}", headers=headers, json=body, timeout=30
    )
    r.raise_for_status()
    return r.json()


def _api_delete(headers: dict, path: str):
    r = requests.delete(f"{METABASE_URL}{path}", headers=headers, timeout=30)
    r.raise_for_status()


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run ``metabase-snapshot`` CLI with given arguments."""
    cmd = [sys.executable, "-m", "metabase_snapshot", *args]
    env = os.environ.copy()
    # Ensure the CLI picks up the same credentials
    env["METABASE_URL"] = METABASE_URL
    if METABASE_API_KEY:
        env["METABASE_API_KEY"] = METABASE_API_KEY
    else:
        env["METABASE_USERNAME"] = METABASE_USERNAME
        env["METABASE_PASSWORD"] = METABASE_PASSWORD
    # Remove DOTENV_LOADED so the CLI doesn't re-load a different .env
    env.pop("DOTENV_LOADED", None)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        cwd=cwd or TEMP_DIR,
        env=env,
        timeout=120,
    )


# ---------------------------------------------------------------------------
# Test registry
# ---------------------------------------------------------------------------

_results: list[tuple[str, str, bool, str]] = []  # (id, name, passed, detail)


def _record(test_id: str, name: str, passed: bool, detail: str = ""):
    _results.append((test_id, name, passed, detail))
    status = "\033[32mPASS\033[0m" if passed else "\033[31mFAIL\033[0m"
    print(f"  {test_id} {name:<40s} {status}  {detail}")


# ---------------------------------------------------------------------------
# Phase 0: Setup
# ---------------------------------------------------------------------------

class _Fixtures:
    """Holds IDs of Metabase objects created during setup for cleanup."""

    temp_collection_id: int = 0
    test_card_id: int = 0
    test_dashboard_id: int = 0
    reconstructed_dashboard_id: int = 0
    reconstructed_card_ids: list[int] = []
    config_path: Path = TEMP_DIR / "config.yaml"
    output_dir: Path = TEMP_DIR / "dashboards"


FIX = _Fixtures()


def setup(headers: dict):
    print("\n--- Phase 0: Setup ---")

    # 1. Create temp collection
    coll = _api_post(headers, "/api/collection", {
        "name": "[TEST] metabase-snapshot integration",
        "parent_id": TEST_COLLECTION_ID,
    })
    FIX.temp_collection_id = coll["id"]
    print(f"  Created temp collection {FIX.temp_collection_id}")

    # 2. Create a test card (native SQL)
    card = _api_post(headers, "/api/card", {
        "name": "[TEST] Integration test card",
        "display": "table",
        "collection_id": FIX.temp_collection_id,
        "dataset_query": {
            "database": TEST_DATABASE_ID,
            "type": "native",
            "native": {
                "query": TEST_SQL_QUERY,
                "template-tags": {},
            },
        },
        "visualization_settings": {},
    })
    FIX.test_card_id = card["id"]
    print(f"  Created test card {FIX.test_card_id}")

    # 3. Create a test dashboard
    dash = _api_post(headers, "/api/dashboard", {
        "name": "[TEST] Integration test dashboard",
        "collection_id": FIX.temp_collection_id,
        "parameters": [
            {
                "id": "test_date_param",
                "name": "Report Date",
                "slug": "report_date",
                "type": "date/single",
            }
        ],
    })
    FIX.test_dashboard_id = dash["id"]
    print(f"  Created test dashboard {FIX.test_dashboard_id}")

    # 4. Add card + heading tile to dashboard
    _api_put(headers, f"/api/dashboard/{FIX.test_dashboard_id}", {
        "dashcards": [
            {
                "id": -1,
                "card_id": FIX.test_card_id,
                "row": 1,
                "col": 0,
                "size_x": 12,
                "size_y": 6,
                "parameter_mappings": [],
                "visualization_settings": {},
                "series": [],
            },
            {
                "id": -2,
                "card_id": None,
                "row": 0,
                "col": 0,
                "size_x": 18,
                "size_y": 1,
                "parameter_mappings": [],
                "visualization_settings": {
                    "virtual_card": {"display": "heading"},
                    "text": "Integration Test Heading",
                },
                "series": [],
            },
        ],
    })
    print(f"  Added tiles to dashboard {FIX.test_dashboard_id}")

    # 5. Write a minimal config.yaml for --list / --all tests
    FIX.config_path.write_text(yaml.dump({
        "dashboards": [
            {"id": TEST_DASHBOARD_ID, "slug": "readonly_test"},
            {"id": FIX.test_dashboard_id, "slug": "integration_test"},
        ],
    }))
    print(f"  Wrote config.yaml at {FIX.config_path}")
    print("  Setup complete.\n")


# ---------------------------------------------------------------------------
# Phase 1: Unit tests
# ---------------------------------------------------------------------------

def phase1_unit_tests():
    print("--- Phase 1: Unit Tests ---")
    pkg_root = Path(__file__).resolve().parents[1]
    # Try pytest first, fall back to unittest
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_regressions.py", "-v"],
        capture_output=True,
        text=True,
        cwd=pkg_root,
        timeout=60,
    )
    if result.returncode != 0 and "No module named pytest" in result.stderr:
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_regressions", "-v"],
            capture_output=True,
            text=True,
            cwd=pkg_root,
            timeout=60,
        )
    _record("1.1", "Unit tests", result.returncode == 0,
            f"exit={result.returncode}")
    if result.returncode != 0:
        lines = (result.stdout + result.stderr).strip().splitlines()
        for line in lines[-10:]:
            print(f"       {line}")


# ---------------------------------------------------------------------------
# Phase 2: Read-only CLI commands
# ---------------------------------------------------------------------------

def phase2_readonly(headers: dict):
    print("\n--- Phase 2: Read-Only CLI Commands ---")

    # 2.1 Discover
    r = _run_cli("--discover")
    _record("2.1", "Discover", r.returncode == 0 and "dashboard(s) total" in r.stdout,
            f"exit={r.returncode}")

    # 2.2 List
    r = _run_cli("--list", "--config", str(FIX.config_path),
                 "--output-dir", str(FIX.output_dir))
    _record("2.2", "List", r.returncode == 0 and "Configured dashboards" in r.stdout,
            f"exit={r.returncode}")

    # 2.3 Snapshot real dashboard
    r = _run_cli("--dashboard-id", str(TEST_DASHBOARD_ID),
                 "--output-dir", str(FIX.output_dir))
    # Find the snapshot dir (ID_slug pattern)
    snap_dirs = [
        d for d in FIX.output_dir.iterdir()
        if d.is_dir() and d.name.startswith(f"{TEST_DASHBOARD_ID}_")
    ] if FIX.output_dir.exists() else []
    has_yaml = any((d / "dashboard.yaml").exists() for d in snap_dirs)
    has_sql_dir = any((d / "sql").is_dir() for d in snap_dirs)
    _record("2.3", "Snapshot real dashboard",
            r.returncode == 0 and has_yaml and has_sql_dir,
            f"exit={r.returncode}, dirs={len(snap_dirs)}")

    # 2.4 Snapshot validity
    valid_yaml = False
    yaml_detail = ""
    if snap_dirs:
        yaml_path = snap_dirs[0] / "dashboard.yaml"
        try:
            with open(yaml_path) as f:
                data = yaml.safe_load(f)
            valid_yaml = (
                isinstance(data, dict)
                and "tiles" in data
                and "name" in data
            )
            yaml_detail = f"keys={list(data.keys())[:5]}"
        except Exception as e:
            yaml_detail = str(e)
    _record("2.4", "Snapshot validity", valid_yaml, yaml_detail)

    # 2.5 SQL files written
    sql_ok = False
    sql_detail = ""
    if snap_dirs:
        sql_dir = snap_dirs[0] / "sql"
        if sql_dir.is_dir():
            sql_files = [f for f in sql_dir.iterdir() if f.is_file() and f.suffix == ".sql"]
            if sql_files:
                first_line = sql_files[0].read_text().splitlines()[0] if sql_files else ""
                sql_ok = len(sql_files) >= 1 and first_line.startswith("--")
                sql_detail = f"{len(sql_files)} file(s), header='{first_line[:50]}'"
    _record("2.5", "SQL files written", sql_ok, sql_detail)

    # 2.6 Diff (no changes)
    r = _run_cli("--dashboard-id", str(TEST_DASHBOARD_ID),
                 "--diff", "--output-dir", str(FIX.output_dir))
    _record("2.6", "Diff (no changes)",
            r.returncode == 0 and "No changes detected" in r.stdout,
            f"exit={r.returncode}")

    # 2.7 Snapshot test dashboard
    r = _run_cli("--dashboard-id", str(FIX.test_dashboard_id),
                 "--output-dir", str(FIX.output_dir))
    test_snap_dirs = [
        d for d in FIX.output_dir.iterdir()
        if d.is_dir() and d.name.startswith(f"{FIX.test_dashboard_id}_")
    ] if FIX.output_dir.exists() else []
    _record("2.7", "Snapshot test dashboard",
            r.returncode == 0 and len(test_snap_dirs) == 1,
            f"exit={r.returncode}")

    # 2.8 Compare two snapshots
    r = _run_cli("--compare", str(TEST_DASHBOARD_ID), str(FIX.test_dashboard_id),
                 "--output-dir", str(FIX.output_dir))
    _record("2.8", "Compare snapshots",
            r.returncode == 0 and "Tile comparison" in r.stdout,
            f"exit={r.returncode}")


# ---------------------------------------------------------------------------
# Phase 3: Diff change detection
# ---------------------------------------------------------------------------

def phase3_diff(headers: dict):
    print("\n--- Phase 3: Diff Change Detection ---")

    # 3.1 Snapshot test dashboard (baseline)
    r = _run_cli("--dashboard-id", str(FIX.test_dashboard_id),
                 "--output-dir", str(FIX.output_dir))
    _record("3.1", "Snapshot before mutation",
            r.returncode == 0 and "Wrote" in r.stdout,
            f"exit={r.returncode}")

    # 3.2 Mutate test card SQL via API
    mutate_ok = False
    mutate_detail = "SQL updated"
    try:
        _api_put(headers, f"/api/card/{FIX.test_card_id}", {
            "dataset_query": {
                "database": TEST_DATABASE_ID,
                "type": "native",
                "native": {
                    "query": "SELECT 999 AS mutated_value",
                    "template-tags": {},
                },
            },
        })
        mutate_ok = True
    except Exception as e:
        mutate_detail = str(e)
    _record("3.2", "Mutate test dashboard", mutate_ok, mutate_detail)

    # 3.3 Diff detects change
    r = _run_cli("--dashboard-id", str(FIX.test_dashboard_id),
                 "--diff", "--output-dir", str(FIX.output_dir))
    _record("3.3", "Diff detects change",
            r.returncode == 0 and "change(s)" in r.stdout and "SQL changed" in r.stdout,
            f"exit={r.returncode}")

    # 3.4 Verbose diff
    r = _run_cli("--dashboard-id", str(FIX.test_dashboard_id),
                 "--diff", "--verbose", "--output-dir", str(FIX.output_dir))
    _record("3.4", "Verbose diff",
            r.returncode == 0 and "change(s)" in r.stdout,
            f"exit={r.returncode}")


# ---------------------------------------------------------------------------
# Phase 4: Reconstruct
# ---------------------------------------------------------------------------

def phase4_reconstruct(headers: dict):
    print("\n--- Phase 4: Reconstruct ---")

    # First, re-snapshot the test dashboard so we have a clean snapshot
    # (it was mutated in phase 3)
    _run_cli("--dashboard-id", str(FIX.test_dashboard_id),
             "--output-dir", str(FIX.output_dir))

    # 4.1 Reconstruct from snapshot
    r = _run_cli("--reconstruct", str(FIX.test_dashboard_id),
                 "--collection-id", str(FIX.temp_collection_id),
                 "--name", "[TEST] Reconstructed",
                 "--output-dir", str(FIX.output_dir))

    reconstruct_ok = r.returncode == 0 and "Created dashboard" in r.stdout
    new_dash_id = 0
    if reconstruct_ok:
        # Parse "Created dashboard NNNN with ..." — grab the FIRST int after the marker
        for line in r.stdout.splitlines():
            m = re.search(r"Created dashboard (\d+)", line)
            if m:
                new_dash_id = int(m.group(1))
                break
    FIX.reconstructed_dashboard_id = new_dash_id
    _record("4.1", "Reconstruct",
            reconstruct_ok and new_dash_id > 0,
            f"exit={r.returncode}, new_id={new_dash_id}")

    if not new_dash_id:
        _record("4.2", "Verify reconstructed dashboard", False, "No dashboard created")
        _record("4.3", "Cards in correct collection", False, "No dashboard created")
        return

    # 4.2 Verify reconstructed dashboard
    try:
        new_dash = _api_get(headers, f"/api/dashboard/{new_dash_id}")
        orig_dash = _api_get(headers, f"/api/dashboard/{FIX.test_dashboard_id}")
        same_tile_count = len(new_dash.get("dashcards", [])) == len(orig_dash.get("dashcards", []))
        _record("4.2", "Verify reconstructed dashboard",
                same_tile_count,
                f"tiles: new={len(new_dash.get('dashcards', []))}, "
                f"orig={len(orig_dash.get('dashcards', []))}")

        # Collect reconstructed card IDs for cleanup
        for dc in new_dash.get("dashcards", []):
            cid = dc.get("card_id")
            if cid and cid != FIX.test_card_id:
                FIX.reconstructed_card_ids.append(cid)
    except Exception as e:
        _record("4.2", "Verify reconstructed dashboard", False, str(e))

    # 4.3 Verify cards in temp collection
    try:
        items = _api_get(headers, f"/api/collection/{FIX.temp_collection_id}/items")
        item_list = items if isinstance(items, list) else items.get("data", [])
        collection_card_ids = {
            item["id"] for item in item_list
            if item.get("model") == "card"
        }
        all_in_collection = all(
            cid in collection_card_ids for cid in FIX.reconstructed_card_ids
        )
        _record("4.3", "Cards in correct collection",
                all_in_collection,
                f"expected={FIX.reconstructed_card_ids}, "
                f"in_collection={collection_card_ids & set(FIX.reconstructed_card_ids)}")
    except Exception as e:
        _record("4.3", "Cards in correct collection", False, str(e))


# ---------------------------------------------------------------------------
# Phase 5: Snapshot --all
# ---------------------------------------------------------------------------

def phase5_all():
    print("\n--- Phase 5: Snapshot --all ---")

    # Use a fresh output dir so we can verify exactly what gets created
    all_output = TEMP_DIR / "dashboards_all"
    r = _run_cli("--all", "--config", str(FIX.config_path),
                 "--output-dir", str(all_output))
    created_dirs = list(all_output.iterdir()) if all_output.exists() else []
    _record("5.1", "Snapshot --all",
            r.returncode == 0 and len(created_dirs) == 2,
            f"exit={r.returncode}, dirs={len(created_dirs)}")


# ---------------------------------------------------------------------------
# Phase 6: Cleanup
# ---------------------------------------------------------------------------

def cleanup(headers: dict):
    print("\n--- Cleanup ---")
    errors = []

    # Delete reconstructed dashboard
    if FIX.reconstructed_dashboard_id:
        try:
            _api_delete(headers, f"/api/dashboard/{FIX.reconstructed_dashboard_id}")
            print(f"  Deleted reconstructed dashboard {FIX.reconstructed_dashboard_id}")
        except Exception as e:
            errors.append(f"dashboard {FIX.reconstructed_dashboard_id}: {e}")

    # Delete reconstructed cards
    for cid in FIX.reconstructed_card_ids:
        try:
            _api_delete(headers, f"/api/card/{cid}")
            print(f"  Deleted reconstructed card {cid}")
        except Exception as e:
            errors.append(f"card {cid}: {e}")

    # Delete test dashboard
    if FIX.test_dashboard_id:
        try:
            _api_delete(headers, f"/api/dashboard/{FIX.test_dashboard_id}")
            print(f"  Deleted test dashboard {FIX.test_dashboard_id}")
        except Exception as e:
            errors.append(f"test dashboard {FIX.test_dashboard_id}: {e}")

    # Delete test card
    if FIX.test_card_id:
        try:
            _api_delete(headers, f"/api/card/{FIX.test_card_id}")
            print(f"  Deleted test card {FIX.test_card_id}")
        except Exception as e:
            errors.append(f"test card {FIX.test_card_id}: {e}")

    # Delete temp collection
    if FIX.temp_collection_id:
        try:
            _api_delete(headers, f"/api/collection/{FIX.temp_collection_id}")
            print(f"  Deleted temp collection {FIX.temp_collection_id}")
        except Exception as e:
            # Some Metabase versions don't support collection deletion;
            # try archiving instead
            try:
                _api_put(headers, f"/api/collection/{FIX.temp_collection_id}",
                         {"archived": True})
                print(f"  Archived temp collection {FIX.temp_collection_id}")
            except Exception as e2:
                errors.append(f"collection {FIX.temp_collection_id}: {e} / {e2}")

    # Remove temp directory
    try:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
        print(f"  Removed {TEMP_DIR}")
    except Exception as e:
        errors.append(f"temp dir: {e}")

    if errors:
        print(f"  \033[33mCleanup warnings:\033[0m")
        for err in errors:
            print(f"    - {err}")
        return False
    return True


# ---------------------------------------------------------------------------
# Scorecard
# ---------------------------------------------------------------------------

def print_scorecard(cleanup_ok: bool):
    print("\n" + "=" * 55)
    print(" metabase-snapshot Integration Test Results")
    print("=" * 55)
    for test_id, name, passed, detail in _results:
        dots = "." * (40 - len(name))
        status = "\033[32mPASS\033[0m" if passed else "\033[31mFAIL\033[0m"
        print(f"  {test_id} {name} {dots} {status}")

    # Cleanup line
    dots = "." * 40
    c_status = "\033[32mOK\033[0m" if cleanup_ok else "\033[33mWARNING\033[0m"
    print(f"  --- Cleanup {dots} {c_status}")

    passed = sum(1 for _, _, p, _ in _results if p)
    total = len(_results)
    print(f"\n  Score: {passed}/{total} passed")
    print("=" * 55)
    return passed == total


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    _require_env()
    headers = _api_headers()
    cleanup_ok = True

    try:
        setup(headers)
        phase1_unit_tests()
        phase2_readonly(headers)
        phase3_diff(headers)
        phase4_reconstruct(headers)
        phase5_all()
    except KeyboardInterrupt:
        print("\n\nInterrupted! Running cleanup...")
    except Exception:
        print(f"\n\033[31mUnexpected error:\033[0m")
        traceback.print_exc()
    finally:
        cleanup_ok = cleanup(headers)

    all_passed = print_scorecard(cleanup_ok)
    sys.exit(0 if all_passed else 1)


if __name__ == "__main__":
    main()
