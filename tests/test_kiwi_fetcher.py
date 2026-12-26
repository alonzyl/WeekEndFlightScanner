"""Focused offline unit tests for KiwiQuoteFetcher and date-level task planning."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest

from flight_engine.calendar_tasks import build_search_tasks, generate_pattern_windows
from flight_engine.cli import _derive_dead_weekday_dates
from flight_engine.config import ProfileConfig, RateLimitConfig, load_profile
from flight_engine.fetchers.kiwi_graphql import (
    KiwiQuoteFetcher,
    build_kiwi_batch_tasks,
    build_kiwi_date_tasks,
    build_kiwi_destination_ids,
    build_kiwi_round_trip_tasks,
    split_kiwi_task,
)
from flight_engine.models import DailyRunReport, FlightLeg, Quote, RouteHint, SearchTask, TaskAudit
from flight_engine.notify import render_markdown_report, render_telegram_messages
from flight_engine.queue_runner import run_search_queue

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
        assert body["variables"]["filter"]["limit"] == 50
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


def test_build_kiwi_batch_tasks_chunks_airports_and_preserves_hour_windows():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    profile.all_week = False
    airports = ["ATH", "BCN", "BER", "BUD", "FCO", "LCA", "PRG"]
    hints = [RouteHint(airport=code, source="test") for code in airports]
    # Mark PRG dead on Wednesday (weekday=2) so it is pruned on Dec 9.
    per_metro, _ = build_search_tasks(
        profile,
        hints,
        start_date=date(2026, 12, 7),
        dead_weekdays={"PRG": {2}},
        max_weekends=1,
    )
    batches = build_kiwi_batch_tasks(profile, per_metro, batch_size=3)
    assert batches

    wed_out = [
        t for t in batches if t.direction == "outbound" and t.departure_date == date(2026, 12, 9)
    ]
    assert len(wed_out) == 2  # 6 active airports (PRG pruned) -> 2 batches of 3
    assert [t.destinations for t in wed_out] == [("ATH", "BCN", "BER"), ("BUD", "FCO", "LCA")]
    assert all(t.earliest_dep_hour == 18 and t.latest_dep_hour == 23 for t in wed_out)
    assert all(t.origins == ("TLV",) for t in wed_out)

    # Chronological ordering keeps outbound & return interleaved.
    dates = [t.departure_date for t in batches]
    assert dates == sorted(dates)


def test_split_kiwi_task_splits_airports_then_hours_then_stops():
    batch = SearchTask(
        task_id="kiwi:out:2026-12-09:18-23:b0",
        direction="outbound",
        origins=("TLV",),
        destinations=("ATH", "BCN", "BUD", "PRG"),
        departure_date=date(2026, 12, 9),
        earliest_dep_hour=18,
        latest_dep_hour=23,
        metro_code="ATH,BCN,BUD,PRG",
    )
    halves = split_kiwi_task(batch)
    assert len(halves) == 2
    assert halves[0].destinations == ("ATH", "BCN")
    assert halves[0].metro_code == "ATH,BCN"
    assert halves[1].destinations == ("BUD", "PRG")
    assert halves[1].metro_code == "BUD,PRG"

    single_airport = SearchTask(
        task_id="kiwi:out:2026-12-09:18-21:b0.a.a",
        direction="outbound",
        origins=("TLV",),
        destinations=("ATH",),
        departure_date=date(2026, 12, 9),
        earliest_dep_hour=18,
        latest_dep_hour=21,
        metro_code="ATH",
    )
    hour_halves = split_kiwi_task(single_airport)
    assert [(t.earliest_dep_hour, t.latest_dep_hour) for t in hour_halves] == [(18, 19), (20, 21)]

    leaf = SearchTask(
        task_id="kiwi:out:2026-12-09:18-18:b0.a.a.h0",
        direction="outbound",
        origins=("TLV",),
        destinations=("ATH",),
        departure_date=date(2026, 12, 9),
        earliest_dep_hour=18,
        latest_dep_hour=18,
        metro_code="ATH",
    )
    assert split_kiwi_task(leaf) == []


def _kiwi_itin(src: str, dst: str, dep_iso: str, arr_iso: str, fno: str, price: int) -> dict:
    return {
        "price": {"amount": str(price), "formattedValue": f"${price}"},
        "sector": {
            "duration": 7200,
            "sectorSegments": [
                {
                    "segment": {
                        "code": fno,
                        "source": {"localTime": dep_iso, "station": {"code": src}},
                        "destination": {"localTime": arr_iso, "station": {"code": dst}},
                        "carrier": {"code": "A3", "name": "Aegean"},
                    }
                }
            ],
        },
    }


async def test_queue_auto_splits_truncated_kiwi_batch_and_verifies_all_airports():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    batch_task = SearchTask(
        task_id="kiwi:out:2026-12-09:18-23:b0",
        direction="outbound",
        origins=("TLV",),
        destinations=("ATH", "LCA", "PRG"),
        departure_date=date(2026, 12, 9),
        earliest_dep_hour=18,
        latest_dep_hour=23,
        metro_code="ATH,LCA,PRG",
        currency="USD",
        max_stops=0,
    )

    seen_requests: list[tuple[list[str], str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        itin = body["variables"]["search"]["itinerary"]
        dst_ids = itin["destination"]["ids"]
        dep_window = itin["outboundDepartureDate"]
        seen_requests.append((dst_ids, dep_window["start"], dep_window["end"]))

        if len(dst_ids) == 3:
            # Simulate hitting the cap (>= split_threshold=2) on the 3-airport batch.
            itins = [
                _kiwi_itin("TLV", "ATH", "2026-12-09T20:00:00", "2026-12-09T22:00:00", "101", 80),
                _kiwi_itin("TLV", "LCA", "2026-12-09T20:30:00", "2026-12-09T21:30:00", "102", 90),
            ]
        elif dst_ids == ["Station:airport:ATH"]:
            itins = [
                _kiwi_itin("TLV", "ATH", "2026-12-09T20:00:00", "2026-12-09T22:00:00", "101", 80),
            ]
        else:
            # Split child ["LCA", "PRG"] returns only LCA (< threshold=2), proving PRG has none.
            itins = [
                _kiwi_itin("TLV", "LCA", "2026-12-09T22:30:00", "2026-12-09T23:30:00", "103", 110),
            ]

        return httpx.Response(
            200,
            json={
                "data": {
                    "onewayItineraries": {"__typename": "Itineraries", "itineraries": itins}
                }
            },
        )

    async def _no_sleep(_: float) -> None:
        return None

    rl = RateLimitConfig(concurrency=2, min_interval_seconds=0.1, jitter_seconds=0.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = KiwiQuoteFetcher(profile, split_threshold=2, client=client)
        quotes, audits = await run_search_queue(
            [batch_task],
            fetcher,
            rl,
            split_on_truncated=split_kiwi_task,
            sleep=_no_sleep,
        )

    # First request hit cap on 3 airports, then split into ["ATH"] and ["LCA", "PRG"].
    assert len(seen_requests) == 3
    assert all(
        start == "2026-12-09T18:00:00" and end == "2026-12-09T23:59:59"
        for _, start, end in seen_requests
    )
    # Parent truncated audit is replaced by the 2 verified child audits (no duplicate quotes).
    assert len(audits) == 2
    assert all(a.status == "ok" for a in audits)
    assert sorted(q.legs[0].destination for q in quotes) == ["ATH", "LCA"]
    assert sorted(q.legs[0].flight_number for q in quotes) == ["101", "103"]
    # Per-airport quote counts are tracked inside each batch audit (PRG explicitly 0).
    audit_by_target = {a.target: a for a in audits}
    assert audit_by_target["ATH"].airport_quotes == {"ATH": 1}
    assert audit_by_target["LCA,PRG"].airport_quotes == {"LCA": 1, "PRG": 0}

    # Dead-weekday derivation marks PRG dead on Wed (2), while ATH & LCA are live.
    dead = _derive_dead_weekday_dates([batch_task], audits, {}, date(2026, 12, 5), quotes=quotes)
    assert dead == {"PRG": {2: date(2026, 12, 5)}}


def test_truncated_audit_not_marked_dead_and_reported_in_coverage():
    leaf = SearchTask(
        task_id="kiwi:out:2026-12-09:18-18:b0.a",
        direction="outbound",
        origins=("TLV",),
        destinations=("PRG",),
        departure_date=date(2026, 12, 9),
        earliest_dep_hour=18,
        latest_dep_hour=18,
        metro_code="PRG",
    )
    trunc_audit = TaskAudit(
        task_id=leaf.task_id,
        direction="outbound",
        target="PRG",
        departure_date="2026-12-09",
        status="truncated",
        quotes_found=45,
        detail="Kiwi returned 50 raw itineraries (>= 45 cap)",
    )
    dead = _derive_dead_weekday_dates([leaf], [trunc_audit], {}, date(2026, 12, 5), quotes=[])
    assert dead == {}

    report = DailyRunReport(
        run_date=date(2026, 12, 5),
        profile_name="tlv-europe-weekends",
        origin="TLV",
        currency="USD",
        discovered_airports=("PRG",),
        iaa_physical_only_airports=(),
        deals=(),
        audits=(trunc_audit,),
        source_counts={"kiwi_graphql": 1},
    )
    md = render_markdown_report(report)
    assert "truncated=1" in md
    assert "Unverified / Failed Searches (1)" in md
    assert "[truncated]" in md

    tg = render_telegram_messages(report)
    assert any("truncated=1" in msg for msg in tg)


def test_build_kiwi_round_trip_tasks_schedule_prunes_all_airlines_and_splits():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={"blackout_dates": []}
    )
    windows = generate_pattern_windows(profile, date(2027, 2, 1), max_weekends=1)

    def _q(
        direction: str, carrier: str, orig: str, dest: str, dep: datetime, arr: datetime
    ) -> Quote:
        return Quote(
            direction=direction,  # type: ignore[arg-type]
            price=250.0,  # Over half of max_budget — still must be included in Stage 2!
            currency="USD",
            legs=(FlightLeg(carrier, carrier, "100", orig, dest, dep, arr, 150),),
            source="kiwi_graphql",
            booking_url="https://example.com/ow",
        )

    stage1 = [
        # Legacy airline (LY) on Thu eve -> post-midnight Sun 00:55 return at ATH
        _q(
            "outbound", "LY", "TLV", "ATH",
            datetime(2027, 2, 4, 21, 0), datetime(2027, 2, 4, 23, 15),
        ),
        _q(
            "return", "LY", "ATH", "TLV",
            datetime(2027, 2, 7, 0, 55), datetime(2027, 2, 7, 2, 55),
        ),
        # Budget airline (W6) on Thu eve -> Sat eve at BUD (must NOT be excluded)
        _q(
            "outbound", "W6", "TLV", "BUD",
            datetime(2027, 2, 4, 21, 30), datetime(2027, 2, 4, 23, 55),
        ),
        _q(
            "return", "W6", "BUD", "TLV",
            datetime(2027, 2, 6, 20, 0), datetime(2027, 2, 6, 23, 30),
        ),
        # Outbound-only airport (PRG) with no return -> pruned out!
        _q(
            "outbound", "QS", "TLV", "PRG",
            datetime(2027, 2, 4, 21, 0), datetime(2027, 2, 4, 23, 55),
        ),
    ]

    rt_tasks = build_kiwi_round_trip_tasks(profile, windows, stage1, batch_size=5)
    assert rt_tasks
    # All tasks are round_trip, contain ATH & BUD, never PRG, and span across midnight cleanly.
    all_dests = {code for t in rt_tasks for code in t.destinations}
    assert all_dests == {"ATH", "BUD"}
    thu_sat = [
        t
        for t in rt_tasks
        if t.departure_date == date(2027, 2, 4) and t.return_date == date(2027, 2, 6)
    ]
    assert len(thu_sat) == 1
    assert thu_sat[0].destinations == ("ATH", "BUD")
    assert thu_sat[0].outbound_window_start == datetime(2027, 2, 4, 18, 0)
    assert thu_sat[0].outbound_window_end == datetime(2027, 2, 5, 1, 59)
    assert thu_sat[0].return_window_start == datetime(2027, 2, 6, 16, 0)
    assert thu_sat[0].return_window_end == datetime(2027, 2, 7, 6, 0)

    # Splitting a multi-airport round_trip task splits airports in half first, then outbound window.
    halves = split_kiwi_task(thu_sat[0])
    assert len(halves) == 2
    assert halves[0].destinations == ("ATH",)
    assert halves[1].destinations == ("BUD",)
    assert halves[0].return_window_end == thu_sat[0].return_window_end

    time_halves = split_kiwi_task(halves[0])
    assert len(time_halves) == 2
    assert time_halves[0].outbound_window_start == halves[0].outbound_window_start
    assert time_halves[1].outbound_window_end == halves[0].outbound_window_end
    assert time_halves[0].outbound_window_end.microsecond == 0  # type: ignore[union-attr]
    assert halves[0].earliest_dep_hour is None
    assert halves[0].latest_dep_hour is None

    # When outbound window is < 2h, split_kiwi_task falls back to halving return window.
    narrow_out = SearchTask(
        task_id="kiwi:rt:narrow",
        direction="round_trip",
        origins=("TLV",),
        destinations=("ATH",),
        departure_date=date(2027, 2, 4),
        return_date=date(2027, 2, 6),
        metro_code="ATH",
        outbound_window_start=datetime(2027, 2, 4, 20, 0),
        outbound_window_end=datetime(2027, 2, 4, 21, 0),
        return_window_start=datetime(2027, 2, 6, 16, 0),
        return_window_end=datetime(2027, 2, 7, 6, 0),
    )
    ret_halves = split_kiwi_task(narrow_out)
    assert len(ret_halves) == 2
    assert ret_halves[0].task_id == "kiwi:rt:narrow.r0"
    assert ret_halves[1].task_id == "kiwi:rt:narrow.r1"
    assert ret_halves[0].return_window_end.microsecond == 0  # type: ignore[union-attr]


async def test_kiwi_quote_fetcher_parses_return_itineraries():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        captured.append(body)
        return httpx.Response(
            200,
            json={
                "data": {
                    "returnItineraries": {
                        "__typename": "Itineraries",
                        "itineraries": [
                            {
                                "price": {"amount": "215", "formattedValue": "$215"},
                                "outbound": {
                                    "duration": 8100,
                                    "sectorSegments": [
                                        {
                                            "segment": {
                                                "code": "541",
                                                "source": {
                                                    "localTime": "2027-02-04T21:00:00",
                                                    "station": {"code": "TLV"},
                                                },
                                                "destination": {
                                                    "localTime": "2027-02-04T23:15:00",
                                                    "station": {"code": "ATH"},
                                                },
                                                "carrier": {"code": "LY", "name": "El Al"},
                                            }
                                        }
                                    ],
                                },
                                "inbound": {
                                    "duration": 7200,
                                    "sectorSegments": [
                                        {
                                            "segment": {
                                                "code": "542",
                                                "source": {
                                                    "localTime": "2027-02-07T00:55:00",
                                                    "station": {"code": "ATH"},
                                                },
                                                "destination": {
                                                    "localTime": "2027-02-07T02:55:00",
                                                    "station": {"code": "TLV"},
                                                },
                                                "carrier": {"code": "LY", "name": "El Al"},
                                            }
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = KiwiQuoteFetcher(profile, client=client)
        task = SearchTask(
            task_id="kiwi:rt:2027-02-04_2027-02-06:18-01:b0",
            direction="round_trip",
            origins=("TLV",),
            destinations=("ATH",),
            departure_date=date(2027, 2, 4),
            return_date=date(2027, 2, 6),
            metro_code="ATH",
            outbound_window_start=datetime(2027, 2, 4, 18, 0),
            outbound_window_end=datetime(2027, 2, 5, 1, 59),
            return_window_start=datetime(2027, 2, 6, 16, 0),
            return_window_end=datetime(2027, 2, 7, 6, 0),
        )
        quotes, audit = await fetcher.fetch(task)

    assert audit.status == "ok"
    assert audit.airport_quotes == {"ATH": 1}
    assert len(quotes) == 1
    q = quotes[0]
    assert q.direction == "round_trip"
    assert q.price == 215.0
    assert q.legs[0].carrier == "LY" and q.legs[0].flight_number == "541"
    assert q.return_legs[0].carrier == "LY" and q.return_legs[0].flight_number == "542"
    assert q.booking_url.startswith("https://www.google.com/travel/flights/booking?tfs=")

    itin_vars = captured[0]["variables"]["search"]["itinerary"]  # type: ignore[index]
    assert itin_vars["outboundDepartureDate"] == {
        "start": "2027-02-04T18:00:00",
        "end": "2027-02-05T01:59:00",
    }
    assert itin_vars["inboundDepartureDate"] == {
        "start": "2027-02-06T16:00:00",
        "end": "2027-02-07T06:00:00",
    }
