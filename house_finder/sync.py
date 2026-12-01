"""Sync service: run all enabled sources for a query and persist results."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import select

from . import metrics
from .config import get_settings
from .db import session_scope
from .models import Listing, ListingStatus, SyncRun, SyncSourceResult, SyncStatus
from .pipeline import deactivate_missing, dedupe_listings, ingest
from .schemas import SearchQuery
from .sources import SourceBlocked, SourceError, get_sources

log = logging.getLogger(__name__)

#: Serialises syncs so the scheduler, API and UI never run one concurrently.
_sync_lock = threading.Lock()


class SyncInProgress(RuntimeError):
    """Raised when a sync is requested while one is already running."""


def is_sync_running() -> bool:
    """True while a sync holds the single-flight lock."""
    return _sync_lock.locked()


def run_sync(
    query: SearchQuery | None = None,
    *,
    source_names: list[str] | None = None,
    notify: bool = True,
    wait: bool = True,
) -> SyncRun:
    """Run a full sync, one at a time.

    ``wait=True`` (default) blocks until any in-progress sync finishes;
    ``wait=False`` raises :class:`SyncInProgress` instead. Serialising runs
    stops the scheduler, API and UI from stacking overlapping syncs against
    the same sources and database.
    """
    if wait:
        _sync_lock.acquire()
    elif not _sync_lock.acquire(blocking=False):
        raise SyncInProgress("another sync is already running")
    try:
        return _run_sync(query, source_names=source_names, notify=notify)
    finally:
        _sync_lock.release()


def _run_sync(
    query: SearchQuery | None = None,
    *,
    source_names: list[str] | None = None,
    notify: bool = True,
) -> SyncRun:
    """The sync body; call :func:`run_sync` instead (it holds the lock)."""
    started_at = time.monotonic()
    settings = get_settings()
    query = query or SearchQuery(
        min_beds=settings.default_beds,
        location=settings.default_location,
        max_price=settings.default_max_price,
        min_price=settings.default_min_price,
        max_results=settings.max_results_per_source,
    )
    sources = get_sources(source_names)

    with session_scope() as session:
        run = SyncRun(
            started_at=datetime.now(timezone.utc),
            status=SyncStatus.RUNNING,
            sources=",".join(s.name for s in sources),
        )
        session.add(run)
        session.flush()
        run_id = run.id

    all_new: list[Listing] = []
    all_price_drops: list[Listing] = []
    errors: list[str] = []
    blocked: list[str] = []
    total_found = total_new = total_updated = 0
    ok_count = 0

    for source in sources:
        started = time.monotonic()
        try:
            raws = source.fetch(query)
            with session_scope() as session:
                stats = ingest(session, raws)
                # A complete fetch is authoritative: hide listings it no
                # longer returns. A blocked/truncated fetch is not.
                if getattr(source, "fetch_complete", False) and getattr(
                    source, "delist_reliable", True
                ):
                    dropped = deactivate_missing(
                        session, source.name, {r.source_id for r in raws}, query
                    )
                    if dropped:
                        metrics.SYNC_DELISTED.inc(dropped)
                        log.info(
                            "sync %s: %d listing(s) delisted", source.name, dropped
                        )
                session.add(
                    SyncSourceResult(
                        run_id=run_id,
                        source=source.name,
                        found=stats.found,
                        new=stats.new,
                        ok=True,
                        login_ok=getattr(source, "login_ok", None),
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                )
                all_new.extend(stats.new_listings)
                all_price_drops.extend(stats.price_drops)
            total_found += stats.found
            total_new += stats.new
            total_updated += stats.updated
            ok_count += 1
            log.info(
                "sync %s: found=%d new=%d updated=%d",
                source.name,
                stats.found,
                stats.new,
                stats.updated,
            )
            metrics.observe_source(
                source.name, "ok", time.monotonic() - started, stats.found
            )
        except SourceBlocked as exc:
            # A known anti-bot block (e.g. OpenRent from a datacenter IP) is a
            # benign skip, not a failure: record it but keep the run successful.
            blocked.append(f"{source.name}: {exc}")
            log.warning("sync %s blocked: %s", source.name, exc)
            with session_scope() as session:
                session.add(
                    SyncSourceResult(
                        run_id=run_id,
                        source=source.name,
                        ok=True,
                        error=f"blocked: {exc}"[:2000],
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                )
            metrics.observe_source(source.name, "blocked", time.monotonic() - started, 0)
            ok_count += 1
        except SourceError as exc:
            metrics.observe_source(source.name, "error", time.monotonic() - started, 0)
            errors.append(f"{source.name}: {exc}")
            log.warning("sync %s failed: %s", source.name, exc)
            with session_scope() as session:
                session.add(
                    SyncSourceResult(
                        run_id=run_id,
                        source=source.name,
                        ok=False,
                        error=str(exc)[:2000],
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                )
        except Exception as exc:  # pragma: no cover - unexpected
            metrics.observe_source(source.name, "crash", time.monotonic() - started, 0)
            errors.append(f"{source.name}: {exc!r}")
            log.exception("sync %s crashed", source.name)
            # Record the crash so the source is never silently missing/green.
            with session_scope() as session:
                session.add(
                    SyncSourceResult(
                        run_id=run_id,
                        source=source.name,
                        ok=False,
                        error=f"crash: {exc!r}"[:2000],
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                )

    # Collapse the same property listed on multiple sites onto one row.
    with session_scope() as session:
        dupes = dedupe_listings(session)
    if dupes:
        log.info("dedupe: %d duplicate listing(s) linked", dupes)

    status = SyncStatus.SUCCESS
    if errors and ok_count == 0:
        status = SyncStatus.FAILED
    elif errors:
        status = SyncStatus.PARTIAL

    with session_scope() as session:
        run = session.get(SyncRun, run_id)
        run.finished_at = datetime.now(timezone.utc)
        run.status = status
        run.found = total_found
        run.new = total_new
        run.updated = total_updated
        run.errors = "\n".join(errors)

    if notify and total_new and settings.notify_enabled and settings.notify_on_new:
        try:
            from .notify import notify_new_listings

            notify_new_listings(all_new)
        except Exception:  # pragma: no cover
            log.exception("notification failed")

    if (
        notify
        and all_price_drops
        and settings.notify_enabled
        and settings.notify_on_price_drop
    ):
        try:
            from .notify import notify_price_drops

            notify_price_drops(all_price_drops)
        except Exception:  # pragma: no cover
            log.exception("price-drop notification failed")

    metrics.observe_sync(
        status.value,
        time.monotonic() - started_at,
        found=total_found,
        new=total_new,
        updated=total_updated,
    )
    with session_scope() as session:
        return session.get(SyncRun, run_id)


def mark_seen(listing_ids: list[int] | None = None) -> int:
    """Mark NEW listings as SEEN. If ids is None, mark all NEW."""
    with session_scope() as session:
        stmt = select(Listing).where(Listing.status == ListingStatus.NEW)
        if listing_ids:
            stmt = stmt.where(Listing.id.in_(listing_ids))
        rows = session.scalars(stmt).all()
        for row in rows:
            row.status = ListingStatus.SEEN
        return len(rows)
