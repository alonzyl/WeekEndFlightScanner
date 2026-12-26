"""Focused unit tests for smart async queue and Google Flights SSR fetcher."""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass
from datetime import date, datetime

import pytest

from flight_engine.config import RateLimitConfig
from flight_engine.fetchers.google_ssr import (
    GoogleSsrFetcher,
    HttpHtmlResponse,
    build_booking_url,
    build_search_tfs,
    parse_google_ssr_html,
)
from flight_engine.models import FlightLeg, Quote, SearchTask, TaskAudit
from flight_engine.queue_runner import run_search_queue


def _sample_task(**overrides: object) -> SearchTask:
    base: dict[str, object] = {
        "task_id": "ow:out:ATH:2027-01-14:18-23",
        "direction": "outbound",
        "origins": ("TLV",),
        "destinations": ("ATH",),
        "departure_date": date(2027, 1, 14),
        "earliest_dep_hour": 18,
        "latest_dep_hour": 23,
        "metro_code": "ATH",
        "currency": "USD",
        "max_stops": 0,
    }
    base.update(overrides)
    return SearchTask(**base)  # type: ignore[arg-type]


def _make_price_token(currency: str) -> str:
    # Protobuf matching fli.core.extract_currency_from_price_token:
    # outer field 3 (len-delim, 0x1a) -> nested field 3 (len-delim, 0x1a) = currency ASCII.
    cur_bytes = currency.encode("ascii")
    nested = b"\x1a" + bytes([len(cur_bytes)]) + cur_bytes
    outer = b"\x1a" + bytes([len(nested)]) + nested
    return base64.b64encode(outer).decode("ascii")


def _make_ssr_html(
    rows: list[object],
    typical_range: list[int] | None = None,
    *,
    raw_ds1: list[object] | None = None,
) -> str:
    ds1: list[object] = (
        raw_ds1
        if raw_ds1 is not None
        else [
            None,
            None,
            [rows],
            [[]],
            None,
            [None, typical_range] if typical_range else None,
        ]
    )
    blob = json.dumps(ds1)
    return (
        "<script>AF_initDataCallback("
        f"{{key: 'ds:1', hash: '1', data:{blob}, sideChannel: {{}}}});</script>"
    )


def _make_raw_leg(
    origin: str = "TLV",
    dest: str = "ATH",
    dep_date: list[int] | None = None,
    arr_date: list[int] | None = None,
    dep_hm: list[int | None] | None = None,
    arr_hm: list[int | None] | None = None,
    carrier: str = "GQ",
    flight_no: str = "721",
    carrier_name: str = "SKY express",
) -> list[object]:
    leg: list[object] = [None] * 24
    leg[3] = origin
    leg[6] = dest
    leg[8] = dep_hm if dep_hm is not None else [21, 5]
    leg[10] = arr_hm if arr_hm is not None else [23, 15]
    leg[11] = 130
    leg[17] = "Airbus A320neo"
    leg[20] = dep_date or [2027, 1, 14]
    leg[21] = arr_date or [2027, 1, 14]
    leg[22] = [carrier, flight_no, None, carrier_name]
    return leg


def _make_flight_row(
    legs: list[list[object]],
    price: int,
    token: str | None,
    airline_code: str = "GQ",
) -> list[object]:
    # Real Google ds:1 row layout: row[0] = [airline_code, [airline_names], legs]
    return [[airline_code, ["SKY express"], legs], [[None, price], token]]


def test_build_search_tfs_and_booking_url_one_way_and_round_trip():
    task = _sample_task(destinations=("LHR", "LTN"), earliest_dep_hour=18, latest_dep_hour=23)
    token = build_search_tfs(task)
    raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    assert b"TLV" in raw and b"LHR" in raw and b"LTN" in raw
    assert b"\x40\x12" in raw and b"\x48\x17" in raw  # field 8=18, field 9=23

    # Valid round-trip encodes both departure and return dates.
    rt_ok = _sample_task(
        direction="round_trip",
        departure_date=date(2027, 1, 14),
        return_date=date(2027, 1, 16),
    )
    rt_raw = base64.urlsafe_b64decode(
        build_search_tfs(rt_ok) + "=" * (-len(build_search_tfs(rt_ok)) % 4)
    )
    assert b"2027-01-14" in rt_raw and b"2027-01-16" in rt_raw

    with pytest.raises(ValueError, match="return_date"):
        build_search_tfs(_sample_task(direction="round_trip", return_date=None))

    out_leg = FlightLeg(
        "A3",
        "Aegean",
        "929",
        "TLV",
        "ATH",
        datetime(2027, 1, 14, 21, 0),
        datetime(2027, 1, 14, 23, 10),
        130,
    )
    ret_leg = FlightLeg(
        "A3",
        "Aegean",
        "928",
        "ATH",
        "TLV",
        datetime(2027, 1, 17, 0, 55),
        datetime(2027, 1, 17, 2, 55),
        120,
    )
    rt_url = build_booking_url((out_leg,), return_legs=(ret_leg,), is_one_way=False)
    assert rt_url.startswith("https://www.google.com/travel/flights/booking?tfs=")
    with pytest.raises(ValueError, match="return_legs"):
        build_booking_url((out_leg,), is_one_way=False)


def test_parse_google_ssr_real_layout_midnight_times_currency_and_stops():
    task = _sample_task(currency="USD", max_stops=0)
    # Midnight departure [None, 55] -> 00:55 must parse cleanly (not dropped!).
    midnight_leg = _make_raw_leg(
        origin="ATH", dest="TLV", dep_hm=[None, 55], arr_hm=[2, 55], carrier="A3", flight_no="928"
    )
    usd_row = _make_flight_row([midnight_leg], 79, _make_price_token("USD"), airline_code="A3")
    ils_row = _make_flight_row([_make_raw_leg(flight_no="999")], 290, _make_price_token("ILS"))
    no_tok_row = _make_flight_row([_make_raw_leg(flight_no="888")], 99, None)
    conn_row = _make_flight_row(
        [_make_raw_leg(dest="LCA"), _make_raw_leg(origin="LCA", dest="ATH")],
        65,
        _make_price_token("USD"),
    )
    html = _make_ssr_html([usd_row, ils_row, no_tok_row, conn_row], typical_range=[90, 180])

    quotes, has_ds1, is_throttled = parse_google_ssr_html(html, task)
    assert has_ds1 is True
    assert is_throttled is False
    assert len(quotes) == 1
    q = quotes[0]
    assert q.price == 79.0
    assert q.currency == "USD"
    assert q.typical_min == 90.0
    assert q.legs[0].departure_local == datetime(2027, 1, 14, 0, 55)
    assert q.booking_url.startswith("https://www.google.com/travel/flights/booking?tfs=")

    # Round-trip task must also enforce max_stops=0 on connecting rows.
    rt_task = _sample_task(direction="round_trip", return_date=date(2027, 1, 16), max_stops=0)
    rt_quotes, _, _ = parse_google_ssr_html(_make_ssr_html([conn_row]), rt_task)
    assert rt_quotes == []


async def test_google_ssr_fetcher_blocked_error_response_and_safe_session_reset():
    task = _sample_task()

    # ds:1 ErrorResponse inside HTTP 200 must return status="blocked" (not "empty").
    throttled_html = _make_ssr_html(
        [], raw_ds1=[13, None, [["type.googleapis.com/google.rpc.ErrorResponse", "throttled"]]]
    )

    async def throttled_fetch(url: str, headers: dict[str, str]) -> HttpHtmlResponse:
        del headers
        return HttpHtmlResponse(200, url, throttled_html)

    _, audit_thr = await GoogleSsrFetcher(fetch_html=throttled_fetch).fetch(task)
    assert audit_thr.status == "blocked"

    # Concurrent session reset must NOT close a session while a sibling worker is still in flight.
    @dataclass
    class _FakeResp:
        status_code: int
        url: str
        text: str

    started = asyncio.Event()
    release_sibling = asyncio.Event()
    closed_while_in_flight = False

    class _FakeSession:
        def __init__(self) -> None:
            self.active = 0
            self.closed = False

        async def get(self, url: str, headers: dict[str, str], allow_redirects: bool) -> _FakeResp:
            del headers, allow_redirects
            self.active += 1
            is_first = not started.is_set()
            try:
                if is_first:
                    started.set()
                    await release_sibling.wait()
                    return _FakeResp(200, url, _make_ssr_html([]))
                await started.wait()
                return _FakeResp(429, url, "Too Many Requests")
            finally:
                self.active -= 1

        async def close(self) -> None:
            nonlocal closed_while_in_flight
            if self.active > 0:
                closed_while_in_flight = True
            self.closed = True

    sessions: list[_FakeSession] = []

    def make_session() -> _FakeSession:
        s = _FakeSession()
        sessions.append(s)
        return s

    fetcher = GoogleSsrFetcher(session_factory=make_session)
    t_ath = asyncio.create_task(fetcher.fetch(_sample_task(task_id="a", destinations=("ATH",))))
    t_bud = asyncio.create_task(fetcher.fetch(_sample_task(task_id="b", destinations=("BUD",))))
    _, audit_bud = await t_bud
    assert audit_bud.status == "blocked"
    assert sessions[0].closed is False  # Sibling still in flight!
    release_sibling.set()
    _, audit_ath = await t_ath
    assert audit_ath.status == "empty"
    assert sessions[0].closed is True  # Closed cleanly after sibling finished!
    assert closed_while_in_flight is False
    await fetcher.aclose()


async def test_smart_queue_cooldown_on_final_retry_and_1to1_audits():
    now = 0.0
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now

    async def fake_sleep(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    class _AlwaysBlockedFetcher:
        name = "fake"

        async def fetch(self, task: SearchTask) -> tuple[list[Quote], TaskAudit]:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target="ATH",
                departure_date=task.departure_date.isoformat(),
                status="blocked",
                detail="HTTP 429",
            )

    # Even with max_retries=0, hitting blocked on task 1 must still trigger cooldown for task 2.
    cfg = RateLimitConfig(
        concurrency=1,
        min_interval_seconds=1.0,
        jitter_seconds=0.0,
        cooldown_seconds=60.0,
        max_retries=0,
    )
    _, audits = await run_search_queue(
        [_sample_task(task_id="t1"), _sample_task(task_id="t2", adults=2)],
        _AlwaysBlockedFetcher(),
        cfg,
        clock=fake_clock,
        sleep=fake_sleep,
    )
    assert len(audits) == 2
    assert all(a.status == "blocked" for a in audits)
    assert any(s >= 59.0 for s in sleeps)


async def test_sgsync_retries_locally_without_cooldown_and_escalates_if_persistent():
    task = _sample_task()
    calls = 0

    async def transient_sgsync(url: str, headers: dict[str, str]) -> HttpHtmlResponse:
        nonlocal calls
        del headers
        calls += 1
        if calls == 1:
            return HttpHtmlResponse(200, "https://www.google.com/sgsync?url=x", "<html></html>")
        row = _make_flight_row([_make_raw_leg()], 79, _make_price_token("USD"))
        return HttpHtmlResponse(200, url, _make_ssr_html([row]))

    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    fetcher = GoogleSsrFetcher(fetch_html=transient_sgsync, sleep=fake_sleep)
    quotes, audit = await fetcher.fetch(task)
    assert calls == 2
    assert audit.status == "ok"
    assert len(quotes) == 1
    assert sleeps == [0.5]  # Short local retry, NO 180s global cooldown!

    # Persistent /sgsync across all attempts must escalate to status="blocked".
    pers_calls = 0

    async def persistent_sgsync(url: str, headers: dict[str, str]) -> HttpHtmlResponse:
        nonlocal pers_calls
        del url, headers
        pers_calls += 1
        return HttpHtmlResponse(200, "https://www.google.com/sgsync?url=x", "<html></html>")

    fetcher2 = GoogleSsrFetcher(fetch_html=persistent_sgsync, sleep=fake_sleep)
    _, audit2 = await fetcher2.fetch(task)
    assert pers_calls == 3
    assert audit2.status == "blocked"

