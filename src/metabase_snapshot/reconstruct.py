"""Reconstruct a Metabase dashboard from a snapshot directory.

Reads dashboard.yaml + sql/*.sql files and creates a new dashboard with
fresh cards via the Metabase REST API.

For MBQL cards, fetches the original card's dataset_query from the API
(which has full pMBQL with lib/uuid) and converts to classic MBQL format.
This avoids lossy conversion from the snapshot YAML (which strips lib/uuid).
Native SQL cards are built directly from YAML + SQL files.
"""

import uuid
from pathlib import Path

import requests
import yaml


# ---------------------------------------------------------------------------
# Snapshot loading
# ---------------------------------------------------------------------------

def load_snapshot(snapshot_dir: Path) -> tuple[dict, dict[str, str]]:
    """Read dashboard.yaml and sql/*.sql files from a snapshot directory.

    Returns (dashboard_dict, sql_files) where sql_files maps
    filename -> raw SQL (comment header stripped).
    """
    yaml_path = snapshot_dir / "dashboard.yaml"
    if not yaml_path.exists():
        raise FileNotFoundError(f"No dashboard.yaml in {snapshot_dir}")

    dashboard = yaml.safe_load(yaml_path.read_text())

    sql_files: dict[str, str] = {}
    sql_dir = snapshot_dir / "sql"
    if sql_dir.exists():
        for f in sorted(sql_dir.iterdir()):
            if f.suffix == ".sql":
                raw = f.read_text()
                # Strip the 3-line comment header
                lines = raw.split("\n")
                if len(lines) >= 3 and lines[0].startswith("-- Card") and lines[2] == "--":
                    raw = "\n".join(lines[3:])
                sql_files[f.name] = raw.strip()

    return dashboard, sql_files


# ---------------------------------------------------------------------------
# Parameter building
# ---------------------------------------------------------------------------

def _build_dashboard_params(yaml_params: list) -> tuple[list[dict], dict[str, str]]:
    """Convert YAML params to API format with stable generated IDs.

    Returns (params_list, slug_to_id_map).
    """
    params = []
    # Build the full slug->id map first so forward references resolve.
    slug_to_id = {
        p["slug"]: f"aa{i:06d}"
        for i, p in enumerate(yaml_params, start=1)
    }

    for p in yaml_params:
        slug = p["slug"]
        param_id = slug_to_id[slug]

        param = {
            "id": param_id,
            "name": p["name"],
            "slug": slug,
            "type": p["type"],
        }
        if p.get("required"):
            param["required"] = True
        if p.get("default") is not None:
            param["default"] = p["default"]
        if p.get("section_id"):
            param["sectionId"] = p["section_id"]
        if p.get("values_query_type"):
            param["values_query_type"] = p["values_query_type"]
        if p.get("is_multi_select") is False:
            param["isMultiSelect"] = False
        # Convert filtering_parameters slugs back to generated IDs
        fp_slugs = p.get("filtering_parameters", [])
        if fp_slugs:
            param["filteringParameters"] = [
                slug_to_id.get(s, s) for s in fp_slugs
            ]
        params.append(param)

    return params, slug_to_id


# ---------------------------------------------------------------------------
# pMBQL → classic MBQL conversion
# ---------------------------------------------------------------------------

def _build_agg_uuid_map(pmbql_aggs: list) -> dict[str, int]:
    """Build a UUID → positional index map from pMBQL aggregation clauses.

    Each aggregation operator in pMBQL has a lib/uuid in its metadata dict
    at position 1. Extract these to map UUID references to indices.
    """
    uuid_map = {}
    for i, agg in enumerate(pmbql_aggs):
        if isinstance(agg, list) and len(agg) >= 2 and isinstance(agg[1], dict):
            agg_uuid = agg[1].get("lib/uuid")
            if agg_uuid:
                uuid_map[agg_uuid] = i
    return uuid_map


def _clean_opts(opts: dict) -> dict:
    """Remove pMBQL-internal keys from an options dict.

    Strips lib/uuid, lib/type, entity_id, name, display-name, and
    effective-type (when redundant with base-type).

    name/display-name are aggregation naming metadata in pMBQL. They are NOT
    valid as trailing arguments in classic MBQL operators (e.g. coalesce, sum).
    Named aggregations are handled separately via aggregation-options wrappers
    in _convert_query_to_classic.

    Preserves: base-type, temporal-unit, include-current, binning, etc.
    """
    cleaned = {}
    for k, v in opts.items():
        if k in ("lib/uuid", "lib/type", "entity_id", "name", "display-name"):
            continue
        if k == "effective-type" and opts.get("base-type") == v:
            continue
        cleaned[k] = v
    return cleaned


def _pmbql_to_classic(obj, agg_uuid_map: dict[str, int] | None = None):
    """Recursively convert pMBQL expression arrays to classic MBQL format.

    pMBQL puts options dict at position 1: ["operator", {opts}, ...args]
    Classic MBQL puts it at the end:      ["operator", ...args, {opts}]

    Key behaviors:
    - Field refs: ["field", {opts}, id] → ["field", id, {cleaned_opts}]
    - Aggregation refs: ["aggregation", {opts}, "uuid"] → ["aggregation", index]
    - Operators with meaningful opts (base-type, temporal-unit, etc.):
      opts dict is cleaned and moved to end position
    - Empty {} at position 1 (after cleaning): stripped entirely
    - Cleaned keys: lib/uuid, lib/type, entity_id, name, display-name,
      redundant effective-type

    Note: name/display-name (aggregation naming) are stripped here. They are
    re-applied as aggregation-options wrappers in _convert_query_to_classic.
    """
    if agg_uuid_map is None:
        agg_uuid_map = {}

    if isinstance(obj, dict):
        return {
            k: _pmbql_to_classic(v, agg_uuid_map)
            for k, v in obj.items()
            if k not in ("lib/uuid", "lib/type", "entity_id")
        }
    if isinstance(obj, list):
        if not obj or not isinstance(obj[0], str):
            return [_pmbql_to_classic(item, agg_uuid_map) for item in obj]

        operator = obj[0]

        # Handle aggregation references: ["aggregation", {opts}, "uuid-string"]
        if operator == "aggregation" and len(obj) >= 2:
            # Find the UUID value (last string element)
            uuid_val = None
            for item in obj[1:]:
                if isinstance(item, str):
                    uuid_val = item
                    break
            if uuid_val and uuid_val in agg_uuid_map:
                return ["aggregation", agg_uuid_map[uuid_val]]
            # If UUID not in map, check if it's already a numeric index
            for item in obj[1:]:
                if isinstance(item, int):
                    return ["aggregation", item]
            # Fallback: strip opts dict if present
            return [_pmbql_to_classic(item, agg_uuid_map) for item in obj
                    if not isinstance(item, dict)]

        # Recursively convert all children first
        converted = [_pmbql_to_classic(item, agg_uuid_map) for item in obj]

        # Now handle the dict-at-position-1 pattern
        if len(converted) >= 2 and isinstance(converted[1], dict):
            opts = _clean_opts(converted[1])

            # Empty after cleaning: strip it
            if not opts:
                return [converted[0]] + converted[2:]

            # Swap to end (classic MBQL position)
            # This preserves name/display-name on aggregation operators,
            # base-type/temporal-unit on field refs, and include-current
            # on time-interval — all in the correct classic position.
            return [converted[0]] + converted[2:] + [opts]

        return converted
    return obj


def _convert_query_to_classic(pmbql_query: dict) -> dict:
    """Convert a full pMBQL dataset_query to classic MBQL format.

    Takes a pMBQL query (from the Metabase API, with lib/uuid intact)
    and produces a classic MBQL dataset_query suitable for card creation.

    Aggregation naming (name/display-name in pMBQL opts dicts) is preserved
    by wrapping named aggregations with ["aggregation-options", <expr>,
    {"display-name": "..."}], which is valid classic MBQL.
    """
    stages = pmbql_query.get("stages", [])
    if not stages:
        return pmbql_query

    stage = stages[0]
    db_id = pmbql_query.get("database")

    # Extract aggregation names BEFORE conversion
    # (because _pmbql_to_classic strips name/display-name via _clean_opts)
    # Both "name" and "display-name" are needed: "name" determines the result
    # column name used by viz_settings (scalar.field, graph.metrics, etc.),
    # while "display-name" controls the UI display label.
    agg_names: dict[int, dict[str, str]] = {}
    for i, agg in enumerate(stage.get("aggregation", [])):
        if isinstance(agg, list) and len(agg) >= 2 and isinstance(agg[1], dict):
            opts = agg[1]
            name = opts.get("name")
            display_name = opts.get("display-name")
            if name or display_name:
                agg_opts: dict[str, str] = {}
                if name:
                    agg_opts["name"] = name
                if display_name:
                    agg_opts["display-name"] = display_name
                agg_names[i] = agg_opts

    # Build UUID → index map from aggregation clauses
    agg_uuid_map = _build_agg_uuid_map(stage.get("aggregation", []))

    # Convert the stage to classic format
    classic_query = _pmbql_to_classic(stage, agg_uuid_map)

    # Strip pMBQL-only keys from the query body
    classic_query.pop("lib/type", None)

    # Wrap named aggregations with aggregation-options
    # Classic MBQL uses ["aggregation-options", <agg>, {opts}] to give
    # aggregation result columns custom names. Both "name" (determines the
    # result column key) and "display-name" (UI label) are needed.
    if "aggregation" in classic_query and agg_names:
        new_aggs = []
        for i, agg in enumerate(classic_query["aggregation"]):
            if i in agg_names:
                new_aggs.append([
                    "aggregation-options", agg, agg_names[i],
                ])
            else:
                new_aggs.append(agg)
        classic_query["aggregation"] = new_aggs

    # Convert pMBQL "filters" (plural, array of clauses) to classic MBQL
    # "filter" (singular, with "and" wrapper for multiple clauses).
    # pMBQL: {"filters": [clause1, clause2]}
    # Classic: {"filter": ["and", clause1, clause2]}
    if "filters" in classic_query:
        filters = classic_query.pop("filters")
        if len(filters) == 1:
            classic_query["filter"] = filters[0]
        elif len(filters) > 1:
            classic_query["filter"] = ["and"] + filters

    return {
        "database": db_id,
        "type": "query",
        "query": classic_query,
    }


# ---------------------------------------------------------------------------
# Card payload building
# ---------------------------------------------------------------------------

def _build_template_tags(yaml_tags: dict) -> dict:
    """Convert YAML template_tags to API format, adding generated IDs."""
    tags = {}
    for name, tag in yaml_tags.items():
        t = dict(tag)
        t["id"] = str(uuid.uuid4())
        # Convert dimension references from pMBQL to classic format
        if "dimension" in t:
            t["dimension"] = _pmbql_to_classic(t["dimension"])
        tags[name] = t
    return tags


def _fetch_original_card(base_url: str, headers: dict, card_id: int) -> dict | None:
    """Fetch the original card from the API. Returns None on failure."""
    try:
        resp = requests.get(
            f"{base_url}/api/card/{card_id}",
            headers=headers,
            timeout=30,
        )
        if resp.ok:
            return resp.json()
    except requests.RequestException:
        pass
    return None


def _build_card_payload(
    tile: dict,
    sql_text: str | None,
    collection_id: int | None,
    base_url: str,
    headers: dict,
) -> dict:
    """Build POST /api/card payload from a YAML tile.

    For MBQL cards, fetches the original card from the API to get the full
    pMBQL query with lib/uuid values, then converts to classic MBQL.
    For native SQL cards, builds from YAML + SQL text.
    """
    payload: dict = {
        "name": tile["name"],
        "display": tile["display"],
        "visualization_settings": tile.get("visualization_settings") or {},
    }
    if collection_id is not None:
        payload["collection_id"] = collection_id

    query_type = tile.get("query_type")

    if query_type == "native" and sql_text is not None:
        # Native SQL card — build from YAML + SQL file
        db_id = tile["database_id"]
        native: dict = {"query": sql_text}
        yaml_tags = tile.get("template_tags")
        if yaml_tags:
            native["template-tags"] = _build_template_tags(yaml_tags)
        payload["database_id"] = db_id
        payload["dataset_query"] = {
            "database": db_id,
            "type": "native",
            "native": native,
        }

    elif query_type == "query":
        # MBQL card — fetch original to get full pMBQL with lib/uuids
        original_card = _fetch_original_card(base_url, headers, tile["card_id"])

        if original_card:
            pmbql = original_card.get("dataset_query", {})
            classic_dq = _convert_query_to_classic(pmbql)
            payload["database_id"] = classic_dq.get("database")
            payload["dataset_query"] = classic_dq
        else:
            # Fallback: convert from YAML (may fail for complex aggregations)
            query_obj = tile["query"]
            db_id = query_obj["database"]
            stages = query_obj.get("stages", [])
            payload["database_id"] = db_id
            if stages:
                agg_uuid_map = _build_agg_uuid_map(stages[0].get("aggregation", []))
                payload["dataset_query"] = {
                    "database": db_id,
                    "type": "query",
                    "query": _pmbql_to_classic(stages[0], agg_uuid_map),
                }
            else:
                payload["dataset_query"] = query_obj

    return payload


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

def _create_card(base_url: str, headers: dict, payload: dict) -> int:
    """POST /api/card and return the new card ID."""
    resp = requests.post(
        f"{base_url}/api/card",
        headers=headers,
        json=payload,
        timeout=30,
    )
    if not resp.ok:
        name = payload.get("name", "unknown")
        raise RuntimeError(
            f"Failed to create card '{name}': {resp.status_code} {resp.text[:500]}"
        )
    return resp.json()["id"]


# ---------------------------------------------------------------------------
# Dashcard building
# ---------------------------------------------------------------------------

def _build_dashcard(
    tile: dict, new_card_id: int, slug_to_id: dict[str, str], dashcard_id: int
) -> dict:
    """Build a dashcard object for a card tile."""
    pos = tile["position"]
    dc: dict = {
        "id": dashcard_id,
        "card_id": new_card_id,
        "row": pos["row"],
        "col": pos["col"],
        "size_x": pos["width"],
        "size_y": pos["height"],
    }

    # Parameter mappings — rewrite slug → generated ID, update card_id
    mappings = tile.get("parameter_mappings", [])
    if mappings:
        api_mappings = []
        for m in mappings:
            api_m: dict = {
                "parameter_id": slug_to_id.get(m["parameter_slug"], m["parameter_slug"]),
                "card_id": new_card_id,
            }
            if "target" in m:
                api_m["target"] = _pmbql_to_classic(m["target"])
            api_mappings.append(api_m)
        dc["parameter_mappings"] = api_mappings

    # Visualization settings (merged card+dashcard level from snapshot)
    viz = tile.get("visualization_settings")
    if viz:
        dc["visualization_settings"] = viz
    else:
        dc["visualization_settings"] = {}

    return dc


def _build_text_dashcard(
    tile: dict, dashcard_id: int, slug_to_id: dict[str, str]
) -> dict:
    """Build a dashcard for a text/heading tile (no backing card).

    Wires parameter_mappings for text-tag variables (e.g. {{Merchant}} in
    headings) if the snapshot captured them, or auto-detects {{var}} patterns
    and maps them to matching dashboard parameters.
    """
    pos = tile["position"]
    tile_type = tile.get("type", "text")
    text = tile.get("text", "")

    dc: dict = {
        "id": dashcard_id,
        "card_id": None,
        "row": pos["row"],
        "col": pos["col"],
        "size_x": pos["width"],
        "size_y": pos["height"],
        "visualization_settings": {
            "virtual_card": {
                "display": tile_type,
                "name": None,
                "dataset_query": {},
                "visualization_settings": {},
                "archived": False,
            },
            "text": text,
        },
    }

    # Wire parameter_mappings for text-tag variables
    mappings = tile.get("parameter_mappings", [])
    if mappings:
        # Use explicit mappings from the snapshot YAML
        api_mappings = []
        for m in mappings:
            api_m: dict = {
                "parameter_id": slug_to_id.get(m["parameter_slug"], m["parameter_slug"]),
                "card_id": None,
            }
            if "target" in m:
                api_m["target"] = m["target"]
            api_mappings.append(api_m)
        dc["parameter_mappings"] = api_mappings
    elif text and slug_to_id:
        # Auto-detect {{variable}} patterns and map to dashboard parameters
        import re
        variables = re.findall(r"\{\{(\w+)\}\}", text)
        if variables:
            api_mappings = []
            for var_name in variables:
                # Match variable name to a dashboard parameter slug
                # (case-insensitive comparison)
                matched_slug = None
                for slug in slug_to_id:
                    if slug.lower() == var_name.lower():
                        matched_slug = slug
                        break
                if matched_slug:
                    api_mappings.append({
                        "parameter_id": slug_to_id[matched_slug],
                        "card_id": None,
                        "target": ["text-tag", var_name],
                    })
            if api_mappings:
                dc["parameter_mappings"] = api_mappings

    return dc


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def reconstruct(
    snapshot_dir: Path,
    base_url: str,
    headers: dict,
    name: str | None = None,
    collection_id: int | None = None,
) -> int:
    """Reconstruct a dashboard from a snapshot directory.

    Returns the new dashboard ID.
    """
    dashboard, sql_files = load_snapshot(snapshot_dir)

    # Dashboard name
    original_name = dashboard.get("name", "Unknown")
    dash_name = name or f"Reconstructed — {original_name.strip()}"

    # Build parameters + slug→ID map
    yaml_params = dashboard.get("parameters", [])
    params, slug_to_id = _build_dashboard_params(yaml_params)

    tiles = dashboard.get("tiles", [])

    # Step 1: Create cards for all card tiles
    print(f"Reconstructing from {snapshot_dir.name}/ ...")
    card_count = 0
    card_tiles = []  # (tile, new_card_id) pairs
    text_tiles = []  # tiles with no backing card

    for tile in tiles:
        if "card_id" in tile:
            # Card tile — create via API
            sql_text = None
            sql_file = tile.get("sql_file")
            if sql_file and isinstance(sql_file, str):
                sql_text = sql_files.get(sql_file)
                if sql_text is None:
                    raise FileNotFoundError(
                        f"SQL file '{sql_file}' referenced but not found in snapshot"
                    )

            payload = _build_card_payload(
                tile, sql_text, collection_id, base_url, headers
            )
            new_id = _create_card(base_url, headers, payload)
            card_tiles.append((tile, new_id))
            card_count += 1
        else:
            text_tiles.append(tile)

    print(f"  Created {card_count} cards")

    # Step 2: Create the dashboard
    dash_payload: dict = {
        "name": dash_name,
        "parameters": params,
    }
    if dashboard.get("description"):
        dash_payload["description"] = dashboard["description"]
    if collection_id is not None:
        dash_payload["collection_id"] = collection_id

    resp = requests.post(
        f"{base_url}/api/dashboard",
        headers=headers,
        json=dash_payload,
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(
            f"Failed to create dashboard: {resp.status_code} {resp.text[:500]}"
        )
    new_dash_id = resp.json()["id"]

    # Step 3: Build dashcards array with negative IDs for new items
    dashcards = []
    dc_id = -1
    for tile, new_card_id in card_tiles:
        dashcards.append(_build_dashcard(tile, new_card_id, slug_to_id, dc_id))
        dc_id -= 1
    for tile in text_tiles:
        dashcards.append(_build_text_dashcard(tile, dc_id, slug_to_id))
        dc_id -= 1

    # Step 4: PUT dashcards onto the dashboard
    put_payload: dict = {"dashcards": dashcards}

    resp = requests.put(
        f"{base_url}/api/dashboard/{new_dash_id}",
        headers=headers,
        json=put_payload,
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(
            f"Failed to update dashboard tiles: {resp.status_code} {resp.text[:500]}"
        )

    text_count = len(text_tiles)
    total_tiles = card_count + text_count
    print(
        f"  Created dashboard {new_dash_id} with {total_tiles} tiles "
        f"({card_count} cards + {text_count} text/heading)"
    )
    print(f"  URL: {base_url}/dashboard/{new_dash_id}")

    return new_dash_id
