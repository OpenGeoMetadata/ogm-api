from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Generator, Iterable

from app.services.ogm_harvest.layout import metadata_root

logger = logging.getLogger(__name__)


@dataclass
class ScanStatus:
    complete: bool = False
    errors: int = 0


@dataclass(frozen=True)
class AardvarkRecordRef:
    record: Dict
    source_path: str  # repo-relative path


def iter_aardvark_json_files(repo_dir: Path) -> Iterable[Path]:
    """Yield JSON candidates from the repository's supported metadata root."""
    base = repo_dir / metadata_root(repo_dir.name)
    if not base.is_dir():
        return

    def fail_walk(error: OSError) -> None:
        # Silent directory omissions could make a published ID look withdrawn.
        raise error

    for directory, dirs, files in os.walk(base, onerror=fail_walk):
        dirs[:] = [name for name in dirs if not name.startswith(".")]
        for name in files:
            if name.startswith(".") or not name.endswith(".json"):
                continue
            path = Path(directory) / name
            if name != "layers.json" and path != repo_dir / "withdrawn.json":
                yield path


def read_aardvark_records(
    repo_dir: Path, *, scan: ScanStatus | None = None
) -> Generator[AardvarkRecordRef, None, None]:
    """
    Read Aardvark JSON records from a repo checkout.

    Supports files that contain:
    - a single JSON object (one record)
    - a JSON array of objects (many records)
    """
    scan = scan or ScanStatus()
    root = metadata_root(repo_dir.name)
    if not (repo_dir / root).is_dir():
        return
    for path in iter_aardvark_json_files(repo_dir):
        try:
            if path.is_symlink():
                raise ValueError("symlink")
            raw = path.read_text(encoding="utf-8-sig")
            doc = json.loads(raw)
        except (OSError, ValueError, RecursionError) as exc:
            logger.warning("Cannot read metadata %s: %s", path, exc)
            scan.errors += 1
            continue

        records: Iterable[Dict]
        if isinstance(doc, dict):
            records = [doc]
        elif isinstance(doc, list):
            records = [r for r in doc if isinstance(r, dict)]
            scan.errors += len(doc) - len(records)
        else:
            scan.errors += 1
            continue

        rel = str(path.relative_to(repo_dir))
        for record in records:
            # Root layouts can contain unrelated JSON or older schema exports.
            if root == "." and record.get("gbl_mdVersion_s") != "Aardvark":
                continue
            yield AardvarkRecordRef(record=record, source_path=rel)
    scan.complete = True


def extract_record_id(record: Dict) -> str | None:
    return (
        record.get("id")
        or record.get("layer_slug_s")
        or record.get("dc_identifier_s")
        or record.get("dct_identifier_s")
    )
