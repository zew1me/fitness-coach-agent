"""Version-checked CTL/ATL/TSB projection from persisted activity TSS."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from backend.engine.training_load import recompute_load_series
from backend.models.training import AI_EXCLUDED_ACTIVITY_SOURCES

if TYPE_CHECKING:
    from backend.models.training import DailyLoadSnapshot, PendingLoadRebuild
    from backend.repos.supabase_repo import SupabaseRepository

_AUTOMATIC_BATCH_DAYS = 90


@dataclass(frozen=True)
class LoadRebuildResult:
    start: date
    seed: DailyLoadSnapshot | None
    snapshots: list[dict]
    published: bool
    complete: bool

    def to_response(self) -> dict[str, object]:
        latest = self.snapshots[-1]
        return {
            "snapshots_written": len(self.snapshots),
            "rebuild_start": self.start.isoformat(),
            "seed_date": self.seed.snapshot_date.isoformat() if self.seed else None,
            "seed_ctl": self.seed.ctl if self.seed else 0.0,
            "seed_atl": self.seed.atl if self.seed else 0.0,
            "latest_ctl": latest["ctl"],
            "latest_atl": latest["atl"],
            "latest_tsb": latest["tsb"],
        }


async def rebuild_load(
    repo: SupabaseRepository,
    user_id: str,
    work: PendingLoadRebuild,
    today: date,
    *,
    automatic: bool,
) -> LoadRebuildResult:
    sport, since = work.sport, work.pending_from
    seed = (
        await repo.get_load_snapshot_on_or_before(user_id, since - timedelta(days=1), sport=sport)
        if since > date.min
        else None
    )
    # A stale seed requires replaying the gap (including rest days). For the initial
    # automatic rebuild, include existing scored history even if it predates this upload.
    start = seed.snapshot_date + timedelta(days=1) if seed else since
    if automatic and seed is None:
        earlier = await repo.get_first_scored_activity_date(
            user_id, sport=sport, before=since, exclude_sources=AI_EXCLUDED_ACTIVITY_SOURCES
        )
        start = earlier or start
    through = min(today, start + timedelta(days=_AUTOMATIC_BATCH_DAYS - 1)) if automatic else today

    # Read every page before publishing. The SQL commit rejects this computation if
    # any concurrent write changed the generation, even when the start date didn't move.
    # Both manual and automatic rebuilds publish snapshots the coach reads.
    daily = await repo.get_daily_activity_tss(
        user_id,
        sport=sport,
        since=start,
        through=through,
        exclude_sources=AI_EXCLUDED_ACTIVITY_SOURCES,
    )
    snapshots = recompute_load_series(
        daily,
        start,
        through,
        seed.ctl if seed else 0.0,
        seed.atl if seed else 0.0,
    )
    published = await repo.finish_load_rebuild(
        user_id, work, snapshots, through=through, today=today
    )
    return LoadRebuildResult(start, seed, snapshots, published, published and through == today)
