"""Focused unit tests for Phase 3 trip combiner, Option B/A storage, CLI, and notifiers."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from flight_engine.calendar_tasks import generate_pattern_windows
from flight_engine.cli import _derive_dead_weekday_dates, run_engine
from flight_engine.config import BlackoutDateRange, load_baggage_rules, load_profile
from flight_engine.models import (
    CoverageSummary,
    DailyRunReport,
    FlightLeg,
    FullOffer,
    Quote,
    SearchTask,
    TaskAudit,
    TripDeal,
)
from flight_engine.notify import (
    FileAndConsoleNotifier,
    TelegramNotifier,
    render_html_report,
    render_markdown_report,
    render_telegram_messages,
)
from flight_engine.storage import (
    HistoryIntegrityError,
    JsonRunStore,
    NullRunStore,
    build_run_store,
)
from flight_engine.trips import build_trip_deals, build_trip_deals_and_offers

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

    # max_age_days=0 disables negative-cache loading completely even when fresh entries exist.
    assert store_day1.load_dead_weekday_dates("TLV", max_age_days=0) == {}

    # Discovery cache retains airports within TTL and drops expired ones.
    store_day1.save_run(
        report,
        {},
        discovered_airport_dates={"ATH": date(2026, 12, 1), "BLQ": date(2026, 10, 1)},
    )
    assert store_day1.load_discovered_airport_dates("TLV", max_age_days=45) == {
        "ATH": date(2026, 12, 1)
    }
    assert store_day1.load_discovered_airport_dates("TLV", max_age_days=0) == {}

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
            TaskAudit(
                "t1", "outbound", "CLJ", "2026-12-10", "ok", 3, 510.0, airport_quotes={"CLJ": 3}
            ),
            TaskAudit("t2", "return", "BUD", "2026-12-12", "blocked", 0, 200.0, "HTTP 429"),
        ),
        source_counts={"kiwi_graphql": 1, "iaa_gov": 2},
        coverage=CoverageSummary(
            expected_slots=5,
            queried=1,
            empty=1,
            skipped=1,
            failed=1,
            truncated=1,
            skipped_airports=("BRI",),
        ),
    )
    md = render_markdown_report(report)
    assert "[Book Return](https://example.com/ret?a=1&b=2)" in md
    assert "Book Outbound" not in md
    assert "`t2` [blocked]: HTTP 429" in md
    assert "5 expected (queried=1, empty=1, skipped=1, failed=1, truncated=1)" in md
    assert "Completely skipped airports:** BRI" in md

    await FileAndConsoleNotifier(tmp_path).send(report)
    assert (tmp_path / "2026-12-04.md").exists()
    assert (tmp_path / "2026-12-04.html").exists()

    html_doc = render_html_report(report)
    assert "<!DOCTYPE html>" in html_doc
    assert "Cluj & <Napoca>" in html_doc  # JSON-encoded in script payload
    assert "https://example.com/ret?a=1&b=2" in html_doc
    assert "HTTP 429" in html_doc
    assert "Slot Coverage (airport × date × direction × window)" in html_doc
    assert "Completely skipped airports (1)" in html_doc

    # Default Telegram message uses expandable blockquote for coverage.
    full_chunks = render_telegram_messages(report)
    assert len(full_chunks) == 1
    assert "<blockquote expandable>" in full_chunks[0]
    assert "<code>W6 123</code>" in full_chunks[0]
    assert "Book Ret</a>" in full_chunks[0]
    assert "queried=1, empty=1, skipped=1, failed=1, truncated=1" in full_chunks[0]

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
        update={"max_deals_per_destination": 2, "top_deals_limit": 10, "blackout_dates": []}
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


def test_per_weekend_ranking_prevents_far_off_crowding_and_persists_all_offers(tmp_path: Path):
    profile = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={
            "max_deals_per_weekend": 3,
            "max_deals_per_destination": None,
            "top_deals_limit": 4,
            "blackout_dates": [],
        }
    )
    rules = load_baggage_rules(ROOT / "config" / "baggage_rules.toml")
    near_thu = date(2027, 2, 4)
    far_thu = date(2027, 3, 4)
    windows = [
        *generate_pattern_windows(profile, near_thu, max_weekends=1),
        *generate_pattern_windows(profile, far_thu, max_weekends=1),
    ]

    # Near weekend: 4 pricier destinations ($200, $220, $240, $260)
    # Far weekend: 4 much cheaper destinations ($80, $90, $100, $110)
    quotes: list[Quote] = []
    near_specs = [("ATH", 100.0), ("SOF", 110.0), ("BUD", 120.0), ("PRG", 130.0)]
    far_specs = [("ATH", 40.0), ("SOF", 45.0), ("BUD", 50.0), ("PRG", 55.0)]
    for day, specs in ((near_thu, near_specs), (far_thu, far_specs)):
        sat = day + timedelta(days=2)
        for idx, (dest, leg_price) in enumerate(specs):
            quotes.append(
                Quote(
                    "outbound",
                    leg_price,
                    "USD",
                    (
                        _leg(
                            "W6",
                            f"1{idx}",
                            "TLV",
                            dest,
                            datetime(day.year, day.month, day.day, 21, 0),
                            datetime(day.year, day.month, day.day, 23, 30),
                        ),
                    ),
                    "kiwi_graphql",
                    booking_url=f"https://example.com/out/{dest}/{day.isoformat()}",
                )
            )
            quotes.append(
                Quote(
                    "return",
                    leg_price,
                    "USD",
                    (
                        _leg(
                            "W6",
                            f"2{idx}",
                            dest,
                            "TLV",
                            datetime(sat.year, sat.month, sat.day, 20, 0),
                            datetime(sat.year, sat.month, sat.day, 23, 0),
                        ),
                    ),
                    "kiwi_graphql",
                    booking_url=f"https://example.com/ret/{dest}/{sat.isoformat()}",
                )
            )

    deals, all_offers = build_trip_deals_and_offers(profile, rules, windows, quotes)

    # All 8 offers are returned in all_offers (not truncated by top_deals_limit=4).
    assert len(all_offers) == 8
    # Top deals keep 3 cheapest from near weekend first, then 1 from far (top_deals_limit=4).
    assert len(deals) == 4
    assert [d.outbound.departure_local.date() for d in deals] == [
        near_thu,
        near_thu,
        near_thu,
        far_thu,
    ]
    assert [d.total_price for d in deals] == [200.0, 220.0, 240.0, 80.0]

    # Raising top_deals_limit to 10 keeps 3 cheapest from near + 3 cheapest from far = 6.
    deals_10, offers_10 = build_trip_deals_and_offers(
        profile.model_copy(update={"top_deals_limit": 10}), rules, windows, quotes
    )
    assert len(offers_10) == 8
    assert len(deals_10) == 6
    assert [d.total_price for d in deals_10] == [200.0, 220.0, 240.0, 80.0, 90.0, 100.0]

    # Persist both files and verify full-YYYY-MM-DD.json fields + unchanged YYYY-MM-DD.json schema.
    run_day = date(2026, 12, 6)
    store = JsonRunStore(tmp_path, today=run_day)
    report = DailyRunReport(
        run_date=run_day,
        profile_name=profile.name,
        origin="TLV",
        currency="USD",
        discovered_airports=("ATH", "BUD", "PRG", "SOF"),
        iaa_physical_only_airports=(),
        deals=tuple(deals),
        audits=(),
        source_counts={"kiwi_graphql": 4},
    )
    store.save_run(report, {}, full_offers=all_offers)

    top_path = tmp_path / "history" / "2026-12-06.json"
    full_path = tmp_path / "history" / "full-2026-12-06.json"
    assert top_path.exists()
    assert full_path.exists()

    top_data = json.loads(top_path.read_text(encoding="utf-8"))
    assert set(top_data.keys()) == {
        "run_date",
        "profile_name",
        "origin",
        "currency",
        "discovered_airports",
        "iaa_physical_only_airports",
        "deals",
        "audits",
        "source_counts",
        "coverage",
        "source_errors",
    }
    assert len(top_data["deals"]) == 4

    full_data = json.loads(full_path.read_text(encoding="utf-8"))
    assert full_data["offer_count"] == 8
    assert len(full_data["offers"]) == 8
    sample = full_data["offers"][0]
    assert sample["outbound_date"] == "2027-02-04"
    assert sample["return_date"] == "2027-02-06"
    assert sample["destination"] == "ATH"
    assert sample["price"] == 200.0
    assert sample["airline"] == "W6"
    assert sample["outbound_departure"] == "2027-02-04T21:00:00"
    assert sample["outbound_arrival"] == "2027-02-04T23:30:00"
    assert sample["return_departure"] == "2027-02-06T20:00:00"
    assert sample["return_arrival"] == "2027-02-06T23:00:00"
    assert sample["nonstop"] is True
    assert sample["booking_links"]["outbound"] == "https://example.com/out/ATH/2027-02-04"
    assert sample["booking_links"]["return"] == "https://example.com/ret/ATH/2027-02-06"
    assert sample["booking_links"]["round_trip"].startswith(
        "https://www.google.com/travel/flights/booking?tfs="
    )


def test_blackout_dates_drop_overlapping_deals_including_post_midnight_arrival():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={
            "blackout_dates": [
                BlackoutDateRange(start=date(2027, 1, 14), end=date(2027, 1, 24)),
                BlackoutDateRange(start=date(2027, 1, 10), end=date(2027, 1, 10)),
            ]
        }
    )
    rules = load_baggage_rules(ROOT / "config" / "baggage_rules.toml")
    # Pass windows built without blackouts to verify trips.py itself enforces overlap checks.
    unfiltered_windows = generate_pattern_windows(
        profile.model_copy(update={"blackout_dates": []}),
        date(2027, 1, 4),
        max_weekends=4,
    )

    quotes = [
        # Jan 7 -> Jan 10 01:30 arrival (post-midnight return overlaps single-day blackout Jan 10)
        Quote(
            "outbound",
            70.0,
            "USD",
            (
                _leg(
                    "W6", "1", "TLV", "ATH",
                    datetime(2027, 1, 7, 21, 0), datetime(2027, 1, 7, 23, 15),
                ),
            ),
            "kiwi_graphql",
        ),
        Quote(
            "return",
            70.0,
            "USD",
            (
                _leg(
                    "W6", "2", "ATH", "TLV",
                    datetime(2027, 1, 9, 23, 30), datetime(2027, 1, 10, 1, 30),
                ),
            ),
            "kiwi_graphql",
        ),
        # Jan 14 -> Jan 16 (inside 2027-01-14..2027-01-24 blackout)
        Quote(
            "outbound",
            60.0,
            "USD",
            (
                _leg(
                    "W6", "3", "TLV", "ATH",
                    datetime(2027, 1, 14, 21, 0), datetime(2027, 1, 14, 23, 15),
                ),
            ),
            "kiwi_graphql",
        ),
        Quote(
            "return",
            60.0,
            "USD",
            (
                _leg(
                    "W6", "4", "ATH", "TLV",
                    datetime(2027, 1, 16, 20, 0), datetime(2027, 1, 16, 22, 15),
                ),
            ),
            "kiwi_graphql",
        ),
        # Jan 28 -> Jan 30 (outside all blackouts -> must survive)
        Quote(
            "outbound",
            80.0,
            "USD",
            (
                _leg(
                    "W6", "5", "TLV", "ATH",
                    datetime(2027, 1, 28, 21, 0), datetime(2027, 1, 28, 23, 15),
                ),
            ),
            "kiwi_graphql",
        ),
        Quote(
            "return",
            80.0,
            "USD",
            (
                _leg(
                    "W6", "6", "ATH", "TLV",
                    datetime(2027, 1, 30, 20, 0), datetime(2027, 1, 30, 22, 15),
                ),
            ),
            "kiwi_graphql",
        ),
    ]

    deals, all_offers = build_trip_deals_and_offers(profile, rules, unfiltered_windows, quotes)
    assert len(deals) == 1
    assert len(all_offers) == 1
    assert deals[0].outbound.departure_local.date() == date(2027, 1, 28)


def test_storage_never_overwrites_or_deletes_earlier_day_history(tmp_path: Path):
    day1 = date(2026, 12, 1)
    day2 = date(2026, 12, 2)

    def _report(d: date) -> DailyRunReport:
        return DailyRunReport(
            run_date=d,
            profile_name="tlv-europe-weekends",
            origin="TLV",
            currency="USD",
            discovered_airports=("ATH",),
            iaa_physical_only_airports=(),
            deals=(),
            audits=(),
            source_counts={"kiwi_graphql": 1},
        )

    offer = FullOffer(
        outbound_date=date(2027, 2, 4),
        return_date=date(2027, 2, 6),
        destination="ATH",
        destination_city="Athens",
        destination_airports=("ATH",),
        price=150.0,
        currency="USD",
        airline="W6",
        outbound_airline="W6",
        return_airline="W6",
        outbound_flight_number="1",
        return_flight_number="2",
        outbound_departure=datetime(2027, 2, 4, 21, 0),
        outbound_arrival=datetime(2027, 2, 4, 23, 15),
        return_departure=datetime(2027, 2, 6, 20, 0),
        return_arrival=datetime(2027, 2, 6, 22, 15),
        nonstop=True,
        booking_links={"outbound": "https://example.com/o", "return": "https://example.com/r"},
        pattern_name="thu-eve-to-sat-night",
        usable_hours=44.8,
        score=0.75,
    )

    store_d1 = JsonRunStore(tmp_path, today=day1)
    store_d1.save_run(_report(day1), {}, full_offers=[offer])

    d1_top = tmp_path / "history" / "2026-12-01.json"
    d1_full = tmp_path / "history" / "full-2026-12-01.json"
    d1_top_bytes = d1_top.read_bytes()
    d1_full_bytes = d1_full.read_bytes()

    # Day 2 run succeeds and leaves Day 1 files completely intact.
    store_d2 = JsonRunStore(tmp_path, today=day2)
    store_d2.save_run(_report(day2), {}, full_offers=[offer])
    assert d1_top.read_bytes() == d1_top_bytes
    assert d1_full.read_bytes() == d1_full_bytes
    assert (tmp_path / "history" / "2026-12-02.json").exists()
    assert (tmp_path / "history" / "full-2026-12-02.json").exists()

    # Same-day re-run on Day 2 is allowed while Day 1 remains untouched.
    store_d2.save_run(_report(day2), {}, full_offers=[])
    assert d1_top.read_bytes() == d1_top_bytes
    assert d1_full.read_bytes() == d1_full_bytes

    # Attempting to overwrite Day 1 from Day 2 MUST fail loudly and leave Day 1 untouched.
    with pytest.raises(HistoryIntegrityError, match="Refusing to overwrite"):
        store_d2.save_run(_report(day1), {}, full_offers=[])
    assert d1_top.read_bytes() == d1_top_bytes
    assert d1_full.read_bytes() == d1_full_bytes

    # Even if today == day1, day2 already exists on disk -> still refuses to overwrite day1.
    with pytest.raises(HistoryIntegrityError, match="Refusing to overwrite"):
        store_d1.save_run(_report(day1), {}, full_offers=[])
    assert d1_top.read_bytes() == d1_top_bytes

    # Calling save_run without full_offers creates YYYY-MM-DD.json only, not full-YYYY-MM-DD.json.
    day3 = date(2026, 12, 3)
    JsonRunStore(tmp_path, today=day3).save_run(_report(day3), {})
    assert (tmp_path / "history" / "2026-12-03.json").exists()
    assert not (tmp_path / "history" / "full-2026-12-03.json").exists()


def test_multileg_mixed_airline_full_offer_and_global_fallback_ranking():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={
            "max_stops": 1,
            "max_deals_per_weekend": 0,  # Normalized to None -> global ranking fallback
            "max_deals_per_destination": None,
            "blackout_dates": [],
        }
    )
    rules = load_baggage_rules(ROOT / "config" / "baggage_rules.toml")
    windows = generate_pattern_windows(profile, date(2027, 2, 4), max_weekends=1)

    # 2-leg outbound (TLV -> VIE -> LHR) + 1-leg mixed-airline return from LGW (metro LON)
    out_q = Quote(
        "outbound",
        90.0,
        "USD",
        (
            _leg(
                "OS", "858", "TLV", "VIE",
                datetime(2027, 2, 4, 20, 30), datetime(2027, 2, 4, 23, 20),
            ),
            _leg(
                "OS", "451", "VIE", "LHR",
                datetime(2027, 2, 5, 0, 30), datetime(2027, 2, 5, 2, 0),
            ),
        ),
        "kiwi_graphql",
        booking_url="https://example.com/out-lon",
    )
    ret_q = Quote(
        "return",
        80.0,
        "USD",
        (
            _leg(
                "U2", "2083", "LGW", "TLV",
                datetime(2027, 2, 6, 19, 0), datetime(2027, 2, 7, 1, 50),
            ),
        ),
        "kiwi_graphql",
        booking_url="https://example.com/ret-lon",
    )

    deals, all_offers = build_trip_deals_and_offers(profile, rules, windows, [out_q, ret_q])
    assert len(deals) == 1
    assert len(all_offers) == 1
    offer = all_offers[0]
    assert offer.nonstop is False
    assert offer.destination == "LHR"  # Final destination, NOT layover VIE
    assert offer.destination_city == "London"
    assert offer.destination_airports == ("LGW", "LHR")
    assert offer.airline == "OS/U2"
    assert offer.outbound_airline == "OS"
    assert offer.return_airline == "U2"
    assert offer.outbound_arrival == datetime(2027, 2, 5, 2, 0)
    assert offer.return_arrival == datetime(2027, 2, 7, 1, 50)
    assert offer.booking_links["outbound"] == "https://example.com/out-lon"
    assert offer.booking_links["return"] == "https://example.com/ret-lon"
    assert offer.booking_links["round_trip"].startswith(
        "https://www.google.com/travel/flights/booking?tfs="
    )


def test_per_weekend_prefers_distinct_metros_before_repeating_same_city():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={
            "max_deals_per_weekend": 2,
            "max_deals_per_destination": 2,
            "top_deals_limit": 10,
            "blackout_dates": [],
        }
    )
    rules = load_baggage_rules(ROOT / "config" / "baggage_rules.toml")
    windows = generate_pattern_windows(profile, date(2027, 2, 4), max_weekends=1)

    # Two cheaper Athens patterns (Thu->Sat $100, Thu->Sun $110) + one Sofia ($140).
    # Pass 1 should pick Athens ($100) + Sofia ($140) for distinct cities on the weekend.
    quotes = [
        Quote(
            "outbound",
            50.0,
            "USD",
            (
                _leg(
                    "W6", "1", "TLV", "ATH",
                    datetime(2027, 2, 4, 21, 0), datetime(2027, 2, 4, 23, 15),
                ),
            ),
            "kiwi_graphql",
        ),
        Quote(
            "return",
            50.0,
            "USD",
            (
                _leg(
                    "W6", "2", "ATH", "TLV",
                    datetime(2027, 2, 6, 20, 0), datetime(2027, 2, 6, 22, 15),
                ),
            ),
            "kiwi_graphql",
        ),
        Quote(
            "return",
            60.0,
            "USD",
            (
                _leg(
                    "W6", "3", "ATH", "TLV",
                    datetime(2027, 2, 7, 20, 0), datetime(2027, 2, 7, 22, 15),
                ),
            ),
            "kiwi_graphql",
        ),
        Quote(
            "outbound",
            70.0,
            "USD",
            (
                _leg(
                    "W6", "4", "TLV", "SOF",
                    datetime(2027, 2, 4, 21, 0), datetime(2027, 2, 4, 23, 30),
                ),
            ),
            "kiwi_graphql",
        ),
        Quote(
            "return",
            70.0,
            "USD",
            (
                _leg(
                    "W6", "5", "SOF", "TLV",
                    datetime(2027, 2, 6, 20, 0), datetime(2027, 2, 6, 22, 30),
                ),
            ),
            "kiwi_graphql",
        ),
    ]
    deals, all_offers = build_trip_deals_and_offers(profile, rules, windows, quotes)
    assert len(all_offers) == 3
    assert [d.destination_city for d in deals] == ["Athens", "Sofia"]


def test_combined_round_trip_booking_link_in_deals_and_notifications():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={"blackout_dates": []}
    )
    rules = load_baggage_rules(ROOT / "config" / "baggage_rules.toml")
    windows = generate_pattern_windows(profile, date(2027, 2, 4), max_weekends=1)

    out_q = Quote(
        "outbound",
        90.0,
        "USD",
        (
            _leg(
                "W6", "1560", "TLV", "WAW",
                datetime(2027, 2, 4, 21, 0), datetime(2027, 2, 4, 23, 55),
            ),
        ),
        "google_ssr",
        booking_url="https://www.google.com/travel/flights/booking?tfs=OUT&hl=en&gl=US&curr=USD",
    )
    ret_q = Quote(
        "return",
        110.0,
        "USD",
        (
            _leg(
                "LO", "151", "WAW", "TLV",
                datetime(2027, 2, 6, 23, 0), datetime(2027, 2, 7, 3, 45),
            ),
        ),
        "google_ssr",
        booking_url="https://www.google.com/travel/flights/booking?tfs=RET&hl=en&gl=US&curr=USD",
    )

    deals, all_offers = build_trip_deals_and_offers(profile, rules, windows, [out_q, ret_q])
    assert len(deals) == 1
    d = deals[0]
    labels = [label for label, _ in d.booking_links]
    assert labels == ["Round-Trip", "Outbound", "Return"]
    rt_url = d.booking_links[0][1]
    assert rt_url.startswith("https://www.google.com/travel/flights/booking?tfs=")
    assert "&gl=US&curr=USD" in rt_url
    assert all_offers[0].booking_links["round_trip"] == rt_url

    report = DailyRunReport(
        run_date=date(2026, 12, 9),
        profile_name=profile.name,
        origin="TLV",
        currency="USD",
        discovered_airports=("WAW",),
        iaa_physical_only_airports=(),
        deals=tuple(deals),
        audits=(),
        source_counts={"google_ssr": 1},
    )
    tg = render_telegram_messages(report)[0]
    assert "Book Trip</a> · <a href=" in tg
    assert "Book Out</a>" in tg
    assert "Book Ret</a>" in tg

    md = render_markdown_report(report)
    assert f"[Book Round-Trip]({rt_url})" in md

    html_doc = render_html_report(report)
    assert '"label": "Book Trip"' in html_doc


def test_round_trip_quote_beats_expensive_one_way_sum_and_tie_breaks_equal_price():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={"blackout_dates": []}
    )
    rules = load_baggage_rules(ROOT / "config" / "baggage_rules.toml")
    windows = generate_pattern_windows(profile, date(2027, 2, 1), max_weekends=1)

    out_leg = _leg(
        "LY", "541", "TLV", "ATH",
        datetime(2027, 2, 4, 21, 0), datetime(2027, 2, 4, 23, 15),
    )
    ret_leg = _leg(
        "LY", "542", "ATH", "TLV",
        datetime(2027, 2, 7, 0, 55), datetime(2027, 2, 7, 2, 55),
    )

    # One-way sum is $250 + $250 = $500 (over $350 budget), but packaged RT is $220!
    ow_out = Quote("outbound", 250.0, "USD", (out_leg,), "kiwi_graphql", booking_url="https://example.com/o")
    ow_ret = Quote("return", 250.0, "USD", (ret_leg,), "kiwi_graphql", booking_url="https://example.com/r")
    rt_q = Quote(
        "round_trip",
        220.0,
        "USD",
        (out_leg,),
        "kiwi_graphql",
        typical_min=260.0,
        typical_max=340.0,
        booking_url="https://www.google.com/travel/flights/booking?tfs=RT&hl=en&gl=IL&curr=USD",
        return_legs=(ret_leg,),
    )

    deals, all_offers = build_trip_deals_and_offers(profile, rules, windows, [ow_out, ow_ret, rt_q])
    assert len(deals) == 1
    d = deals[0]
    assert d.total_price == 220.0
    assert d.is_separate_tickets is False
    assert d.fx_warning == ""
    assert d.booking_links == (
        ("Round-Trip", "https://www.google.com/travel/flights/booking?tfs=RT&hl=en&gl=IL&curr=USD"),
    )
    # Typical mid is (260+340)/2 = 300 -> (300 - 220) / 300 = 26.7% (not doubled!)
    assert d.typical_savings_pct == 26.7
    assert all_offers[0].booking_links == {
        "round_trip": "https://www.google.com/travel/flights/booking?tfs=RT&hl=en&gl=IL&curr=USD"
    }

    # Equal-price tie-breaker: $110 + $110 one-way vs $220 packaged RT -> packaged RT wins!
    ow_out_eq = Quote("outbound", 110.0, "USD", (out_leg,), "kiwi_graphql", booking_url="https://example.com/o")
    ow_ret_eq = Quote("return", 110.0, "USD", (ret_leg,), "kiwi_graphql", booking_url="https://example.com/r")
    deals_eq, _ = build_trip_deals_and_offers(profile, rules, windows, [ow_out_eq, ow_ret_eq, rt_q])
    assert len(deals_eq) == 1
    assert deals_eq[0].is_separate_tickets is False
    assert [label for label, _ in deals_eq[0].booking_links] == ["Round-Trip"]

    # Mixed-airline RT quote from Kiwi still marks separate tickets and exposes all 3 links.
    ret_mixed = _leg(
        "A3", "928", "ATH", "TLV",
        datetime(2027, 2, 7, 0, 55), datetime(2027, 2, 7, 2, 55),
    )
    rt_mixed = Quote(
        "round_trip",
        190.0,
        "USD",
        (out_leg,),
        "kiwi_graphql",
        booking_url="https://www.google.com/travel/flights/booking?tfs=MIX&hl=en&gl=IL&curr=USD",
        return_legs=(ret_mixed,),
    )
    deals_mix, _ = build_trip_deals_and_offers(profile, rules, windows, [rt_mixed])
    assert len(deals_mix) == 1
    assert deals_mix[0].is_separate_tickets is True
    assert [label for label, _ in deals_mix[0].booking_links] == [
        "Round-Trip",
        "Outbound",
        "Return",
    ]


def _report_with_source_errors() -> DailyRunReport:
    return DailyRunReport(
        run_date=date(2026, 12, 10),
        profile_name="p",
        origin="TLV",
        currency="USD",
        discovered_airports=("ATH",),
        iaa_physical_only_airports=(),
        deals=(),
        audits=(),
        source_counts={"kiwi_graphql": 1, "iaa_gov": 0},
        source_errors={"iaa_gov": "RuntimeError: network down"},
    )


def test_source_errors_saved_in_history_json_and_markdown(tmp_path: Path):
    store = JsonRunStore(tmp_path, today=date(2026, 12, 10))
    report = _report_with_source_errors()
    store.save_run(report, {})
    saved = json.loads((tmp_path / "history" / "2026-12-10.json").read_text(encoding="utf-8"))
    assert saved["source_errors"] == {"iaa_gov": "RuntimeError: network down"}
    assert "RuntimeError: network down" in render_markdown_report(report)


@pytest.mark.asyncio
async def test_run_engine_propagates_failing_source_into_source_errors(monkeypatch):
    import flight_engine.cli as cli_mod
    from flight_engine.models import RouteHint
    from flight_engine.sources import discover_all_routes

    class _OkSource:
        name = "kiwi_graphql"

        async def discover(self, origin: str, horizon_days: int):
            return [RouteHint("ATH", "kiwi_graphql")]

    class _FailingSource:
        name = "iaa_gov"

        async def discover(self, origin: str, horizon_days: int):
            raise RuntimeError("network down")

    async def fake_discover(profile, cached_airports=None):
        return await discover_all_routes(profile, sources=[_OkSource(), _FailingSource()])

    monkeypatch.setattr(cli_mod, "discover_all_routes", fake_discover)
    report = await run_engine(
        ROOT / "config" / "tlv_europe.toml",
        ROOT / "config" / "baggage_rules.toml",
        dry_run=True,
        send_telegram=False,
    )
    assert report.source_counts["iaa_gov"] == 0
    assert report.source_errors == {"iaa_gov": "RuntimeError: network down"}
