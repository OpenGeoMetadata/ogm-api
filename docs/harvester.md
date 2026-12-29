# OpenGeoMetadata Harvester

The standalone harvester now lives in `backend/scripts/ogm_harvester.py`. It mirrors the GeoCombine-style workflow for cloning OpenGeoMetadata repositories, pulling updates, and iterating over Aardvark records for indexing.

## Overview

`OGMHarvester` provides:

- repository discovery from the OpenGeoMetadata GitHub organization
- clone and pull support for metadata repositories
- recursive Aardvark/GeoBlacklight JSON harvesting
- schema-version filtering
- a generator interface for downstream indexing work

## CLI Usage

Run it from the backend directory:

```bash
cd backend

# List repositories
python scripts/ogm_harvester.py --action list

# Clone all harvestable repositories
python scripts/ogm_harvester.py --action clone

# Pull updates from existing clones
python scripts/ogm_harvester.py --action pull

# Clone or pull, then stream harvestable records
python scripts/ogm_harvester.py --action harvest

# Override defaults
python scripts/ogm_harvester.py --ogm-path data/opengeometadata --schema-version Aardvark
```

## Python Usage

```python
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd() / "backend" / "scripts"))

from ogm_harvester import OGMHarvester

harvester = OGMHarvester(
    ogm_path="backend/data/opengeometadata",
    schema_version="Aardvark",
)

for record, path in harvester.docs_to_index():
    record_id = record.get("id") or record.get("layer_slug_s")
    print(record_id, path)
```

## Defaults

- default clone location: `data/opengeometadata` relative to the backend working directory
- default schema version: `Aardvark`

The harvester denylist automatically excludes non-metadata repositories such as `GeoCombine`, `aardvark`, and other utility repos in the org.

## Related Backend Flows

Application discovery and harvesting share explicit metadata locations. Most
repositories use `metadata-aardvark/`. Harvard (`edu.harvard`) publishes its discovery
records under `ogm-aardvark/`. Lunaris (`ca.lunaris`) groups records by provider
and UMass Amherst (`edu.umass`) by resource class at the repository root.
Both root layouts require `gbl_mdVersion_s: Aardvark`. The reader skips hidden
paths, `layers.json` and the repository's root `withdrawn.json`.

For the full application workflow, these backend scripts usually matter more than the standalone harvester:

- `scripts/populate_ogm_repos.py`
- `scripts/trigger_ogm_nightly_sync.py`
- `scripts/run_index.py`

Those scripts populate the database tables used by the API and enqueue the nightly ingest pipeline, while `ogm_harvester.py` remains useful for direct inspection and lower-level debugging.

## Withdrawing a record

Follow the [OGM withdrawal convention](https://opengeometadata.org/withdraw-records/).
Remove the metadata record and add its exact ID to `withdrawn.json` at the
repository root. Keep previous entries in the file.

```json
{
  "ogm_version": "1.0",
  "withdrawn": [
    {"id": "example-123", "date": "2026-03-14", "reason": "duplicate"}
  ]
}
```

The application reads the entire log during each harvest, including one
triggered by a push that only changes the log. It accepts 1.x logs and assumes
1.0 when the version is omitted, following GeoCombine. Use a full calendar
date or a timestamp with a time zone. The last valid entry per ID wins.
Invalid entries and unreadable or incompatible logs generate warnings.
Unknown reasons become `other`. Notes stay out of API responses and logs.

Only a complete metadata scan and successful import can mark memberships
missing and apply withdrawals. Keep the metadata directory in Git even when
removing its final record (for example, with a `.gitkeep` file). An ordinary
missing file alone leaves the record searchable. A withdrawal requires prior
membership in the requesting repository. If any repository still reports the
ID as present, the record stays available. Memberships reflect the latest
completed scan of each source, so a shared ID may need another nightly cycle.

The application sets both publication fields to `withdrawn` and retains the
database row and source history. Resource routes return HTTP 404. Search sync
evicts cached representations and retries exact-ID Elasticsearch deletes on
each run. Reindexing excludes withdrawn records. Republish the metadata to
restore the record. Removing the log entry alone does not restore it.

Check `ogm_harvest_runs.ogm_stats_json` for `withdrawals` counts, including
newly applied, invalid, still published and deferred entries. The
`search_index.deleted` count measures actual index deletions. A retry can
succeed with zero deletions. No database migration is required.

After a successful repository upsert, the application detects new records and
changes to thumbnail-bearing fields (references, image fields, access rights,
resource class, service identifier, and geometry). It re-primes only those
records into OGM-owned visual storage and invalidates generated resource
representations that may contain an older asset URL. This refresh can be disabled
with `OGM_THUMBNAIL_REFRESH_ENABLED=false`; a refresh failure is recorded in the
harvest statistics and does not turn an otherwise successful metadata harvest
into a failure.

Repository discovery always reconciles archived GitHub repositories into the
catalog as disabled with manual watch mode, including repositories that were
previously enabled. The legacy `--include-archived` flag is accepted for
compatibility but is no longer needed. Archived BTAA repositories are replaced
by the active `geobtaa` repository. Harvest jobs check the saved enabled/archive
status before pulling and preserve catalog settings when starting a run.
The standalone harvester also excludes archived checkouts when streaming records.
Existing records are retained until refreshed from their current source; disabling
a repository does not delete its previously harvested records.
