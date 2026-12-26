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

    assert compare(100) is None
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
    assert not run(100)
    (deal,) = run(99)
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

    p = P.model_copy(update={"data_dir": str(tmp_path), "report_dir": str(tmp_path / "reports")})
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
