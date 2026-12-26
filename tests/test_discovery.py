from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

from flight_engine.calendar_tasks import build_search_tasks
from flight_engine.config import load_baggage_rules, load_profile
from flight_engine.models import FlightLeg, Quote, RouteHint, TaskAudit
from flight_engine.queue_runner import run_search_queue

P = load_profile(Path("config/tlv_europe.toml"))
RULES = load_baggage_rules(Path("config/baggage_rules.toml"))
MON = date(2027, 4, 5)


def test_shared_days():
    tasks, _ = build_search_tasks(P, [RouteHint("PRG", "test")], MON)
    slots = [(t.direction, t.departure_date) for t in tasks]
    assert ("outbound", MON) in slots
    assert len(set(slots)) == len(tasks)
    assert all(t.earliest_dep_hour == 0 and t.latest_dep_hour == 23 for t in tasks)
    assert not any(
        t.departure_date > MON + timedelta(days=8)
        for t in build_search_tasks(P, [RouteHint("PRG", "test")], MON, max_weekends=1)[0]
    )


async def test_shared_queue():
    task = build_search_tasks(P, [RouteHint("PRG", "test")], MON)[0][0]
    calls = []

    class Provider:
        name = "test"

        async def fetch(self, task):
            calls.append(task)
            return [], TaskAudit(
                task.task_id, task.direction, "PRG", str(task.departure_date), "empty"
            )

    stats = {}
    _, audits = await run_search_queue(
        [task, replace(task, task_id="alias"), replace(task, task_id="other", adults=2)],
        Provider(),
        P.rate_limit,
        stats=stats,
    )
    assert len(calls) == 2 and len(audits) == 3 and stats["cache_hits"] == 1


def test_overnight_and_history_thresholds(tmp_path):
    from flight_engine.intelligence import Discovery, work_impact

    thu = datetime(2027, 4, 8, 19)
    sun = datetime(2027, 4, 11, 5)
    impact = work_impact(thu, sun)
    assert impact["vacation_days"] == 0 and impact["leave_work_early"]
    assert work_impact(thu, sun + timedelta(minutes=1))["late_for_work"]
    scan = Discovery(P.model_copy(update={"data_dir": str(tmp_path)}), MON)

    def compare(price):
        return scan.compare("PRG", "PRG", thu, sun, price)["exceptional_reason"]

    assert compare(151) is None
    assert compare(150) == "under_threshold"
    key = next(iter(scan.prices))
    scan.history[key] = [600] * 6
    assert compare(300) is None
    scan.history[key].append(600)
    assert compare(480) == "new_low" and compare(481) is None
    scan.history[key] = [1000] * 7
    assert compare(500) == "discount" and compare(501) is None


def test_exceptional_not_hidden_by_weekend_cap(tmp_path):
    from flight_engine.intelligence import Discovery
    from flight_engine.trips import build_trip_deals_and_offers

    p = P.model_copy(update={"max_deals_per_destination": 1, "data_dir": str(tmp_path)})
    quotes = pair(MON, 80) + pair(MON + timedelta(days=3), 150, 21, 2)
    windows = build_search_tasks(p, [], MON)[1]
    deals, _ = build_trip_deals_and_offers(p, RULES, windows, quotes, discovery=Discovery(p, MON))
    assert [d.insights["match"] for d in deals] == ["exact", "exceptional"]


def pair(day, price, hour=10, nights=3, airport="PRG"):
    start = datetime.combine(day, datetime.min.time()).replace(hour=hour)
    back = (start + timedelta(days=nights)).replace(hour=20)
    return [
        Quote(
            direction,
            price / 2,
            "USD",
            (FlightLeg("W6", "Wizz", number, a, b, dep, dep + timedelta(hours=3), 180),),
            "test",
        )
        for direction, number, a, b, dep in [
            ("outbound", "123", "TLV", airport, start),
            ("return", "456", airport, "TLV", back),
        ]
    ]


def test_history_and_weekdays(tmp_path):
    from flight_engine.intelligence import Discovery
    from flight_engine.trips import build_trip_deals_and_offers

    p = P.model_copy(update={"data_dir": str(tmp_path)})
    scan = Discovery(p, MON - timedelta(days=1))

    def run(price):
        return build_trip_deals_and_offers(p, RULES, [], pair(MON, price), discovery=scan)[0]

    assert not run(700) and 700 in scan.prices.values()
    assert not run(151)
    (deal,) = run(150)
    assert deal.insights["match"] == "exceptional" and deal.insights["vacation_days"] == 4
    scan.history = {key: [700] * 7 for key in scan.prices}
    assert run(420)[0].insights["discount_pct"] == 40
    assert not run(501)


def test_global_and_flex(tmp_path):
    from flight_engine.intelligence import Discovery
    from flight_engine.trips import build_trip_deals_and_offers

    p = P.model_copy(update={"top_deals_limit": 1, "data_dir": str(tmp_path)})
    scan = Discovery(p, MON)
    windows = build_search_tasks(p, [], MON)[1]
    deals, offers = build_trip_deals_and_offers(
        p,
        RULES,
        windows,
        pair(MON + timedelta(days=3), 240, 19, 2) + pair(MON + timedelta(days=17), 120, 21, 2),
        discovery=scan,
    )
    assert deals[0].total_price == 120 and deals[0].insights["match"] == "exact"
    assert offers[0].insights["match"] == "flexible" and offers[0].insights["deviations"]


async def test_daily_run(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from flight_engine import cli
    from flight_engine.intelligence import Discovery

    p = P.model_copy(
        update={
            "data_dir": str(tmp_path),
            "report_dir": str(tmp_path / "reports"),
            "direct_airlines": [],
            "rt_sample_nights": [],
        }
    )
    p.rate_limit = P.rate_limit.model_copy(update={"min_interval_seconds": 0, "jitter_seconds": 0})

    class Day(date):
        @classmethod
        def today(cls):
            return MON - timedelta(days=1)

    async def routes(*args, **kwargs):
        return SimpleNamespace(
            airports=("PRG",),
            hints=[RouteHint("PRG", "test")],
            source_counts={},
            live_airports=(),
            iaa_physical_only_airports=(),
        )

    calls = []

    async def fetch(self, t):
        calls.append(t)
        quotes = [
            q
            for q in pair(MON, 90)
            if q.direction == t.direction and q.legs[0].departure_local.date() == t.departure_date
        ]
        return quotes, TaskAudit(
            t.task_id,
            t.direction,
            "PRG",
            str(t.departure_date),
            "ok" if quotes else "empty",
            len(quotes),
        )

    monkeypatch.setattr(cli, "date", Day)
    monkeypatch.setattr(cli, "discover_all_routes", routes)
    monkeypatch.setattr(cli, "load_profile", lambda _: p)
    monkeypatch.setattr(cli.KiwiQuoteFetcher, "fetch", fetch)
    report = await cli.run_engine(
        Path("config/tlv_europe.toml"),
        Path("config/baggage_rules.toml"),
        fetcher_mode="kiwi",
        send_telegram=False,
    )
    assert report.deals[0].insights["match"] == "exceptional"
    assert report.coverage and report.coverage.search_stats["attempts"] == len(calls)
    assert len([t for t in calls if t.direction == "round_trip"]) == 1
    payload = json.loads((tmp_path / "history" / f"full-{Day.today()}.json").read_text())
    assert payload["offers"][0]["insights"]["history_days"] == 0
    assert list(Discovery(p, MON).history.values()) == [[90]]


async def test_split_collision():
    task = build_search_tasks(P, [RouteHint("PRG", "test")], MON)[0][0]
    child = replace(task, task_id="child", latest_dep_hour=11)
    calls = []

    class Provider:
        name = "test"

        async def fetch(self, task):
            calls.append(task)
            return [], TaskAudit(
                task.task_id,
                task.direction,
                "PRG",
                str(MON),
                "empty" if task == child else "truncated",
            )

    await run_search_queue(
        [task, child],
        Provider(),
        P.rate_limit,
        split_on_truncated=lambda _: [replace(child, task_id="split")],
    )
    assert len(calls) == 2


def test_all_week_blacked_out_max_weekends_emits_no_tasks():
    from flight_engine.config import BlackoutDateRange

    p = P.model_copy(
        update={
            "horizon_months": 1,
            "blackout_dates": [BlackoutDateRange(start=MON, end=MON + timedelta(days=40))],
        }
    )
    tasks, windows = build_search_tasks(p, [RouteHint("PRG", "test")], MON, max_weekends=1)
    assert windows == [] and tasks == []


def test_multistop_destination_cap_uses_final_airport(tmp_path):
    from flight_engine.intelligence import Discovery
    from flight_engine.trips import build_trip_deals_and_offers

    p = P.model_copy(
        update={
            "data_dir": str(tmp_path),
            "max_stops": 1,
            "max_deals_per_destination": 1,
            "max_deals_per_weekend": 5,
        }
    )
    thu = MON + timedelta(days=3)
    dep = datetime.combine(thu, datetime.min.time()).replace(hour=21)
    ret = datetime.combine(thu + timedelta(days=2), datetime.min.time()).replace(hour=20)

    def one_stop(dest: str, fno: str):
        return [
            Quote(
                "outbound",
                80.0,
                "USD",
                (
                    FlightLeg(
                        "OS", "Austrian", fno, "TLV", "VIE", dep, dep + timedelta(hours=3), 180
                    ),
                    FlightLeg(
                        "OS",
                        "Austrian",
                        f"{fno}b",
                        "VIE",
                        dest,
                        dep + timedelta(hours=4),
                        dep + timedelta(hours=5),
                        60,
                    ),
                ),
                "test",
            ),
            Quote(
                "return",
                80.0,
                "USD",
                (
                    FlightLeg(
                        "OS", "Austrian", f"{fno}r", dest, "TLV", ret, ret + timedelta(hours=3), 180
                    ),
                ),
                "test",
            ),
        ]

    windows = build_search_tasks(p, [], MON)[1]
    deals, _ = build_trip_deals_and_offers(
        p,
        RULES,
        windows,
        one_stop("PRG", "1") + one_stop("BUD", "2"),
        discovery=Discovery(p, MON),
    )
    assert {d.destination_airports[0] for d in deals} == {"PRG", "BUD"}


def test_discovery_history_filtering_and_compact_minima(tmp_path):
    import json

    from flight_engine.intelligence import Discovery

    hist = tmp_path / "history"
    hist.mkdir()
    p = P.model_copy(update={"data_dir": str(tmp_path)})
    scope = [p.origin, p.currency, p.adults, p.cabin, p.baggage, p.max_stops]
    key = "PRG:PRG:2027-04-05:2027-04-08"

    # 1. Compact minima file with valid price + bool (must be ignored)
    d1 = MON - timedelta(days=1)
    (hist / f"minima-{d1}.json").write_text(
        json.dumps(
            {
                "run_date": str(d1),
                "comparison_scope": scope,
                "daily_minima": {key: 210, "BAD:BAD:2027-04-05:2027-04-08": True},
            },
            separators=(",", ":"),
        )
    )
    # 2. Legacy full snapshot (no comparison_scope) -> rejected
    d2 = MON - timedelta(days=2)
    (hist / f"full-{d2}.json").write_text(
        json.dumps({"run_date": str(d2), "daily_minima": {key: 50}})
    )
    # 3. Mismatched scope (different max_stops) -> rejected
    d3 = MON - timedelta(days=3)
    (hist / f"minima-{d3}.json").write_text(
        json.dumps(
            {
                "run_date": str(d3),
                "comparison_scope": [*scope[:-1], 1],
                "daily_minima": {key: 60},
            }
        )
    )
    # 4. Corrupt JSON -> skipped safely
    d4 = MON - timedelta(days=4)
    (hist / f"minima-{d4}.json").write_text("{not-json")
    # 5. Fallback to full-*.json when minima-*.json absent
    d5 = MON - timedelta(days=5)
    (hist / f"full-{d5}.json").write_text(
        json.dumps(
            {
                "run_date": str(d5),
                "comparison_scope": scope,
                "daily_minima": {key: 250},
            }
        )
    )

    scan = Discovery(p, MON)
    assert scan.history == {key: [210, 250]}


def test_rank_global_backfill_preferred_budget_late_work_and_exceptional_price(tmp_path):
    from flight_engine.config import BaggageRulesConfig, CarrierBaggageRule
    from flight_engine.intelligence import Discovery
    from flight_engine.trips import build_trip_deals_and_offers

    # Exact preferred_budget ($300) and late_for_work (05:30 Sun landing within 120m tol) qualify
    p = P.model_copy(
        update={
            "data_dir": str(tmp_path),
            "top_deals_limit": 5,
            "max_deals_per_destination": 1,
            "max_deals_per_weekend": 1,
        }
    )
    thu = MON + timedelta(days=3)
    sun_late = datetime.combine(thu + timedelta(days=3), datetime.min.time()).replace(
        hour=5, minute=30
    )
    quotes_late = [
        Quote(
            "outbound",
            150.0,
            "USD",
            (
                FlightLeg(
                    "W6",
                    "Wizz",
                    "10",
                    "TLV",
                    "PRG",
                    datetime.combine(thu, datetime.min.time()).replace(hour=21),
                    datetime.combine(thu, datetime.min.time()).replace(hour=23, minute=30),
                    150,
                ),
            ),
            "test",
        ),
        Quote(
            "return",
            150.0,
            "USD",
            (
                FlightLeg(
                    "W6",
                    "Wizz",
                    "11",
                    "PRG",
                    "TLV",
                    sun_late - timedelta(hours=3),
                    sun_late,
                    180,
                ),
            ),
            "test",
        ),
    ]
    windows = build_search_tasks(p, [], MON)[1]
    deals, _ = build_trip_deals_and_offers(
        p, RULES, windows, quotes_late, discovery=Discovery(p, MON)
    )
    assert len(deals) == 1
    assert deals[0].total_price == 300.0
    assert deals[0].insights["match"] == "flexible"
    assert deals[0].insights["late_for_work"] is True
    assert any("Landing after" in d for d in deals[0].insights["deviations"])

    # Backfill: 2 exceptional deals for same city/week -> cap=1 leaves 1 slot to backfill exact
    p2 = p.model_copy(update={"top_deals_limit": 5, "max_deals_per_weekend": 5})
    scan = Discovery(p2, MON)
    # 5 exact deals across different cities + 2 exceptional for PRG (capped to 1)
    q_backfill = (
        pair(MON, 80, airport="PRG")
        + pair(MON + timedelta(days=1), 85, nights=2, airport="PRG")
        + pair(thu, 150, 21, 2, airport="ATH")
        + pair(thu, 160, 21, 2, airport="BUD")
        + pair(thu, 170, 21, 2, airport="VIE")
        + pair(thu, 180, 21, 2, airport="FCO")
    )
    deals2, _ = build_trip_deals_and_offers(p2, RULES, windows, q_backfill, discovery=scan)
    assert len(deals2) == 5
    assert sum(1 for d in deals2 if d.insights["match"] == "exceptional") == 1
    assert sum(1 for d in deals2 if d.insights["match"] == "exact") == 4

    # Exceptional price scoring differentiates $360 vs $495 (above max_budget=$350)
    scan3 = Discovery(p2, MON)
    key_a = f"ATH:ATH:{MON}:{MON + timedelta(days=3)}"
    key_b = f"BUD:BUD:{MON}:{MON + timedelta(days=3)}"
    scan3.history[key_a] = [900.0] * 7
    scan3.history[key_b] = [1000.0] * 7
    deals3, _ = build_trip_deals_and_offers(
        p2,
        RULES,
        [],
        pair(MON, 495, airport="BUD") + pair(MON, 360, airport="ATH"),
        discovery=scan3,
    )
    assert deals3[0].outbound.destination == "ATH"
    assert deals3[0].score > deals3[1].score

    # Carrier without personal_item_included is excluded via baggage_included flag
    strict_rules = BaggageRulesConfig(
        default=CarrierBaggageRule(personal_item_included=False, cabin_trolley_fee_usd=35.0)
    )
    deals_no_bag, offers_no_bag = build_trip_deals_and_offers(
        p2,
        strict_rules,
        windows,
        pair(thu, 150, 21, 2, airport="ATH"),
        discovery=Discovery(p2, MON),
    )
    assert deals_no_bag == []
    assert len(offers_no_bag) == 1


def test_weekday_hub_checks_selection_and_normalization():
    from flight_engine.fetchers.kiwi_graphql import weekday_hub_checks
    from flight_engine.models import SearchTask

    p = P.model_copy(update={"legacy_rt_hubs": ["prg"], "max_stops": 1})
    # Outbound/return pairs in same ISO week:
    # MON->WED ($100, covered by `planned`), MON->THU ($50+$30=$80), TUE->THU ($30+$30=$60).
    quotes = [
        *pair(MON, 100, nights=2, airport="PRG"),
        *pair(MON + timedelta(days=1), 60, nights=2, airport="PRG"),
    ]
    # Lowercase currency should still match
    quotes = [replace(q, currency="usd") for q in quotes]
    planned = [
        SearchTask(
            task_id="rt-existing",
            direction="round_trip",
            origins=("TLV",),
            destinations=("PRG",),
            departure_date=MON,
            return_date=MON + timedelta(days=2),
        )
    ]
    tasks = weekday_hub_checks(p, quotes, planned)
    assert len(tasks) == 1
    assert tasks[0].destinations == ("PRG",)
    assert tasks[0].departure_date == MON + timedelta(days=1)
    assert tasks[0].return_date == MON + timedelta(days=3)
    assert tasks[0].max_stops == 1


def test_all_week_covers_final_horizon_post_midnight_return():
    p = P.model_copy(update={"horizon_months": 1, "blackout_dates": []})
    tasks, _ = build_search_tasks(p, [RouteHint("PRG", "test")], MON)
    horizon_end = MON + timedelta(days=32)
    return_dates = {t.departure_date for t in tasks if t.direction == "return"}
    assert horizon_end + timedelta(days=1) in return_dates


def test_notify_renders_insights_and_search_stats(tmp_path):
    from flight_engine.intelligence import Discovery
    from flight_engine.models import CoverageSummary, DailyRunReport
    from flight_engine.notify import (
        render_html_report,
        render_markdown_report,
        render_telegram_messages,
    )
    from flight_engine.trips import build_trip_deals_and_offers

    p = P.model_copy(update={"data_dir": str(tmp_path)})
    windows = build_search_tasks(p, [], MON)[1]
    deals, _ = build_trip_deals_and_offers(
        p,
        RULES,
        windows,
        pair(MON, 80, airport="PRG") + pair(MON + timedelta(days=3), 200, 19, 2, airport="ATH"),
        discovery=Discovery(p, MON),
    )
    report = DailyRunReport(
        run_date=MON,
        profile_name=p.name,
        origin=p.origin,
        currency=p.currency,
        discovered_airports=("PRG", "ATH"),
        iaa_physical_only_airports=(),
        deals=tuple(deals),
        audits=(),
        source_counts={"test": 2},
        coverage=CoverageSummary(
            expected_slots=2,
            queried=2,
            search_stats={"unique_searches": 2, "cache_hits": 1, "attempts": 3, "retries": 1},
        ),
    )
    md = render_markdown_report(report)
    html_doc = render_html_report(report)
    tg = "\n".join(render_telegram_messages(report))
    for rendered in (md, html_doc, tg):
        assert "exceptional (cheap fare)" in rendered
        assert "flexible" in rendered
        assert "Outside thu outbound" in rendered
        assert "vac day" in rendered
    assert "cache_hits=1" in md
    assert "Cache Hits" in html_doc
    assert "cache_hits=1" in tg
