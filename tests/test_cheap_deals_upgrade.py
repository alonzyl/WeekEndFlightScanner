"""Offline unit tests for route medians, cheap deals, direct fetchers, and worldwide profile."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from flight_engine.calendar_tasks import build_search_tasks
from flight_engine.config import load_baggage_rules, load_profile
from flight_engine.fetchers.direct_airlines import EasyJetDirectFetcher, RyanairDirectFetcher
from flight_engine.fetchers.kiwi_graphql import build_kiwi_direct_rt_tasks, split_kiwi_task
from flight_engine.intelligence import Discovery
from flight_engine.models import DailyRunReport, FlightLeg, Quote, RouteHint, TripDeal
from flight_engine.notify import TelegramNotifier
from flight_engine.trips import build_trip_report_deals

ROOT = Path(__file__).resolve().parents[1]
EUROPE = load_profile(ROOT / "config" / "tlv_europe.toml")
WORLDWIDE = load_profile(ROOT / "config" / "tlv_worldwide.toml")
RULES = load_baggage_rules(ROOT / "config" / "baggage_rules.toml")
MON = date(2027, 4, 5)


def _pair(day: date, price: float, *, hour: int = 10, nights: int = 3, airport: str = "FCO"):
    start = datetime.combine(day, datetime.min.time()).replace(hour=hour)
    back = (start + timedelta(days=nights)).replace(hour=20)
    return [
        Quote(
            "outbound",
            price / 2,
            "USD",
            (
                FlightLeg(
                    "W6", "Wizz", "101", "TLV", airport, start, start + timedelta(hours=3), 180
                ),
            ),
            "test",
        ),
        Quote(
            "return",
            price / 2,
            "USD",
            (FlightLeg("W6", "Wizz", "102", airport, "TLV", back, back + timedelta(hours=3), 180),),
            "test",
        ),
    ]


def test_worldwide_and_europe_profiles_load_cleanly():
    assert EUROPE.horizon_months == 6
    assert EUROPE.exceptional_price == 150.0
    assert EUROPE.direct_airlines == ["ryanair", "easyjet"]
    assert WORLDWIDE.horizon_months == 9
    assert WORLDWIDE.rt_only is True
    assert WORLDWIDE.max_stops == 1
    assert WORLDWIDE.min_nights == 5 and WORLDWIDE.max_nights == 14
    assert WORLDWIDE.data_dir == "data/worldwide"
    assert WORLDWIDE.patterns == []
    # rt_only=True emits zero one-way tasks in build_search_tasks
    ow_tasks, _ = build_search_tasks(WORLDWIDE, [RouteHint("JFK", "seed_config")], MON)
    assert ow_tasks == []


def test_route_fallback_median_and_delta_detection(tmp_path: Path):
    hist = tmp_path / "history"
    hist.mkdir()
    p = EUROPE.model_copy(update={"data_dir": str(tmp_path)})
    scope = [p.origin, p.currency, p.adults, p.cabin, p.baggage, p.max_stops]

    # Seed 7 days of FCO 3-night prices on *earlier* travel dates ($400 each)
    for age in range(1, 8):
        d = MON - timedelta(days=age)
        dep = MON + timedelta(days=age)
        ret = dep + timedelta(days=3)
        (hist / f"minima-{d}.json").write_text(
            json.dumps(
                {
                    "run_date": str(d),
                    "comparison_scope": scope,
                    "daily_minima": {f"FCO:FCO:{dep}:{ret}": 400.0},
                }
            ),
            encoding="utf-8",
        )

    scan = Discovery(p, MON)
    # Brand-new travel dates (0 exact-date history) should fall back to route_nights median ($400)!
    new_dep = datetime(2027, 5, 10, 10, 0)
    new_ret = datetime(2027, 5, 13, 20, 0)
    info = scan.compare("FCO", "FCO", new_dep, new_ret, 170.0)
    assert info["history_days"] == 0
    assert info["baseline_source"] == "route_nights"
    assert info["median"] == 400.0
    assert info["discount_pct"] == 57.5
    assert info["savings_amount"] == 230.0
    assert info["exceptional_reason"] == "discount"
    assert info["deal_tier"] == "error_fare"
    assert info["is_new_drop"] is True


def test_uncapped_cheap_deals_list_surfaces_more_than_five(tmp_path: Path):
    p = EUROPE.model_copy(
        update={
            "data_dir": str(tmp_path),
            "top_deals_limit": 10,
            "cheap_deals_limit": 20,
            "max_deals_per_destination": 1,
        }
    )
    airports = ["ATH", "BUD", "PRG", "SOF", "VIE", "FCO", "MXP", "BCN"]
    quotes: list[Quote] = []
    for idx, code in enumerate(airports):
        quotes.extend(_pair(MON, 80.0 + idx * 5.0, airport=code))

    windows = build_search_tasks(p, [], MON)[1]
    deals, cheap_deals, _ = build_trip_report_deals(
        p, RULES, windows, quotes, discovery=Discovery(p, MON)
    )
    # All 8 cheap flights appear in cheap_deals (not throttled to limit // 5 = 2!)
    assert len(cheap_deals) == 8
    assert len(deals) >= 2


def test_build_kiwi_direct_rt_tasks_worldwide_and_caps():
    tasks = build_kiwi_direct_rt_tasks(WORLDWIDE, MON, max_weekends=2)
    assert tasks
    assert all(t.direction == "round_trip" for t in tasks)
    assert all(t.max_stops == 1 for t in tasks)
    assert all(len(t.destinations) == 1 for t in tasks)
    assert all((t.return_date - t.departure_date).days in (7, 10, 14) for t in tasks)
    # 1-stop single-airport round-trip tasks must NOT hour-split (avoids timeout explosion).
    assert split_kiwi_task(tasks[0]) == []


def test_cheap_deals_sorting_and_worldwide_without_cheap_limit(tmp_path: Path):
    p = EUROPE.model_copy(
        update={
            "data_dir": str(tmp_path),
            "top_deals_limit": 10,
            "cheap_deals_limit": 10,
            "max_deals_per_destination": 1,
        }
    )
    scan = Discovery(p, MON)
    key_expensive = f"ZRH:ZRH:{MON}:{MON + timedelta(days=3)}"
    scan.history[key_expensive] = [800.0] * 7
    quotes = _pair(MON, 75.0, airport="FCO") + _pair(MON, 490.0, airport="ZRH")
    _, cheap_deals, _ = build_trip_report_deals(p, RULES, [], quotes, discovery=scan)
    # $75 no-history flight must beat $490 38%-off flight.
    assert cheap_deals[0].outbound.destination == "FCO"

    # Pattern-less profile with cheap_deals_limit=0 still populates deals without duplicating.
    w = WORLDWIDE.model_copy(update={"data_dir": str(tmp_path), "cheap_deals_limit": 0})
    w_deals, w_cheap, _ = build_trip_report_deals(
        w, RULES, [], _pair(MON, 400.0, nights=7, airport="JFK"), discovery=Discovery(w, MON)
    )
    assert len(w_deals) == 1
    assert w_cheap == []


def test_route_fallback_does_not_trigger_new_low_across_seasons(tmp_path: Path):
    hist = tmp_path / "history"
    hist.mkdir()
    p = EUROPE.model_copy(update={"data_dir": str(tmp_path)})
    scope = [p.origin, p.currency, p.adults, p.cabin, p.baggage, p.max_stops]
    for age in range(1, 8):
        d = MON - timedelta(days=age)
        dep = MON + timedelta(days=age)
        (hist / f"minima-{d}.json").write_text(
            json.dumps(
                {
                    "run_date": str(d),
                    "comparison_scope": scope,
                    "daily_minima": {f"FCO:FCO:{dep}:{dep + timedelta(days=3)}": 300.0},
                }
            ),
            encoding="utf-8",
        )
    scan = Discovery(p, MON)
    # 25% below route median ($225 vs $300) is NOT >= 35% discount and must NOT fire new_low
    # because baseline_source is route_nights, not exact.
    info = scan.compare("FCO", "FCO", datetime(2027, 8, 1, 10), datetime(2027, 8, 4, 20), 225.0)
    assert info["baseline_source"] == "route_nights"
    assert info["exceptional_reason"] is None


@pytest.mark.asyncio
async def test_ryanair_and_easyjet_direct_fetchers_offline():
    def ryanair_handler(request: httpx.Request) -> httpx.Response:
        dep = request.url.params.get("departureAirportIataCode")
        if dep == "TLV":
            return httpx.Response(
                200,
                json={
                    "total": 1,
                    "fares": [
                        {
                            "outbound": {
                                "departureAirport": {"iataCode": "TLV"},
                                "arrivalAirport": {"iataCode": "PFO"},
                                "departureDate": "2027-04-06T08:00:00",
                                "arrivalDate": "2027-04-06T09:10:00",
                                "flightNumber": "FR712",
                                "price": {"value": 29.99, "currencyCode": "USD"},
                            }
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "total": 1,
                "fares": [
                    {
                        "outbound": {
                            "departureAirport": {"iataCode": "PFO"},
                            "arrivalAirport": {"iataCode": "TLV"},
                            "departureDate": "2027-04-09T19:00:00",
                            "arrivalDate": "2027-04-09T20:10:00",
                            "flightNumber": "FR713",
                            "price": {"value": 34.50, "currencyCode": "USD"},
                        }
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ryanair_handler)) as client:
        r_quotes, r_audits = await RyanairDirectFetcher(EUROPE, client=client).fetch_all(
            ["PFO"], MON, MON + timedelta(days=14)
        )
    assert len(r_quotes) == 2
    assert {q.direction for q in r_quotes} == {"outbound", "return"}
    assert r_quotes[0].legs[0].carrier == "FR"
    assert r_quotes[0].legs[0].flight_number == "712"
    assert all(a.status == "ok" for a in r_audits)

    def easyjet_handler(request: httpx.Request) -> httpx.Response:
        dep = request.url.params.get("DepartureAirport")
        arr = request.url.params.get("ArrivalAirport")
        return httpx.Response(
            200,
            json=[
                {
                    "flightNumber": "2521",
                    "departureAirport": dep,
                    "arrivalAirport": arr,
                    "outboundPrice": 62.5,
                    "departureDateTime": "2027-04-07T14:00:00",
                    "arrivalDateTime": "2027-04-07T18:30:00",
                    "serviceError": None,
                }
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(easyjet_handler)) as client:
        e_quotes, e_audits = await EasyJetDirectFetcher(EUROPE, client=client).fetch_all(
            ["LTN"], MON, MON + timedelta(days=14)
        )
    assert len(e_quotes) == 2
    assert e_quotes[0].legs[0].carrier == "U2"
    assert e_quotes[0].legs[0].flight_number == "2521"
    assert all(a.status == "ok" for a in e_audits)

    # Multi-adult profiles must skip 1-adult direct fare fetchers.
    two_adults = EUROPE.model_copy(update={"adults": 2})
    end = MON + timedelta(days=7)
    assert await RyanairDirectFetcher(two_adults).fetch_all(["PFO"], MON, end) == ([], [])
    assert await EasyJetDirectFetcher(two_adults).fetch_all(["LTN"], MON, end) == ([], [])


@pytest.mark.asyncio
async def test_telegram_delta_only_skips_empty_and_sends_only_new_drops():
    payloads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(request.content.decode("utf-8", errors="ignore"))
        return httpx.Response(200, json={"ok": True})

    empty_report = DailyRunReport(
        run_date=MON,
        profile_name="tlv-europe-weekends",
        origin="TLV",
        currency="USD",
        discovered_airports=("FCO",),
        iaa_physical_only_airports=(),
        deals=(),
        audits=(),
        source_counts={},
        cheap_deals=(),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = TelegramNotifier(
            bot_token="tok",
            chat_id="123",
            client=client,
            delta_only=True,
            send_html_attachment=False,
        )
        await notifier.send(empty_report)
    assert payloads == []

    def _deal(dest: str, city: str, is_new: bool) -> TripDeal:
        dep = datetime(2027, 4, 6, 10, 0)
        ret = datetime(2027, 4, 9, 20, 0)
        return TripDeal(
            pattern_name="all-week",
            destination_city=city,
            destination_airports=(dest,),
            outbound=FlightLeg("W6", "Wizz", "1", "TLV", dest, dep, dep + timedelta(hours=3), 180),
            inbound=FlightLeg("W6", "Wizz", "2", dest, "TLV", ret, ret + timedelta(hours=3), 180),
            total_price=95.0,
            currency="USD",
            usable_hours=79.0,
            score=0.9,
            is_separate_tickets=True,
            is_mixed_airlines=False,
            is_different_airports=False,
            tolerance_minutes_used=0,
            booking_links=(),
            baggage_note="Personal item included",
            insights={"match": "exceptional", "is_new_drop": is_new},
        )

    mixed_report = DailyRunReport(
        run_date=MON,
        profile_name="tlv-europe-weekends",
        origin="TLV",
        currency="USD",
        discovered_airports=("FCO", "ATH"),
        iaa_physical_only_airports=(),
        deals=(),
        audits=(),
        source_counts={},
        cheap_deals=(_deal("FCO", "Rome", True), _deal("ATH", "Athens", False)),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = TelegramNotifier(
            bot_token="tok",
            chat_id="123",
            client=client,
            delta_only=True,
            send_html_attachment=False,
        )
        await notifier.send(mixed_report)
    assert len(payloads) == 1
    assert "Rome" in payloads[0]
    assert "Athens" not in payloads[0]
