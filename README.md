# metabase-snapshot

Snapshot, diff, compare, and reconstruct Metabase dashboards as git-trackable YAML + SQL.

## What this does

Metabase dashboards are living documents — team members edit SQL, swap visualizations, adjust filters, and rearrange tiles. But Metabase has no built-in way to see what changed, when, or why. This tool snapshots dashboard definitions into git-friendly files (structured YAML + standalone SQL), stripping volatile metadata so that `git diff` shows only meaningful changes. You get version control, drift detection, cross-dashboard comparison, and disaster recovery for your most important dashboards.

## Quick start

```bash
pip install metabase-snapshot
```

Create a `.env` file with your Metabase credentials:

```bash
cp .env.example .env
# Edit .env with your Metabase URL and API key
```

Snapshot a dashboard:

```bash
metabase-snapshot --dashboard-id 42
```

Or create a `config.yaml` to track multiple dashboards:

```yaml
dashboards:
  - id: 42
    slug: weekly_sales_report
  - id: 85
    slug: customer_retention
```

```bash
metabase-snapshot --all
```

Inspect the output:

```
dashboards/
└── 42_weekly_sales_report/
    ├── dashboard.yaml
    └── sql/
        ├── 101_daily_revenue.sql
        └── 102_top_products_by_sales.sql
```

The snapshots are plain files — add them to any existing git repo (e.g. your analytics or dbt repo) or create a dedicated one. Use `--output-dir` to control where they land:

```bash
metabase-snapshot --all --output-dir path/to/repo/metabase-dashboards
```

Commit and push. Next time you snapshot, `git diff` shows exactly what changed.

## Commands

### Snapshot a single dashboard

```bash
metabase-snapshot --dashboard-id 42
```

### Snapshot all dashboards in config

```bash
metabase-snapshot --all
```

### Diff against existing snapshot (read-only)

```bash
metabase-snapshot --dashboard-id 42 --diff
metabase-snapshot --dashboard-id 42 --diff --verbose   # show field-level detail
```

Shows a summary of changes without overwriting the existing snapshot:
```
Dashboard 42 (weekly_sales_report):
  3 change(s) detected:
    * Tile changed: Daily Revenue
    * SQL changed: 101_daily_revenue.sql
    * Parameters changed
```

With `--verbose`, each change includes what exactly differs:
```
    * Tile changed: Daily Revenue
        ~ changed query: {database: 1, ...} -> {database: 1, ...}
        + added visualization_settings: {graph.y_axis.title_text: Revenue}
```

### Compare two dashboards structurally

```bash
metabase-snapshot --compare 42 85
```

Matches tiles by grid position (row, col) — not card ID — so you can verify that a duplicated or rebuilt dashboard is logically identical to the original:
```
Tile comparison (matched by grid position):
  Identical: 8
  Different: 2
  Only in 42: 1
  Only in 85: 0

Details:
  (4,0) DIFF: Revenue by Region
           Changed fields: query, visualization_settings
```

### Reconstruct a dashboard from snapshot

```bash
metabase-snapshot --reconstruct 42
metabase-snapshot --reconstruct 42 --name "Sales Report (Restored)" --collection-id 15
```

Creates a **new** dashboard with fresh cards, all parameters wired, tiles positioned, and visualization settings applied. Never modifies the original.

### List configured dashboards

```bash
metabase-snapshot --list
```

Shows all dashboards from your `config.yaml` with their snapshot status:
```
Configured dashboards (config.yaml):

      ID  Slug                            Snapshot
     ---  ---                             ---
      42  weekly_sales_report             exists
      85  customer_retention              not yet
```

### Discover dashboards on your instance

```bash
metabase-snapshot --discover
```

Lists all dashboards available on the Metabase instance. Useful for finding dashboard IDs without opening the browser.

### Additional options

```bash
metabase-snapshot --config path/to/config.yaml    # Custom config location
metabase-snapshot --output-dir path/to/snapshots   # Custom output directory
metabase-snapshot --quiet                          # Suppress progress messages
metabase-snapshot --verbose                        # Show field-level diff detail
```

## Output format

Each dashboard gets a directory:

```
dashboards/
└── {id}_{slug}/
    ├── dashboard.yaml    # Metadata, parameters, tile definitions
    └── sql/              # One file per native SQL card
        ├── {card_id}_{name}.sql
        └── ...
```

**`dashboard.yaml`** contains:
- Dashboard name, description, ID
- Parameters with slugs, types, defaults, and filtering relationships
- Embedding configuration
- Tab definitions
- Tile array — each tile has position, display type, and either:
  - An inline MBQL query (structured queries)
  - A `sql_file` reference + `template_tags` (native SQL queries)
  - Text/heading content
- Parameter mappings linking dashboard filters to card fields
- Visualization settings (axis labels, formatting, chart options)

**SQL files** contain the raw query with a comment header:
```sql
-- Card 101: daily revenue
-- Dashboard: 42
--
SELECT ...
```

## What's tracked vs. stripped

| Preserved (business logic) | Stripped (volatile/mechanical) |
|---|---|
| Dashboard name, description | Entity IDs / UUIDs |
| Parameters (slug, type, defaults) | Parameter UUIDs (replaced with slugs) |
| Tile positions and sizes | View counts |
| MBQL queries (inline) | Timestamps (created_at, updated_at) |
| Native SQL (extracted to files) | Creator/editor info |
| Template tags | Result metadata & fingerprints |
| Parameter mappings | Cache TTL |
| Visualization settings | lib/uuid, lib/type (pMBQL noise) |
| Embedding config | Redundant effective-type |
| Tab definitions | Empty option dicts in expressions |

## Use cases

**Drift detection**: Run `--diff` on a schedule (cron, CI) to detect when a production dashboard changes unexpectedly.

**PR review**: Snapshot before and after a dashboard change. The `git diff` tells the story — reviewers see exactly which queries, filters, or layout positions were modified.

**Disaster recovery**: Accidentally broke a dashboard? `--reconstruct` rebuilds it from any previous snapshot, including all cards, parameters, and visualization settings.

**Migration verification**: Copied a dashboard to a new collection or rebuilt it on a different instance? `--compare` confirms the two are structurally identical (or shows you exactly what differs).

The example dashboard and SQL in `examples/` reference Metabase's built-in [Sample Database](https://www.metabase.com/glossary/sample-database), which ships with every Metabase instance. Field IDs in the YAML are instance-specific; the SQL files are portable.

## Alternatives

| | metabase-snapshot | Metabase Serialization | Metabase Remote Sync | metabase-migration-toolkit | metabase_vcs |
|---|---|---|---|---|---|
| **Plan required** | Any (including free/OSS) | Pro/Enterprise | Pro/Enterprise | Any | Any |
| **Output format** | YAML + SQL files | YAML (full export) | YAML (GitHub sync) | JSON packages + sync workflows | Raw JSON |
| **Diff readability focus** | High (strips UUIDs/timestamps/fingerprints) | Often metadata-heavy | Often metadata-heavy | Not a primary goal | Usually metadata-heavy |
| **SQL extraction** | Standalone `.sql` files | Inline in YAML | Inline in YAML | Inline in exported payloads | Inline in JSON |
| **Drift detection** | `--diff` | Manual comparison | N/A | N/A | N/A |
| **Compare dashboards** | `--compare` | N/A | N/A | N/A | N/A |
| **Reconstruct** | `--reconstruct` | Full instance restore | N/A | Cross-instance migration/sync | N/A |
| **Scope** | Selected dashboards | Full instance | Full instance | Full instance / migration workflows | Selected dashboards |
| **Status** | Active | Official | Official | Active | Low activity |

## Configuration

### `.env` — Authentication

```bash
METABASE_URL=https://your-instance.metabaseapp.com

# Option 1: API key (recommended)
METABASE_API_KEY=mb_abc123...

# Option 2: Session auth
METABASE_USERNAME=user@example.com
METABASE_PASSWORD=your_password
```

API key is preferred — session auth creates a new session on every run. Create an API key in Metabase under **Admin > Settings > Authentication > API Keys**.

### `config.yaml` — Dashboard list

```yaml
dashboards:
  - id: 42
    slug: weekly_sales_report
  - id: 85
    slug: customer_retention
```

The `slug` is used for the output directory name (`{id}_{slug}/`). Pick something short and descriptive.

`config.yaml` is only required for `--all` and `--list`. When using `--dashboard-id`, the slug is auto-generated from the dashboard name if no config exists.

## Reconstruction

`--reconstruct` creates a complete new dashboard from snapshot files:

- **Native SQL cards**: Built directly from the `.sql` files and template tags in the YAML
- **MBQL cards**: Fetches the original card from the API to get the full query with `lib/uuid` values, converts pMBQL to classic MBQL format. If the original is unavailable, falls back to the YAML (may fail for complex aggregations)
- **Text/heading tiles**: Recreated with content and type. `{{variable}}` patterns are auto-detected and wired to matching dashboard parameters
- **Parameters**: Regenerated with stable IDs, all mappings rewired

### Limitations

- Reconstructed cards are **new** cards — they won't share history with the originals
- MBQL reconstruction from YAML (when the original card is gone) may fail for queries with named aggregations or complex expressions
- Dashboard-level settings not captured in the snapshot (caching, auto-apply filters) use Metabase defaults

## FAQ

**Does this work with Metabase Cloud?**
Yes. It uses the same REST API whether your instance is self-hosted or on Metabase Cloud.

**Does this require a paid Metabase plan?**
No. It works on all plans including the free/OSS edition. Metabase's own serialization feature requires Pro/Enterprise.

**Does this modify my dashboards?**
Snapshot, diff, and compare are read-only. Only `--reconstruct` writes to Metabase, and it creates a *new* dashboard — it never modifies existing ones.

**How is this different from Metabase's built-in serialization?**
Serialization exports your entire instance in YAML for staging-to-production promotion. It includes UUIDs, data fingerprints, timestamps, and other metadata that create noisy diffs. This tool focuses on specific dashboards, strips the noise, and extracts SQL to standalone files — optimized for `git diff` readability.

**Can I use this for backup/disaster recovery?**
Yes. `--reconstruct` can rebuild a dashboard from any snapshot. It's not a full instance backup, but for individual critical dashboards it works well.

**What if my dashboard has 50+ tiles?**
The tool handles dashboards of any size. The API returns the full dashboard in one call.

**Can I run this in CI?**
Yes. Run `--diff` in CI to detect drift: snapshot the current state and fail the build if changes are detected since the last committed snapshot.

**Does it track who made changes?**
No. It tracks *what* changed between snapshots. For who/when, check Metabase's built-in History tab or audit logs (Pro/Enterprise).

## License

MIT
