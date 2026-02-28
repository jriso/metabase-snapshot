# Changelog

## v0.1.0 — 2026-02-28

Initial release.

- Snapshot Metabase dashboards to YAML + SQL files
- Diff current state against existing snapshots
- Compare two dashboards structurally by grid position
- Reconstruct dashboards from snapshot files via the Metabase API
- CLI with `--dashboard-id`, `--all`, `--diff`, `--compare`, `--reconstruct`
- `--list` to show configured dashboards with snapshot status
- `--discover` to list all dashboards on the Metabase instance
- `--verbose` / `-v` for field-level diff detail
- `--quiet` / `-q` to suppress progress messages
- `--output-dir` for custom snapshot output location
- `--dashboard-id` works without config.yaml (auto-generates slug from dashboard name)
- Colored terminal output (respects `NO_COLOR` env var)
- Structured error messages for auth failures, network issues, and missing config
- Strips volatile metadata (UUIDs, timestamps, view counts) for clean diffs
- Extracts native SQL to standalone `.sql` files
- Supports API key and session-based authentication
- Example snapshot using Metabase's built-in Sample Database
