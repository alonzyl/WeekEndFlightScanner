"""Focused offline unit tests for KiwiQuoteFetcher and date-level task planning."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from flight_engine.calendar_tasks import generate_pattern_windows
from flight_engine.config import ProfileConfig, load_profile
from flight_engine.fetchers.kiwi_graphql import (
    KiwiQuoteFetcher,
    build_kiwi_date_tasks,
    build_kiwi_destination_ids,
)
from flight_engine.models import SearchTask

ROOT = Path(__file__).resolve().parents[1]


def test_build_kiwi_destination_ids_dedups_eu_and_rejects_unknown_region():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    # CY is already in EUROPE_COUNTRIES -> skipped when EU is set; GE/AZ/AM kept!
    ids = build_kiwi_destination_ids(profile)
    assert ids == ["Continent:europe", "Country:GE", "Country:AZ", "Country:AM"]

    bad = profile.model_copy(update={"regions": ["EUROPE"]})
    with pytest.raises(ValueError, match="Unknown Kiwi region"):
        build_kiwi_destination_ids(bad)


def test_build_kiwi_date_tasks_interleaved_and_only_reachable_days():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    # Start Mon Dec 7 2026 -> Wed Dec 9, Thu Dec 10, Fri Dec 11, Sat Dec 12, Sun Dec 13, Mon Dec 14
    windows = generate_pattern_windows(profile, date(2026, 12, 7), max_weekends=1)
    tasks = build_kiwi_date_tasks(profile, windows, start_date=date(2026, 12, 7))
    out_dates = [t.departure_date for t in tasks if t.direction == "outbound"]
    ret_dates = [t.departure_date for t in tasks if t.direction == "return"]

    # Tuesday Dec 8 and Saturday Dec 12 are unreachable for outbound and must NOT be queried!
    assert date(2026, 12, 8) not in out_dates
    assert date(2026, 12, 12) not in out_dates
    assert out_dates == [date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11)]
    assert ret_dates == [date(2026, 12, 12), date(2026, 12, 13), date(2026, 12, 14)]

    # Chronological interleaving across multiple weekends keeps outbound & return paired early.
    windows_2 = generate_pattern_windows(profile, date(2026, 12, 7), max_weekends=2)
    tasks_2 = build_kiwi_date_tasks(profile, windows_2, start_date=date(2026, 12, 7))
    first_six_dirs = {t.direction for t in tasks_2[:6]}
    assert first_six_dirs == {"outbound", "return"}

    # Strict 00:00 arrival + 0 tolerance skips post-midnight return day.
    strict = ProfileConfig.model_validate(
        {
            "name": "strict",
            "origin": "TLV",
            "tolerance_minutes": 0,
            "patterns": [
                {
                    "name": "p1",
                    "outbound_day": "thu",
                    "outbound_after": "20:00",
                    "return_day": "sat",
                    "return_arrive_before_next_day": "00:00",
                }
            ],
        }
    )
    strict_wins = generate_pattern_windows(strict, date(2026, 12, 7), max_weekends=1)
    strict_tasks = build_kiwi_date_tasks(strict, strict_wins, start_date=date(2026, 12, 7))
    strict_ret = [t.departure_date for t in strict_tasks if t.direction == "return"]
    assert strict_ret == [date(2026, 12, 12)]


async def test_kiwi_quote_fetcher_return_currency_stops_and_error_classification():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    ret_task = SearchTask(
        task_id="kiwi:ret:2026-12-12",
        direction="return",
        origins=("REGION",),
        destinations=("TLV",),
        departure_date=date(2026, 12, 12),
        metro_code="REGION",
        currency="USD",
        max_stops=0,
    )

    def ok_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        # Return query sends REGION as source and TLV as destination.
        assert body["variables"]["search"]["itinerary"]["destination"]["ids"] == [
            "Station:airport:TLV"
        ]
        assert body["variables"]["filter"]["limit"] == 1000
        return httpx.Response(
            200,
            json={
                "data": {
                    "onewayItineraries": {
                        "__typename": "Itineraries",
                        "itineraries": [
                            {
                                "price": {"amount": "115", "formattedValue": "$115"},
                                "sector": {
                                    "duration": 7800,
                                    "sectorSegments": [
                                        {
                                            "segment": {
                                                "code": "720",
                                                "source": {
                                                    "localTime": "2026-12-12T22:30:00",
                                                    "station": {"code": "ATH"},
                                                },
                                                "destination": {
                                                    "localTime": "2026-12-13T00:45:00",
                                                    "station": {"code": "TLV"},
                                                },
                                                "carrier": {"code": "GQ", "name": "SKY express"},
                                            }
                                        }
                                    ],
                                },
                            },
                            # Foreign currency € mismatch must be rejected!
                            {
                                "price": {"amount": "95", "formattedValue": "€95"},
                                "sector": {
                                    "duration": 7800,
                                    "sectorSegments": [
                                        {
                                            "segment": {
                                                "code": "928",
                                                "source": {
                                                    "localTime": "2026-12-12T21:00:00",
                                                    "station": {"code": "ATH"},
                                                },
                                                "destination": {
                                                    "localTime": "2026-12-12T23:10:00",
                                                    "station": {"code": "TLV"},
                                                },
                                                "carrier": {"code": "A3", "name": "Aegean"},
                                            }
                                        }
                                    ],
                                },
                            },
                            # 1-stop connecting itinerary must be rejected for max_stops=0!
                            {
                                "price": {"amount": "80", "formattedValue": "$80"},
                                "sector": {
                                    "duration": 14400,
                                    "sectorSegments": [
                                        {
                                            "segment": {
                                                "code": "1",
                                                "source": {
                                                    "localTime": "2026-12-12T18:00:00",
                                                    "station": {"code": "ATH"},
                                                },
                                                "destination": {
                                                    "localTime": "2026-12-12T19:00:00",
                                                    "station": {"code": "LCA"},
                                                },
                                                "carrier": {"code": "A3", "name": "Aegean"},
                                            }
                                        },
                                        {
                                            "segment": {
                                                "code": "2",
                                                "source": {
                                                    "localTime": "2026-12-12T20:00:00",
                                                    "station": {"code": "LCA"},
                                                },
                                                "destination": {
                                                    "localTime": "2026-12-12T21:00:00",
                                                    "station": {"code": "TLV"},
                                                },
                                                "carrier": {"code": "A3", "name": "Aegean"},
                                            }
                                        },
                                    ],
                                },
                            },
                        ],
                    }
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        quotes, audit = await KiwiQuoteFetcher(profile, client=client).fetch(ret_task)
        assert audit.status == "ok"
        assert len(quotes) == 1
        assert quotes[0].legs[0].flight_number == "720"
        assert quotes[0].booking_url.startswith("https://www.google.com/travel/flights/booking?tfs=")

    # HTTP 403 -> blocked; non-rate AppError -> error; rate AppError -> blocked; null block -> error
    cases = [
        (httpx.Response(403, text="forbidden"), "blocked"),
        (
            httpx.Response(
                200,
                json={"data": {"onewayItineraries": {"__typename": "AppError", "error": "bad id"}}},
            ),
            "error",
        ),
        (
            httpx.Response(
                200,
                json={
                    "data": {
                        "onewayItineraries": {"__typename": "AppError", "error": "rate limit"}
                    }
                },
            ),
            "blocked",
        ),
        (httpx.Response(200, json={"data": {"onewayItineraries": None}}), "error"),
    ]
    for resp_obj, expected_status in cases:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _, r=resp_obj: r)
        ) as client:
            _, a = await KiwiQuoteFetcher(profile, client=client).fetch(ret_task)
            assert a.status == expected_status
