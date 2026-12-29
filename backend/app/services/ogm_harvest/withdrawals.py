"""Read the OGM 1.x repository withdrawal log independently of record files."""

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)
REASONS = {
    "superseded",
    "duplicate",
    "upstream-removed",
    "rights",
    "privacy",
    "quality",
    "out-of-scope",
    "other",
}
DATE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9]))?"
)


@dataclass(frozen=True)
class Withdrawal:
    date: str
    reason: str | None


@dataclass
class WithdrawalLog:
    entries: dict[str, Withdrawal] = field(default_factory=dict)
    invalid: int = 0


def _valid_date(value: object) -> bool:
    if not isinstance(value, str) or not DATE.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value)
        return True
    except ValueError:
        return False


def _valid_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", value)
    )


def read_withdrawals(repo_dir: Path) -> WithdrawalLog:
    path = repo_dir / "withdrawn.json"
    try:
        if path.is_symlink():
            raise ValueError("unexpected symbolic link")
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(doc, dict) or not isinstance(doc.get("withdrawn"), list):
            raise ValueError("expected a withdrawn array")
        version = doc.get("ogm_version", "1.0")
        if not isinstance(version, str) or not re.fullmatch(r"1\.[0-9]+", version):
            raise ValueError("unsupported ogm_version")
    except FileNotFoundError:
        return WithdrawalLog()
    except (OSError, ValueError, RecursionError) as exc:
        logger.warning("Skipping withdrawal log %s: %s", path, exc)
        return WithdrawalLog(invalid=1)

    log = WithdrawalLog()
    for index, entry in enumerate(doc["withdrawn"]):
        if (
            not isinstance(entry, dict)
            or not _valid_id(entry.get("id"))
            or not _valid_date(entry.get("date"))
        ):
            logger.warning("Skipping invalid withdrawal at %s entry %d", path, index)
            log.invalid += 1
            continue
        reason = entry.get("reason")
        if reason is not None and (not isinstance(reason, str) or reason not in REASONS):
            reason = "other"
        # The last valid entry wins. Never expose the publisher's private note.
        log.entries[entry["id"]] = Withdrawal(entry["date"], reason)
    return log
