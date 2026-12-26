"""Offline unit tests for Skyscanner Phase-2 fetcher, GeoId caching, and CLI Stage-3 checks."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest

from flight_engine import cli
from flight_engine.config import ProfileConfig
from flight_engine.fetchers import (
    SkyscannerQuoteFetcher,
    build_skyscanner_tasks,
    build_skyscanner_top_deal_tasks,
    build_skyscanner_url,
)
from flight_engine.fetchers.skyscanner import (
    _parse_dt,
    _skyscanner_currency_matches,
    extract_autosuggest_geo_id,
)
from flight_engine.models import FlightLeg, Quote, RouteHint, SearchTask, TaskAudit, TripDeal


def _profile(**overrides: object) -> ProfileConfig:
    base: dict[str, object] = {
        "name": "test-skyscanner",
        "origin": "TLV",
        "regions": ["EU"],
        "include_countries": ["CY"],
        "exclude_countries": ["IL"],
        "save_history": False,
        "patterns": [
            {
                "name": "thu-sat",
                "outbound_day": "thu",
                "outbound_after": "18:00",
                "outbound_before": "23:59",
                "return_day": "sat",
                "return_depart_after": "18:00",
                "return_arrive_before_next_day": "04:00",
            }
        ],
    }
    base.update(overrides)
    return ProfileConfig.model_validate(base)


def test_build_skyscanner_url_task_expansion_and_helpers():
    url = build_skyscanner_url(
        "TLV",
        "ATH",
        date(2027, 1, 28),
        return_date=date(2027, 1, 30),
        adults=2,
        cabin="premium-economy",
        max_stops=0,
        currency="USD",
    )
    assert url.startswith("https://www.skyscanner.com/transport/flights/tlv/ath/270128/270130/?")
    assert "adultsv2=2" in url
    assert "cabinclass=premiumeconomy" in url
    assert "preferdirects=true" in url
    assert "rtn=1" in url

    # Exact-match-only autocomplete must reject non-matching fuzzy row 0.
    assert extract_autosuggest_geo_id([{"PlaceId": "RMA", "GeoId": "111"}], "RMQ") is None
    assert (
        extract_autosuggest_geo_id([{"PlaceId": "BUD", "GeoId": "95673399"}], "BUD") == "95673399"
    )

    # Strict currency matching rejects foreign codes & foreign dollar prefixes.
    assert _skyscanner_currency_matches("$55", "USD") is True
    assert _skyscanner_currency_matches("USD 55", "USD") is True
    assert _skyscanner_currency_matches("PLN 200", "USD") is False
    assert _skyscanner_currency_matches("CA$120", "USD") is False
    assert _skyscanner_currency_matches("NT$3500", "USD") is False
    assert _skyscanner_currency_matches("€50", "USD") is False

    # UTC Z-suffixed timestamp converts to local airport time (TLV winter = UTC+2).
    assert _parse_dt("2027-01-28T18:00:00Z", "TLV") == datetime(2027, 1, 28, 20, 0)
    assert _parse_dt("2027-01-28T20:00:00", "TLV") == datetime(2027, 1, 28, 20, 0)

    prof = _profile()
    metro_task = SearchTask(
        task_id="out:VIE:2027-01-28:18-23",
        direction="outbound",
        origins=("TLV",),
        destinations=("VIE", "BTS"),
        departure_date=date(2027, 1, 28),
        earliest_dep_hour=18,
        latest_dep_hour=23,
        metro_code="VIE",
    )
    expanded = build_skyscanner_tasks(prof, [metro_task])
    assert [(t.origins, t.destinations) for t in expanded] == [
        (("TLV",), ("VIE",)),
        (("TLV",), ("BTS",)),
    ]


async def test_skyscanner_serpapi_overnight_return_currency_quota_and_geo_cache(tmp_path):
    prof = _profile()
    cache_file = tmp_path / "skyscanner_geo_ids.json"
    auto_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal auto_calls
        engine = request.url.params.get("engine", "")
        if engine == "skyscanner_autocomplete":
            auto_calls += 1
            q = request.url.params.get("q")
            if q == "RMQ":
                return httpx.Response(
                    200, json={"suggestions": [{"id": "999", "iata_code": "RMA", "name": "Roma"}]}
                )
            return httpx.Response(
                200,
                json={"suggestions": [{"id": "95673399", "iata_code": "BUD", "name": "Budapest"}]},
            )

        assert engine == "skyscanner_flights"
        return httpx.Response(
            200,
            json={
                "search_parameters": {"currency": "USD"},
                "itineraries": [
                    # Overnight return: departs Sat 21:00, lands Sun 00:35 (must NOT be dropped!)
                    {
                        "price": 190.0,
                        "formatted_price": "$190",
                        "legs": [
                            {
                                "departure_airport": {"id": "TLV", "time": "2027-01-28T20:50:00"},
                                "arrival_airport": {"id": "BUD", "time": "2027-01-28T23:25:00"},
                                "duration": 215,
                                "stops": 0,
                                "airlines": [{"name": "Wizz Air", "code": "W6"}],
                                "flights": [{"airline": "Wizz Air", "flight_number": "2330"}],
                            },
                            {
                                "departure_airport": {"id": "BUD", "time": "2027-01-30T21:00:00"},
                                "arrival_airport": {"id": "TLV", "time": "2027-01-31T00:35:00"},
                                "duration": 155,
                                "stops": 0,
                                "airlines": [{"name": "El Al", "code": "LY"}],
                                "flights": [{"airline": "El Al", "flight_number": "2360"}],
                            },
                        ],
                        "booking_options": [
                            {"agent": "OTA High", "price": 199, "link": "https://ota.example/high"},
                            {"agent": "Sky Low", "price": 175.5, "link": "https://ota.example/low"},
                        ],
                    },
                    # Foreign PLN price must be rejected
                    {
                        "price": 200,
                        "formatted_price": "PLN 200",
                        "legs": [
                            {
                                "departure_airport": {"id": "TLV", "time": "2027-01-28T21:00:00"},
                                "arrival_airport": {"id": "BUD", "time": "2027-01-28T23:30:00"},
                                "stops": 0,
                                "airlines": [{"name": "Wizz Air", "code": "W6"}],
                                "flights": [{"airline": "Wizz Air", "flight_number": "2332"}],
                            },
                            {
                                "departure_airport": {"id": "BUD", "time": "2027-01-30T21:00:00"},
                                "arrival_airport": {"id": "TLV", "time": "2027-01-31T00:35:00"},
                                "stops": 0,
                                "airlines": [{"name": "El Al", "code": "LY"}],
                                "flights": [{"airline": "El Al", "flight_number": "2360"}],
                            },
                        ],
                    },
                ],
            },
        )

    rt_task = SearchTask(
        task_id="skyscanner:verify:rt:BUD:2027-01-28_2027-01-30",
        direction="round_trip",
        origins=("TLV",),
        destinations=("BUD",),
        departure_date=date(2027, 1, 28),
        return_date=date(2027, 1, 30),
        metro_code="BUD",
        outbound_window_start=datetime(2027, 1, 28, 0, 0),
        outbound_window_end=datetime(2027, 1, 28, 23, 59, 59),
        return_window_start=datetime(2027, 1, 30, 0, 0),
        return_window_end=datetime(2027, 1, 30, 23, 59, 59),
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        f1 = SkyscannerQuoteFetcher(
            prof, serpapi_key="free-key", client=client, geo_cache_path=cache_file
        )
        # Concurrent calls for uncached BUD deduplicate to 1 autocomplete call.
        (q1, a1), (q2, a2) = await asyncio.gather(f1.fetch(rt_task), f1.fetch(rt_task))
        assert auto_calls == 1
        assert a1.status == "ok" and a2.status == "ok"
        assert len(q1) == 1
        assert q1[0].price == 175.5  # aligned with cheapest booking_option link
        assert q1[0].booking_url == "https://ota.example/low"
        assert q1[0].return_legs[0].arrival_local == datetime(2027, 1, 31, 0, 35)

        # Unmatched airport must raise instead of falling back to fuzzy row 0.
        with pytest.raises(RuntimeError, match="no exact match"):
            await f1._resolve_geo_id("RMQ")

        # Second fetcher instance loads persisted skyscanner_geo_ids.json -> 0 autocomplete calls.
        f2 = SkyscannerQuoteFetcher(
            prof, serpapi_key="free-key", client=client, geo_cache_path=cache_file
        )
        _, a3 = await f2.fetch(rt_task)
        assert a3.status == "ok"
        assert auto_calls == 2  # only BUD once + RMQ once

    # Missing key returns status="error" (never "blocked") immediately.
    f_nokey = SkyscannerQuoteFetcher(prof, serpapi_key="")
    assert f_nokey.configured is False
    _, nokey_audit = await f_nokey.fetch(rt_task)
    assert nokey_audit.status == "error"

    # Monthly quota exhaustion sets status="error" and short-circuits subsequent calls.
    quota_hits = 0

    def quota_handler(request: httpx.Request) -> httpx.Response:
        nonlocal quota_hits
        quota_hits += 1
        if "2027-01-29" in str(request.url):
            return httpx.Response(
                200, json={"error": "Skyscanner hasn't returned any results for this query."}
            )
        return httpx.Response(200, json={"error": "Your account has run out of searches."})

    t_empty = SearchTask(
        "s1", "outbound", ("TLV",), ("ATH",), date(2027, 1, 29), metro_code="ATH"
    )
    t_q1 = SearchTask("s2", "outbound", ("TLV",), ("ATH",), date(2027, 1, 30), metro_code="ATH")
    t_q2 = SearchTask("s3", "outbound", ("TLV",), ("ATH",), date(2027, 1, 31), metro_code="ATH")
    async with httpx.AsyncClient(transport=httpx.MockTransport(quota_handler)) as client:
        fq = SkyscannerQuoteFetcher(prof, serpapi_key="free-key", client=client)
        assert (await fq.fetch(t_empty))[1].status == "empty"
        assert (await fq.fetch(t_q1))[1].status == "error"
        assert (await fq.fetch(t_q2))[1].status == "error"
        assert quota_hits == 2  # t_q2 short-circuited without HTTP call


async def test_cli_stage3_overnight_upgrade_and_coverage_isolation(monkeypatch, tmp_path):
    prof = _profile(report_dir=str(tmp_path / "reports"), data_dir=str(tmp_path / "data"))

    class FixedDate(date):
        @classmethod
        def today(cls) -> FixedDate:
            return cls(2027, 1, 25)

    out_leg = FlightLeg(
        carrier="A3",
        carrier_name="Aegean",
        flight_number="927",
        origin="TLV",
        destination="ATH",
        departure_local=datetime(2027, 1, 28, 20, 15),
        arrival_local=datetime(2027, 1, 28, 22, 25),
        duration_minutes=130,
    )
    ret_leg = FlightLeg(
        carrier="A3",
        carrier_name="Aegean",
        flight_number="928",
        origin="ATH",
        destination="TLV",
        departure_local=datetime(2027, 1, 30, 22, 30),
        arrival_local=datetime(2027, 1, 31, 0, 35),
        duration_minutes=125,
    )

    async def fake_discover(profile, **kwargs):
        del profile, kwargs
        from flight_engine.sources import DiscoveryResult

        return DiscoveryResult(
            hints=(RouteHint("ATH", "kiwi_graphql"),),
            airports=("ATH",),
            iaa_physical_only_airports=(),
            source_counts={"kiwi_graphql": 1},
            source_errors={},
            live_airports=("ATH",),
        )

    async def fake_kiwi_fetch(self, task: SearchTask):
        del self
        if task.direction == "outbound" and task.departure_date == date(2027, 1, 28):
            q = Quote("outbound", 110.0, "USD", (out_leg,), "kiwi_graphql", booking_url="https://g/o")
            return [q], TaskAudit(task.task_id, "outbound", "ATH", "2027-01-28", "ok", 1)
        if task.direction == "return" and task.departure_date == date(2027, 1, 30):
            q = Quote("return", 110.0, "USD", (ret_leg,), "kiwi_graphql", booking_url="https://g/r")
            return [q], TaskAudit(task.task_id, "return", "ATH", "2027-01-30", "ok", 1)
        return [], TaskAudit(task.task_id, task.direction, "ATH", str(task.departure_date), "empty")

    async def fake_sky_fetch(self, task: SearchTask):
        del self
        rt_q = Quote(
            direction="round_trip",
            price=169.0,
            currency="USD",
            legs=(out_leg,),
            return_legs=(ret_leg,),
            source="skyscanner",
            booking_url="https://www.skyscanner.com/transport/flights/tlv/ath/270128/270130/",
        )
        return [rt_q], TaskAudit(task.task_id, "round_trip", "ATH", "2027-01-28", "ok", 1)

    monkeypatch.setenv("SERPAPI_API_KEY", "test-free-key")
    monkeypatch.setattr(cli, "date", FixedDate)
    monkeypatch.setattr(cli, "discover_all_routes", fake_discover)
    monkeypatch.setattr(cli, "load_profile", lambda _: prof)
    monkeypatch.setattr(cli.KiwiQuoteFetcher, "fetch", fake_kiwi_fetch)
    monkeypatch.setattr(cli.SkyscannerQuoteFetcher, "fetch", fake_sky_fetch)

    report = await cli.run_engine(
        Path("config/tlv_europe.toml"),
        Path("config/baggage_rules.toml"),
        fetcher_mode="kiwi",
        skyscanner_top_deals=2,
        max_weekends=1,
        send_telegram=False,
    )
    assert report.deals[0].total_price == 169.0
    assert report.deals[0].booking_links[0][1].startswith("https://www.skyscanner.com/")
    assert report.coverage is not None and report.coverage.failed == 0

    # Even if Stage-3 Skyscanner fails on an open-jaw one-way task, Phase-2 coverage stays clean.
    async def fake_sky_error(self, task: SearchTask):
        del self
        return [], TaskAudit(task.task_id, "outbound", "ATH", "2027-01-28", "error", detail="fail")

    monkeypatch.setattr(cli.SkyscannerQuoteFetcher, "fetch", fake_sky_error)
    report_err = await cli.run_engine(
        Path("config/tlv_europe.toml"),
        Path("config/baggage_rules.toml"),
        fetcher_mode="kiwi",
        skyscanner_top_deals=2,
        max_weekends=1,
        send_telegram=False,
    )
    assert report_err.coverage is not None and report_err.coverage.failed == 0


async def test_cli_rt_only_all_fetcher_shares_max_tasks(monkeypatch, tmp_path):
    prof = _profile(
        regions=[],
        include_countries=[],
        all_week=True,
        rt_only=True,
        rt_sample_nights=[7],
        rt_step_days=7,
        seed_airports=["JFK", "BKK"],
        patterns=[],
        report_dir=str(tmp_path / "reports"),
        data_dir=str(tmp_path / "data"),
    )

    class FixedDate(date):
        @classmethod
        def today(cls) -> FixedDate:
            return cls(2027, 1, 25)

    async def fake_discover(profile, **kwargs):
        del profile, kwargs
        from flight_engine.sources import DiscoveryResult

        return DiscoveryResult(
            hints=(RouteHint("JFK", "seed"), RouteHint("BKK", "seed")),
            airports=("BKK", "JFK"),
            iaa_physical_only_airports=(),
            source_counts={"seed": 2},
            source_errors={},
        )

    kiwi_seen: list[SearchTask] = []
    sky_seen: list[SearchTask] = []

    async def fake_kiwi(self, task: SearchTask):
        del self
        kiwi_seen.append(task)
        return [], TaskAudit(
            task.task_id, task.direction, task.metro_code, str(task.departure_date), "empty"
        )

    async def fake_sky(self, task: SearchTask):
        del self
        sky_seen.append(task)
        return [], TaskAudit(
            task.task_id, task.direction, task.metro_code, str(task.departure_date), "empty"
        )

    monkeypatch.setenv("SERPAPI_API_KEY", "test-free-key")
    monkeypatch.setattr(cli, "date", FixedDate)
    monkeypatch.setattr(cli, "discover_all_routes", fake_discover)
    monkeypatch.setattr(cli, "load_profile", lambda _: prof)
    monkeypatch.setattr(cli.KiwiQuoteFetcher, "fetch", fake_kiwi)
    monkeypatch.setattr(cli.SkyscannerQuoteFetcher, "fetch", fake_sky)

    await cli.run_engine(
        Path("config/tlv_worldwide.toml"),
        Path("config/baggage_rules.toml"),
        fetcher_mode="all",
        max_weekends=2,
        max_tasks=4,
        send_telegram=False,
    )
    assert len(kiwi_seen) == 2
    assert len(sky_seen) == 2


def test_build_skyscanner_top_deal_tasks_handles_open_jaw():
    prof = _profile()
    out_leg = FlightLeg(
        "W6",
        "Wizz",
        "1",
        "TLV",
        "LTN",
        datetime(2027, 2, 4, 20, 0),
        datetime(2027, 2, 4, 23, 0),
        300,
    )
    in_leg = FlightLeg(
        "LY",
        "El Al",
        "2",
        "LHR",
        "TLV",
        datetime(2027, 2, 6, 21, 0),
        datetime(2027, 2, 7, 3, 50),
        290,
    )
    deal = TripDeal(
        pattern_name="p1",
        destination_city="London",
        destination_airports=("LHR", "LTN"),
        outbound=out_leg,
        inbound=in_leg,
        total_price=210.0,
        currency="USD",
        usable_hours=46.0,
        score=0.8,
        is_separate_tickets=True,
        is_mixed_airlines=True,
        is_different_airports=True,
        tolerance_minutes_used=0,
        booking_links=(),
        baggage_note="Personal item included",
    )
    tasks = build_skyscanner_top_deal_tasks(prof, [deal], limit=2)
    assert [t.direction for t in tasks] == ["outbound", "return"]
    assert build_skyscanner_top_deal_tasks(prof, [deal], limit=1) == []
