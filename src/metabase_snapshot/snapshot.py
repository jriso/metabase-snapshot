"""Metabase Dashboard Snapshot Tool.

Fetches dashboard definitions from the Metabase API and writes them as
git-trackable YAML + SQL files. Business-logic fields are preserved;
volatile/mechanical fields (view counts, timestamps, UUIDs) are stripped
so that diffs reflect only meaningful changes.
"""

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

import requests
import yaml
from dotenv import load_dotenv


# ---------------------------------------------------------------------------
# YAML helpers — keep output clean and readable
# ---------------------------------------------------------------------------

class _LiteralStr(str):
    """String subclass that YAML dumps as a literal block scalar."""


def _literal_representer(dumper, data):
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


yaml.add_representer(_LiteralStr, _literal_representer)


def _none_representer(dumper, _data):
    return dumper.represent_scalar("tag:yaml.org,2002:null", "")


yaml.add_representer(type(None), _none_representer)


# ---------------------------------------------------------------------------
# Terminal colors (no dependencies, gracefully degrades)
# ---------------------------------------------------------------------------

def _supports_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if not hasattr(sys.stdout, "isatty") or not sys.stdout.isatty():
        return False
    return True


_COLOR = _supports_color()


def _c(code: str, text: str) -> str:
    if not _COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"


def _green(text: str) -> str:
    return _c("32", text)


def _red(text: str) -> str:
    return _c("31", text)


def _yellow(text: str) -> str:
    return _c("33", text)


def _cyan(text: str) -> str:
    return _c("36", text)


def _dim(text: str) -> str:
    return _c("2", text)


def _bold(text: str) -> str:
    return _c("1", text)


# ---------------------------------------------------------------------------
# Config / Auth
# ---------------------------------------------------------------------------

def load_config(config_path: str) -> dict:
    try:
        with open(config_path) as f:
            return yaml.safe_load(f)
    except FileNotFoundError:
        sys.exit(f"Config file not found: {config_path}\nCreate one from config.example.yaml or specify --config.")
    except yaml.YAMLError as e:
        sys.exit(f"Invalid YAML in {config_path}: {e}")


def get_auth():
    """Return (headers_dict, base_url) for Metabase API requests.

    Supports two auth modes:
      1. API key: set METABASE_API_KEY
      2. Session: set METABASE_USERNAME + METABASE_PASSWORD
    """
    load_dotenv()
    base_url = os.environ.get("METABASE_URL", "").rstrip("/")
    if not base_url:
        sys.exit(
            "METABASE_URL not set.\n"
            "Create a .env file (see .env.example) or export METABASE_URL."
        )

    api_key = os.environ.get("METABASE_API_KEY")
    if api_key:
        return {"x-api-key": api_key}, base_url

    username = os.environ.get("METABASE_USERNAME")
    password = os.environ.get("METABASE_PASSWORD")
    if username and password:
        try:
            resp = requests.post(
                f"{base_url}/api/session",
                json={"username": username, "password": password},
                timeout=15,
            )
        except requests.ConnectionError:
            sys.exit(f"Cannot connect to {base_url}. Check METABASE_URL and your network.")
        except requests.Timeout:
            sys.exit(f"Connection to {base_url} timed out.")
        if resp.status_code == 401:
            sys.exit("Authentication failed. Check METABASE_USERNAME and METABASE_PASSWORD.")
        resp.raise_for_status()
        token = resp.json()["id"]
        return {"X-Metabase-Session": token}, base_url

    sys.exit(
        "No credentials configured.\n"
        "Set METABASE_API_KEY or (METABASE_USERNAME + METABASE_PASSWORD) in .env."
    )


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def fetch_dashboard(base_url: str, headers: dict, dashboard_id: int) -> dict:
    url = f"{base_url}/api/dashboard/{dashboard_id}"
    try:
        resp = requests.get(url, headers=headers, timeout=30)
    except requests.ConnectionError:
        raise ConnectionError(f"Cannot connect to {base_url}. Check METABASE_URL and your network.")
    except requests.Timeout:
        raise ConnectionError(f"Request to {base_url} timed out.")
    if resp.status_code == 404:
        raise ValueError(f"Dashboard {dashboard_id} not found (404).")
    if resp.status_code == 401:
        raise PermissionError("Authentication expired or invalid. Check your credentials.")
    resp.raise_for_status()
    return resp.json()


def fetch_all_dashboards(base_url: str, headers: dict) -> list[dict]:
    """Fetch all dashboards from the Metabase instance."""
    try:
        resp = requests.get(f"{base_url}/api/dashboard", headers=headers, timeout=30)
    except requests.ConnectionError:
        sys.exit(f"Cannot connect to {base_url}. Check METABASE_URL and your network.")
    except requests.Timeout:
        sys.exit(f"Request to {base_url} timed out.")
    if resp.status_code == 401:
        sys.exit("Authentication expired or invalid. Check your credentials.")
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def _slugify(text: str) -> str:
    """Turn a card name into a filesystem-safe slug."""
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    text = text.strip("_")
    return text[:80]


def _strip_uuids_from_query(obj):
    """Recursively remove lib/uuid and entity_id keys from a query dict."""
    if isinstance(obj, dict):
        return {
            k: _strip_uuids_from_query(v)
            for k, v in obj.items()
            if k not in ("lib/uuid", "entity_id")
        }
    if isinstance(obj, list):
        return [_strip_uuids_from_query(item) for item in obj]
    return obj


def _strip_pmbql_noise(obj):
    """Recursively strip pMBQL-only structural noise from a query dict.

    Removes:
    - lib/type keys (e.g., mbql/query, mbql.stage/mbql, mbql.stage/native)
    - effective-type when it equals base-type (redundant in ~100% of cases)
    - Empty {} option dicts at position 1 of expression arrays
      (e.g., [distinct, {}, [field, ...]] → [distinct, [field, ...]])
    """
    if isinstance(obj, dict):
        result = {}
        for k, v in obj.items():
            if k == "lib/type":
                continue
            if k == "effective-type" and obj.get("base-type") == v:
                continue
            result[k] = _strip_pmbql_noise(v)
        return result
    if isinstance(obj, list):
        cleaned = [_strip_pmbql_noise(item) for item in obj]
        # Remove empty {} at position 1 when list starts with a string (operator)
        if (
            len(cleaned) >= 2
            and isinstance(cleaned[0], str)
            and isinstance(cleaned[1], dict)
            and not cleaned[1]
        ):
            cleaned = [cleaned[0]] + cleaned[2:]
        return cleaned
    return obj


def _extract_pmbql_native(query: dict) -> tuple:
    """Detect pMBQL native queries where SQL is at stages[0]['native'].

    Returns (sql_text, template_tags) or (None, None).
    """
    stages = query.get("stages")
    if not stages or not isinstance(stages, list):
        return None, None
    stage0 = stages[0]
    if not isinstance(stage0, dict):
        return None, None
    native = stage0.get("native")
    if not isinstance(native, str):
        return None, None
    tags = stage0.get("template-tags")
    return native, tags


def _parse_query(card: dict) -> dict | None:
    """Extract the logical query from a card, preferring legacy_query."""
    # legacy_query is a JSON string without lib/uuid noise
    legacy = card.get("legacy_query")
    if legacy:
        parsed = json.loads(legacy) if isinstance(legacy, str) else legacy
        return _strip_pmbql_noise(_strip_uuids_from_query(parsed))

    # Fallback to dataset_query with UUID stripping
    dq = card.get("dataset_query")
    if dq:
        return _strip_pmbql_noise(_strip_uuids_from_query(dq))

    return None


def _normalize_template_tags(tags: dict) -> dict:
    """Strip volatile fields from template tags."""
    result = {}
    for name, tag in sorted(tags.items()):
        cleaned = {k: v for k, v in tag.items() if k not in ("id",)}
        result[name] = cleaned
    return result


def _normalize_parameter_mappings(mappings: list, dashboard_params: list) -> list:
    """Convert parameter_id UUIDs to readable slugs where possible."""
    # Build UUID -> slug lookup from dashboard parameters
    uuid_to_slug = {}
    for p in dashboard_params:
        if "id" in p and "slug" in p:
            uuid_to_slug[p["id"]] = p["slug"]

    result = []
    for m in mappings:
        normalized = {}
        param_id = m.get("parameter_id", "")
        slug = uuid_to_slug.get(param_id, param_id)
        normalized["parameter_slug"] = slug
        if "card_id" in m:
            normalized["card_id"] = m["card_id"]
        target = m.get("target")
        if target:
            normalized["target"] = _strip_uuids_from_query(target)
        result.append(normalized)
    return result


def _normalize_viz_settings(settings: dict) -> dict | None:
    """Return visualization_settings if they contain meaningful config."""
    if not settings:
        return None
    # Filter out empty dicts and None values
    cleaned = {k: v for k, v in settings.items() if v is not None and v != {}}
    # Skip if only virtual_card remains (that's the text card marker, handled separately)
    if not cleaned or set(cleaned.keys()) == {"virtual_card"}:
        return None
    # Remove virtual_card from the output (redundant for text cards)
    cleaned.pop("virtual_card", None)
    if not cleaned:
        return None
    return cleaned


# ---------------------------------------------------------------------------
# Tile processing
# ---------------------------------------------------------------------------

def _process_text_tile(dc: dict, dashboard_params: list) -> dict:
    """Process a text or heading tile (no backing card)."""
    viz = dc.get("visualization_settings", {})
    vc = viz.get("virtual_card", {})
    tile = {
        "type": vc.get("display", "text"),
        "position": {
            "row": dc["row"],
            "col": dc["col"],
            "width": dc["size_x"],
            "height": dc["size_y"],
        },
    }
    text = viz.get("text", "")
    if text:
        tile["text"] = _LiteralStr(text) if "\n" in text else text

    # Parameter mappings for text-tag variables (e.g. {{Merchant}} in headings)
    pm = dc.get("parameter_mappings", [])
    if pm:
        tile["parameter_mappings"] = _normalize_parameter_mappings(
            pm, dashboard_params
        )

    return tile


def _process_card_tile(dc: dict, dashboard_params: list) -> tuple[dict, str | None]:
    """Process a query card tile. Returns (tile_dict, sql_text_or_None)."""
    card = dc.get("card") or {}
    query = _parse_query(card)

    tile = {
        "card_id": card.get("id"),
        "name": card.get("name"),
        "display": card.get("display"),
        "query_type": card.get("query_type"),
        "position": {
            "row": dc["row"],
            "col": dc["col"],
            "width": dc["size_x"],
            "height": dc["size_y"],
        },
    }

    sql_text = None

    if query:
        native = query.get("native", {})
        if native and isinstance(native, dict):
            sql = native.get("query", "")
            if sql:
                sql_text = sql
                # Reference the SQL file instead of inlining
                tile["sql_file"] = True

            tags = native.get("template-tags", {})
            if tags:
                tile["template_tags"] = _normalize_template_tags(tags)

            # Include database from query
            if "database" in query:
                tile["database_id"] = query["database"]
        else:
            # Check for pMBQL native query (SQL at stages[0]["native"])
            pmbql_sql, pmbql_tags = _extract_pmbql_native(query)
            if pmbql_sql:
                sql_text = pmbql_sql
                tile["sql_file"] = True
                if pmbql_tags:
                    tile["template_tags"] = _normalize_template_tags(pmbql_tags)
                if "database" in query:
                    tile["database_id"] = query["database"]
            else:
                # Structured MBQL query — include inline
                tile["query"] = query

    # Parameter mappings
    pm = dc.get("parameter_mappings", [])
    if pm:
        tile["parameter_mappings"] = _normalize_parameter_mappings(
            pm, dashboard_params
        )

    # Visualization settings (non-trivial only)
    # Merge card-level and dashcard-level viz settings.
    # Card-level = settings on the saved question itself.
    # Dashcard-level = dashboard-specific overrides (take precedence).
    card_viz = card.get("visualization_settings", {})
    dc_viz = dc.get("visualization_settings", {})
    merged_viz = {**card_viz, **dc_viz}
    viz = _normalize_viz_settings(merged_viz)
    if viz:
        tile["visualization_settings"] = viz

    return tile, sql_text


# ---------------------------------------------------------------------------
# Dashboard normalization
# ---------------------------------------------------------------------------

def normalize_dashboard(raw: dict) -> tuple[dict, dict[str, str]]:
    """Normalize a raw dashboard API response.

    Returns:
        (dashboard_dict, sql_files) where sql_files maps
        "{card_id}_{slug}.sql" -> sql_text
    """
    dashboard_params = raw.get("parameters", [])

    # Dashboard-level metadata
    output = {
        "dashboard_id": raw["id"],
        "name": raw.get("name"),
        "description": raw.get("description"),
    }

    # Build param ID → slug map for filteringParameters conversion
    param_id_to_slug = {
        p["id"]: p["slug"]
        for p in dashboard_params
        if "id" in p and "slug" in p
    }

    # Parameters (strip IDs but keep defaults and filter config)
    params = []
    for p in dashboard_params:
        param = {
            "name": p.get("name"),
            "slug": p.get("slug"),
            "type": p.get("type"),
        }
        if p.get("required"):
            param["required"] = True
        if p.get("default") is not None:
            param["default"] = p["default"]
        if p.get("sectionId"):
            param["section_id"] = p["sectionId"]
        if p.get("values_query_type"):
            param["values_query_type"] = p["values_query_type"]
        if p.get("isMultiSelect") is False:
            param["is_multi_select"] = False
        # Convert filteringParameters IDs to slugs for portability
        fp = p.get("filteringParameters", [])
        if fp:
            param["filtering_parameters"] = [
                param_id_to_slug.get(pid, pid) for pid in fp
            ]
        params.append(param)
    if params:
        output["parameters"] = params

    # Embedding config
    ep = raw.get("embedding_params")
    if ep:
        output["embedding_params"] = ep

    # Tabs
    tabs = raw.get("tabs", [])
    if tabs:
        output["tabs"] = [
            {"id": t.get("id"), "name": t.get("name"), "position": t.get("position")}
            for t in tabs
        ]

    # Tiles — sorted by (row, col) for stable output
    dashcards = sorted(
        raw.get("dashcards", []), key=lambda dc: (dc.get("row", 0), dc.get("col", 0))
    )

    tiles = []
    sql_files: dict[str, str] = {}

    for dc in dashcards:
        card_id = dc.get("card_id")
        if card_id is None:
            # Text or heading tile
            tiles.append(_process_text_tile(dc, dashboard_params))
        else:
            tile, sql_text = _process_card_tile(dc, dashboard_params)
            if sql_text is not None:
                card_name = (dc.get("card") or {}).get("name", "unnamed")
                filename = f"{card_id}_{_slugify(card_name)}.sql"
                tile["sql_file"] = filename
                sql_files[filename] = sql_text
            else:
                tile.pop("sql_file", None)
            tiles.append(tile)

    output["tiles"] = tiles
    return output, sql_files


# ---------------------------------------------------------------------------
# SQL file formatting
# ---------------------------------------------------------------------------

def _format_sql_file(sql: str, card_id: int, card_name: str, dashboard_id: int) -> str:
    """Wrap SQL in a comment header."""
    header = (
        f"-- Card {card_id}: {card_name}\n"
        f"-- Dashboard: {dashboard_id}\n"
        f"--\n"
    )
    return header + sql.rstrip() + "\n"


# ---------------------------------------------------------------------------
# Output writers
# ---------------------------------------------------------------------------

def write_snapshot(
    output_dir: Path,
    dashboard_dict: dict,
    sql_files: dict[str, str],
    dashboard_id: int,
):
    """Write dashboard.yaml and sql/ files to output_dir."""
    # Clean and recreate directory
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Write dashboard.yaml
    yaml_path = output_dir / "dashboard.yaml"
    yaml_content = yaml.dump(
        dashboard_dict,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
        width=120,
    )
    yaml_path.write_text(yaml_content)

    # Write SQL files
    if sql_files:
        sql_dir = output_dir / "sql"
        sql_dir.mkdir(exist_ok=True)
        for filename, sql_text in sorted(sql_files.items()):
            # Extract card_id and name from filename
            parts = filename.split("_", 1)
            card_id_str = parts[0]
            card_name = parts[1].replace("_", " ").replace(".sql", "") if len(parts) > 1 else ""
            formatted = _format_sql_file(
                sql_text,
                int(card_id_str),
                card_name,
                dashboard_id,
            )
            (sql_dir / filename).write_text(formatted)


# ---------------------------------------------------------------------------
# Diff helpers
# ---------------------------------------------------------------------------

def _format_value(val, indent: int = 10) -> str:
    """Format a value for display in verbose diff output."""
    if val is None:
        return _dim("(none)")
    if isinstance(val, str) and len(val) > 80:
        return val[:77] + "..."
    if isinstance(val, (dict, list)):
        s = yaml.dump(val, default_flow_style=True, width=200).strip()
        if len(s) > 100:
            s = s[:97] + "..."
        return s
    return str(val)


# ---------------------------------------------------------------------------
# Diff summary
# ---------------------------------------------------------------------------

def diff_summary(
    output_dir: Path,
    dashboard_dict: dict,
    sql_files: dict[str, str],
    verbose: bool = False,
):
    """Print a summary of changes vs. existing snapshot."""
    yaml_path = output_dir / "dashboard.yaml"
    if not yaml_path.exists():
        print(f"  {_yellow('No existing snapshot')} at {output_dir}. Run without --diff first.")
        return

    existing_yaml = yaml.safe_load(yaml_path.read_text())
    new_yaml = yaml.safe_load(
        yaml.dump(dashboard_dict, default_flow_style=False, sort_keys=False)
    )

    changes = []

    # Compare tile count
    old_tiles = len(existing_yaml.get("tiles", []))
    new_tiles = len(new_yaml.get("tiles", []))
    if old_tiles != new_tiles:
        changes.append({
            "summary": f"Tile count: {old_tiles} -> {new_tiles}",
            "details": [],
        })

    # Compare parameters
    old_params = existing_yaml.get("parameters", [])
    new_params = new_yaml.get("parameters", [])
    if old_params != new_params:
        details = []
        if verbose:
            old_slugs = {p.get("slug"): p for p in old_params}
            new_slugs = {p.get("slug"): p for p in new_params}
            for slug in sorted(set(old_slugs) | set(new_slugs)):
                if slug not in old_slugs:
                    details.append((_green("+ added"), slug, ""))
                elif slug not in new_slugs:
                    details.append((_red("- removed"), slug, ""))
                elif old_slugs[slug] != new_slugs[slug]:
                    old_p = old_slugs[slug]
                    new_p = new_slugs[slug]
                    for k in sorted(set(old_p) | set(new_p)):
                        if old_p.get(k) != new_p.get(k):
                            details.append((
                                _yellow("~ changed"),
                                f"{slug}.{k}",
                                f"{_format_value(old_p.get(k))} -> {_format_value(new_p.get(k))}",
                            ))
        changes.append({
            "summary": "Parameters changed",
            "details": details,
        })

    # Compare each tile
    for i, (old_t, new_t) in enumerate(
        zip(existing_yaml.get("tiles", []), new_yaml.get("tiles", []))
    ):
        if old_t != new_t:
            name = new_t.get("name") or new_t.get("type", f"tile {i}")
            details = []
            if verbose:
                all_keys = sorted(set(old_t) | set(new_t))
                for k in all_keys:
                    ov = old_t.get(k)
                    nv = new_t.get(k)
                    if ov != nv:
                        if ov is None:
                            details.append((_green("+ added"), k, _format_value(nv)))
                        elif nv is None:
                            details.append((_red("- removed"), k, _format_value(ov)))
                        else:
                            details.append((
                                _yellow("~ changed"),
                                k,
                                f"{_format_value(ov)} -> {_format_value(nv)}",
                            ))
            changes.append({
                "summary": f"Tile changed: {name}",
                "details": details,
            })

    # Compare SQL files
    sql_dir = output_dir / "sql"
    existing_sql = set()
    if sql_dir.exists():
        existing_sql = {f.name for f in sql_dir.iterdir() if f.suffix == ".sql"}
    new_sql = set(sql_files.keys())

    added = new_sql - existing_sql
    removed = existing_sql - new_sql
    for f in sorted(added):
        changes.append({"summary": _green(f"SQL file added: {f}"), "details": []})
    for f in sorted(removed):
        changes.append({"summary": _red(f"SQL file removed: {f}"), "details": []})

    for f in sorted(existing_sql & new_sql):
        old_content = (sql_dir / f).read_text()
        # Strip comment headers for comparison (first 3 lines)
        old_body = "\n".join(old_content.split("\n")[3:])
        new_body = sql_files[f].rstrip() + "\n"
        if old_body.strip() != new_body.strip():
            details = []
            if verbose:
                old_lines = old_body.strip().splitlines()
                new_lines = new_body.strip().splitlines()
                # Simple line-level diff
                max_lines = max(len(old_lines), len(new_lines))
                for li in range(max_lines):
                    ol = old_lines[li] if li < len(old_lines) else None
                    nl = new_lines[li] if li < len(new_lines) else None
                    if ol != nl:
                        if ol is None:
                            details.append((_green("+"), f"L{li+1}", nl))
                        elif nl is None:
                            details.append((_red("-"), f"L{li+1}", ol))
                        else:
                            details.append((_red("-"), f"L{li+1}", ol))
                            details.append((_green("+"), f"L{li+1}", nl))
            changes.append({
                "summary": f"SQL changed: {f}",
                "details": details,
            })

    if changes:
        count = len(changes)
        print(f"  {_yellow(f'{count} change(s)')} detected:")
        for c in changes:
            print(f"    {_yellow('*')} {c['summary']}")
            for marker, field, value in c.get("details", []):
                if value:
                    print(f"        {marker} {_bold(field)}: {value}")
                else:
                    print(f"        {marker} {_bold(field)}")
    else:
        print(f"  {_green('No changes detected.')}")


# ---------------------------------------------------------------------------
# Cross-dashboard comparison
# ---------------------------------------------------------------------------

def compare_snapshots(dashboards_dir: Path, id_a: int, id_b: int):
    """Compare two existing dashboard snapshots by grid position."""
    if not dashboards_dir.exists() or not dashboards_dir.is_dir():
        sys.exit(f"Snapshot directory not found: {dashboards_dir}")

    # Find snapshot directories
    dir_a = dir_b = None
    for d in dashboards_dir.iterdir():
        if d.is_dir() and d.name.startswith(f"{id_a}_"):
            dir_a = d
        if d.is_dir() and d.name.startswith(f"{id_b}_"):
            dir_b = d

    if not dir_a:
        sys.exit(f"No snapshot found for dashboard {id_a} in {dashboards_dir}")
    if not dir_b:
        sys.exit(f"No snapshot found for dashboard {id_b} in {dashboards_dir}")

    yaml_a = yaml.safe_load((dir_a / "dashboard.yaml").read_text())
    yaml_b = yaml.safe_load((dir_b / "dashboard.yaml").read_text())

    print(f"Comparing dashboard {_bold(str(id_a))} ({dir_a.name}) vs {_bold(str(id_b))} ({dir_b.name})\n")

    # Compare dashboard-level fields
    for key in ("parameters", "embedding_params", "tabs"):
        val_a = yaml_a.get(key)
        val_b = yaml_b.get(key)
        if val_a != val_b:
            if val_a and not val_b:
                print(f"  {_yellow('*')} Dashboard-level: '{key}' only in {id_a}")
            elif val_b and not val_a:
                print(f"  {_yellow('*')} Dashboard-level: '{key}' only in {id_b}")
            else:
                print(f"  {_yellow('*')} Dashboard-level: '{key}' differs")

    # Index tiles by grid position (row, col)
    def tile_key(tile):
        pos = tile.get("position", {})
        return (pos.get("row", 0), pos.get("col", 0))

    tiles_a = {tile_key(t): t for t in yaml_a.get("tiles", [])}
    tiles_b = {tile_key(t): t for t in yaml_b.get("tiles", [])}

    all_positions = sorted(set(tiles_a.keys()) | set(tiles_b.keys()))

    identical = 0
    different = 0
    only_a = 0
    only_b = 0
    diff_details = []

    # Fields to skip when comparing (will always differ between dashboards)
    skip_fields = {"card_id"}

    def _sql_body(sql_path: Path) -> str | None:
        """Read SQL file body, stripping tool-generated comment headers."""
        if not sql_path.exists() or not sql_path.is_file():
            return None
        raw = sql_path.read_text()
        lines = raw.split("\n")
        if len(lines) >= 3 and lines[0].startswith("-- Card") and lines[2] == "--":
            raw = "\n".join(lines[3:])
        return raw.strip()

    def _strip_card_ids(obj):
        """Recursively remove card_id from nested structures for comparison."""
        if isinstance(obj, dict):
            return {k: _strip_card_ids(v) for k, v in obj.items() if k != "card_id"}
        if isinstance(obj, list):
            return [_strip_card_ids(item) for item in obj]
        return obj

    for pos in all_positions:
        ta = tiles_a.get(pos)
        tb = tiles_b.get(pos)

        if ta and not tb:
            only_a += 1
            name = ta.get("name") or ta.get("type", "tile")
            diff_details.append(f"  ({pos[0]},{pos[1]}) {_red('Only in')} {id_a}: {name}")
            continue
        if tb and not ta:
            only_b += 1
            name = tb.get("name") or tb.get("type", "tile")
            diff_details.append(f"  ({pos[0]},{pos[1]}) {_red('Only in')} {id_b}: {name}")
            continue

        # Both exist — compare field by field (excluding skip_fields)
        all_keys = sorted((set(ta.keys()) | set(tb.keys())) - skip_fields)
        field_diffs = []
        for key in all_keys:
            if key in skip_fields:
                continue
            if key == "sql_file":
                sql_a_name = ta.get("sql_file")
                sql_b_name = tb.get("sql_file")
                if isinstance(sql_a_name, str) and isinstance(sql_b_name, str):
                    body_a = _sql_body(dir_a / "sql" / sql_a_name)
                    body_b = _sql_body(dir_b / "sql" / sql_b_name)
                    # Card IDs differ across dashboards, so file names may differ
                    # even when the SQL logic is identical.
                    if body_a is not None and body_b is not None and body_a == body_b:
                        continue
            va = _strip_card_ids(ta.get(key))
            vb = _strip_card_ids(tb.get(key))
            if va != vb:
                field_diffs.append(key)

        if field_diffs:
            different += 1
            name_a = ta.get("name") or ta.get("type", "tile")
            name_b = tb.get("name") or tb.get("type", "tile")
            label = name_a if name_a == name_b else f"{name_a} / {name_b}"
            diff_details.append(
                f"  ({pos[0]},{pos[1]}) {_yellow('DIFF')}: {label}\n"
                f"           Changed fields: {', '.join(field_diffs)}"
            )
        else:
            identical += 1

    # Also compare SQL files
    sql_a = dir_a / "sql"
    sql_b = dir_b / "sql"
    sql_files_a = (
        {
            f.name: f.read_text()
            for f in sql_a.iterdir()
            if f.is_file() and f.suffix == ".sql"
        }
        if sql_a.exists() and sql_a.is_dir()
        else {}
    )
    sql_files_b = (
        {
            f.name: f.read_text()
            for f in sql_b.iterdir()
            if f.is_file() and f.suffix == ".sql"
        }
        if sql_b.exists() and sql_b.is_dir()
        else {}
    )

    print(f"\nTile comparison (matched by grid position):")
    print(f"  {_green(f'Identical: {identical}')}")
    print(f"  {_yellow(f'Different: {different}') if different else f'Different: {different}'}")
    print(f"  Only in {id_a}: {only_a}")
    print(f"  Only in {id_b}: {only_b}")

    if diff_details:
        print(f"\nDetails:")
        for d in diff_details:
            print(d)

    print(f"\nSQL files: {len(sql_files_a)} in {id_a}, {len(sql_files_b)} in {id_b}")


# ---------------------------------------------------------------------------
# List / Discover
# ---------------------------------------------------------------------------

def list_dashboards(config_path: str, dashboards_dir: Path):
    """List dashboards from config.yaml with snapshot status."""
    config = load_config(config_path)
    dashboards = config.get("dashboards", [])
    if not dashboards:
        print("No dashboards configured. Add entries to config.yaml.")
        return

    print(f"{_bold('Configured dashboards')} ({config_path}):\n")
    print(f"  {'ID':>6}  {'Slug':<30}  {'Snapshot'}")
    print(f"  {'---':>6}  {'---':<30}  {'---'}")
    for d in dashboards:
        did = d["id"]
        slug = d["slug"]
        snap_dir = dashboards_dir / f"{did}_{slug}"
        if snap_dir.exists():
            status = _green("exists")
        else:
            status = _dim("not yet")
        print(f"  {did:>6}  {slug:<30}  {status}")


def discover_dashboards(base_url: str, headers: dict):
    """List all dashboards available on the Metabase instance."""
    dashboards = fetch_all_dashboards(base_url, headers)
    if not dashboards:
        print("No dashboards found on this instance.")
        return

    print(f"{_bold('Dashboards on')} {base_url}:\n")
    print(f"  {'ID':>6}  {'Name':<50}  {'Collection'}")
    print(f"  {'---':>6}  {'---':<50}  {'---'}")
    for d in sorted(dashboards, key=lambda x: x.get("id", 0)):
        did = d.get("id", "?")
        name = d.get("name", "(unnamed)")
        if len(name) > 48:
            name = name[:45] + "..."
        collection = d.get("collection", {})
        coll_name = collection.get("name", "") if collection else ""
        print(f"  {did:>6}  {name:<50}  {_dim(coll_name)}")

    print(f"\n  {_dim(f'{len(dashboards)} dashboard(s) total')}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Snapshot Metabase dashboards to git-trackable YAML + SQL."
    )
    parser.add_argument(
        "--dashboard-id",
        type=int,
        help="Snapshot a single dashboard by ID (config.yaml not required).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Snapshot all dashboards listed in config.yaml.",
    )
    parser.add_argument(
        "--diff",
        action="store_true",
        help="Show a summary of changes vs. existing snapshot.",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        type=int,
        metavar=("ID_A", "ID_B"),
        help="Compare two existing snapshots by dashboard ID.",
    )
    parser.add_argument(
        "--reconstruct",
        type=int,
        metavar="ID",
        help="Reconstruct a dashboard from its snapshot by original dashboard ID.",
    )
    parser.add_argument(
        "--name",
        help="Custom name for the reconstructed dashboard (default: 'Reconstructed — {original}').",
    )
    parser.add_argument(
        "--collection-id",
        type=int,
        help="Target collection ID for reconstructed dashboard/cards (default: root).",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List configured dashboards and their snapshot status.",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="List all dashboards available on the Metabase instance.",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to config.yaml (default: ./config.yaml).",
    )
    parser.add_argument(
        "--output-dir",
        default="dashboards",
        help="Directory for snapshot output (default: ./dashboards/).",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Show field-level detail in diff output.",
    )
    parser.add_argument(
        "--quiet", "-q",
        action="store_true",
        help="Suppress progress messages, only show results.",
    )
    args = parser.parse_args()

    dashboards_dir = Path(args.output_dir)

    # --list: show configured dashboards (no API call needed)
    if args.list:
        list_dashboards(args.config, dashboards_dir)
        return

    # --discover: list all dashboards on the instance
    if args.discover:
        headers, base_url = get_auth()
        discover_dashboards(base_url, headers)
        return

    # --compare: compare two existing snapshots (no API call needed)
    if args.compare:
        compare_snapshots(dashboards_dir, args.compare[0], args.compare[1])
        return

    # --reconstruct: rebuild a dashboard from snapshot
    if args.reconstruct:
        from metabase_snapshot.reconstruct import reconstruct

        # Find snapshot directory matching the ID
        snapshot_dir = None
        if dashboards_dir.exists():
            for d in dashboards_dir.iterdir():
                if d.is_dir() and d.name.startswith(f"{args.reconstruct}_"):
                    snapshot_dir = d
                    break
        if not snapshot_dir:
            sys.exit(f"No snapshot found for dashboard {args.reconstruct} in {dashboards_dir}")

        headers, base_url = get_auth()
        reconstruct(snapshot_dir, base_url, headers, args.name, args.collection_id)
        if not args.quiet:
            print("Done.")
        return

    if not args.dashboard_id and not args.all:
        parser.error("Specify --dashboard-id, --all, --list, --discover, --compare, or --reconstruct.")

    headers, base_url = get_auth()

    # Build list of dashboards to process
    targets = []
    if args.dashboard_id:
        # Try to find slug from config, but config is optional for --dashboard-id
        slug = None
        config_path = Path(args.config)
        if config_path.exists():
            config = load_config(args.config)
            for d in config.get("dashboards", []):
                if d["id"] == args.dashboard_id:
                    slug = d["slug"]
                    break
        if not slug:
            # Fetch dashboard name from API to generate a slug
            if not args.quiet:
                print(f"Fetching dashboard {args.dashboard_id} to determine slug...")
            try:
                raw = fetch_dashboard(base_url, headers, args.dashboard_id)
                name = raw.get("name", "")
                slug = _slugify(name) if name else str(args.dashboard_id)
            except (ValueError, ConnectionError, PermissionError) as e:
                sys.exit(str(e))
        targets.append({"id": args.dashboard_id, "slug": slug})
    else:
        config = load_config(args.config)
        targets = config.get("dashboards", [])

    if not targets:
        sys.exit("No dashboards to process. Check config.yaml.")

    for target in targets:
        did = target["id"]
        slug = target["slug"]
        output_dir = dashboards_dir / f"{did}_{slug}"

        if not args.quiet:
            print(f"Dashboard {_bold(str(did))} ({slug}):")
            print(f"  Fetching from {_dim(f'{base_url}/api/dashboard/{did}')} ...")

        try:
            # Reuse already-fetched data for single dashboard
            if args.dashboard_id and 'raw' in dir():
                pass  # raw already set above
            else:
                raw = fetch_dashboard(base_url, headers, did)
        except ValueError as e:
            print(f"  {_red('Skipping')}: {e}")
            continue
        except (ConnectionError, PermissionError) as e:
            print(f"  {_red('Error')}: {e}")
            continue

        dashboard_dict, sql_files = normalize_dashboard(raw)

        if args.diff:
            diff_summary(output_dir, dashboard_dict, sql_files, verbose=args.verbose)
        else:
            write_snapshot(output_dir, dashboard_dict, sql_files, did)
            tile_count = len(dashboard_dict.get("tiles", []))
            sql_count = len(sql_files)
            if not args.quiet:
                print(f"  {_green('Wrote')} {tile_count} tiles, {sql_count} SQL files to {output_dir}")

    if not args.quiet:
        print("Done.")


if __name__ == "__main__":
    main()
