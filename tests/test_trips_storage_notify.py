"""Focused unit tests for Phase 3 trip combiner, Option B/A storage, CLI, and notifiers."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from flight_engine.calendar_tasks import generate_pattern_windows
from flight_engine.cli import _derive_dead_weekday_dates, run_engine
from flight_engine.config import load_baggage_rules, load_profile
from flight_engine.models import DailyRunReport, FlightLeg, Quote, SearchTask, TaskAudit, TripDeal
from flight_engine.notify import (
    FileAndConsoleNotifier,
    TelegramNotifier,
    render_html_report,
    render_markdown_report,
    render_telegram_messages,
)
from flight_engine.storage import JsonRunStore, NullRunStore, build_run_store
from flight_engine.trips import build_trip_deals

ROOT = Path(__file__).resolve().parents[1]


def _leg(
    carrier: str,
    fno: str,
    orig: str,
    dest: str,
    dep: datetime,
    arr: datetime,
    dur: int = 130,
) -> FlightLeg:
    return FlightLeg(carrier, carrier, fno, orig, dest, dep, arr, dur)


def test_build_trip_deals_mixed_airlines_dst_baggage_and_link_labels():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    rules = load_baggage_rules(ROOT / "config" / "baggage_rules.toml")
    # March 25–28, 2027 crosses Israel DST (Mar 26) before EU DST (Mar 28)!
    windows = generate_pattern_windows(profile, date(2027, 3, 22), max_weekends=1)

    out_ath = Quote(
        direction="outbound",
        price=75.0,
        currency="USD",
        legs=(
            _leg(
                "W6", "123", "TLV", "ATH",
                datetime(2027, 3, 25, 21, 0), datetime(2027, 3, 25, 23, 15),
            ),
        ),
        source="google_ssr",
        typical_min=110.0,
        typical_max=190.0,
        booking_url="",  # Missing outbound URL must NOT mislabel return URL as Outbound!
    )
    # Post-midnight return Sunday Mar 28 00:55 ATH (still EET UTC+2, switches at 03:00!)
    ret_ath = Quote(
        direction="return",
        price=85.0,
        currency="USD",
        legs=(
            _leg(
                "A3", "928", "ATH", "TLV",
                datetime(2027, 3, 28, 0, 55), datetime(2027, 3, 28, 2, 55),
            ),
        ),
        source="google_ssr",
        typical_min=100.0,
        typical_max=180.0,
        booking_url="https://www.google.com/travel/flights/booking?tfs=RET1",
    )
    # Over-budget return ($300 + $75 = $375 > $350) must be excluded.
    ret_expensive = Quote(
        direction="return",
        price=300.0,
        currency="USD",
        legs=(
            _leg(
                "LY", "542", "ATH", "TLV",
                datetime(2027, 3, 27, 22, 0), datetime(2027, 3, 28, 0, 10),
            ),
        ),
        source="google_ssr",
    )

    deals = build_trip_deals(profile, rules, windows, [out_ath, ret_ath, ret_expensive])
    assert len(deals) == 1
    d = deals[0]
    assert d.destination_city == "Athens"
    assert d.total_price == 160.0
    assert d.usable_hours == 49.7  # Thu 23:15 EET -> Sun 00:55 EET = 49h40m
    assert d.booking_links == (("Return", "https://www.google.com/travel/flights/booking?tfs=RET1"),)

    # In cabin_bag mode with USD, W6 adds $35 -> $195.
    cabin_usd = profile.model_copy(update={"baggage": "cabin_bag"})
    assert build_trip_deals(cabin_usd, rules, windows, [out_ath, ret_ath])[0].total_price == 195.0

    # In cabin_bag mode with non-USD currency (EUR), USD fee is NOT blindly added to EUR price.
    cabin_eur = profile.model_copy(update={"baggage": "cabin_bag", "currency": "EUR"})
    out_eur = Quote(**{**out_ath.__dict__, "currency": "EUR"})
    ret_eur = Quote(**{**ret_ath.__dict__, "currency": "EUR"})
    eur_deal = build_trip_deals(cabin_eur, rules, windows, [out_eur, ret_eur])[0]
    assert eur_deal.total_price == 160.0
    assert "not added" in eur_deal.baggage_note


def test_storage_per_entry_expiry_origin_scope_and_option_a(tmp_path: Path):
    profile_b = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={"save_history": True, "data_dir": str(tmp_path)}
    )
    store_day1 = JsonRunStore(tmp_path, today=date(2026, 12, 1))
    report = DailyRunReport(
        run_date=date(2026, 12, 1),
        profile_name=profile_b.name,
        origin="TLV",
        currency="USD",
        discovered_airports=("ATH", "BUD"),
        iaa_physical_only_airports=("RHO",),
        deals=(),
        audits=(TaskAudit("t1", "outbound", "ATH", "2027-01-14", "ok", 2, 500.0),),
        source_counts={"kiwi_graphql": 2},
    )
    # Save one old entry (Nov 20) and one fresh entry (Dec 1)
    store_day1.save_run(report, {"BUD": {2: date(2026, 11, 20), 5: date(2026, 12, 1)}})

    # Loading on Dec 1 with max_age_days=7 drops Nov 20 (11 days old) and keeps Dec 1!
    loaded = store_day1.load_dead_weekday_dates("TLV", max_age_days=7)
    assert loaded == {"BUD": {5: date(2026, 12, 1)}}

    # Different origin does NOT reuse TLV's cache.
    assert store_day1.load_dead_weekday_dates("JFK", max_age_days=7) == {}

    # Option A (save_history=False) uses NullRunStore and writes nothing.
    opt_a_dir = tmp_path / "opt_a"
    null_store = build_run_store(
        profile_b.model_copy(update={"save_history": False, "data_dir": str(opt_a_dir)})
    )
    assert isinstance(null_store, NullRunStore)
    null_store.save_run(report, {"BUD": {2: date(2026, 12, 1)}})
    assert not opt_a_dir.exists()


def test_derive_dead_weekdays_does_not_poison_on_partial_blocked_tasks():
    t_post = SearchTask(
        "t_post", "return", ("BUD",), ("TLV",), date(2026, 12, 13), None, 0, 6, "BUD"
    )
    t_eve = SearchTask(
        "t_eve", "return", ("BUD",), ("TLV",), date(2026, 12, 13), None, 16, 23, "BUD"
    )
    # Post-midnight empty + evening blocked -> Sunday (6) MUST NOT be marked dead!
    audits = [
        TaskAudit("t_post", "return", "BUD", "2026-12-13", "empty"),
        TaskAudit("t_eve", "return", "BUD", "2026-12-13", "blocked", detail="HTTP 429"),
    ]
    res = _derive_dead_weekday_dates([t_post, t_eve], audits, {}, date(2026, 12, 4))
    assert res == {}

    # When BOTH tasks on Sunday are empty, Sunday is marked dead with run_date.
    audits_all_empty = [
        TaskAudit("t_post", "return", "BUD", "2026-12-13", "empty"),
        TaskAudit("t_eve", "return", "BUD", "2026-12-13", "empty"),
    ]
    res2 = _derive_dead_weekday_dates([t_post, t_eve], audits_all_empty, {}, date(2026, 12, 4))
    assert res2 == {"BUD": {6: date(2026, 12, 4)}}


async def test_cli_rejects_non_positive_caps():
    cfg = ROOT / "config" / "tlv_europe.toml"
    bag = ROOT / "config" / "baggage_rules.toml"
    with pytest.raises(ValueError, match="max_tasks"):
        await run_engine(cfg, bag, max_tasks=-5)
    with pytest.raises(ValueError, match="max_weekends"):
        await run_engine(cfg, bag, max_weekends=0)


async def test_markdown_and_telegram_deals_escaping_and_oversized_chunking(tmp_path: Path):
    deal = TripDeal(
        pattern_name="thu-eve-to-sat-night",
        destination_city="Cluj & <Napoca>",
        destination_airports=("CLJ",),
        outbound=_leg(
            "W6", "123", "TLV", "CLJ",
            datetime(2026, 12, 10, 21, 0), datetime(2026, 12, 10, 23, 30),
        ),
        inbound=_leg(
            "W6", "124", "CLJ", "TLV",
            datetime(2026, 12, 12, 20, 0), datetime(2026, 12, 12, 22, 30),
        ),
        total_price=140.0,
        currency="USD",
        usable_hours=44.5,
        score=0.82,
        is_separate_tickets=True,
        is_mixed_airlines=False,
        is_different_airports=False,
        tolerance_minutes_used=0,
        booking_links=(("Return", "https://example.com/ret?a=1&b=2"),),
        baggage_note="Personal item included",
        typical_savings_pct=25.0,
    )
    report = DailyRunReport(
        run_date=date(2026, 12, 4),
        profile_name="tlv-europe-weekends",
        origin="TLV",
        currency="USD",
        discovered_airports=("CLJ", "RHO"),
        iaa_physical_only_airports=("RHO",),
        deals=(deal,),
        audits=(
            TaskAudit("t1", "outbound", "CLJ", "2026-12-10", "ok", 3, 510.0),
            TaskAudit("t2", "return", "BUD", "2026-12-12", "blocked", 0, 200.0, "HTTP 429"),
        ),
        source_counts={"kiwi_graphql": 1, "iaa_gov": 2},
    )
    md = render_markdown_report(report)
    assert "[Book Return](https://example.com/ret?a=1&b=2)" in md
    assert "Book Outbound" not in md
    assert "`t2` [blocked]: HTTP 429" in md

    await FileAndConsoleNotifier(tmp_path).send(report)
    assert (tmp_path / "2026-12-04.md").exists()
    assert (tmp_path / "2026-12-04.html").exists()

    html_doc = render_html_report(report)
    assert "<!DOCTYPE html>" in html_doc
    assert "Cluj & <Napoca>" in html_doc  # JSON-encoded in script payload
    assert "https://example.com/ret?a=1&b=2" in html_doc
    assert "HTTP 429" in html_doc

    # Default Telegram message uses expandable blockquote for coverage.
    full_chunks = render_telegram_messages(report)
    assert len(full_chunks) == 1
    assert "<blockquote expandable>" in full_chunks[0]
    assert "<code>W6 123</code>" in full_chunks[0]
    assert "Book Ret</a>" in full_chunks[0]

    # Even with tiny max_chars=120, oversized deal blocks split cleanly and escape HTML.
    chunks = render_telegram_messages(report, max_chars=120)
    assert len(chunks) >= 2
    assert all(len(c) <= 120 for c in chunks)
    joined = "\n".join(chunks)
    assert "Cluj &amp; &lt;Napoca&gt;" in joined

    sent_messages: list[dict[str, object]] = []
    sent_documents: list[tuple[str, bytes]] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sendMessage"):
            sent_messages.append(json.loads(request.content))
        elif request.url.path.endswith("/sendDocument"):
            sent_documents.append((request.url.path, request.content))
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as client:
        tg = TelegramNotifier(bot_token="123:ABC", chat_id="999", client=client)
        await tg.send(report)
    assert len(sent_messages) >= 1
    assert sent_messages[0]["chat_id"] == "999"
    assert len(sent_documents) == 1
    assert b"flight-deals-2026-12-04.html" in sent_documents[0][1]
    assert b"<!DOCTYPE html>" in sent_documents[0][1]


def test_build_trip_deals_caps_per_destination_metro():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={"max_deals_per_destination": 2, "top_deals_limit": 10}
    )
    rules = load_baggage_rules(ROOT / "config" / "baggage_rules.toml")
    windows = generate_pattern_windows(profile, date(2027, 1, 4), max_weekends=3)

    # 3 cheap weekends to Rome (mixing FCO & CIA under metro ROM) + 1 pricier weekend to Prague.
    quotes: list[Quote] = []
    for idx, thu_day in enumerate((date(2027, 1, 7), date(2027, 1, 14), date(2027, 1, 21))):
        sat_day = thu_day + timedelta(days=2)
        airport = "FCO" if idx < 2 else "CIA"
        quotes.append(
            Quote(
                "outbound",
                50.0 + idx,
                "USD",
                (
                    _leg(
                        "W4",
                        f"10{idx}",
                        "TLV",
                        airport,
                        datetime(thu_day.year, thu_day.month, thu_day.day, 21, 0),
                        datetime(thu_day.year, thu_day.month, thu_day.day, 23, 30),
                    ),
                ),
                "kiwi_graphql",
            )
        )
        quotes.append(
            Quote(
                "return",
                50.0 + idx,
                "USD",
                (
                    _leg(
                        "W4",
                        f"20{idx}",
                        airport,
                        "TLV",
                        datetime(sat_day.year, sat_day.month, sat_day.day, 20, 0),
                        datetime(sat_day.year, sat_day.month, sat_day.day, 23, 30),
                    ),
                ),
                "kiwi_graphql",
            )
        )

    quotes.extend(
        [
            Quote(
                "outbound",
                120.0,
                "USD",
                (
                    _leg(
                        "QS",
                        "1",
                        "TLV",
                        "PRG",
                        datetime(2027, 1, 7, 21, 0),
                        datetime(2027, 1, 7, 23, 50),
                    ),
                ),
                "kiwi_graphql",
            ),
            Quote(
                "return",
                120.0,
                "USD",
                (
                    _leg(
                        "QS",
                        "2",
                        "PRG",
                        "TLV",
                        datetime(2027, 1, 9, 20, 0),
                        datetime(2027, 1, 9, 23, 50),
                    ),
                ),
                "kiwi_graphql",
            ),
        ]
    )

    deals = build_trip_deals(profile, rules, windows, quotes)
    cities = [d.destination_city for d in deals]
    assert cities.count("Rome") == 2
    assert cities.count("Prague") == 1
    assert len(deals) == 3

    # Setting max_deals_per_destination=None disables the cap.
    uncapped = profile.model_copy(update={"max_deals_per_destination": None})
    assert len(build_trip_deals(uncapped, rules, windows, quotes)) == 4
