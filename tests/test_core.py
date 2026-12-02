"""Tests for normalisation, pipeline dedupe, and the API."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("HF_DATABASE_URL", "sqlite:///./test_house_finder.db")
os.environ.setdefault("HF_SCHEDULER_ENABLED", "false")

from house_finder import normalize  # noqa: E402
from house_finder.db import Base, engine, session_scope  # noqa: E402
from house_finder.models import Listing, ListingStatus  # noqa: E402
from house_finder.pipeline import ingest  # noqa: E402
from house_finder.schemas import RawListing  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


def test_parse_price():
    assert normalize.parse_price("£2,400 pcm") == 2400
    assert normalize.parse_price("2400") == 2400
    assert normalize.parse_price("") is None


def test_parse_beds():
    assert normalize.parse_beds("6 bed house") == 6
    assert normalize.parse_beds("7 bedrooms") == 7
    assert normalize.parse_beds("") is None


def test_postcode_and_area():
    assert normalize.parse_postcode("12 Oldfield Park, Bath BA2 3AB") == "BA2 3AB"
    assert normalize.detect_area("Oldfield Park, Bath") == "Oldfield Park"


def test_pppw():
    # £2400 pcm / 6 people -> ~£92.31 pp/pw
    assert normalize.price_per_person_per_week(2400, 6) == pytest.approx(92.31, abs=0.01)
    assert normalize.price_per_person_per_week(None, 6) is None


def test_parse_date_formats():
    from datetime import date

    assert normalize.parse_date("2026-07-01") == date(2026, 7, 1)
    assert normalize.parse_date("2026-07") == date(2026, 7, 1)
    assert normalize.parse_date("01/07/2026") == date(2026, 7, 1)
    assert normalize.parse_date("1st July 2026") == date(2026, 7, 1)
    assert normalize.parse_date("July 2026") == date(2026, 7, 1)
    assert normalize.parse_date("Now") is None
    assert normalize.parse_date("") is None
    assert normalize.normalise_date("1 July 2026") == "2026-07-01"


def test_available_now_detection():
    assert normalize.is_available_now("Available now")
    assert normalize.is_available_now("ASAP")
    assert not normalize.is_available_now("Available 1 July 2026")


def test_ingest_derives_tenancy_start():
    from datetime import date

    raw = RawListing(
        source="rightmove",
        source_id="TS1",
        url="https://example.com/ts1",
        title="6 bed house",
        price_pcm=2400,
        beds=6,
        available_from="1st July 2026",
    )
    with session_scope() as s:
        ingest(s, [raw])
    with session_scope() as s:
        listing = s.query(Listing).filter_by(source_id="TS1").one()
        assert listing.tenancy_start == date(2026, 7, 1)
        assert listing.available_now is False

    raw_now = raw.model_copy(
        update={"source_id": "TS2", "available_from": "Available now"}
    )
    with session_scope() as s:
        ingest(s, [raw_now])
    with session_scope() as s:
        listing = s.query(Listing).filter_by(source_id="TS2").one()
        assert listing.tenancy_start is None
        assert listing.available_now is True


def test_ingest_new_then_update():
    raw = RawListing(
        source="rightmove",
        source_id="X1",
        url="https://example.com/x1",
        title="6 bed house",
        price_pcm=2400,
        beds=6,
        address="1 Oldfield Park, Bath BA2 3AB",
    )
    with session_scope() as s:
        stats = ingest(s, [raw])
    assert stats.new == 1

    # Same listing again -> not new.
    with session_scope() as s:
        stats2 = ingest(s, [raw])
    assert stats2.new == 0

    # Price change -> tracked.
    raw2 = raw.model_copy(update={"price_pcm": 2300})
    with session_scope() as s:
        stats3 = ingest(s, [raw2])
    assert stats3.price_changes == 1
    with session_scope() as s:
        listing = s.query(Listing).filter_by(source_id="X1").one()
        assert listing.previous_price_pcm == 2400
        assert listing.price_pcm == 2300


def test_ingest_dedupes_within_batch():
    """Some sources return the same listing twice in one page."""
    raw = RawListing(
        source="zoopla",
        source_id="Z9",
        url="https://example.com/z9",
        title="6 bed house",
        price_pcm=2000,
        beds=6,
    )
    with session_scope() as s:
        stats = ingest(s, [raw, raw, raw])
    assert stats.found == 1
    assert stats.new == 1


def test_api_health_and_listings():
    from fastapi.testclient import TestClient

    from house_finder.app import app

    with TestClient(app) as client:
        assert client.get("/api/health").json()["status"] == "ok"
        assert client.get("/api/sources").status_code == 200
        assert client.get("/api/listings").status_code == 200
        assert client.get("/").status_code == 200


def test_empty_query_params_are_tolerated():
    """The HTMX filter form submits empty strings for optional numeric fields."""
    from fastapi.testclient import TestClient

    from house_finder.app import app

    with TestClient(app) as client:
        resp = client.get(
            "/partials/listings",
            params={
                "q": "",
                "min_beds": "6",
                "max_beds": "",
                "min_price": "",
                "max_price": "",
                "area": "",
                "source": "",
                "status": "",
                "furnished": "",
                "bills": "",
                "sort": "price_asc",
                "active_only": "true",
            },
        )
        assert resp.status_code == 200
        assert "listing(s)" in resp.text or "No listings" in resp.text


def test_tenancy_start_filter():
    """The tenancy start window filters listings by parsed move-in date."""
    from fastapi.testclient import TestClient

    from house_finder.app import app

    raws = [
        RawListing(
            source="rightmove",
            source_id="T-JUL",
            url="https://example.com/jul",
            title="6 bed house",
            price_pcm=2400,
            beds=6,
            available_from="2026-07-01",
        ),
        RawListing(
            source="rightmove",
            source_id="T-SEP",
            url="https://example.com/sep",
            title="6 bed house",
            price_pcm=2400,
            beds=6,
            available_from="2026-09-01",
        ),
        RawListing(
            source="rightmove",
            source_id="T-NOW",
            url="https://example.com/now",
            title="6 bed house",
            price_pcm=2400,
            beds=6,
            available_from="Available now",
        ),
    ]
    with session_scope() as s:
        ingest(s, raws)

    with TestClient(app) as client:
        # Window covering only July.
        resp = client.get(
            "/api/listings",
            params={"tenancy_start_from": "2026-06-01", "tenancy_start_to": "2026-08-01"},
        )
        ids = {x["source_id"] for x in resp.json()}
        assert ids == {"T-JUL"}

        # Open-ended from September.
        resp = client.get("/api/listings", params={"tenancy_start_from": "2026-09-01"})
        assert {x["source_id"] for x in resp.json()} == {"T-SEP"}

        # Available now only.
        resp = client.get("/api/listings", params={"available_now": "yes"})
        assert {x["source_id"] for x in resp.json()} == {"T-NOW"}

        # No filter -> all three.
        resp = client.get("/api/listings")
        assert {x["source_id"] for x in resp.json()} >= {"T-JUL", "T-SEP", "T-NOW"}


def test_tenancy_sort_and_partial():
    from fastapi.testclient import TestClient

    from house_finder.app import app

    with TestClient(app) as client:
        resp = client.get("/partials/listings", params={"sort": "tenancy_asc"})
        assert resp.status_code == 200
        resp = client.get(
            "/partials/listings",
            params={"tenancy_start_from": "2026-07-01", "tenancy_start_to": ""},
        )
        assert resp.status_code == 200


def test_status_update_returns_card_for_htmx():
    raw = RawListing(
        source="rightmove",
        source_id="HX1",
        url="https://example.com/hx1",
        title="6 bed house",
        price_pcm=2100,
        beds=6,
    )
    with session_scope() as s:
        ingest(s, [raw])
        listing_id = s.query(Listing).filter_by(source_id="HX1").one().id

    from fastapi.testclient import TestClient

    from house_finder.app import app

    with TestClient(app) as client:
        resp = client.post(
            f"/listings/{listing_id}/status",
            data={"status": "shortlisted"},
            headers={"HX-Request": "true"},
        )
        assert resp.status_code == 200
        assert f'id="listing-{listing_id}"' in resp.text
        assert "shortlisted" in resp.text

    with session_scope() as s:
        assert s.get(Listing, listing_id).status == ListingStatus.SHORTLISTED


def test_detect_let_agreed():
    assert normalize.detect_let_agreed("LET AGREED * SIX BED STUDENT PROPERTY FOR 27/28")
    assert normalize.detect_let_agreed("Under offer")
    assert normalize.detect_let_agreed("Let agreed stc")
    assert normalize.detect_let_agreed("No longer available")
    assert normalize.detect_let_agreed("Now let")
    assert normalize.detect_let_agreed("Applications pending")
    # Ordinary marketing language must not match.
    assert not normalize.detect_let_agreed("6 bed house to let")
    assert not normalize.detect_let_agreed("Available to let from July")
    assert not normalize.detect_let_agreed("Available now")
    assert not normalize.detect_let_agreed("")


def test_ingest_flags_let_agreed_from_text():
    from sqlalchemy import select

    raws = [
        RawListing(
            source="rightmove",
            source_id="LA1",
            url="https://example.com/la1",
            title="6 bed house",
            price_pcm=4200,
            beds=6,
            description="LET AGREED * SIX BED STUDENT PROPERTY FOR 27/28",
        )
    ]
    with session_scope() as s:
        ingest(s, raws)
    with session_scope() as s:
        row = s.scalar(select(Listing).where(Listing.source_id == "LA1"))
        assert row is not None
        assert row.let_agreed is True


def test_hide_let_agreed_filter_defaults_on():
    from fastapi.testclient import TestClient

    from house_finder.app import app

    raws = [
        RawListing(
            source="rightmove",
            source_id="LA-Y",
            url="https://example.com/y",
            title="6 bed house",
            price_pcm=4200,
            beds=6,
            description="A lovely six bed student house for 2027/28.",
        ),
        RawListing(
            source="rightmove",
            source_id="LA-N",
            url="https://example.com/n",
            title="6 bed house",
            price_pcm=4200,
            beds=6,
            description="LET AGREED * SIX BED STUDENT PROPERTY FOR 27/28",
        ),
    ]
    with session_scope() as s:
        ingest(s, raws)

    with TestClient(app) as client:
        default_ids = {x["source_id"] for x in client.get("/api/listings").json()}
        assert "LA-Y" in default_ids
        assert "LA-N" not in default_ids

        shown = client.get("/api/listings", params={"hide_let_agreed": "false"}).json()
        assert {"LA-Y", "LA-N"} <= {x["source_id"] for x in shown}


def test_result_cap_helpers():
    from house_finder.schemas import SearchQuery
    from house_finder.sources.rightmove import RightmoveSource

    src = RightmoveSource()
    items = [1, 2, 3]
    assert src._result_cap(SearchQuery(max_results=0)) == 0
    assert src._apply_cap(items, SearchQuery(max_results=0)) == [1, 2, 3]
    assert src._apply_cap(items, SearchQuery(max_results=2)) == [1, 2]
    assert src._at_cap(2, SearchQuery(max_results=2)) is True
    assert src._at_cap(3, SearchQuery(max_results=0)) is False


def test_send_retries_on_rate_limit(monkeypatch):
    from types import SimpleNamespace

    import house_finder.sources.base as base_mod
    from house_finder.sources.base import BaseSource

    class _Resp:
        def __init__(self, code, headers=None):
            self.status_code = code
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise base_mod.httpx.HTTPStatusError(
                    "boom", request=base_mod.httpx.Request("GET", "https://x"),
                    response=base_mod.httpx.Response(self.status_code),
                )

    calls = {"n": 0}

    def request():
        calls["n"] += 1
        return _Resp(429, {"Retry-After": "0"}) if calls["n"] == 1 else _Resp(200)

    class Src(BaseSource):
        def fetch(self, query):  # pragma: no cover - not used
            return []

    src = Src()
    src.settings = SimpleNamespace(
        max_retries=2, retry_backoff_seconds=0.0,
        request_delay_seconds=0.0, request_jitter_seconds=0.0,
    )
    monkeypatch.setattr(src, "_robots_allows", lambda url: True)
    monkeypatch.setattr(src, "_throttle", lambda: None)
    monkeypatch.setattr(base_mod.time, "sleep", lambda s: None)

    resp = src._send("https://example.com/x", request)
    assert resp.status_code == 200
    assert calls["n"] == 2


def test_rightmove_fetches_everything_when_uncapped(monkeypatch):
    from types import SimpleNamespace

    from house_finder.schemas import RawListing, SearchQuery
    from house_finder.sources.rightmove import RightmoveSource

    src = RightmoveSource()
    src.settings = SimpleNamespace(max_pages_per_source=10, use_playwright_fallback=False)
    state = {"n": 0}

    def fake_parse(html):
        state["n"] += 1
        size = 10 if state["n"] >= 5 else 24  # 4 full pages then a short final page
        return [
            RawListing(
                source="rightmove", source_id=f"{state['n']}-{i}",
                url="https://example.com/", title="6 bed house",
                price_pcm=3000, beds=6,
            )
            for i in range(size)
        ]

    monkeypatch.setattr(src, "resolve_location", lambda location: "REGION^116")
    monkeypatch.setattr(src, "get_text", lambda url, params=None: "html")
    monkeypatch.setattr(src, "_parse_next_data", fake_parse)
    monkeypatch.setattr(src, "_parse_json_ld", lambda html: [])

    out = src.fetch(SearchQuery(min_beds=6, max_results=0))
    assert state["n"] == 5
    assert len(out) == 24 * 4 + 10  # 106, well past the old 60 cap


def test_zoopla_and_spareroom_paginate_urls():
    from house_finder.schemas import SearchQuery
    from house_finder.sources.spareroom import SpareRoomSource
    from house_finder.sources.zoopla import ZooplaSource

    q = SearchQuery(min_beds=6)
    z = ZooplaSource()
    assert "pn=2" in z.search_url(q, page=2)
    assert "pn=" not in z.search_url(q)
    sp = SpareRoomSource()
    assert sp.search_url(q, page=3).endswith("?page=3")
    assert "page=" not in sp.search_url(q)


def test_rightmove_marks_fetch_complete_at_natural_end(monkeypatch):
    from types import SimpleNamespace

    from house_finder.schemas import RawListing, SearchQuery
    from house_finder.sources.rightmove import RightmoveSource

    src = RightmoveSource()
    src.settings = SimpleNamespace(max_pages_per_source=10, use_playwright_fallback=False)
    state = {"n": 0}

    def fake_parse(html):
        state["n"] += 1
        size = 5 if state["n"] >= 2 else 24  # short second page == natural end
        return [
            RawListing(source="rightmove", source_id=f"{state['n']}-{i}",
                       url="https://example.com/", title="6 bed house",
                       price_pcm=3000, beds=6)
            for i in range(size)
        ]

    monkeypatch.setattr(src, "resolve_location", lambda location: "REGION^116")
    monkeypatch.setattr(src, "get_text", lambda url, params=None: "html")
    monkeypatch.setattr(src, "_parse_next_data", fake_parse)
    monkeypatch.setattr(src, "_parse_json_ld", lambda html: [])

    src.fetch(SearchQuery(min_beds=6, max_results=0))
    assert src.fetch_complete is True


def test_deactivate_missing_scopes_to_query():
    from sqlalchemy import select

    from house_finder.pipeline import deactivate_missing
    from house_finder.schemas import RawListing, SearchQuery

    with session_scope() as s:
        ingest(s, [
            RawListing(source="rightmove", source_id="S6", url="u", title="6 bed", beds=6, price_pcm=3000),
            RawListing(source="rightmove", source_id="S4", url="u", title="4 bed", beds=4, price_pcm=2000),
            RawListing(source="rightmove", source_id="S7", url="u", title="7 bed", beds=7, price_pcm=4000),
        ])

    with session_scope() as s:
        dropped = deactivate_missing(s, "rightmove", {"S6"}, SearchQuery(min_beds=6, max_results=0))
        assert dropped == 1  # S7 only; S4 is out of the 6+ bed scope

    with session_scope() as s:
        rows = {r.source_id: r.is_active for r in s.scalars(select(Listing))}
    assert rows == {"S6": True, "S4": True, "S7": False}


def test_deactivate_missing_guard_skips_mass_drop():
    from sqlalchemy import select

    from house_finder.pipeline import deactivate_missing
    from house_finder.schemas import RawListing, SearchQuery

    with session_scope() as s:
        ingest(s, [
            RawListing(source="rightmove", source_id=f"G{i}", url="u",
                       title="6 bed", beds=6, price_pcm=3000)
            for i in range(20)
        ])
    with session_scope() as s:
        assert deactivate_missing(s, "rightmove", set(), SearchQuery(min_beds=6)) == 0
    with session_scope() as s:
        assert all(r.is_active for r in s.scalars(select(Listing)))


def test_ingest_reactivates_delisted_listing():
    from sqlalchemy import select

    from house_finder.pipeline import deactivate_missing
    from house_finder.schemas import RawListing, SearchQuery

    raw = RawListing(source="rightmove", source_id="R1", url="u", title="6 bed", beds=6, price_pcm=3000)
    with session_scope() as s:
        ingest(s, [raw])
    with session_scope() as s:
        deactivate_missing(s, "rightmove", set(), SearchQuery(min_beds=6))
    with session_scope() as s:
        assert s.scalar(select(Listing).where(Listing.source_id == "R1")).is_active is False
    with session_scope() as s:
        ingest(s, [raw])  # source returns it again
    with session_scope() as s:
        assert s.scalar(select(Listing).where(Listing.source_id == "R1")).is_active is True


def test_run_sync_delists_missing_when_source_complete(monkeypatch):
    from sqlalchemy import select

    import house_finder.sync as sync_mod
    from house_finder.schemas import RawListing, SearchQuery
    from house_finder.sources import BaseSource

    with session_scope() as s:
        ingest(s, [
            RawListing(source="fake", source_id="A", url="u", title="6 bed house", beds=6, price_pcm=3000),
            RawListing(source="fake", source_id="B", url="u", title="6 bed house", beds=6, price_pcm=3000),
        ])

    class Fake(BaseSource):
        name = "fake"

        def fetch(self, query):
            self.fetch_complete = True
            return [
                RawListing(source="fake", source_id="A", url="u",
                           title="6 bed house", beds=6, price_pcm=3000)
            ]

    monkeypatch.setattr(sync_mod, "get_sources", lambda names=None: [Fake()])
    sync_mod.run_sync(SearchQuery(min_beds=6, max_results=0), source_names=["fake"], notify=False)

    with session_scope() as s:
        rows = {r.source_id: r.is_active for r in s.scalars(select(Listing).where(Listing.source == "fake"))}
    assert rows["A"] is True
    assert rows["B"] is False


def test_run_sync_skips_delisting_for_unreliable_source(monkeypatch):
    from sqlalchemy import select

    import house_finder.sync as sync_mod
    from house_finder.schemas import RawListing, SearchQuery
    from house_finder.sources import BaseSource

    with session_scope() as s:
        ingest(s, [
            RawListing(source="fake", source_id="A", url="u", title="6 bed house", beds=6, price_pcm=3000),
            RawListing(source="fake", source_id="B", url="u", title="6 bed house", beds=6, price_pcm=3000),
        ])

    class Fake(BaseSource):
        name = "fake"
        delist_reliable = False

        def fetch(self, query):
            self.fetch_complete = True
            return [
                RawListing(source="fake", source_id="A", url="u",
                           title="6 bed house", beds=6, price_pcm=3000)
            ]

    monkeypatch.setattr(sync_mod, "get_sources", lambda names=None: [Fake()])
    sync_mod.run_sync(SearchQuery(min_beds=6, max_results=0), source_names=["fake"], notify=False)

    with session_scope() as s:
        rows = {r.source_id: r.is_active for r in s.scalars(select(Listing).where(Listing.source == "fake"))}
    assert rows["A"] is True
    assert rows["B"] is True  # unreliable source must never delist


def test_zoopla_total_results_parsing():
    from house_finder.sources.zoopla import ZooplaSource

    assert ZooplaSource._total_results(
        '<p data-testid="total-results">35 results</p>'
    ) == 35
    assert ZooplaSource._total_results('{"pagination":{"totalResults":1234}}') == 1234
    assert ZooplaSource._total_results("<html></html>") is None


def test_sqlite_wal_and_missing_index_recreated():
    from sqlalchemy import text

    from house_finder.db import engine, init_db

    # Simulate an upgraded database that predates the let_agreed index.
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_listings_let_agreed"))
    init_db()
    with engine.connect() as conn:
        mode = conn.execute(text("PRAGMA journal_mode")).scalar()
        fk = conn.execute(text("PRAGMA foreign_keys")).scalar()
        indexes = {row[1] for row in conn.execute(text("PRAGMA index_list(listings)"))}
    assert str(mode).lower() == "wal"
    assert fk == 1
    assert "ix_listings_let_agreed" in indexes


def test_run_sync_is_single_flight():
    import house_finder.sync as sync_mod
    from house_finder.schemas import SearchQuery

    assert sync_mod._sync_lock.acquire(blocking=False)
    try:
        with pytest.raises(sync_mod.SyncInProgress):
            sync_mod.run_sync(SearchQuery(min_beds=6), wait=False)
    finally:
        sync_mod._sync_lock.release()


def test_sync_ui_is_non_blocking(monkeypatch):
    from fastapi.testclient import TestClient

    import house_finder.app as app_mod

    started = {}
    monkeypatch.setattr(app_mod, "_start_background_sync", lambda q, n: started.update(ok=True))
    with TestClient(app_mod.app) as client:
        resp = client.post("/sync", headers={"HX-Request": "true"}, data={"min_beds": "6"})
        assert resp.status_code == 200
        assert "Syncing" in resp.text
        assert started.get("ok") is True
        assert client.get("/partials/sync-status", params={"min_beds": "6"}).status_code == 200


def test_backup_database_creates_and_prunes(tmp_path):
    import sqlite3

    from house_finder.backup import backup_database

    db = tmp_path / "house.db"
    con = sqlite3.connect(db)
    con.execute("create table t(a)")
    con.execute("insert into t values (1)")
    con.commit()
    con.close()

    dest = tmp_path / "backups"
    dest.mkdir()
    for i in range(3):
        (dest / f"house-2026010{i}-000000.db").write_text("x")

    out = backup_database(str(db), dest, keep=2)
    assert out.exists()
    assert len(list(dest.glob("house-*.db"))) == 2


def test_metrics_and_source_health_endpoints():
    from fastapi.testclient import TestClient

    from house_finder.app import app

    with TestClient(app) as client:
        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        assert "house_finder_listings_total" in metrics.text
        health = client.get("/api/source-health")
        assert health.status_code == 200
        assert "sources" in health.json()


def test_ingest_records_price_drop():
    from house_finder.schemas import RawListing

    raw = RawListing(
        source="rightmove", source_id="PD", url="u", title="6 bed", beds=6, price_pcm=4000
    )
    with session_scope() as s:
        ingest(s, [raw])
    lower = raw.model_copy(update={"price_pcm": 3500})
    with session_scope() as s:
        stats = ingest(s, [lower])
    assert stats.price_changes == 1
    assert len(stats.price_drops) == 1
    assert stats.price_drops[0].previous_price_pcm == 4000
    assert stats.price_drops[0].price_pcm == 3500


def test_rightmove_structured_let_agreed():
    from house_finder.sources.rightmove import RightmoveSource

    listing = RightmoveSource()._from_property(
        {
            "id": "1",
            "price": {"amount": 1000, "frequency": "monthly"},
            "propertySubType": "House",
            "displayAddress": "1 Test Road, Bath BA2 3AB",
            "bedrooms": 6,
            "productLabel": "LET AGREED",
        }
    )
    assert listing is not None
    assert listing.let_agreed is True


def test_metrics_are_rich():
    from fastapi.testclient import TestClient

    from house_finder.app import app

    with TestClient(app) as client:
        client.get("/api/health")
        text = client.get("/metrics").text
    assert "house_finder_build_info" in text
    assert "house_finder_listings_total" in text
    assert "house_finder_http_requests_total" in text
    assert 'endpoint="/api/health"' in text
    assert "house_finder_sync_runs_total" in text
    assert "house_finder_source_fetch_total" in text
    # Standard process/platform collectors.
    assert "process_cpu_seconds_total" in text
    assert "python_info" in text


def test_metrics_prime_materialises_series():
    from house_finder import metrics

    metrics.prime(["rightmove"])
    text = metrics.render().decode()
    assert 'house_finder_sync_runs_total{status="success"}' in text
    assert 'source="rightmove"' in text


def test_source_status_derivation():
    from house_finder.models import SyncSourceResult

    assert SyncSourceResult(ok=True, error="").status == "ok"
    assert SyncSourceResult(ok=True, error="blocked: cloudflare").status == "blocked"
    assert SyncSourceResult(ok=False, error="boom").status == "error"
    assert SyncSourceResult(ok=False, error="crash: ValueError()").status == "crash"
    assert SyncSourceResult(ok=True, error="", login_ok=False).status == "login"


def test_run_sync_records_crash_result(monkeypatch):
    from sqlalchemy import select

    import house_finder.sync as sync_mod
    from house_finder.models import SyncSourceResult
    from house_finder.schemas import SearchQuery
    from house_finder.sources import BaseSource

    class Boom(BaseSource):
        name = "boom"

        def fetch(self, query):
            raise ValueError("nope")

    monkeypatch.setattr(sync_mod, "get_sources", lambda names=None: [Boom()])
    run = sync_mod.run_sync(SearchQuery(min_beds=6, max_results=0), source_names=["boom"], notify=False)

    with session_scope() as s:
        rows = list(s.scalars(select(SyncSourceResult).where(SyncSourceResult.run_id == run.id)))
    assert len(rows) == 1
    assert rows[0].ok is False
    assert rows[0].status == "crash"


def test_metrics_source_health_and_login():
    from house_finder import metrics
    from house_finder.models import SyncRun, SyncSourceResult, SyncStatus

    with session_scope() as s:
        run = SyncRun(status=SyncStatus.SUCCESS, sources="studentpad")
        s.add(run)
        s.flush()
        s.add(
            SyncSourceResult(run_id=run.id, source="studentpad", ok=True, error="", login_ok=False)
        )
        s.add(SyncSourceResult(run_id=run.id, source="rightmove", ok=True, error=""))

    text = metrics.render().decode()
    assert 'house_finder_source_health{source="studentpad"} 1' in text
    assert 'house_finder_source_health{source="rightmove"} 2' in text
    assert 'house_finder_source_login_ok{source="studentpad"} 0' in text


def test_openrent_block_detection_ignores_turnstile():
    from house_finder.sources.openrent import _looks_blocked

    # A real results page that also carries the Turnstile login widget.
    results = (
        '<a class="pli search-property-card" data-listing-id="1"></a>'
        '<div class="js-captcha" data-turnstile-action="account_logon"></div>'
    )
    assert _looks_blocked(results) is False
    # A genuine interstitial (no cards).
    assert _looks_blocked("<title>Just a moment...</title>checking your browser") is True
    assert _looks_blocked('<div class="awswaf"></div>') is True


def test_afs_source_is_registered():
    from house_finder.sources import available_sources

    assert "afs" in available_sources()


def test_afs_parses_property():
    from house_finder.sources.afs import AccommodationForStudentsSource

    listing = AccommodationForStudentsSource()._from_property(
        {
            "id": "61415",
            "propertyType": "house",
            "occupancy": {"total": 6, "available": 6},
            "coordinates": {"lat": 51.38, "lon": -2.36},
            "address": {
                "address1": "1",
                "address2": "Windsor place",
                "city": "Bath",
                "area": "City Centre",
                "postcode": "BA13DF",
            },
            "terms": {
                "rentPpw": {"value": 190},
                "bills": ["water", "gas"],
                "billsIncluded": "all",
            },
            "numberOfBathrooms": 2,
            "isSoldOut": False,
            "accommodationProvider": {"name": "Joint Living"},
            "url": "/property/61415-6-bed-house-city-centre-bath",
            "images": [{"url": "https://img.example/x.jpg"}],
            "contracts": [{"startDate": "2027-07-01T00:00:00", "numberOfWeeks": 52}],
        }
    )
    assert listing.source == "afs"
    assert listing.source_id == "61415"
    assert listing.beds == 6
    assert listing.price_pcm == round(190 * 6 * 52 / 12)
    assert listing.postcode == "BA1 3DF"
    assert listing.area == "City Centre"
    assert listing.bills_included is True
    assert listing.url == (
        "https://www.accommodationforstudents.com/property/"
        "61415-6-bed-house-city-centre-bath"
    )
    assert listing.available_from == "2027-07-01"
    assert listing.latitude == 51.38
    assert "Windsor place" in listing.title


def test_afs_flags_sold_out():
    from house_finder.sources.afs import AccommodationForStudentsSource

    listing = AccommodationForStudentsSource()._from_property(
        {
            "id": "1",
            "propertyType": "flat",
            "occupancy": {"total": 1, "available": 0},
            "address": {"postcode": "BA11AA"},
            "terms": {"rentPpw": {"value": 100}},
        }
    )
    assert listing is not None
    assert listing.let_agreed is True


def test_afs_extract_payload_handles_embedded_json():
    from house_finder.sources.afs import _extract_payload

    assert _extract_payload('{"criteria": {}, "properties": [], "numberOfResults": 0}')
    assert _extract_payload('junk <script>{"criteria": {}, "numberOfResults": 5}</script>')
    assert _extract_payload("<html>no json here</html>") is None
