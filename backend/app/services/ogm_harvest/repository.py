from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode

from sqlalchemy import String, cast, func, literal, select, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from db.database import database
from db.models import ogm_harvest_runs, ogm_repos, ogm_resource_state, resources


def _published_resources():
    return func.lower(
        func.coalesce(
            func.nullif(resources.c.b1g_publication_state_s, cast(literal(""), String())),
            func.nullif(resources.c.publication_state, cast(literal(""), String())),
            cast(literal("published"), String()),
        )
    ) == cast(literal("published"), String())


def _active_memberships():
    return (
        select(
            ogm_resource_state.c.ogm_resource_id,
            ogm_resource_state.c.ogm_repo_name,
        )
        .select_from(
            ogm_resource_state.join(
                ogm_repos, ogm_resource_state.c.ogm_repo_name == ogm_repos.c.ogm_repo_name
            )
        )
        .where(
            ogm_resource_state.c.ogm_missing_since.is_(None),
            ogm_repos.c.ogm_enabled.is_(True),
            func.coalesce(ogm_repos.c.ogm_tags["ogm_archived"].as_boolean(), False).is_(False),
        )
    )


class OGMHarvestRepository:
    """
    Minimal async repository for OGM harvest tables.

    This intentionally uses the app-wide `db.database.database` (databases/asyncpg)
    to match the rest of the backend.
    """

    async def list_repos(self) -> List[Dict[str, Any]]:
        rows = await database.fetch_all(select(ogm_repos).order_by(ogm_repos.c.ogm_repo_name))
        return [dict(r) for r in rows]

    async def get_public_dashboard_counts(self) -> Dict[str, int]:
        """Count unique active-source records and all published database records."""
        active = _active_memberships().subquery("active_memberships")
        row = await database.fetch_one(
            select(
                select(func.count(func.distinct(active.c.ogm_resource_id)))
                .select_from(active.join(resources, resources.c.id == active.c.ogm_resource_id))
                .scalar_subquery()
                .label("active_record_count"),
                select(func.count())
                .select_from(resources)
                .where(_published_resources())
                .scalar_subquery()
                .label("published_record_count"),
            )
        )
        return {
            key: int(row[key] or 0) for key in ("active_record_count", "published_record_count")
        }

    async def list_public_repo_summaries(self) -> List[Dict[str, Any]]:
        """
        Public-facing OGM repo summaries.

        For each configured OGM repo, return:
        - repo metadata discovered from GitHub
        - latest crawl status in this app
        - latest run's imported/error counts (when available)
        - current harvested resource counts and API-available record counts
        """
        latest_run_ids = (
            select(
                ogm_harvest_runs.c.ogm_repo_name.label("repo_name"),
                func.max(ogm_harvest_runs.c.ogm_id).label("latest_ogm_id"),
            )
            .group_by(ogm_harvest_runs.c.ogm_repo_name)
            .subquery()
        )
        last_successful_runs = (
            select(
                ogm_harvest_runs.c.ogm_repo_name,
                func.max(ogm_harvest_runs.c.ogm_completed_at).label("last_successful_harvest_at"),
            )
            .where(ogm_harvest_runs.c.ogm_status == "success")
            .group_by(ogm_harvest_runs.c.ogm_repo_name)
            .subquery("last_successful_runs")
        )
        harvested_counts = (
            select(
                ogm_resource_state.c.ogm_repo_name,
                func.count().label("harvested_record_count"),
            )
            .where(ogm_resource_state.c.ogm_missing_since.is_(None))
            .group_by(ogm_resource_state.c.ogm_repo_name)
            .subquery("harvested_counts")
        )
        empty_string = cast(literal(""), String())
        published_state = cast(literal("published"), String())
        ogm_repo_tag_prefix = cast(literal("ogm_repo:"), String())
        effective_publication_state = func.lower(
            func.coalesce(
                func.nullif(resources.c.b1g_publication_state_s, empty_string),
                func.nullif(resources.c.publication_state, empty_string),
                published_state,
            )
        )
        # Expand each resource's tags once, then calculate all counts together.
        # DISTINCT preserves ANY's one-match-per-resource behavior for duplicate tags.
        repo_tags = (
            select(func.unnest(resources.c.b1g_adminTags_sm).label("repo_tag"))
            .distinct()
            .correlate(resources)
            .lateral("repo_tags")
        )
        resource_counts = (
            select(
                repo_tags.c.repo_tag,
                func.count()
                .filter(effective_publication_state == published_state)
                .label("available_record_count"),
                func.count()
                .filter(resources.c.gbl_suppressed_b.is_(True))
                .label("suppressed_record_count"),
                func.count()
                .filter(effective_publication_state != published_state)
                .label("unpublished_record_count"),
            )
            .select_from(resources.join(repo_tags, true()))
            .where(func.starts_with(repo_tags.c.repo_tag, ogm_repo_tag_prefix))
            .group_by(repo_tags.c.repo_tag)
            .subquery("resource_counts")
        )

        active = _active_memberships().subquery("active_memberships")
        other_active_counts = (
            select(
                ogm_resource_state.c.ogm_repo_name,
                func.count(func.distinct(ogm_resource_state.c.ogm_resource_id)).label(
                    "other_active_source_count"
                ),
            )
            .select_from(
                ogm_resource_state.join(
                    active,
                    (ogm_resource_state.c.ogm_resource_id == active.c.ogm_resource_id)
                    & (ogm_resource_state.c.ogm_repo_name != active.c.ogm_repo_name),
                )
            )
            .where(ogm_resource_state.c.ogm_missing_since.is_(None))
            .group_by(ogm_resource_state.c.ogm_repo_name)
            .subquery("other_active_counts")
        )

        q = (
            select(
                ogm_repos.c.ogm_repo_name,
                func.coalesce(other_active_counts.c.other_active_source_count, 0).label(
                    "other_active_source_count"
                ),
                ogm_repos.c.ogm_enabled,
                ogm_repos.c.ogm_watch_mode,
                ogm_repos.c.ogm_last_harvest_started_at,
                ogm_repos.c.ogm_last_harvest_completed_at,
                ogm_repos.c.ogm_last_harvest_status,
                ogm_repos.c.ogm_last_commit_sha,
                ogm_repos.c.ogm_tags,
                last_successful_runs.c.last_successful_harvest_at,
                ogm_harvest_runs.c.ogm_id.label("last_run_id"),
                ogm_harvest_runs.c.ogm_started_at.label("last_run_started_at"),
                ogm_harvest_runs.c.ogm_completed_at.label("last_run_completed_at"),
                ogm_harvest_runs.c.ogm_status.label("last_run_status"),
                ogm_harvest_runs.c.ogm_stats_json.label("last_run_stats_json"),
                func.coalesce(harvested_counts.c.harvested_record_count, 0).label(
                    "harvested_record_count"
                ),
                func.coalesce(resource_counts.c.available_record_count, 0).label(
                    "available_record_count"
                ),
                func.coalesce(resource_counts.c.suppressed_record_count, 0).label(
                    "suppressed_record_count"
                ),
                func.coalesce(resource_counts.c.unpublished_record_count, 0).label(
                    "unpublished_record_count"
                ),
            )
            .select_from(
                ogm_repos.outerjoin(
                    other_active_counts,
                    ogm_repos.c.ogm_repo_name == other_active_counts.c.ogm_repo_name,
                )
                .outerjoin(
                    last_successful_runs,
                    last_successful_runs.c.ogm_repo_name == ogm_repos.c.ogm_repo_name,
                )
                .outerjoin(latest_run_ids, ogm_repos.c.ogm_repo_name == latest_run_ids.c.repo_name)
                .outerjoin(
                    ogm_harvest_runs, ogm_harvest_runs.c.ogm_id == latest_run_ids.c.latest_ogm_id
                )
                .outerjoin(
                    harvested_counts,
                    harvested_counts.c.ogm_repo_name == ogm_repos.c.ogm_repo_name,
                )
                .outerjoin(
                    resource_counts,
                    resource_counts.c.repo_tag
                    == func.concat(ogm_repo_tag_prefix, ogm_repos.c.ogm_repo_name),
                )
            )
            .order_by(ogm_repos.c.ogm_repo_name)
        )
        rows = await database.fetch_all(q)

        def _to_int(value: Any) -> int:
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0

        summaries: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            stats = item.get("last_run_stats_json") or {}
            tags = item.get("ogm_tags") or {}
            latest_status = item.get("last_run_status") or item.get("ogm_last_harvest_status")
            latest_started_at = item.get("last_run_started_at") or item.get(
                "ogm_last_harvest_started_at"
            )
            # A running run has no completion time; never borrow an older run's timestamp.
            latest_completed_at = (
                item.get("last_run_completed_at")
                if item.get("last_run_id") is not None
                else item.get("ogm_last_harvest_completed_at")
            )
            repo_full_name = tags.get("ogm_repo_full_name") or item.get("ogm_repo_name")
            if repo_full_name and "/" not in repo_full_name:
                repo_full_name = f"OpenGeoMetadata/{repo_full_name}"
            has_aardvark = tags.get("ogm_has_aardvark")
            if has_aardvark is None and "ogm_missing_aardvark" in tags:
                has_aardvark = not bool(tags["ogm_missing_aardvark"])
            summaries.append(
                {
                    "ogm_repo_name": item.get("ogm_repo_name"),
                    "ogm_repo_full_name": repo_full_name,
                    "ogm_github_url": (
                        f"https://github.com/{quote(repo_full_name, safe='/')}"
                        if repo_full_name
                        else None
                    ),
                    "ogm_search_url": "/api/v1/search?"
                    + urlencode({"ogm_repo": item["ogm_repo_name"]}),
                    "ogm_enabled": item.get("ogm_enabled"),
                    "ogm_watch_mode": item.get("ogm_watch_mode"),
                    "ogm_has_aardvark": has_aardvark,
                    "ogm_default_branch": tags.get("ogm_default_branch"),
                    "ogm_archived": bool(tags.get("ogm_archived", False)),
                    "last_commit_at": tags.get("ogm_pushed_at"),
                    "last_commit_sha": item.get("ogm_last_commit_sha"),
                    "last_crawl_started_at": latest_started_at,
                    "last_crawl_completed_at": latest_completed_at,
                    "last_crawl_status": latest_status,
                    "last_run_id": item.get("last_run_id"),
                    "last_run_stage": stats.get("stage") if latest_status == "running" else None,
                    "last_successful_harvest_at": item.get("last_successful_harvest_at"),
                    "harvested_success_count": _to_int(stats.get("imported")),
                    "harvested_failure_count": _to_int(stats.get("errors")),
                    "harvested_record_count": _to_int(item.get("harvested_record_count")),
                    "other_active_source_count": _to_int(item.get("other_active_source_count")),
                    "available_record_count": _to_int(item.get("available_record_count")),
                    "suppressed_record_count": _to_int(item.get("suppressed_record_count")),
                    "unpublished_record_count": _to_int(item.get("unpublished_record_count")),
                    "harvest_failure_samples": list(stats.get("error_samples") or [])[:5],
                }
            )

        return summaries

    async def get_repo(self, ogm_repo_name: str) -> Optional[Dict[str, Any]]:
        row = await database.fetch_one(
            select(ogm_repos).where(ogm_repos.c.ogm_repo_name == ogm_repo_name)
        )
        return dict(row) if row else None

    async def ensure_repo(self, ogm_repo_name: str) -> None:
        """Create an unknown repo without overwriting existing discovery/admin settings."""
        stmt = pg_insert(ogm_repos).values(ogm_repo_name=ogm_repo_name)
        await database.execute(
            stmt.on_conflict_do_nothing(index_elements=[ogm_repos.c.ogm_repo_name])
        )

    async def upsert_repo(
        self,
        ogm_repo_name: str,
        ogm_enabled: bool = True,
        ogm_watch_mode: str = "nightly",
        ogm_notes: Optional[str] = None,
        ogm_tags: Optional[Dict[str, Any]] = None,
    ) -> None:
        stmt = pg_insert(ogm_repos).values(
            ogm_repo_name=ogm_repo_name,
            ogm_enabled=ogm_enabled,
            ogm_watch_mode=ogm_watch_mode,
            ogm_notes=ogm_notes,
            ogm_tags=ogm_tags,
            ogm_updated_at=datetime.utcnow(),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[ogm_repos.c.ogm_repo_name],
            set_={
                "ogm_enabled": stmt.excluded.ogm_enabled,
                "ogm_watch_mode": stmt.excluded.ogm_watch_mode,
                "ogm_notes": stmt.excluded.ogm_notes,
                "ogm_tags": stmt.excluded.ogm_tags,
                "ogm_updated_at": stmt.excluded.ogm_updated_at,
            },
        )
        await database.execute(stmt)

    async def create_harvest_run(
        self,
        ogm_repo_name: str,
        ogm_trigger: str,
    ) -> int:
        stmt = (
            pg_insert(ogm_harvest_runs)
            .values(
                ogm_repo_name=ogm_repo_name,
                ogm_trigger=ogm_trigger,
                ogm_started_at=datetime.utcnow(),
                ogm_status="running",
            )
            .returning(ogm_harvest_runs.c.ogm_id)
        )
        run_id = await database.fetch_val(stmt)
        return int(run_id) if run_id is not None else 0

    async def finalize_harvest_run(
        self,
        ogm_id: int,
        ogm_status: str,
        ogm_stats_json: Optional[Dict[str, Any]] = None,
        ogm_dump_dir: Optional[str] = None,
        ogm_error: Optional[str] = None,
    ) -> None:
        stmt = (
            update(ogm_harvest_runs)
            .where(ogm_harvest_runs.c.ogm_id == ogm_id)
            .values(
                ogm_completed_at=datetime.utcnow(),
                ogm_status=ogm_status,
                ogm_stats_json=ogm_stats_json,
                ogm_dump_dir=ogm_dump_dir,
                ogm_error=ogm_error,
            )
        )
        await database.execute(stmt)

    async def update_harvest_run(
        self,
        ogm_id: int,
        ogm_status: Optional[str] = None,
        ogm_stats_json: Optional[Dict[str, Any]] = None,
        ogm_dump_dir: Optional[str] = None,
        ogm_error: Optional[str] = None,
    ) -> None:
        """
        Update an in-progress harvest run without marking it completed.
        Use this to emit progress/stage information that can be surfaced via the admin API.
        """
        values: Dict[str, Any] = {}
        if ogm_status is not None:
            values["ogm_status"] = ogm_status
        if ogm_stats_json is not None:
            values["ogm_stats_json"] = ogm_stats_json
        if ogm_dump_dir is not None:
            values["ogm_dump_dir"] = ogm_dump_dir
        if ogm_error is not None:
            values["ogm_error"] = ogm_error
        if not values:
            return
        stmt = update(ogm_harvest_runs).where(ogm_harvest_runs.c.ogm_id == ogm_id).values(**values)
        await database.execute(stmt)

    async def cancel_other_running_runs(
        self,
        ogm_repo_name: str,
        *,
        keep_ogm_id: int,
        reason: str,
    ) -> int:
        """
        If we enqueue/trigger multiple harvests for the same repo (or a worker restarts mid-run),
        older runs can remain stuck in 'running'. This cancels all other running runs for that repo.
        """
        now = datetime.utcnow()
        stmt = (
            update(ogm_harvest_runs)
            .where(ogm_harvest_runs.c.ogm_repo_name == ogm_repo_name)
            .where(ogm_harvest_runs.c.ogm_status == "running")
            .where(ogm_harvest_runs.c.ogm_id != keep_ogm_id)
            .values(
                ogm_completed_at=now,
                ogm_status="cancelled",
                ogm_error=reason,
            )
        )
        return await database.execute(stmt)

    async def list_harvest_runs(
        self,
        ogm_repo_name: Optional[str] = None,
        ogm_status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        q = select(ogm_harvest_runs).order_by(ogm_harvest_runs.c.ogm_id.desc())
        if ogm_repo_name:
            q = q.where(ogm_harvest_runs.c.ogm_repo_name == ogm_repo_name)
        if ogm_status:
            q = q.where(ogm_harvest_runs.c.ogm_status == ogm_status)
        q = q.limit(limit).offset(offset)
        rows = await database.fetch_all(q)
        return [dict(r) for r in rows]

    async def get_harvest_run(self, ogm_id: int) -> Optional[Dict[str, Any]]:
        row = await database.fetch_one(
            select(ogm_harvest_runs).where(ogm_harvest_runs.c.ogm_id == ogm_id)
        )
        return dict(row) if row else None

    async def list_missing_for_repo(
        self,
        ogm_repo_name: str,
        limit: int = 200,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        q = (
            select(ogm_resource_state)
            .where(ogm_resource_state.c.ogm_repo_name == ogm_repo_name)
            .where(ogm_resource_state.c.ogm_missing_since.is_not(None))
            .order_by(ogm_resource_state.c.ogm_missing_since.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = await database.fetch_all(q)
        return [dict(r) for r in rows]

    async def mark_repo_harvest_started(self, ogm_repo_name: str) -> None:
        stmt = (
            update(ogm_repos)
            .where(ogm_repos.c.ogm_repo_name == ogm_repo_name)
            .values(
                ogm_last_harvest_started_at=datetime.utcnow(),
                ogm_last_harvest_status="running",
                ogm_updated_at=datetime.utcnow(),
            )
        )
        await database.execute(stmt)

    async def mark_repo_harvest_completed(
        self,
        ogm_repo_name: str,
        ogm_status: str,
        ogm_last_commit_sha: Optional[str] = None,
    ) -> None:
        stmt = (
            update(ogm_repos)
            .where(ogm_repos.c.ogm_repo_name == ogm_repo_name)
            .values(
                ogm_last_harvest_completed_at=datetime.utcnow(),
                ogm_last_harvest_status=ogm_status,
                ogm_last_commit_sha=ogm_last_commit_sha,
                ogm_updated_at=datetime.utcnow(),
            )
        )
        await database.execute(stmt)

    async def upsert_resource_seen(
        self,
        ogm_repo_name: str,
        ogm_resource_id: str,
        ogm_source_path: Optional[str] = None,
        ogm_source_commit_sha: Optional[str] = None,
        ogm_last_seen_at: Optional[datetime] = None,
    ) -> None:
        now = datetime.utcnow()
        last_seen_at = ogm_last_seen_at or now
        stmt = pg_insert(ogm_resource_state).values(
            ogm_repo_name=ogm_repo_name,
            ogm_resource_id=ogm_resource_id,
            ogm_first_seen_at=now,
            ogm_last_seen_at=last_seen_at,
            ogm_missing_since=None,
            ogm_source_path=ogm_source_path,
            ogm_source_commit_sha=ogm_source_commit_sha,
            ogm_updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                ogm_resource_state.c.ogm_repo_name,
                ogm_resource_state.c.ogm_resource_id,
            ],
            set_={
                "ogm_last_seen_at": stmt.excluded.ogm_last_seen_at,
                "ogm_missing_since": None,
                "ogm_source_path": stmt.excluded.ogm_source_path,
                "ogm_source_commit_sha": stmt.excluded.ogm_source_commit_sha,
                "ogm_updated_at": stmt.excluded.ogm_updated_at,
            },
        )
        await database.execute(stmt)

    async def upsert_resources_seen_batch(
        self,
        ogm_repo_name: str,
        items: List[Dict[str, Any]],
    ) -> int:
        """
        Batch upsert into ogm_resource_state.

        Each item should include:
          - ogm_resource_id (required)
          - ogm_last_seen_at (required)
          - ogm_source_path, ogm_source_commit_sha (optional)
        """
        if not items:
            return 0
        now = datetime.utcnow()
        rows = []
        for it in items:
            rid = it.get("ogm_resource_id")
            if not rid:
                continue
            rows.append(
                {
                    "ogm_repo_name": ogm_repo_name,
                    "ogm_resource_id": str(rid),
                    "ogm_first_seen_at": now,
                    "ogm_last_seen_at": it.get("ogm_last_seen_at") or now,
                    "ogm_missing_since": None,
                    "ogm_source_path": it.get("ogm_source_path"),
                    "ogm_source_commit_sha": it.get("ogm_source_commit_sha"),
                    "ogm_updated_at": now,
                }
            )
        if not rows:
            return 0

        stmt = pg_insert(ogm_resource_state).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                ogm_resource_state.c.ogm_repo_name,
                ogm_resource_state.c.ogm_resource_id,
            ],
            set_={
                "ogm_last_seen_at": stmt.excluded.ogm_last_seen_at,
                "ogm_missing_since": None,
                "ogm_source_path": stmt.excluded.ogm_source_path,
                "ogm_source_commit_sha": stmt.excluded.ogm_source_commit_sha,
                "ogm_updated_at": stmt.excluded.ogm_updated_at,
            },
        )
        await database.execute(stmt)
        return len(rows)

    async def apply_withdrawals(
        self, repo_name: str, run_id: int, ids: list[str]
    ) -> Dict[str, int]:
        """Only withdraw this source's missing records with no current publisher."""
        # One snapshot for the membership checks and update. Keep the source rows
        # so sync_repo_search can retry deletes and a new import can restore the ID.
        row = await database.fetch_one(
            """
            WITH candidates AS (
                SELECT s.ogm_resource_id AS id, EXISTS (
                    SELECT 1 FROM ogm_resource_state live
                    WHERE live.ogm_resource_id = s.ogm_resource_id
                      AND live.ogm_missing_since IS NULL
                ) AS present
                FROM ogm_resource_state s
                JOIN ogm_repos repo ON repo.ogm_repo_name = s.ogm_repo_name
                JOIN ogm_harvest_runs run ON run.ogm_repo_name = s.ogm_repo_name
                WHERE s.ogm_repo_name = :repo_name AND repo.ogm_enabled
                  AND run.ogm_id = :run_id AND run.ogm_status = 'running'
                  AND s.ogm_resource_id = ANY(CAST(:ids AS varchar[]))
            ), changed AS (
                UPDATE resources r
                SET publication_state = 'withdrawn', b1g_publication_state_s = 'withdrawn'
                FROM candidates c
                WHERE r.id = c.id AND NOT c.present
                  AND lower(coalesce(nullif(r.b1g_publication_state_s, ''),
                      nullif(r.publication_state, ''), 'published')) = 'published'
                RETURNING r.id
            )
            SELECT (SELECT count(*) FROM changed) AS applied,
                   (SELECT count(*) FROM candidates WHERE present) AS still_published
            """,
            {"repo_name": repo_name, "run_id": run_id, "ids": ids},
        )
        return dict(row)

    async def mark_missing_stale(
        self,
        ogm_repo_name: str,
        run_started_at: datetime,
    ) -> int:
        """
        Mark resources as missing for a repo when their ogm_last_seen_at is older than
        the current run's start timestamp.
        """
        now = datetime.utcnow()
        stmt = (
            update(ogm_resource_state)
            .where(ogm_resource_state.c.ogm_repo_name == ogm_repo_name)
            .where(ogm_resource_state.c.ogm_last_seen_at < run_started_at)
            .where(ogm_resource_state.c.ogm_missing_since.is_(None))
            .values(ogm_missing_since=now, ogm_updated_at=now)
            .returning(ogm_resource_state.c.ogm_resource_id)
        )
        rows = await database.fetch_all(stmt)
        return len(rows)
