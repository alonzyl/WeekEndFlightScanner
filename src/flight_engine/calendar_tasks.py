"""Pure Phase-1.5 planner: converts discovered routes + profile patterns into SearchTasks."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from flight_engine.config import ProfileConfig, TravelPattern, clock_to_minutes
from flight_engine.models import Direction, RouteHint, SearchTask

_MINUTES_PER_DAY = 1440


@dataclass(frozen=True)
class PatternWindow:
    """One concrete calendar occurrence of a configured travel pattern."""

    pattern: TravelPattern
    outbound_date: date
    return_date: date  # Nominal return evening date (e.g. Saturday or Sunday)


def weekend_key_for_return(return_date: date) -> tuple[int, int]:
    """Return the (iso_year, iso_week) weekend key, keeping Monday returns in the same weekend."""
    anchor = return_date - timedelta(days=1) if return_date.weekday() == 0 else return_date
    iso_year, iso_week, _ = anchor.isocalendar()
    return (iso_year, iso_week)


def generate_pattern_windows(
    profile: ProfileConfig,
    start_date: date,
    max_weekends: int | None = None,
) -> list[PatternWindow]:
    """Generate every concrete (outbound_date, return_date) window across the rolling horizon."""
    end_date = start_date + timedelta(days=profile.horizon_months * 30 + 2)
    windows: list[PatternWindow] = []
    seen_week_keys: set[tuple[int, int]] = set()

    cur = start_date
    while cur <= end_date:
        wd = cur.weekday()
        for pat in profile.patterns:
            if wd != pat.outbound_weekday:
                continue
            delta = (pat.return_weekday - pat.outbound_weekday) % 7
            if delta == 0:
                delta = 7
            ret_date = cur + timedelta(days=delta)
            if ret_date > end_date:
                continue
            if any(b.overlaps(cur, ret_date) for b in profile.blackout_dates):
                continue
            week_key = weekend_key_for_return(ret_date)
            if (
                max_weekends is not None
                and week_key not in seen_week_keys
                and len(seen_week_keys) >= max_weekends
            ):
                continue
            seen_week_keys.add(week_key)
            windows.append(PatternWindow(pattern=pat, outbound_date=cur, return_date=ret_date))
        cur += timedelta(days=1)
    return windows


def _group_targets(
    airports: set[str],
    metro_groups: dict[str, list[str]],
    allow_same_city: bool,
) -> dict[str, tuple[str, ...]]:
    """Collapse multi-airport cities (e.g. LHR/LGW/LTN -> LON) into single query targets."""
    if not allow_same_city:
        return {code: (code,) for code in sorted(airports)}

    airport_to_metro: dict[str, str] = {}
    for metro, members in metro_groups.items():
        for code in members:
            airport_to_metro[code.upper()] = metro.upper()

    grouped: dict[str, list[str]] = {}
    for code in sorted(airports):
        key = airport_to_metro.get(code, code)
        grouped.setdefault(key, []).append(code)
    return {k: tuple(v) for k, v in sorted(grouped.items())}


def _merge_hour_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent integer hour spans [lo, hi] to avoid duplicate queries."""
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(spans):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _outbound_day_spans(
    outbound_date: date,
    earliest_min: int,
    latest_min: int,
    tolerance_min: int,
    start_date: date,
) -> list[tuple[date, int, int]]:
    """Split an outbound window + tolerance across calendar day boundaries [0..23]."""
    lo_min = earliest_min - tolerance_min
    hi_min = latest_min + tolerance_min
    spans: list[tuple[date, int, int]] = []

    if lo_min < 0 and outbound_date > start_date:
        spans.append((outbound_date - timedelta(days=1), (_MINUTES_PER_DAY + lo_min) // 60, 23))

    spans.append((outbound_date, max(0, lo_min) // 60, min(23, hi_min // 60)))

    if hi_min >= _MINUTES_PER_DAY:
        overflow_h = min(23, (hi_min - _MINUTES_PER_DAY) // 60)
        spans.append((outbound_date + timedelta(days=1), 0, overflow_h))

    return spans


def build_search_tasks(
    profile: ProfileConfig,
    routes: list[RouteHint],
    start_date: date,
    dead_weekdays: dict[str, set[int]] | None = None,
    max_weekends: int | None = None,
) -> tuple[list[SearchTask], list[PatternWindow]]:
    """Build deduplicated outbound, return (incl. post-midnight), and legacy-RT SearchTasks."""
    dead = {k.strip().upper(): set(v) for k, v in (dead_weekdays or {}).items()}
    windows = generate_pattern_windows(profile, start_date, max_weekends=max_weekends)

    # Merge discovered airports and known operating weekdays across all Phase-1 sources.
    discovered: set[str] = set()
    known_days: dict[str, set[int]] = {}
    for hint in routes:
        code = hint.airport.strip().upper()
        if code == profile.origin:
            continue
        discovered.add(code)
        if hint.operating_weekdays:
            known_days.setdefault(code, set()).update(hint.operating_weekdays)

    targets = _group_targets(discovered, profile.metro_groups, profile.allow_same_city_airports)

    # Collect one-way hour spans per (direction, metro, dep_date) so overlapping patterns merge.
    # shortcut: v1 emits one-way legs only; packaged legacy_rt_hubs round-trip tasks are deferred
    # until a two-step RT fetcher returns both legs and a verified round-trip booking URL.
    ow_spans: dict[tuple[Direction, str, date], list[tuple[int, int]]] = {}

    def _is_pruned(codes: tuple[str, ...], weekday: int) -> bool:
        # Only skip if EVERY airport in the group is known dead on this weekday.
        return all(
            weekday in dead.get(c, set()) and weekday not in known_days.get(c, set())
            for c in codes
        )

    for metro, codes in targets.items():
        for win in windows:
            pat = win.pattern
            ret_wd = win.return_date.weekday()

            # 1. Outbound one-way spans (including post-midnight / pre-midnight tolerance spillover)
            for dep_day, lo_h, hi_h in _outbound_day_spans(
                win.outbound_date,
                clock_to_minutes(pat.outbound_after),
                clock_to_minutes(pat.outbound_before),
                profile.tolerance_minutes,
                start_date,
            ):
                if not _is_pruned(codes, dep_day.weekday()):
                    ow_spans.setdefault(("outbound", metro, dep_day), []).append((lo_h, hi_h))

            # 2A. Return evening one-way span (departs Europe on return_day evening)
            if not _is_pruned(codes, ret_wd):
                ret_lo = max(
                    0,
                    (clock_to_minutes(pat.return_depart_after) - profile.tolerance_minutes) // 60,
                )
                ow_spans.setdefault(("return", metro, win.return_date), []).append((ret_lo, 23))

            # 2B. Post-midnight return span (e.g. A3 928 dep 00:55 Mon -> arr TLV 02:55 Mon)
            arr_limit_min = (
                clock_to_minutes(pat.return_arrive_before_next_day) + profile.tolerance_minutes
            )
            next_day = win.return_date + timedelta(days=1)
            if arr_limit_min > 0 and not _is_pruned(codes, next_day.weekday()):
                latest_post_midnight_h = min(23, arr_limit_min // 60)
                ow_spans.setdefault(("return", metro, next_day), []).append(
                    (0, latest_post_midnight_h)
                )

    tasks: list[SearchTask] = []
    for (direction, metro, dep_day), raw_spans in ow_spans.items():
        codes = targets[metro]
        origins = (profile.origin,) if direction == "outbound" else codes
        destinations = codes if direction == "outbound" else (profile.origin,)
        prefix = "out" if direction == "outbound" else "ret"
        for lo_h, hi_h in _merge_hour_spans(raw_spans):
            tid = f"ow:{prefix}:{metro}:{dep_day.isoformat()}:{lo_h}-{hi_h}"
            tasks.append(
                SearchTask(
                    task_id=tid,
                    direction=direction,
                    origins=origins,
                    destinations=destinations,
                    departure_date=dep_day,
                    earliest_dep_hour=lo_h,
                    latest_dep_hour=hi_h,
                    metro_code=metro,
                    currency=profile.currency,
                    max_stops=profile.max_stops,
                    adults=profile.adults,
                    cabin=profile.cabin,
                )
            )

    return tasks, windows
