"""Prometheus instrumentation.

A single registry (uvicorn runs one worker here) covering HTTP latency, sync
and per-source timings, notifications, and DB-backed business gauges, plus the
standard Python process/platform collectors. Rendered at ``/metrics``.
"""

from __future__ import annotations

import logging

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    PlatformCollector,
    ProcessCollector,
    generate_latest,
)
from prometheus_client.core import GaugeMetricFamily

from . import __version__

log = logging.getLogger(__name__)

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

REGISTRY = CollectorRegistry(auto_describe=True)
ProcessCollector(registry=REGISTRY)
PlatformCollector(registry=REGISTRY)

BUILD_INFO = Gauge(
    "house_finder_build_info", "Build information.", ["version"], registry=REGISTRY
)
BUILD_INFO.labels(version=__version__).set(1)

# ---- HTTP ---------------------------------------------------------------
HTTP_REQUESTS = Counter(
    "house_finder_http_requests_total",
    "HTTP requests handled.",
    ["method", "endpoint", "status"],
    registry=REGISTRY,
)
HTTP_LATENCY = Histogram(
    "house_finder_http_request_duration_seconds",
    "HTTP request latency.",
    ["method", "endpoint"],
    registry=REGISTRY,
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)

# ---- Sync runs ----------------------------------------------------------
SYNC_RUNS = Counter(
    "house_finder_sync_runs_total", "Completed sync runs.", ["status"], registry=REGISTRY
)
SYNC_DURATION = Histogram(
    "house_finder_sync_duration_seconds",
    "Wall-clock duration of a sync run.",
    ["status"],
    registry=REGISTRY,
    buckets=(5, 15, 30, 60, 120, 300, 600, 1800),
)
SYNC_FOUND = Counter(
    "house_finder_sync_found_total", "Listings returned across syncs.", registry=REGISTRY
)
SYNC_NEW = Counter(
    "house_finder_sync_new_total", "New listings ingested.", registry=REGISTRY
)
SYNC_UPDATED = Counter(
    "house_finder_sync_updated_total", "Updated listings.", registry=REGISTRY
)
SYNC_DELISTED = Counter(
    "house_finder_sync_delisted_total", "Listings marked inactive.", registry=REGISTRY
)

# ---- Sources ------------------------------------------------------------
SOURCE_FETCH = Counter(
    "house_finder_source_fetch_total",
    "Source fetch attempts by result.",
    ["source", "result"],
    registry=REGISTRY,
)
SOURCE_DURATION = Histogram(
    "house_finder_source_fetch_duration_seconds",
    "Source fetch duration.",
    ["source"],
    registry=REGISTRY,
    buckets=(1, 2, 5, 10, 20, 40, 90, 180, 300, 600),
)
SOURCE_LISTINGS = Gauge(
    "house_finder_source_listings_found",
    "Listings returned by a source in its most recent fetch.",
    ["source"],
    registry=REGISTRY,
)

# ---- Notifications ------------------------------------------------------
NOTIFICATIONS = Counter(
    "house_finder_notifications_total",
    "Notifications dispatched.",
    ["kind"],
    registry=REGISTRY,
)


def observe_source(source: str, result: str, duration_s: float, found: int) -> None:
    SOURCE_FETCH.labels(source, result).inc()
    SOURCE_DURATION.labels(source).observe(duration_s)
    SOURCE_LISTINGS.labels(source).set(found)


def prime(sources: list[str] | None = None) -> None:
    """Materialise zero-valued series so the dashboard has data at rest.

    Labelled counters/histograms only appear once a labelled series has
    been touched; without this a freshly restarted process shows "No data"
    on the sync/source panels until the next sync.
    """
    for status in ("success", "partial", "failed"):
        SYNC_RUNS.labels(status)
        SYNC_DURATION.labels(status)
    for kind in ("new", "price_drop"):
        NOTIFICATIONS.labels(kind)
    for source in sources or []:
        SOURCE_DURATION.labels(source)
        SOURCE_LISTINGS.labels(source).set(0)
        for result in ("ok", "blocked", "error", "crash"):
            SOURCE_FETCH.labels(source, result)


def observe_sync(
    status: str, duration_s: float, *, found: int, new: int, updated: int
) -> None:
    SYNC_RUNS.labels(status).inc()
    SYNC_DURATION.labels(status).observe(duration_s)
    if found:
        SYNC_FOUND.inc(found)
    if new:
        SYNC_NEW.inc(new)
    if updated:
        SYNC_UPDATED.inc(updated)


class _DbCollector:
    """Business gauges read straight from SQLite at scrape time.

    Keeping these in a collector (rather than caching them) means the values
    are always current without the sync having to push them.
    """

    def collect(self):
        # Called once at registration (before the tables exist) and again on
        # every scrape; never raise, so a missing or locked database simply
        # yields no gauges for that scrape.
        try:
            yield from self._collect()
        except Exception:  # pragma: no cover - DB not ready
            log.debug("metrics: skipping DB gauges", exc_info=True)

    def _collect(self):
        from sqlalchemy import func, select

        from .db import SessionLocal
        from .models import (
            SOURCE_STATUS_SCORE,
            Listing,
            SyncRun,
            SyncSourceResult,
            TransitRoute,
            TransitStop,
        )

        with SessionLocal() as session:

            def count(*where) -> int:
                stmt = (
                    select(func.count())
                    .select_from(Listing)
                    .where(Listing.duplicate_of_id.is_(None), *where)
                )
                return session.scalar(stmt) or 0

            yield GaugeMetricFamily(
                "house_finder_listings_total",
                "Listings after cross-source dedupe.",
                value=count(),
            )
            yield GaugeMetricFamily(
                "house_finder_listings_active",
                "Active (not delisted) listings.",
                value=count(Listing.is_active.is_(True)),
            )
            yield GaugeMetricFamily(
                "house_finder_listings_let_agreed",
                "Listings flagged let agreed.",
                value=count(Listing.let_agreed.is_(True)),
            )

            dims = GaugeMetricFamily(
                "house_finder_listings",
                "Listings by dimension.",
                labels=["kind", "value"],
            )
            for status, number in session.execute(
                select(Listing.status, func.count())
                .where(Listing.duplicate_of_id.is_(None))
                .group_by(Listing.status)
            ):
                key = status.value if hasattr(status, "value") else str(status)
                dims.add_metric(["status", key], number)
            for source, number in session.execute(
                select(Listing.source, func.count())
                .where(
                    Listing.is_active.is_(True), Listing.duplicate_of_id.is_(None)
                )
                .group_by(Listing.source)
            ):
                dims.add_metric(["source", source], number)
            yield dims

            last = session.scalars(
                select(SyncRun).order_by(SyncRun.started_at.desc()).limit(1)
            ).first()

        if last is not None:
            started = last.started_at.timestamp() if last.started_at else 0
            yield GaugeMetricFamily(
                "house_finder_last_sync_started_seconds",
                "Unix time the most recent sync started.",
                value=started,
            )
            if last.finished_at is not None and last.started_at is not None:
                yield GaugeMetricFamily(
                    "house_finder_last_sync_duration_seconds",
                    "Duration of the most recent sync.",
                    value=(last.finished_at - last.started_at).total_seconds(),
                )
            yield GaugeMetricFamily(
                "house_finder_last_sync_found",
                "Listings found in the most recent sync.",
                value=last.found,
            )
            yield GaugeMetricFamily(
                "house_finder_last_sync_new",
                "New listings in the most recent sync.",
                value=last.new,
            )

            with SessionLocal() as session:
                health = GaugeMetricFamily(
                    "house_finder_source_health",
                    "Source health in the most recent sync: 2=ok, 1=degraded (blocked/login), 0=failed.",
                    labels=["source"],
                )
                login = GaugeMetricFamily(
                    "house_finder_source_login_ok",
                    "1 when the source signed in during the most recent sync.",
                    labels=["source"],
                )
                any_login = False
                for row in session.scalars(
                    select(SyncSourceResult).where(SyncSourceResult.run_id == last.id)
                ):
                    health.add_metric([row.source], SOURCE_STATUS_SCORE.get(row.status, 0))
                    if row.login_ok is not None:
                        login.add_metric([row.source], 1 if row.login_ok else 0)
                        any_login = True
                yield health
                if any_login:
                    yield login
                yield GaugeMetricFamily(
                    "house_finder_transit_routes_total",
                    "Transit routes cached.",
                    value=session.scalar(select(func.count()).select_from(TransitRoute))
                    or 0,
                )
                yield GaugeMetricFamily(
                    "house_finder_transit_stops_total",
                    "Transit stops cached.",
                    value=session.scalar(select(func.count()).select_from(TransitStop))
                    or 0,
                )


REGISTRY.register(_DbCollector())


def render() -> bytes:
    """Render the registry in the Prometheus text exposition format."""
    return generate_latest(REGISTRY)
