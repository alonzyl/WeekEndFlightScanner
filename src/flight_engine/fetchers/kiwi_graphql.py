"""Kiwi.com keyless GraphQL QuoteFetcher (fast continent-wide pricing, works on cloud IPs)."""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from math import isfinite

import httpx

from flight_engine.calendar_tasks import PatternWindow, _outbound_day_spans
from flight_engine.config import ProfileConfig, clock_to_minutes
from flight_engine.fetchers.google_ssr import build_booking_url
from flight_engine.models import Direction, FlightLeg, Quote, SearchTask, TaskAudit
from flight_engine.sources.geo import EUROPE_COUNTRIES, is_eligible_destination
from flight_engine.sources.kiwi_graphql import KIWI_GRAPHQL_URL, REGION_TO_KIWI_ID

logger = logging.getLogger(__name__)

_CABIN_TO_KIWI: dict[str, str] = {
    "economy": "ECONOMY",
    "premium-economy": "ECONOMY_PREMIUM",
    "business": "BUSINESS",
    "first": "FIRST_CLASS",
}

_CURRENCY_SYMBOLS: dict[str, str] = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "ILS": "₪",
}

_KIWI_LIMIT = 50
_KIWI_DEFAULT_SPLIT_THRESHOLD = 45
_KIWI_DEFAULT_BATCH_SIZE = 5
_RATE_LIMIT_KEYWORDS = ("rate", "limit", "throttl", "block", "too many")

_PRICING_QUERY = """
query SearchOneWayItinerariesQuery(
  $search: SearchOnewayInput
  $filter: ItinerariesFilterInput
  $options: ItinerariesOptionsInput
) {
  onewayItineraries(search: $search, filter: $filter, options: $options) {
    __typename
    ... on AppError {
      error: message
    }
    ... on Itineraries {
      itineraries {
        ... on ItineraryOneWay {
          price { amount formattedValue }
          sector {
            duration
            sectorSegments {
              segment {
                code
                source { localTime station { code } }
                destination { localTime station { code } }
                carrier { code name }
              }
            }
          }
        }
      }
    }
  }
}
"""


_RETURN_PRICING_QUERY = """
query SearchReturnItinerariesQuery(
  $search: SearchReturnInput
  $filter: ItinerariesFilterInput
  $options: ItinerariesOptionsInput
) {
  returnItineraries(search: $search, filter: $filter, options: $options) {
    __typename
    ... on AppError {
      error: message
    }
    ... on Itineraries {
      itineraries {
        ... on ItineraryReturn {
          price { amount formattedValue }
          outbound {
            duration
            sectorSegments {
              segment {
                code
                source { localTime station { code } }
                destination { localTime station { code } }
                carrier { code name }
              }
            }
          }
          inbound {
            duration
            sectorSegments {
              segment {
                code
                source { localTime station { code } }
                destination { localTime station { code } }
                carrier { code name }
              }
            }
          }
        }
      }
    }
  }
}
"""


def _parse_kiwi_sector(sector: object, max_stops: int) -> tuple[FlightLeg, ...] | None:
    """Parse one Kiwi GraphQL sector object into FlightLegs, or None if invalid/too many stops."""
    if not isinstance(sector, dict):
        return None
    segs = sector.get("sectorSegments") or []
    if not segs or (len(segs) - 1) > max_stops:
        return None
    dur_sec = sector.get("duration") or 0
    legs: list[FlightLeg] = []
    for entry in segs:
        seg = entry.get("segment") or {}
        src_iata = (
            str(((seg.get("source") or {}).get("station") or {}).get("code") or "").strip().upper()
        )
        dst_iata = (
            str(((seg.get("destination") or {}).get("station") or {}).get("code") or "")
            .strip()
            .upper()
        )
        carrier = str((seg.get("carrier") or {}).get("code") or "").strip().upper()
        carrier_name = str((seg.get("carrier") or {}).get("name") or carrier).strip()
        fno = str(seg.get("code") or "").strip()
        dep_raw = str((seg.get("source") or {}).get("localTime") or "").strip()
        arr_raw = str((seg.get("destination") or {}).get("localTime") or "").strip()
        if not (src_iata and dst_iata and carrier and fno and dep_raw and arr_raw):
            return None
        try:
            dep_dt = datetime.fromisoformat(dep_raw)
            arr_dt = datetime.fromisoformat(arr_raw)
        except ValueError:
            return None
        legs.append(
            FlightLeg(
                carrier=carrier,
                carrier_name=carrier_name,
                flight_number=fno,
                origin=src_iata,
                destination=dst_iata,
                departure_local=dep_dt,
                arrival_local=arr_dt,
                duration_minutes=int(dur_sec) // 60 if len(segs) == 1 else 0,
            )
        )
    return tuple(legs) if legs else None


def build_kiwi_destination_ids(profile: ProfileConfig) -> list[str]:
    """Translate profile regions + include_countries into Kiwi GraphQL location IDs."""
    ids: list[str] = []
    has_eu = False
    for region in profile.regions:
        key = region.strip().upper()
        if key not in REGION_TO_KIWI_ID:
            raise ValueError(
                f"Unknown Kiwi region {region!r}; supported: {sorted(REGION_TO_KIWI_ID)}"
            )
        if key == "EU":
            has_eu = True
        mapped = REGION_TO_KIWI_ID[key]
        if mapped not in ids:
            ids.append(mapped)

    for country in profile.include_countries:
        code = country.strip().upper()
        if len(code) != 2 or not code.isalpha():
            continue
        # Skip countries already covered by Continent:europe when EU is active.
        if has_eu and code in EUROPE_COUNTRIES:
            continue
        cid = f"Country:{code}"
        if cid not in ids:
            ids.append(cid)
    return ids


def build_kiwi_date_tasks(
    profile: ProfileConfig,
    windows: list[PatternWindow],
    start_date: date,
) -> list[SearchTask]:
    """Build interleaved, reachable continent-wide SearchTasks (1 per unique date & direction)."""
    ordered_keys: list[tuple[date, Direction]] = []
    seen: set[tuple[date, Direction]] = set()

    def _add(dep_day: date, direction: Direction) -> None:
        key = (dep_day, direction)
        if key not in seen:
            seen.add(key)
            ordered_keys.append(key)

    for win in windows:
        pat = win.pattern
        # Reuse exact outbound day-span math so unreachable tolerance days are never queried.
        for dep_day, _, _ in _outbound_day_spans(
            win.outbound_date,
            clock_to_minutes(pat.outbound_after),
            clock_to_minutes(pat.outbound_before),
            profile.tolerance_minutes,
            start_date,
        ):
            _add(dep_day, "outbound")

        _add(win.return_date, "return")
        arr_limit_min = (
            clock_to_minutes(pat.return_arrive_before_next_day) + profile.tolerance_minutes
        )
        if arr_limit_min > 0:
            _add(win.return_date + timedelta(days=1), "return")

    # Sort chronologically so capped runs (--max-tasks N) always get paired outbound + return dates.
    ordered_keys.sort(key=lambda item: (item[0], 0 if item[1] == "outbound" else 1))

    tasks: list[SearchTask] = []
    for dep_day, direction in ordered_keys:
        prefix = "out" if direction == "outbound" else "ret"
        origins = (profile.origin,) if direction == "outbound" else ("REGION",)
        destinations = ("REGION",) if direction == "outbound" else (profile.origin,)
        tasks.append(
            SearchTask(
                task_id=f"kiwi:{prefix}:{dep_day.isoformat()}",
                direction=direction,
                origins=origins,
                destinations=destinations,
                departure_date=dep_day,
                metro_code="REGION",
                currency=profile.currency,
                max_stops=profile.max_stops,
                adults=profile.adults,
                cabin=profile.cabin,
            )
        )
    return tasks


def build_kiwi_batch_tasks(
    profile: ProfileConfig,
    per_metro_tasks: list[SearchTask],
    *,
    batch_size: int = _KIWI_DEFAULT_BATCH_SIZE,
) -> list[SearchTask]:
    """Batch per-metro SearchTasks by (date, direction, hour_span) into small airport groups.

    Each batch queries at most ``batch_size`` explicit airports within the exact departure hour
    window so Kiwi's 50-result server cap is rarely hit; any batch that still hits the cap is
    automatically split by ``split_kiwi_task``.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")

    grouped: dict[tuple[date, Direction, int, int], set[str]] = {}
    for task in per_metro_tasks:
        if task.direction == "round_trip":
            continue
        lo_h = task.earliest_dep_hour if task.earliest_dep_hour is not None else 0
        hi_h = task.latest_dep_hour if task.latest_dep_hour is not None else 23
        remote_codes = task.destinations if task.direction == "outbound" else task.origins
        bucket = grouped.setdefault((task.departure_date, task.direction, lo_h, hi_h), set())
        for code in remote_codes:
            cleaned = code.strip().upper()
            if len(cleaned) == 3 and cleaned.isalpha() and cleaned != profile.origin:
                bucket.add(cleaned)

    ordered_keys = sorted(
        grouped.keys(),
        key=lambda item: (item[0], 0 if item[1] == "outbound" else 1, item[2], item[3]),
    )

    tasks: list[SearchTask] = []
    for dep_day, direction, lo_h, hi_h in ordered_keys:
        airports = sorted(grouped[(dep_day, direction, lo_h, hi_h)])
        prefix = "out" if direction == "outbound" else "ret"
        for batch_idx, start in enumerate(range(0, len(airports), batch_size)):
            chunk = tuple(airports[start : start + batch_size])
            origins = (profile.origin,) if direction == "outbound" else chunk
            destinations = chunk if direction == "outbound" else (profile.origin,)
            tasks.append(
                SearchTask(
                    task_id=f"kiwi:{prefix}:{dep_day.isoformat()}:{lo_h}-{hi_h}:b{batch_idx}",
                    direction=direction,
                    origins=origins,
                    destinations=destinations,
                    departure_date=dep_day,
                    earliest_dep_hour=lo_h,
                    latest_dep_hour=hi_h,
                    metro_code=",".join(chunk),
                    currency=profile.currency,
                    max_stops=profile.max_stops,
                    adults=profile.adults,
                    cabin=profile.cabin,
                )
            )
    return tasks


def build_kiwi_round_trip_tasks(
    profile: ProfileConfig,
    windows: list[PatternWindow],
    stage1_quotes: list[Quote],
    *,
    batch_size: int = _KIWI_DEFAULT_BATCH_SIZE,
) -> list[SearchTask]:
    """Build schedule-pruned Kiwi round-trip tasks for all airlines from Stage 1 quotes.

    Only queries (airports, outbound_window, return_window) combinations where Stage 1
    found both an outbound and a return flight fitting the configured window + tolerance
    (regardless of one-way price or airline), batched into small airport groups.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")

    metro_map: dict[str, str] = {}
    if profile.allow_same_city_airports:
        for metro, members in profile.metro_groups.items():
            for code in members:
                metro_map[code.strip().upper()] = metro.strip().upper()

    out_by_metro: dict[str, list[tuple[str, datetime]]] = {}
    ret_by_metro: dict[str, list[tuple[str, datetime, datetime]]] = {}
    for q in stage1_quotes:
        if q.currency.upper() != profile.currency.upper() or not q.legs or q.price <= 0:
            continue
        if q.direction == "outbound":
            dest = q.legs[-1].destination.strip().upper()
            if dest == profile.origin:
                continue
            metro = metro_map.get(dest, dest)
            out_by_metro.setdefault(metro, []).append((dest, q.legs[0].departure_local))
        elif q.direction == "return":
            orig = q.legs[0].origin.strip().upper()
            if orig == profile.origin:
                continue
            metro = metro_map.get(orig, orig)
            ret_by_metro.setdefault(metro, []).append(
                (orig, q.legs[0].departure_local, q.legs[-1].arrival_local)
            )

    active_metros = sorted(set(out_by_metro) & set(ret_by_metro))
    if not active_metros:
        return []

    tol = timedelta(minutes=profile.tolerance_minutes)
    grouped: dict[tuple[datetime, datetime, datetime, datetime, date, date], set[str]] = {}

    for win in windows:
        if any(b.overlaps(win.outbound_date, win.return_date) for b in profile.blackout_dates):
            continue
        pat = win.pattern
        out_start = (
            datetime.combine(win.outbound_date, dt_time(0, 0))
            + timedelta(minutes=clock_to_minutes(pat.outbound_after))
            - tol
        )
        out_end = (
            datetime.combine(win.outbound_date, dt_time(0, 0))
            + timedelta(minutes=clock_to_minutes(pat.outbound_before))
            + tol
        )
        ret_start = (
            datetime.combine(win.return_date, dt_time(0, 0))
            + timedelta(minutes=clock_to_minutes(pat.return_depart_after))
            - tol
        )
        ret_end = (
            datetime.combine(win.return_date + timedelta(days=1), dt_time(0, 0))
            + timedelta(minutes=clock_to_minutes(pat.return_arrive_before_next_day))
            + tol
        )

        key = (out_start, out_end, ret_start, ret_end, win.outbound_date, win.return_date)
        for metro in active_metros:
            matching_out_airports = {
                dest for dest, dep_dt in out_by_metro[metro] if out_start <= dep_dt <= out_end
            }
            if not matching_out_airports:
                continue
            matching_ret_airports = {
                orig
                for orig, dep_dt, arr_dt in ret_by_metro[metro]
                if dep_dt >= ret_start and arr_dt <= ret_end
            }
            if not matching_ret_airports:
                continue
            if not profile.allow_same_city_airports:
                both = matching_out_airports & matching_ret_airports
                if not both:
                    continue
                airports_to_add = both
            else:
                airports_to_add = matching_out_airports | matching_ret_airports
            grouped.setdefault(key, set()).update(airports_to_add)

    tasks: list[SearchTask] = []
    for key in sorted(grouped.keys(), key=lambda k: (k[4], k[5], k[0], k[2])):
        out_start, out_end, ret_start, ret_end, out_day, ret_day = key
        airports = sorted(grouped[key])
        for batch_idx, start in enumerate(range(0, len(airports), batch_size)):
            chunk = tuple(airports[start : start + batch_size])
            tasks.append(
                SearchTask(
                    task_id=(
                        f"kiwi:rt:{out_day.isoformat()}_{ret_day.isoformat()}"
                        f":{out_start:%H%M}-{out_end:%H%M}"
                        f"_{ret_start:%H%M}-{ret_end:%H%M}:b{batch_idx}"
                    ),
                    direction="round_trip",
                    origins=(profile.origin,),
                    destinations=chunk,
                    departure_date=out_day,
                    return_date=ret_day,
                    earliest_dep_hour=None,
                    latest_dep_hour=None,
                    metro_code=",".join(chunk),
                    currency=profile.currency,
                    max_stops=profile.max_stops,
                    adults=profile.adults,
                    cabin=profile.cabin,
                    outbound_window_start=out_start,
                    outbound_window_end=out_end,
                    return_window_start=ret_start,
                    return_window_end=ret_end,
                )
            )
    return tasks


def weekday_hub_checks(
    profile: ProfileConfig, quotes: list[Quote], planned: list[SearchTask]
) -> list[SearchTask]:
    """Probe one promising non-weekend date pair per hub and ISO week."""
    hubs = {h.strip().upper() for h in profile.legacy_rt_hubs if h.strip()}
    expected_currency = profile.currency.upper()
    covered = {
        (code.strip().upper(), t.departure_date, t.return_date)
        for t in planned
        for code in t.destinations
    }
    outbound: dict[tuple[str, date], float] = {}
    inbound: dict[tuple[str, date], float] = {}
    for q in quotes:
        if (
            not q.legs
            or (len(q.legs) - 1) > profile.max_stops
            or q.direction == "round_trip"
            or q.currency.upper() != expected_currency
            or not isfinite(q.price)
            or q.price <= 0
        ):
            continue
        code = (
            q.legs[-1].destination if q.direction == "outbound" else q.legs[0].origin
        ).strip().upper()
        if code not in hubs:
            continue
        index = outbound if q.direction == "outbound" else inbound
        key = (code, q.legs[0].departure_local.date())
        index[key] = min(q.price, index.get(key, q.price))
    best: dict[tuple[str, int, int], tuple[float, date, date]] = {}
    for (code, day), price in outbound.items():
        year, week, _ = day.isocalendar()
        for nights in range(profile.min_nights, profile.max_nights + 1):
            back = day + timedelta(days=nights)
            if (code, back) not in inbound or (code, day, back) in covered:
                continue
            if any(b.overlaps(day, back) for b in profile.blackout_dates):
                continue
            candidate = (price + inbound[code, back], day, back)
            slot = (code, year, week)
            best[slot] = min(candidate, best.get(slot, candidate))
    return [
        SearchTask(
            task_id=f"kiwi:hub:{code}:{day}_{back}",
            direction="round_trip",
            origins=(profile.origin,),
            destinations=(code,),
            departure_date=day,
            return_date=back,
            metro_code=code,
            currency=profile.currency,
            adults=profile.adults,
            cabin=profile.cabin,
            max_stops=profile.max_stops,
            outbound_window_start=datetime.combine(day, dt_time.min),
            outbound_window_end=datetime.combine(day, dt_time(23, 59, 59)),
            return_window_start=datetime.combine(back, dt_time.min),
            return_window_end=datetime.combine(back, dt_time(23, 59, 59)),
        )
        for (code, _, _), (_, day, back) in sorted(best.items())
    ]


def build_kiwi_direct_rt_tasks(
    profile: ProfileConfig,
    start_date: date,
    *,
    max_weekends: int | None = None,
    already_planned: list[SearchTask] | None = None,
    batch_size: int | None = None,
) -> list[SearchTask]:
    """Build direct Kiwi round-trip tasks across seed_airports (rt_only) or legacy_rt_hubs."""
    if not profile.rt_only and not profile.rt_sample_nights:
        return []
    raw_airports = profile.seed_airports if profile.rt_only else profile.legacy_rt_hubs
    airports = sorted(
        {
            code.strip().upper()
            for code in raw_airports
            if code.strip() and code.strip().upper() != profile.origin.upper()
        }
    )
    if not airports:
        return []

    sample_nights = profile.rt_sample_nights or [
        n
        for n in (profile.min_nights, (profile.min_nights + profile.max_nights) // 2)
        if profile.min_nights <= n <= profile.max_nights
    ]
    sample_nights = sorted(set(sample_nights))
    if not sample_nights:
        return []

    horizon_end = start_date + timedelta(days=profile.horizon_months * 30 + 2)
    if max_weekends is not None:
        horizon_end = min(
            horizon_end, start_date + timedelta(days=max_weekends * 7 + max(sample_nights))
        )

    covered = {
        (code.strip().upper(), t.departure_date, t.return_date)
        for t in (already_planned or ())
        for code in t.destinations
        if t.direction == "round_trip"
    }

    step = max(1, profile.rt_step_days)
    # 1-stop round-trips easily hit Kiwi's 50-result cap per airport; keep them 1 airport per query.
    default_batch = 1 if profile.max_stops > 0 else _KIWI_DEFAULT_BATCH_SIZE
    size = max(1, batch_size if batch_size is not None else default_batch)
    tasks: list[SearchTask] = []
    dep = start_date
    while dep <= horizon_end:
        for nights in sample_nights:
            ret = dep + timedelta(days=nights)
            if ret > horizon_end:
                continue
            if any(b.overlaps(dep, ret) for b in profile.blackout_dates):
                continue
            uncovered = [a for a in airports if (a, dep, ret) not in covered]
            if not uncovered:
                continue
            out_start = datetime.combine(dep, dt_time.min)
            out_end = datetime.combine(dep, dt_time(23, 59, 59))
            ret_start = datetime.combine(ret, dt_time.min)
            ret_end = datetime.combine(ret, dt_time(23, 59, 59))
            for batch_idx, i in enumerate(range(0, len(uncovered), size)):
                chunk = tuple(uncovered[i : i + size])
                tasks.append(
                    SearchTask(
                        task_id=f"kiwi:drt:{dep.isoformat()}_{ret.isoformat()}:b{batch_idx}",
                        direction="round_trip",
                        origins=(profile.origin,),
                        destinations=chunk,
                        departure_date=dep,
                        return_date=ret,
                        metro_code=",".join(chunk),
                        currency=profile.currency,
                        max_stops=profile.max_stops,
                        adults=profile.adults,
                        cabin=profile.cabin,
                        outbound_window_start=out_start,
                        outbound_window_end=out_end,
                        return_window_start=ret_start,
                        return_window_end=ret_end,
                    )
                )
        dep += timedelta(days=step)
    return tasks


def split_kiwi_task(task: SearchTask) -> list[SearchTask]:
    """Split a truncated Kiwi SearchTask in half (by airport batch first, then by hour span)."""
    remote = task.destinations if task.direction in ("outbound", "round_trip") else task.origins
    if len(remote) > 1:
        mid = len(remote) // 2
        halves = ((remote[:mid], "a"), (remote[mid:], "b"))
        subtasks: list[SearchTask] = []
        for sub_codes, suffix in halves:
            origins = task.origins if task.direction in ("outbound", "round_trip") else sub_codes
            destinations = (
                sub_codes if task.direction in ("outbound", "round_trip") else task.destinations
            )
            subtasks.append(
                SearchTask(
                    task_id=f"{task.task_id}.{suffix}",
                    direction=task.direction,
                    origins=origins,
                    destinations=destinations,
                    departure_date=task.departure_date,
                    return_date=task.return_date,
                    earliest_dep_hour=task.earliest_dep_hour,
                    latest_dep_hour=task.latest_dep_hour,
                    metro_code=",".join(sub_codes),
                    currency=task.currency,
                    max_stops=task.max_stops,
                    adults=task.adults,
                    cabin=task.cabin,
                    outbound_window_start=task.outbound_window_start,
                    outbound_window_end=task.outbound_window_end,
                    return_window_start=task.return_window_start,
                    return_window_end=task.return_window_end,
                )
            )
        return subtasks

    if task.direction == "round_trip":
        # Kiwi already sorts by PRICE (top 50 cheapest); hour-splitting 1-stop RTs explodes into
        # hundreds of sub-queries per airport and times out GitHub Actions.
        if task.max_stops > 0:
            return []
        if (
            task.outbound_window_start is not None
            and task.outbound_window_end is not None
            and (task.outbound_window_end - task.outbound_window_start) >= timedelta(hours=2)
        ):
            span_sec = int((task.outbound_window_end - task.outbound_window_start).total_seconds())
            mid_dt = task.outbound_window_start + timedelta(seconds=span_sec // 2)
            return [
                SearchTask(
                    task_id=f"{task.task_id}.h0",
                    direction="round_trip",
                    origins=task.origins,
                    destinations=task.destinations,
                    departure_date=task.departure_date,
                    return_date=task.return_date,
                    earliest_dep_hour=task.earliest_dep_hour,
                    latest_dep_hour=task.latest_dep_hour,
                    metro_code=task.metro_code,
                    currency=task.currency,
                    max_stops=task.max_stops,
                    adults=task.adults,
                    cabin=task.cabin,
                    outbound_window_start=task.outbound_window_start,
                    outbound_window_end=mid_dt,
                    return_window_start=task.return_window_start,
                    return_window_end=task.return_window_end,
                ),
                SearchTask(
                    task_id=f"{task.task_id}.h1",
                    direction="round_trip",
                    origins=task.origins,
                    destinations=task.destinations,
                    departure_date=task.departure_date,
                    return_date=task.return_date,
                    earliest_dep_hour=task.earliest_dep_hour,
                    latest_dep_hour=task.latest_dep_hour,
                    metro_code=task.metro_code,
                    currency=task.currency,
                    max_stops=task.max_stops,
                    adults=task.adults,
                    cabin=task.cabin,
                    outbound_window_start=mid_dt + timedelta(seconds=1),
                    outbound_window_end=task.outbound_window_end,
                    return_window_start=task.return_window_start,
                    return_window_end=task.return_window_end,
                ),
            ]
        if (
            task.return_window_start is not None
            and task.return_window_end is not None
            and (task.return_window_end - task.return_window_start) >= timedelta(hours=2)
        ):
            span_sec = int((task.return_window_end - task.return_window_start).total_seconds())
            mid_dt = task.return_window_start + timedelta(seconds=span_sec // 2)
            return [
                SearchTask(
                    task_id=f"{task.task_id}.r0",
                    direction="round_trip",
                    origins=task.origins,
                    destinations=task.destinations,
                    departure_date=task.departure_date,
                    return_date=task.return_date,
                    earliest_dep_hour=task.earliest_dep_hour,
                    latest_dep_hour=task.latest_dep_hour,
                    metro_code=task.metro_code,
                    currency=task.currency,
                    max_stops=task.max_stops,
                    adults=task.adults,
                    cabin=task.cabin,
                    outbound_window_start=task.outbound_window_start,
                    outbound_window_end=task.outbound_window_end,
                    return_window_start=task.return_window_start,
                    return_window_end=mid_dt,
                ),
                SearchTask(
                    task_id=f"{task.task_id}.r1",
                    direction="round_trip",
                    origins=task.origins,
                    destinations=task.destinations,
                    departure_date=task.departure_date,
                    return_date=task.return_date,
                    earliest_dep_hour=task.earliest_dep_hour,
                    latest_dep_hour=task.latest_dep_hour,
                    metro_code=task.metro_code,
                    currency=task.currency,
                    max_stops=task.max_stops,
                    adults=task.adults,
                    cabin=task.cabin,
                    outbound_window_start=task.outbound_window_start,
                    outbound_window_end=task.outbound_window_end,
                    return_window_start=mid_dt + timedelta(seconds=1),
                    return_window_end=task.return_window_end,
                ),
            ]
        return []

    lo_h = task.earliest_dep_hour if task.earliest_dep_hour is not None else 0
    hi_h = task.latest_dep_hour if task.latest_dep_hour is not None else 23
    if lo_h < hi_h:
        mid_h = (lo_h + hi_h) // 2
        spans = ((lo_h, mid_h, "h0"), (mid_h + 1, hi_h, "h1"))
        return [
            SearchTask(
                task_id=f"{task.task_id}.{suffix}",
                direction=task.direction,
                origins=task.origins,
                destinations=task.destinations,
                departure_date=task.departure_date,
                return_date=task.return_date,
                earliest_dep_hour=sub_lo,
                latest_dep_hour=sub_hi,
                metro_code=task.metro_code,
                currency=task.currency,
                max_stops=task.max_stops,
                adults=task.adults,
                cabin=task.cabin,
            )
            for sub_lo, sub_hi, suffix in spans
        ]

    return []


def _currency_matches(formatted_value: str, expected_currency: str) -> bool:
    """Verify Kiwi formattedValue matches expected currency (rejects foreign fallback)."""
    if not formatted_value:
        return True
    expected = expected_currency.upper()
    sym = _CURRENCY_SYMBOLS.get(expected)
    if sym and sym in formatted_value:
        return True
    if expected in formatted_value.upper():
        return True
    # Reject if another known currency symbol appears instead of expected.
    return not any(other_sym in formatted_value for other_sym in _CURRENCY_SYMBOLS.values())


class KiwiQuoteFetcher:
    """Phase 2 QuoteFetcher using Kiwi's keyless GraphQL API (works on cloud datacenter IPs)."""

    name = "kiwi_graphql"

    def __init__(
        self,
        profile: ProfileConfig,
        *,
        gl: str = "IL",
        timeout: float = 25.0,
        split_threshold: int = _KIWI_DEFAULT_SPLIT_THRESHOLD,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._profile = profile
        self._gl = gl
        self._timeout = timeout
        self._split_threshold = max(1, split_threshold)
        self._dest_ids = build_kiwi_destination_ids(profile)
        self._external_client = client
        self._client: httpx.AsyncClient | None = client

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                headers={
                    "Content-Type": "application/json",
                    "Origin": "https://www.kiwi.com",
                    "Referer": "https://www.kiwi.com/",
                },
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._external_client is None:
            await self._client.aclose()
            self._client = None

    def _resolve_station_ids(self, codes: tuple[str, ...]) -> list[str]:
        if codes == ("REGION",):
            return list(self._dest_ids)
        return [
            f"Station:airport:{c.strip().upper()}"
            for c in codes
            if c.strip() and c.strip().upper() != "REGION"
        ]

    async def fetch(self, task: SearchTask) -> tuple[list[Quote], TaskAudit]:
        t0 = time.perf_counter()
        is_rt = task.direction == "round_trip"
        remote_codes = (
            task.destinations if task.direction in ("outbound", "round_trip") else task.origins
        )
        target = task.metro_code or ",".join(remote_codes) or "REGION"
        day_iso = task.departure_date.isoformat()

        src_ids = self._resolve_station_ids(task.origins)
        dst_ids = self._resolve_station_ids(task.destinations)
        if not src_ids or not dst_ids:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                detail="Kiwi requires at least one source and destination station or region",
            )

        lo_h = max(0, min(23, task.earliest_dep_hour if task.earliest_dep_hour is not None else 0))
        hi_h = max(lo_h, min(23, task.latest_dep_hour if task.latest_dep_hour is not None else 23))

        if is_rt:
            if task.return_date is None and task.return_window_start is None:
                return [], TaskAudit(
                    task_id=task.task_id,
                    direction=task.direction,
                    target=target,
                    departure_date=day_iso,
                    status="error",
                    detail="Kiwi round_trip task is missing return_date",
                )
            out_start_s = (
                task.outbound_window_start.strftime("%Y-%m-%dT%H:%M:%S")
                if task.outbound_window_start is not None
                else f"{day_iso}T{lo_h:02d}:00:00"
            )
            out_end_s = (
                task.outbound_window_end.strftime("%Y-%m-%dT%H:%M:%S")
                if task.outbound_window_end is not None
                else f"{day_iso}T{hi_h:02d}:59:59"
            )
            ret_iso = (
                task.return_date.isoformat()
                if task.return_date is not None
                else task.return_window_start.date().isoformat()  # type: ignore[union-attr]
            )
            ret_start_s = (
                task.return_window_start.strftime("%Y-%m-%dT%H:%M:%S")
                if task.return_window_start is not None
                else f"{ret_iso}T00:00:00"
            )
            ret_end_s = (
                task.return_window_end.strftime("%Y-%m-%dT%H:%M:%S")
                if task.return_window_end is not None
                else f"{ret_iso}T23:59:59"
            )
            itinerary_input: dict[str, object] = {
                "source": {"ids": src_ids},
                "destination": {"ids": dst_ids},
                "outboundDepartureDate": {"start": out_start_s, "end": out_end_s},
                "inboundDepartureDate": {"start": ret_start_s, "end": ret_end_s},
            }
            query_str = _RETURN_PRICING_QUERY
            root_field = "returnItineraries"
        else:
            itinerary_input = {
                "source": {"ids": src_ids},
                "destination": {"ids": dst_ids},
                "outboundDepartureDate": {
                    "start": f"{day_iso}T{lo_h:02d}:00:00",
                    "end": f"{day_iso}T{hi_h:02d}:59:59",
                },
            }
            query_str = _PRICING_QUERY
            root_field = "onewayItineraries"

        variables = {
            "search": {
                "itinerary": itinerary_input,
                "passengers": {"adults": task.adults, "children": 0, "infants": 0},
                "cabinClass": {
                    "cabinClass": _CABIN_TO_KIWI.get(task.cabin, "ECONOMY"),
                    "applyMixedClasses": False,
                },
            },
            "filter": {"maxStopsCount": task.max_stops, "limit": _KIWI_LIMIT},
            "options": {
                "currency": task.currency.upper(),
                "locale": "en",
                "partner": "skypicker",
                "sortBy": "PRICE",
            },
        }

        try:
            resp = await self._ensure_client().post(
                KIWI_GRAPHQL_URL, json={"query": query_str, "variables": variables}
            )
        except Exception as exc:
            elapsed = round((time.perf_counter() - t0) * 1000, 1)
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                elapsed_ms=elapsed,
                detail=f"{type(exc).__name__}: {exc}",
            )

        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        if resp.status_code in (403, 429, 503):
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="blocked",
                elapsed_ms=elapsed,
                detail=f"HTTP {resp.status_code}",
            )
        if resp.status_code != 200:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                elapsed_ms=elapsed,
                detail=f"HTTP {resp.status_code}",
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                elapsed_ms=elapsed,
                detail=f"invalid JSON: {exc}",
            )

        if not isinstance(payload, dict) or payload.get("errors"):
            err_info = payload.get("errors") if isinstance(payload, dict) else "non-dict"
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                elapsed_ms=elapsed,
                detail=f"Kiwi GraphQL errors: {err_info}",
            )

        block = (payload.get("data") or {}).get(root_field)
        if not isinstance(block, dict):
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                elapsed_ms=elapsed,
                detail=f"Kiwi returned null/invalid {root_field}",
            )

        typename = block.get("__typename")
        if typename == "AppError":
            err_msg = str(block.get("error") or "")
            is_rate = any(k in err_msg.lower() for k in _RATE_LIMIT_KEYWORDS)
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="blocked" if is_rate else "error",
                elapsed_ms=elapsed,
                detail=f"Kiwi AppError: {err_msg}",
            )
        if typename != "Itineraries":
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                elapsed_ms=elapsed,
                detail=f"Unexpected Kiwi __typename: {typename!r}",
            )

        itineraries = block.get("itineraries") or []
        is_truncated = len(itineraries) >= self._split_threshold
        if is_truncated:
            logger.warning(
                "kiwi_graphql returned %d raw itineraries (>= %d cap) on %s; marking truncated",
                len(itineraries),
                self._split_threshold,
                task.task_id,
            )

        airport_counts: dict[str, int] = {
            c.strip().upper(): 0
            for c in remote_codes
            if c.strip() and c.strip().upper() != "REGION"
        }
        quotes: list[Quote] = []
        for itin in itineraries:
            if not isinstance(itin, dict):
                continue

            if is_rt:
                legs_tuple = _parse_kiwi_sector(itin.get("outbound"), task.max_stops)
                ret_legs_tuple = _parse_kiwi_sector(itin.get("inbound"), task.max_stops)
                if not legs_tuple or not ret_legs_tuple:
                    continue
                remote = legs_tuple[-1].destination
            else:
                legs_tuple = _parse_kiwi_sector(itin.get("sector"), task.max_stops)
                ret_legs_tuple = ()
                if not legs_tuple:
                    continue
                remote = (
                    legs_tuple[-1].destination
                    if task.direction == "outbound"
                    else legs_tuple[0].origin
                )

            if not is_eligible_destination(remote, self._profile):
                continue

            price_obj = itin.get("price") or {}
            formatted_val = str(price_obj.get("formattedValue") or "")
            if not _currency_matches(formatted_val, task.currency):
                logger.warning(
                    "Skipping Kiwi quote on %s: formattedValue %r != %s",
                    task.task_id,
                    formatted_val,
                    task.currency,
                )
                continue

            try:
                price = float(price_obj.get("amount"))
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue

            booking_url = build_booking_url(
                legs_tuple,
                return_legs=ret_legs_tuple,
                is_one_way=not is_rt,
                adults=task.adults,
                cabin=task.cabin,
                currency=task.currency,
                gl=self._gl,
            )
            quotes.append(
                Quote(
                    direction=task.direction,
                    price=price,
                    currency=task.currency.upper(),
                    legs=legs_tuple,
                    return_legs=ret_legs_tuple,
                    source=self.name,
                    booking_url=booking_url,
                )
            )
            airport_counts[remote] = airport_counts.get(remote, 0) + 1

        if is_truncated:
            return quotes, TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="truncated",
                quotes_found=len(quotes),
                elapsed_ms=elapsed,
                detail=(
                    f"Kiwi returned {len(itineraries)} raw itineraries "
                    f"(>= {self._split_threshold} cap)"
                ),
                airport_quotes=airport_counts,
            )

        status = "ok" if quotes else "empty"
        return quotes, TaskAudit(
            task_id=task.task_id,
            direction=task.direction,
            target=target,
            departure_date=day_iso,
            status=status,
            quotes_found=len(quotes),
            elapsed_ms=elapsed,
            airport_quotes=airport_counts,
        )
