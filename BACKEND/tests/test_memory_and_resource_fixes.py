"""
Unit tests verifying DISHA backend memory, cache, lock, and scheduler fixes
without altering website behavior.
"""

import os
import sys
import time
import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

import pytest

_backend_dir = Path(__file__).resolve().parent.parent
if str(_backend_dir) not in sys.path:
    sys.path.insert(0, str(_backend_dir))

from app.core.config import settings
from app.routes.emergency_services import get_nearby_services_endpoint
from app.services import emergency_service
from app.services import geo_filter_service
from app.services import events_service
from app.services import ingestion_scheduler
from app.dependencies.rate_limiter import SlidingWindowRateLimiter
from app.sources.sachet import SACHETSource, scrape_sachet_alerts
from app.utils.memory_monitor import get_process_memory_snapshot, track_pipeline_memory


def test_dev_map_disabled_by_default():
    assert settings.ENABLE_DEV_MAP_HTML is False


def test_emergency_endpoint_is_sync_nonblocking():
    assert not inspect.iscoroutinefunction(get_nearby_services_endpoint)


def test_emergency_cache_bounded_and_ttl_evicted():
    original_provider = emergency_service.get_emergency_service_provider()
    original_ttl = emergency_service._CACHE_TTL_SECONDS
    original_maxsize = emergency_service._CACHE_MAXSIZE
    with emergency_service._CACHE_LOCK:
        emergency_service._CACHE.clear()

    class SyntheticProvider(emergency_service.BaseEmergencyServiceProvider):
        def find_nearby_services(self, lat, lng, radius_m=5000, limit_per_category=None):
            # Call Overpass provider cache helpers directly via OverpassEmergencyServiceProvider
            return {"medical": [], "police": [], "fire": []}

    provider = emergency_service.OverpassEmergencyServiceProvider()
    try:
        emergency_service._CACHE_TTL_SECONDS = 1
        emergency_service._CACHE_MAXSIZE = 10

        with patch.object(
            provider,
            "_execute_overpass_query",
            return_value=[
                {
                    "type": "node",
                    "id": 1,
                    "lat": 28.6139,
                    "lon": 77.2090,
                    "tags": {"amenity": "hospital", "name": "Test Hospital"},
                }
            ],
        ):
            for i in range(25):
                provider.find_nearby_services(28.0 + i * 0.01, 77.0 + i * 0.01, radius_m=5000)

            assert len(emergency_service._CACHE) <= 10

            # Wait for TTL expiration and insert one more to trigger active purge
            time.sleep(1.1)
            provider.find_nearby_services(19.0, 72.0, radius_m=5000)
            assert len(emergency_service._CACHE) == 1
    finally:
        emergency_service._CACHE_TTL_SECONDS = original_ttl
        emergency_service._CACHE_MAXSIZE = original_maxsize
        with emergency_service._CACHE_LOCK:
            emergency_service._CACHE.clear()
        emergency_service.set_emergency_service_provider(original_provider)


def test_geocode_cache_bounded():
    with geo_filter_service._GEOCODE_CACHE_LOCK:
        geo_filter_service._GEOCODE_CACHE.clear()
    original_max = geo_filter_service._GEOCODE_CACHE_MAXSIZE
    try:
        geo_filter_service._GEOCODE_CACHE_MAXSIZE = 20
        for i in range(50):
            geo_filter_service.geocode_with_cache(state="India", city=f"nonexistent_city_{i}")
        assert len(geo_filter_service._GEOCODE_CACHE) <= 20
    finally:
        geo_filter_service._GEOCODE_CACHE_MAXSIZE = original_max
        with geo_filter_service._GEOCODE_CACHE_LOCK:
            geo_filter_service._GEOCODE_CACHE.clear()


def test_rate_limiter_bounded_and_cleans_expired():
    limiter = SlidingWindowRateLimiter(max_keys=15)
    for i in range(30):
        req = SimpleNamespace(client=SimpleNamespace(host=f"10.0.0.{i}"), headers={})
        limiter.check_rate_limit(req, "login", max_requests=5, window_seconds=1)
    assert len(limiter._records) <= 15


def test_get_event_by_id_uses_targeted_find_one_not_unified_scan():
    mock_eq_doc = {
        "_id": "abc123",
        "event_id": "ncs_test_1",
        "magnitude": 4.2,
        "latitude": 28.5,
        "longitude": 77.2,
        "location": "Delhi",
        "region": "Delhi",
        "origin_timestamp": 1700000000.0,
        "status": "reviewed",
    }

    mock_coll = MagicMock()
    mock_coll.find_one.return_value = mock_eq_doc

    with patch.object(events_service, "get_unified_events", side_effect=AssertionError("Must not scan all events")):
        with patch.object(events_service, "db", {"earthquakes": mock_coll, "sachet_alerts": MagicMock(find_one=MagicMock(return_value=None)), "disaster_events": MagicMock(find_one=MagicMock(return_value=None)), "incident_reports": MagicMock(find_one=MagicMock(return_value=None))}):
            ev = events_service.get_event_by_id("ncs_test_1")

    assert ev is not None
    assert ev["id"] == "ncs_test_1"
    assert ev["source"] == "NCS_RISEQ"


def test_scheduler_retry_succeeds_after_transient_error():
    mock_lock = MagicMock()
    mock_lock.acquire.return_value = True

    calls = {"n": 0}

    def flaky_gnews():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient network glitch")
        return {
            "status": "success",
            "articles_fetched": 12,
            "new_articles": 3,
            "events_created": 1,
            "events_updated": 0,
            "gemini_verified": 1,
        }

    with patch.object(ingestion_scheduler, "DistributedLock", return_value=mock_lock), \
         patch.object(ingestion_scheduler, "fetch_gnews", side_effect=flaky_gnews), \
         patch.object(ingestion_scheduler, "get_checkpoint", return_value={"last_successful_timestamp": None}), \
         patch.object(ingestion_scheduler, "advance_checkpoint") as mock_adv, \
         patch.object(ingestion_scheduler, "record_failed_run") as mock_fail, \
         patch.object(ingestion_scheduler, "log_pipeline_run") as mock_log, \
         patch.object(ingestion_scheduler.time, "sleep"):
        res = ingestion_scheduler.run_gnews_ingestion(is_scheduled=False, max_retries=2)

    assert res["status"] == "success"
    mock_adv.assert_called_once()
    mock_fail.assert_not_called()
    assert mock_log.call_args.kwargs["status"] == "success"


def test_memory_monitor_snapshot_and_context():
    snap = get_process_memory_snapshot()
    assert snap["rss_mb"] > 0
    assert snap["threads"] >= 1

    with track_pipeline_memory("test_pipe", "exec_1", sample_interval_sec=0.1) as ctx:
        ctx["records_processed"] = 7

    assert ctx["telemetry"]["pipeline_name"] == "test_pipe"
    assert ctx["telemetry"]["records_processed"] == 7
    assert ctx["telemetry"]["rss_peak_mb"] >= ctx["telemetry"]["rss_before_mb"]


def test_sachet_html_feed_fallback_parses_items():
    from datetime import datetime, timezone

    sample_html = b"""<html><head><META http-equiv="Content-Type" content="text/html; charset=UTF-8"></head>
    <body><div class="Snippet"><dl>
      <dd><a href="https://sachet.ndma.gov.in/cap_public_website/FetchXMLFile?identifier=1796969838619024">Dense Fog likely over Haryana</a></dd>
      <dt><br><span class="comments">Fri, 11 Dec 2026 06:50:48 GMT</span></dt>
      <dd><a href="https://sachet.ndma.gov.in/cap_public_website/FetchXMLFile?identifier=1796969834811036">Heavy Rain likely over Assam</a></dd>
      <dt><br><span class="comments">Fri, 11 Dec 2026 06:20:13 GMT</span></dt>
    </dl></div></body></html>"""

    src = SACHETSource()
    try:
        ref_now = datetime(2026, 12, 11, 8, 0, 0, tzinfo=timezone.utc)
        records, total_items, within_30d = src.parse_feed_and_normalize(
            sample_html,
            reference_now=ref_now,
            fetch_underlying_cap=False,
        )
    finally:
        src.close()

    assert total_items == 2
    assert within_30d == 2
    assert len(records) == 2
    assert records[0]["guid"] == "1796969838619024"
    assert records[1]["disaster_type"] == "heavy_rain"


def test_sachet_unparseable_feed_returns_error():
    with patch.object(
        SACHETSource,
        "fetch_rss",
        return_value=("success", b"not xml and not sachet html", None, None, None),
    ):
        res = scrape_sachet_alerts()
    assert res["status"] == "error"
    assert res["events"] == []
