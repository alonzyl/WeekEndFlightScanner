"""Focused unit tests for config validation and calendar task generation."""

from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from flight_engine.calendar_tasks import (
    build_coverage_summary,
    build_search_tasks,
    generate_pattern_windows,
    weekend_key_for_return,
)
from flight_engine.config import (
    BaggageRulesConfig,
    BlackoutDateRange,
    ProfileConfig,
    TravelPattern,
    load_baggage_rules,
    load_profile,
)
from flight_engine.fetchers.kiwi_graphql import build_kiwi_batch_tasks
from flight_engine.models import RouteHint, TaskAudit
from flight_engine.storage import JsonRunStore

ROOT = Path(__file__).resolve().parents[1]


def _minimal_pattern(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "name": "p1",
        "outbound_day": "thu",
        "outbound_after": "20:00",
        "outbound_before": "23:59",
        "return_day": "sat",
        "return_depart_after": "18:00",
        "return_arrive_before_next_day": "04:00",
    }
    base.update(overrides)
    return base


def test_load_tlv_profile_and_baggage_rules():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    assert profile.origin == "TLV"
    assert profile.currency == "USD"
    assert profile.max_budget == 350.0
    assert profile.max_deals_per_weekend == 3
    assert profile.negative_cache_days == 0
    assert profile.blackout_dates == [
        BlackoutDateRange(start=date(2027, 1, 14), end=date(2027, 1, 24))
    ]
    assert len(profile.patterns) == 4

    rules = load_baggage_rules(ROOT / "config" / "baggage_rules.toml")
    assert rules.for_carrier("W6").personal_item_included is True
    assert rules.for_carrier("W6").cabin_trolley_fee_usd == 35.0
    assert rules.for_carrier("LY").cabin_trolley_fee_usd == 0.0


def test_config_rejects_bad_budget_typos_currency_and_reversed_clocks():
    with pytest.raises(ValidationError, match="preferred_budget"):
        ProfileConfig(
            name="bad",
            origin="TLV",
            preferred_budget=400.0,
            max_budget=350.0,
            patterns=[_minimal_pattern()],
        )

    # Extra/misspelled keys must fail loudly instead of silently using defaults.
    with pytest.raises(ValidationError, match="save_histroy"):
        ProfileConfig(
            name="typo",
            origin="TLV",
            save_histroy=False,  # type: ignore[call-arg]
            patterns=[_minimal_pattern()],
        )

    # Invalid 3-char currency must be rejected; whitespace around valid code is normalized.
    with pytest.raises(ValidationError, match="currency"):
        ProfileConfig(name="bad_curr", origin="TLV", currency="US ", patterns=[_minimal_pattern()])
    ok = ProfileConfig(
        name="ok_curr", origin=" tlv ", currency=" usd ", patterns=[_minimal_pattern()]
    )
    assert ok.origin == "TLV"
    assert ok.currency == "USD"

    # Reversed / cross-midnight outbound clocks and bad weekday must be rejected.
    with pytest.raises(ValidationError, match="outbound_after"):
        TravelPattern(**_minimal_pattern(outbound_after="22:00", outbound_before="01:30"))
    with pytest.raises(ValidationError, match="Weekday"):
        TravelPattern(**_minimal_pattern(outbound_day="funday"))

    # Baggage carrier keys are normalized case-insensitively on load.
    rules = BaggageRulesConfig.model_validate(
        {"carriers": {"w6": {"cabin_trolley_fee_usd": 42.0}}}
    )
    assert rules.for_carrier("W6").cabin_trolley_fee_usd == 42.0


def test_calendar_tasks_dedup_metro_spillover_and_legacy_rt():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    profile.all_week = False  # Exercise the narrow-window planner.
    routes = [
        RouteHint(airport="TLV", source="iaa"),  # Origin itself must be ignored
        RouteHint(airport="LHR", source="kiwi"),
        RouteHint(airport="LTN", source="wizz"),
        RouteHint(airport="ATH", source="kiwi"),
        RouteHint(airport="BUD", source="wizz"),  # Non-legacy hub
    ]
    tasks, windows = build_search_tasks(
        profile, routes, start_date=date(2026, 12, 7), max_weekends=2
    )
    assert len(windows) > 0
    assert all("TLV" not in t.destinations for t in tasks if t.direction == "outbound")

    # LHR + LTN collapsed into single LON metro target for one-way tasks.
    lon_out = [t for t in tasks if t.direction == "outbound" and t.metro_code == "LON"]
    assert lon_out
    assert lon_out[0].destinations == ("LHR", "LTN")

    # Thu has both Wed spillover (0..1) and deduplicated Thu evening (18..23 across thu->sat/sun).
    thu_ath = [
        t
        for t in tasks
        if t.direction == "outbound" and t.metro_code == "ATH" and t.departure_date.weekday() == 3
    ]
    thu_evening = [t for t in thu_ath if (t.earliest_dep_hour, t.latest_dep_hour) == (18, 23)]
    thu_spillover = [t for t in thu_ath if (t.earliest_dep_hour, t.latest_dep_hour) == (0, 1)]
    assert len(thu_evening) == 2
    assert len(thu_spillover) == 2

    # Thu 23:59 + 120m tolerance spills into Fri 00:00..01:59, which merges with Fri 02:30..12:00
    # -> single Fri 0..12 outbound task (no 00:00-01:59 blind spot before TLV 01:40 curfew).
    fri_ath = [
        t
        for t in tasks
        if t.direction == "outbound" and t.metro_code == "ATH" and t.departure_date.weekday() == 4
    ]
    assert fri_ath
    assert all((t.earliest_dep_hour, t.latest_dep_hour) == (0, 12) for t in fri_ath)

    # Post-midnight Monday return (00:00..06:00 for 04:00 + 120m tolerance) generated for Sun.
    mon_returns = [
        t for t in tasks if t.direction == "return" and t.departure_date.weekday() == 0
    ]
    assert mon_returns
    assert all((t.earliest_dep_hour, t.latest_dep_hour) == (0, 6) for t in mon_returns)

    # v1 emits one-way tasks only (packaged RT deferred until 2-step RT fetcher exists).
    assert all(t.direction != "round_trip" for t in tasks)


def test_dead_weekday_pruning_metro_and_known_override():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    routes = [
        RouteHint(airport="BUD", source="kiwi", operating_weekdays=frozenset({3})),  # Thu active
        RouteHint(airport="LHR", source="kiwi"),
        RouteHint(airport="LTN", source="wizz"),
    ]
    # Lowercase dead key still matches; Thu active in Kiwi overrides stale dead cache.
    # LHR is dead on Sat (5) while LTN is alive -> LON one-way Sat return stays!
    dead = {"bud": {2, 3, 6, 0}, "LHR": {5}}
    tasks, _ = build_search_tasks(
        profile, routes, start_date=date(2026, 12, 7), dead_weekdays=dead, max_weekends=1
    )
    bud_out_wds = {
        t.departure_date.weekday()
        for t in tasks
        if t.direction == "outbound" and t.metro_code == "BUD"
    }
    bud_ret_wds = {
        t.departure_date.weekday()
        for t in tasks
        if t.direction == "return" and t.metro_code == "BUD"
    }
    assert 3 in bud_out_wds
    assert 2 not in bud_out_wds
    assert 6 not in bud_ret_wds
    assert 0 not in bud_ret_wds

    lon_sat_ret = [
        t
        for t in tasks
        if t.direction == "return" and t.metro_code == "LON" and t.departure_date.weekday() == 5
    ]
    assert lon_sat_ret  # LTN is alive on Saturday


def test_post_midnight_return_disabled_and_morning_cap_and_no_same_city():
    strict = ProfileConfig(
        name="strict",
        origin="TLV",
        tolerance_minutes=0,
        allow_same_city_airports=False,
        metro_groups={"LON": ["LHR", "LTN"]},
        patterns=[_minimal_pattern(return_arrive_before_next_day="00:00")],
    )
    tasks, _ = build_search_tasks(
        strict,
        [RouteHint(airport="LHR", source="kiwi"), RouteHint(airport="LTN", source="wizz")],
        start_date=date(2026, 12, 7),
        max_weekends=1,
    )
    # No metro collapsing when allow_same_city_airports=False
    assert {t.metro_code for t in tasks} == {"LHR", "LTN"}
    # Strict 00:00 arrival + 0 tolerance -> no Sunday post-midnight return tasks
    assert not [t for t in tasks if t.direction == "return" and t.departure_date.weekday() == 6]

    # Morning arrival cap (05:30 + 120m = 07:30) must allow up to hour 7 (not capped at 5)
    morning = ProfileConfig(
        name="morning",
        origin="TLV",
        tolerance_minutes=120,
        patterns=[_minimal_pattern(return_arrive_before_next_day="05:30")],
    )
    m_tasks, _ = build_search_tasks(
        morning,
        [RouteHint(airport="LCA", source="kiwi")],
        start_date=date(2026, 12, 7),
        max_weekends=1,
    )
    sun_ret = [t for t in m_tasks if t.direction == "return" and t.departure_date.weekday() == 6]
    assert sun_ret and sun_ret[0].latest_dep_hour == 7


def test_five_month_horizon_window_count():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={"horizon_months": 5}
    )
    no_blackouts = profile.model_copy(update={"blackout_dates": []})
    windows_all = generate_pattern_windows(no_blackouts, start_date=date(2026, 12, 4))
    # ~21 weekends x 4 patterns = ~84 pattern occurrences
    assert 78 <= len(windows_all) <= 92

    # With the default 2027-01-14..2027-01-24 blackout, overlapping windows are excluded.
    windows_filtered = generate_pattern_windows(profile, start_date=date(2026, 12, 4))
    assert len(windows_filtered) < len(windows_all)
    assert all(
        not (w.outbound_date <= date(2027, 1, 24) and date(2027, 1, 14) <= w.return_date)
        for w in windows_filtered
    )


def test_blackout_date_range_validation_and_max_weekends():
    with pytest.raises(ValidationError, match="blackout start"):
        BlackoutDateRange(start=date(2027, 1, 24), end=date(2027, 1, 14))

    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    # Starting Jan 11, 2027: weekends Jan 14-17 and Jan 21-24 are blacked out,
    # so max_weekends=1 must skip both and pick Jan 28-31.
    windows = generate_pattern_windows(profile, start_date=date(2027, 1, 11), max_weekends=1)
    assert windows
    assert all(w.outbound_date >= date(2027, 1, 27) for w in windows)

    # Exact inclusive boundary checks on BlackoutDateRange.overlaps
    b = BlackoutDateRange(start=date(2027, 1, 14), end=date(2027, 1, 24))
    assert b.overlaps(date(2027, 1, 12), date(2027, 1, 14)) is True  # trip_end == start
    assert b.overlaps(date(2027, 1, 24), date(2027, 1, 26)) is True  # trip_start == end
    assert b.overlaps(date(2027, 1, 11), date(2027, 1, 13)) is False  # day before start
    assert b.overlaps(date(2027, 1, 25), date(2027, 1, 27)) is False  # day after end

    # 0 disables max_deals_per_weekend and max_deals_per_destination in TOML-friendly way.
    unlimited = ProfileConfig(
        name="u",
        origin="TLV",
        max_deals_per_weekend=0,
        max_deals_per_destination=0,
        patterns=[_minimal_pattern()],
    )
    assert unlimited.max_deals_per_weekend is None
    assert unlimited.max_deals_per_destination is None

    # Monday return shares the same weekend key as Sat/Sun of that weekend.
    sat_key = weekend_key_for_return(date(2027, 1, 9))
    sun_key = weekend_key_for_return(date(2027, 1, 10))
    mon_key = weekend_key_for_return(date(2027, 1, 11))
    assert sat_key == sun_key == mon_key


def test_bri_deb_ias_planned_with_old_negative_cache_when_pruning_disabled(tmp_path: Path):
    """Regression: full-coverage profile must plan BRI, DEB, IAS even with Dec 5 dead cache."""
    import json

    profile = load_profile(ROOT / "config" / "tlv_europe.toml").model_copy(
        update={"horizon_months": 5}
    )
    assert profile.negative_cache_days == 0

    old_cache = {
        "updated_date": "2026-12-07",
        "origin": "TLV",
        "discovered_airports": ["BRI", "DEB", "IAS", "ATH"],
        "dead_weekday_dates": {
            "BRI": {str(wd): "2026-12-05" for wd in (0, 2, 3, 4, 5, 6)},
            "DEB": {str(wd): "2026-12-05" for wd in (0, 2, 3, 4, 5, 6)},
            "IAS": {str(wd): "2026-12-05" for wd in (0, 2, 3, 4, 5, 6)},
        },
    }
    (tmp_path / "routes_cache.json").write_text(json.dumps(old_cache), encoding="utf-8")

    store = JsonRunStore(tmp_path, today=date(2026, 12, 8))
    dead_dates = store.load_dead_weekday_dates(profile.origin, profile.negative_cache_days)
    assert dead_dates == {}

    hints = [RouteHint(airport=code, source="test") for code in ("ATH", "BRI", "DEB", "IAS")]
    per_metro, windows = build_search_tasks(
        profile,
        hints,
        start_date=date(2026, 12, 9),
        dead_weekdays={k: set(v.keys()) for k, v in dead_dates.items()},
    )
    assert len(windows) == 80
    batches = build_kiwi_batch_tasks(profile, per_metro)

    for code in ("BRI", "DEB", "IAS"):
        planned_slots = [
            t
            for t in batches
            if code in (t.destinations if t.direction == "outbound" else t.origins)
        ]
        # 142 non-blackout dates each way (incl. +1 day for final post-midnight return).
        assert len(planned_slots) == 284


def test_build_coverage_summary_counts_all_slot_states_per_airport():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    profile.all_week = False
    hints = [
        RouteHint(airport="ATH", source="test"),
        RouteHint(airport="BRI", source="test"),
        RouteHint(airport="DEB", source="test"),
        RouteHint(airport="IAS", source="test"),
    ]
    expected, _ = build_search_tasks(
        profile, hints, start_date=date(2026, 12, 9), dead_weekdays=None, max_weekends=1
    )
    # 4 airports x 8 merged leg-slots for 1 weekend = 32 expected slots.
    # Prune IAS completely to test `skipped` + `skipped_airports`.
    pruned, _ = build_search_tasks(
        profile,
        hints,
        start_date=date(2026, 12, 9),
        dead_weekdays={"IAS": {0, 2, 3, 4, 5, 6}},
        max_weekends=1,
    )
    batches = build_kiwi_batch_tasks(profile, pruned, batch_size=5)
    assert len(batches) == 8  # 3 airports fit in 1 batch per slot x 8 slots

    audits: list[TaskAudit] = []
    for idx, b in enumerate(batches):
        if idx == 0:
            # Batch ok: ATH has 2 quotes (queried), BRI & DEB have 0 quotes (empty).
            audits.append(
                TaskAudit(
                    b.task_id,
                    b.direction,
                    b.metro_code,
                    b.departure_date.isoformat(),
                    "ok",
                    quotes_found=2,
                    airport_quotes={"ATH": 2, "BRI": 0, "DEB": 0},
                )
            )
        elif idx == 1:
            # Failed batch (blocked) -> 3 failed slots.
            audits.append(
                TaskAudit(
                    b.task_id,
                    b.direction,
                    b.metro_code,
                    b.departure_date.isoformat(),
                    "blocked",
                    detail="HTTP 429",
                )
            )
        elif idx == 2:
            # Truncated batch -> 3 truncated slots.
            audits.append(
                TaskAudit(
                    b.task_id,
                    b.direction,
                    b.metro_code,
                    b.departure_date.isoformat(),
                    "truncated",
                    quotes_found=45,
                    airport_quotes={"ATH": 25, "BRI": 10, "DEB": 10},
                )
            )
        else:
            # Empty batch -> 3 empty slots each (5 * 3 = 15).
            audits.append(
                TaskAudit(
                    b.task_id,
                    b.direction,
                    b.metro_code,
                    b.departure_date.isoformat(),
                    "empty",
                    quotes_found=0,
                    airport_quotes={"ATH": 0, "BRI": 0, "DEB": 0},
                )
            )

    cov = build_coverage_summary(expected, audits, planned_tasks=batches)
    assert cov.expected_slots == 32
    assert cov.queried == 1
    assert cov.empty == 17  # 2 from idx=0 + 15 from idx=3..7
    assert cov.skipped == 8  # all 8 slots for IAS
    assert cov.failed == 3
    assert cov.truncated == 3
    assert cov.queried + cov.empty + cov.skipped + cov.failed + cov.truncated == cov.expected_slots
    assert cov.skipped_airports == ("IAS",)


def test_tlv_taiwan_profile_fixed_date_range_and_validation():
    profile = load_profile(ROOT / "config" / "tlv_taiwan.toml")
    assert profile.origin == "TLV"
    assert profile.include_countries == ["TW"]
    assert profile.date_start == date(2027, 10, 1)
    assert profile.date_end == date(2027, 12, 31)
    assert profile.min_nights == 14
    assert profile.max_nights == 21
    assert profile.max_stops == 1
    assert profile.max_budget == 1500.0
    assert profile.data_dir != "data"
    assert profile.report_dir != "reports"

    hints = [RouteHint(airport=code, source="seed_config") for code in profile.seed_airports]
    tasks, windows = build_search_tasks(profile, hints, start_date=date(2026, 12, 27))
    assert windows == []
    out_days = sorted({t.departure_date for t in tasks if t.direction == "outbound"})
    ret_days = sorted({t.departure_date for t in tasks if t.direction == "return"})
    assert out_days[0] == date(2027, 10, 1)
    assert out_days[-1] == date(2027, 12, 17)
    assert ret_days[0] == date(2027, 10, 15)
    assert ret_days[-1] == date(2027, 12, 31)
    assert len(out_days) == 78
    assert len(ret_days) == 78

    batches = build_kiwi_batch_tasks(profile, tasks)
    assert len(batches) == 156

    # Running mid-October clamps start to tomorrow instead of querying past dates.
    mid_tasks, _ = build_search_tasks(profile, hints, start_date=date(2027, 10, 20))
    first_mid_out = min(t.departure_date for t in mid_tasks if t.direction == "outbound")
    assert first_mid_out == date(2027, 10, 20)

    # Reversed date range is rejected at config validation.
    with pytest.raises(ValidationError):
        ProfileConfig.model_validate(
            {
                **profile.model_dump(),
                "date_start": date(2027, 12, 31),
                "date_end": date(2027, 10, 1),
            }
        )

