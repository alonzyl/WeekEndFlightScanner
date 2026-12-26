"""Phase 3 pure trip combiner: pairs outbound/return quotes, enforces rules, and ranks deals."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from math import isfinite
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from flight_engine.calendar_tasks import PatternWindow, weekend_key_for_return
from flight_engine.config import BaggageRulesConfig, ProfileConfig, clock_to_minutes
from flight_engine.fetchers.google_ssr import build_booking_url
from flight_engine.intelligence import EXCEPTIONAL_BUDGET, Discovery, work_impact
from flight_engine.models import FlightLeg, FullOffer, Quote, TripDeal
from flight_engine.sources.geo import airport_city, airport_timezone

_UTC = ZoneInfo("UTC")


@lru_cache(maxsize=256)
def _zone(tz_name: str) -> ZoneInfo:
    return ZoneInfo(tz_name)


def _airport_to_metro(profile: ProfileConfig) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if not profile.allow_same_city_airports:
        return mapping
    for metro, members in profile.metro_groups.items():
        for code in members:
            mapping[code.strip().upper()] = metro.strip().upper()
    return mapping


def _to_utc(local_dt: datetime, airport_iata: str) -> datetime:
    tz = _zone(airport_timezone(airport_iata))
    return local_dt.replace(tzinfo=tz).astimezone(_UTC)


def _outbound_tolerance_used(
    dep_local: datetime,
    win: PatternWindow,
    tolerance_min: int,
) -> int | None:
    """Return tolerance minutes used if outbound departure fits the window, else None."""
    if win.unrestricted or win.pattern is None:
        return 0 if dep_local.date() == win.outbound_date else None
    after_m = clock_to_minutes(win.pattern.outbound_after)
    before_m = clock_to_minutes(win.pattern.outbound_before)
    win_start = datetime.combine(win.outbound_date, time(after_m // 60, after_m % 60))
    win_end = datetime.combine(win.outbound_date, time(before_m // 60, before_m % 60))

    if win_start <= dep_local <= win_end:
        return 0
    if dep_local < win_start:
        diff = int((win_start - dep_local).total_seconds() // 60)
        return diff if diff <= tolerance_min else None
    diff = int((dep_local - win_end).total_seconds() // 60)
    return diff if diff <= tolerance_min else None


def _return_tolerance_used(
    dep_local: datetime,
    arr_local: datetime,
    win: PatternWindow,
    tolerance_min: int,
) -> int | None:
    """Return tolerance minutes used if return dep/arr fit the pattern window, else None."""
    if win.unrestricted or win.pattern is None:
        return 0 if dep_local.date() == win.return_date else None
    ret_after_m = clock_to_minutes(win.pattern.return_depart_after)
    ret_dep_min_dt = datetime.combine(win.return_date, time(ret_after_m // 60, ret_after_m % 60))

    arr_before_m = clock_to_minutes(win.pattern.return_arrive_before_next_day)
    next_day = win.return_date + timedelta(days=1)
    ret_arr_max_dt = datetime.combine(next_day, time(arr_before_m // 60, arr_before_m % 60))

    dep_tol = 0
    if dep_local < ret_dep_min_dt:
        dep_tol = int((ret_dep_min_dt - dep_local).total_seconds() // 60)
        if dep_tol > tolerance_min:
            return None

    arr_tol = 0
    if arr_local > ret_arr_max_dt:
        arr_tol = int((arr_local - ret_arr_max_dt).total_seconds() // 60)
        if arr_tol > tolerance_min:
            return None

    return max(dep_tol, arr_tol)


def _window_deviations(
    out_dep: datetime,
    ret_dep: datetime,
    ret_arr: datetime,
    win: PatternWindow,
) -> tuple[str, ...]:
    """Return human-readable schedule deviations when a candidate relies on tolerance."""
    if win.unrestricted or win.pattern is None:
        return ()
    pat = win.pattern
    deviations: list[str] = []
    after_m = clock_to_minutes(pat.outbound_after)
    before_m = clock_to_minutes(pat.outbound_before)
    win_start = datetime.combine(win.outbound_date, time(after_m // 60, after_m % 60))
    win_end = datetime.combine(win.outbound_date, time(before_m // 60, before_m % 60))
    if not (win_start <= out_dep <= win_end):
        deviations.append(
            f"Outside {pat.outbound_day} outbound {pat.outbound_after}-{pat.outbound_before}"
        )
    ret_after_m = clock_to_minutes(pat.return_depart_after)
    ret_dep_min_dt = datetime.combine(win.return_date, time(ret_after_m // 60, ret_after_m % 60))
    if ret_dep < ret_dep_min_dt:
        deviations.append(f"Return before {pat.return_depart_after}")
    arr_before_m = clock_to_minutes(pat.return_arrive_before_next_day)
    ret_arr_max_dt = datetime.combine(
        win.return_date + timedelta(days=1), time(arr_before_m // 60, arr_before_m % 60)
    )
    if ret_arr > ret_arr_max_dt:
        deviations.append(f"Landing after {pat.return_arrive_before_next_day}")
    return tuple(deviations)


def _baggage_adjustment(
    profile: ProfileConfig,
    baggage_rules: BaggageRulesConfig,
    out_leg: FlightLeg,
    ret_leg: FlightLeg,
) -> tuple[float, str, bool]:
    """Compute any required baggage fee adjustment, note, and verified-inclusion flag."""
    r_out = baggage_rules.for_carrier(out_leg.carrier)
    r_ret = baggage_rules.for_carrier(ret_leg.carrier)
    if profile.baggage == "personal_item":
        if r_out.personal_item_included and r_ret.personal_item_included:
            return 0.0, "Personal item included", True
        return 0.0, "Check airline personal-item policy", False

    fee = r_out.cabin_trolley_fee_usd + r_ret.cabin_trolley_fee_usd
    if fee <= 0:
        return 0.0, "Cabin trolley included", True
    if profile.currency.upper() != "USD":
        return (
            0.0,
            f"Est. +USD {fee:.0f} cabin trolley fee (not added to {profile.currency} total)",
            True,
        )
    return fee, f"Includes est. +USD {fee:.0f} cabin trolley fee", True


def _typical_savings_pct(out_q: Quote, ret_q: Quote, base_total: float) -> float | None:
    if (
        out_q.typical_min is not None
        and out_q.typical_max is not None
        and ret_q.typical_min is not None
        and ret_q.typical_max is not None
    ):
        typical_mid = (
            out_q.typical_min + out_q.typical_max + ret_q.typical_min + ret_q.typical_max
        ) / 2.0
        if typical_mid > 0:
            return round(((typical_mid - base_total) / typical_mid) * 100.0, 1)
    return None


def _round_trip_typical_savings_pct(rt_q: Quote, base_total: float) -> float | None:
    if rt_q.typical_min is not None and rt_q.typical_max is not None:
        typical_mid = (rt_q.typical_min + rt_q.typical_max) / 2.0
        if typical_mid > 0:
            return round(((typical_mid - base_total) / typical_mid) * 100.0, 1)
    return None


@dataclass(frozen=True)
class _CandidateRecord:
    deal: TripDeal
    weekend_key: tuple[int, int]
    destination_airport: str
    nonstop: bool
    outbound_arrival: datetime
    return_arrival: datetime
    outbound_booking_url: str
    return_booking_url: str
    round_trip_booking_url: str = ""
    baggage_included: bool = True
    deviations: tuple[str, ...] = ()
    compare_info: dict | None = None


def _build_round_trip_url(out_q: Quote, ret_q: Quote, profile: ProfileConfig) -> str:
    """Build a combined Google Flights round-trip booking deep link for paired quotes."""
    if not (
        out_q.booking_url
        and ret_q.booking_url
        and all(leg.carrier and leg.flight_number for leg in out_q.legs)
        and all(leg.carrier and leg.flight_number for leg in ret_q.legs)
    ):
        return ""
    gl = parse_qs(urlsplit(out_q.booking_url).query).get("gl", ["IL"])[0] or "IL"
    return build_booking_url(
        out_q.legs,
        return_legs=ret_q.legs,
        is_one_way=False,
        adults=profile.adults,
        cabin=profile.cabin,
        currency=profile.currency.upper(),
        gl=gl,
    )


def _to_full_offer(rec: _CandidateRecord) -> FullOffer:
    d = rec.deal
    airline = (
        d.outbound.carrier
        if d.outbound.carrier == d.inbound.carrier
        else f"{d.outbound.carrier}/{d.inbound.carrier}"
    )
    offer_links: dict[str, str] = {}
    if rec.round_trip_booking_url:
        offer_links["round_trip"] = rec.round_trip_booking_url
    if rec.outbound_booking_url:
        offer_links["outbound"] = rec.outbound_booking_url
    if rec.return_booking_url:
        offer_links["return"] = rec.return_booking_url
    return FullOffer(
        outbound_date=d.outbound.departure_local.date(),
        return_date=d.inbound.departure_local.date(),
        destination=rec.destination_airport,
        destination_city=d.destination_city,
        destination_airports=d.destination_airports,
        price=d.total_price,
        currency=d.currency,
        airline=airline,
        outbound_airline=d.outbound.carrier,
        return_airline=d.inbound.carrier,
        outbound_flight_number=d.outbound.flight_number,
        return_flight_number=d.inbound.flight_number,
        outbound_departure=d.outbound.departure_local,
        outbound_arrival=rec.outbound_arrival,
        return_departure=d.inbound.departure_local,
        return_arrival=rec.return_arrival,
        nonstop=rec.nonstop,
        booking_links=offer_links,
        pattern_name=d.pattern_name,
        usable_hours=d.usable_hours,
        score=d.score,
        insights=d.insights,
    )


def build_trip_report_deals(
    profile: ProfileConfig,
    baggage_rules: BaggageRulesConfig,
    windows: list[PatternWindow],
    quotes: list[Quote],
    *,
    discovery: Discovery | None = None,
) -> tuple[list[TripDeal], list[TripDeal], list[FullOffer]]:
    """Pair verified quotes into (top_deals, uncapped_cheap_deals, all_offers)."""
    metro_map = _airport_to_metro(profile)
    out_by_key: dict[tuple[str, date], list[Quote]] = {}
    ret_by_key: dict[tuple[str, date], list[Quote]] = {}
    rt_quotes: list[Quote] = []

    for q in quotes:
        if discovery and (
            not isfinite(q.price)
            or (len(q.legs) - 1) > profile.max_stops
            or (q.direction == "round_trip" and (len(q.return_legs) - 1) > profile.max_stops)
        ):
            continue
        if q.currency.upper() != profile.currency.upper() or not q.legs or q.price <= 0:
            continue
        if q.direction == "outbound":
            dest = q.legs[-1].destination.upper()
            metro = metro_map.get(dest, dest)
            out_by_key.setdefault((metro, q.legs[0].departure_local.date()), []).append(q)
        elif q.direction == "return":
            orig = q.legs[0].origin.upper()
            metro = metro_map.get(orig, orig)
            ret_by_key.setdefault((metro, q.legs[0].departure_local.date()), []).append(q)
        elif q.direction == "round_trip" and q.return_legs:
            rt_quotes.append(q)

    metros = sorted({m for m, _ in out_by_key} & {m for m, _ in ret_by_key})
    raw_candidates: list[_CandidateRecord] = []

    if discovery:
        days = sorted(
            {day for _, day in out_by_key} | {q.legs[0].departure_local.date() for q in rt_quotes}
        )
        base_pat = profile.patterns[0] if profile.patterns else None
        windows = [
            *windows,
            *(
                PatternWindow(base_pat, day, day + timedelta(days=n), True)
                for day in days
                for n in range(profile.min_nights, profile.max_nights + 1)
            ),
        ]
    windows_by_day: dict[date, list[PatternWindow]] = {}
    for window in windows:
        for offset in (0,) if window.unrestricted else (-1, 0, 1):
            windows_by_day.setdefault(window.outbound_date + timedelta(days=offset), []).append(
                window
            )

    for metro in metros:
        for win in windows:
            if any(b.overlaps(win.outbound_date, win.return_date) for b in profile.blackout_dates):
                continue

            out_quotes: list[Quote] = []
            for d_off in (0,) if win.unrestricted else (-1, 0, 1):
                key = (metro, win.outbound_date + timedelta(days=d_off))
                out_quotes.extend(out_by_key.get(key, ()))
            ret_quotes: list[Quote] = []
            for d_off in (0,) if win.unrestricted else (0, 1):
                key = (metro, win.return_date + timedelta(days=d_off))
                ret_quotes.extend(ret_by_key.get(key, ()))

            if not out_quotes or not ret_quotes:
                continue

            # Pre-filter return quotes against this window once before pairing.
            valid_returns: list[tuple[Quote, int]] = []
            for ret_q in ret_quotes:
                ret_tol = _return_tolerance_used(
                    ret_q.legs[0].departure_local,
                    ret_q.legs[-1].arrival_local,
                    win,
                    profile.tolerance_minutes,
                )
                if ret_tol is not None:
                    valid_returns.append((ret_q, ret_tol))
            if not valid_returns:
                continue

            weekend_key = weekend_key_for_return(win.return_date)

            for out_q in out_quotes:
                out_first, out_last = out_q.legs[0], out_q.legs[-1]
                out_tol = _outbound_tolerance_used(
                    out_first.departure_local, win, profile.tolerance_minutes
                )
                if out_tol is None:
                    continue
                arr_utc = _to_utc(out_last.arrival_local, out_last.destination)

                for ret_q, ret_tol in valid_returns:
                    ret_first, ret_last = ret_q.legs[0], ret_q.legs[-1]
                    if any(
                        b.overlaps(
                            out_first.departure_local.date(),
                            ret_last.arrival_local.date(),
                        )
                        for b in profile.blackout_dates
                    ):
                        continue
                    if not profile.allow_mixed_airlines and out_first.carrier != ret_first.carrier:
                        continue
                    if (
                        not profile.allow_same_city_airports
                        and out_last.destination != ret_first.origin
                    ):
                        continue

                    dep_utc = _to_utc(ret_first.departure_local, ret_first.origin)
                    usable_hours = round((dep_utc - arr_utc).total_seconds() / 3600.0, 1)
                    if usable_hours <= 0:
                        continue

                    bag_fee, bag_note, bag_ok = _baggage_adjustment(
                        profile, baggage_rules, out_first, ret_first
                    )
                    base_total = out_q.price + ret_q.price
                    total_price = round(base_total + bag_fee, 2)
                    compare_info: dict | None = None
                    if discovery:
                        compare_info = discovery.compare(
                            out_last.destination,
                            ret_first.origin,
                            out_first.departure_local,
                            ret_first.departure_local,
                            total_price,
                        )
                        if win.unrestricted and not compare_info["exceptional_reason"]:
                            continue
                    elif total_price > profile.max_budget:
                        continue

                    tol_used = max(out_tol, ret_tol)
                    dest_airports = tuple(sorted({out_last.destination, ret_first.origin}))
                    round_trip_url = _build_round_trip_url(out_q, ret_q, profile)
                    booking_links = tuple(
                        (label, url)
                        for label, url in (
                            ("Round-Trip", round_trip_url),
                            ("Outbound", out_q.booking_url),
                            ("Return", ret_q.booking_url),
                        )
                        if url
                    )

                    deal = TripDeal(
                        pattern_name="all-week" if win.unrestricted else win.pattern.name,
                        destination_city=airport_city(out_last.destination),
                        destination_airports=dest_airports,
                        outbound=out_first,
                        inbound=ret_first,
                        total_price=total_price,
                        currency=profile.currency.upper(),
                        usable_hours=usable_hours,
                        score=0.0,
                        is_separate_tickets=True,
                        is_mixed_airlines=out_first.carrier != ret_first.carrier,
                        is_different_airports=out_last.destination != ret_first.origin,
                        tolerance_minutes_used=tol_used,
                        booking_links=booking_links,
                        baggage_note=bag_note,
                        fx_warning=(
                            "Separate tickets: pay in airline's native currency to avoid DCC."
                        ),
                        typical_savings_pct=_typical_savings_pct(out_q, ret_q, base_total),
                    )
                    raw_candidates.append(
                        _CandidateRecord(
                            deal=deal,
                            weekend_key=weekend_key,
                            destination_airport=out_last.destination,
                            nonstop=len(out_q.legs) == 1 and len(ret_q.legs) == 1,
                            outbound_arrival=out_last.arrival_local,
                            return_arrival=ret_last.arrival_local,
                            outbound_booking_url=out_q.booking_url,
                            return_booking_url=ret_q.booking_url,
                            round_trip_booking_url=round_trip_url,
                            baggage_included=bag_ok,
                            deviations=(
                                _window_deviations(
                                    out_first.departure_local,
                                    ret_first.departure_local,
                                    ret_last.arrival_local,
                                    win,
                                )
                                if tol_used
                                else ()
                            ),
                            compare_info=compare_info,
                        )
                    )

    for rt_q in rt_quotes:
        out_first, out_last = rt_q.legs[0], rt_q.legs[-1]
        ret_first, ret_last = rt_q.return_legs[0], rt_q.return_legs[-1]
        is_mixed = out_first.carrier != ret_first.carrier
        is_diff_airports = out_last.destination != ret_first.origin
        if not profile.allow_mixed_airlines and is_mixed:
            continue
        if not profile.allow_same_city_airports and is_diff_airports:
            continue
        if is_diff_airports and (
            metro_map.get(out_last.destination.upper(), out_last.destination.upper())
            != metro_map.get(ret_first.origin.upper(), ret_first.origin.upper())
        ):
            continue
        if any(
            b.overlaps(
                out_first.departure_local.date(),
                ret_last.arrival_local.date(),
            )
            for b in profile.blackout_dates
        ):
            continue

        arr_utc = _to_utc(out_last.arrival_local, out_last.destination)
        dep_utc = _to_utc(ret_first.departure_local, ret_first.origin)
        usable_hours = round((dep_utc - arr_utc).total_seconds() / 3600.0, 1)
        if usable_hours <= 0:
            continue

        bag_fee, bag_note, bag_ok = _baggage_adjustment(
            profile, baggage_rules, out_first, ret_first
        )
        base_total = rt_q.price
        total_price = round(base_total + bag_fee, 2)
        if not discovery and total_price > profile.max_budget:
            continue

        is_separate = is_mixed or is_diff_airports
        gl = (
            parse_qs(urlsplit(rt_q.booking_url).query).get("gl", ["IL"])[0] or "IL"
            if rt_q.booking_url
            else "IL"
        )
        rt_url = rt_q.booking_url or (
            build_booking_url(
                rt_q.legs,
                return_legs=rt_q.return_legs,
                is_one_way=False,
                adults=profile.adults,
                cabin=profile.cabin,
                currency=profile.currency.upper(),
                gl=gl,
            )
            if all(leg.carrier and leg.flight_number for leg in (*rt_q.legs, *rt_q.return_legs))
            else ""
        )
        if is_separate:
            out_url = (
                build_booking_url(
                    rt_q.legs,
                    is_one_way=True,
                    adults=profile.adults,
                    cabin=profile.cabin,
                    currency=profile.currency.upper(),
                    gl=gl,
                )
                if all(leg.carrier and leg.flight_number for leg in rt_q.legs)
                else ""
            )
            ret_url = (
                build_booking_url(
                    rt_q.return_legs,
                    is_one_way=True,
                    adults=profile.adults,
                    cabin=profile.cabin,
                    currency=profile.currency.upper(),
                    gl=gl,
                )
                if all(leg.carrier and leg.flight_number for leg in rt_q.return_legs)
                else ""
            )
            rt_booking_links = tuple(
                (label, url)
                for label, url in (
                    ("Round-Trip", rt_url),
                    ("Outbound", out_url),
                    ("Return", ret_url),
                )
                if url
            )
            fx_warn = "Separate tickets: pay in airline's native currency to avoid DCC."
        else:
            out_url = ""
            ret_url = ""
            rt_booking_links = (("Round-Trip", rt_url),) if rt_url else ()
            fx_warn = ""

        dest_airports = tuple(sorted({out_last.destination, ret_first.origin}))
        for win in windows_by_day.get(out_first.departure_local.date(), []):
            if any(b.overlaps(win.outbound_date, win.return_date) for b in profile.blackout_dates):
                continue
            out_tol = _outbound_tolerance_used(
                out_first.departure_local, win, profile.tolerance_minutes
            )
            if out_tol is None:
                continue
            ret_tol = _return_tolerance_used(
                ret_first.departure_local,
                ret_last.arrival_local,
                win,
                profile.tolerance_minutes,
            )
            if ret_tol is None:
                continue

            rt_compare_info: dict | None = None
            if discovery:
                rt_compare_info = discovery.compare(
                    out_last.destination,
                    ret_first.origin,
                    out_first.departure_local,
                    ret_first.departure_local,
                    total_price,
                )
                if win.unrestricted and not rt_compare_info["exceptional_reason"]:
                    continue
            tol_used = max(out_tol, ret_tol)
            deal = TripDeal(
                pattern_name="all-week" if win.unrestricted else win.pattern.name,
                destination_city=airport_city(out_last.destination),
                destination_airports=dest_airports,
                outbound=out_first,
                inbound=ret_first,
                total_price=total_price,
                currency=profile.currency.upper(),
                usable_hours=usable_hours,
                score=0.0,
                is_separate_tickets=is_separate,
                is_mixed_airlines=is_mixed,
                is_different_airports=is_diff_airports,
                tolerance_minutes_used=tol_used,
                booking_links=rt_booking_links,
                baggage_note=bag_note,
                fx_warning=fx_warn,
                typical_savings_pct=_round_trip_typical_savings_pct(rt_q, base_total),
            )
            raw_candidates.append(
                _CandidateRecord(
                    deal=deal,
                    weekend_key=weekend_key_for_return(win.return_date),
                    destination_airport=out_last.destination,
                    nonstop=len(rt_q.legs) == 1 and len(rt_q.return_legs) == 1,
                    outbound_arrival=out_last.arrival_local,
                    return_arrival=ret_last.arrival_local,
                    outbound_booking_url=out_url,
                    return_booking_url=ret_url,
                    round_trip_booking_url=rt_url,
                    baggage_included=bag_ok,
                    deviations=(
                        _window_deviations(
                            out_first.departure_local,
                            ret_first.departure_local,
                            ret_last.arrival_local,
                            win,
                        )
                        if tol_used
                        else ()
                    ),
                    compare_info=rt_compare_info,
                )
            )

    if not raw_candidates:
        return [], [], []

    dedup: dict[tuple[object, ...], _CandidateRecord] = {}
    for rec in raw_candidates:
        deal = rec.deal
        key = (
            rec.destination_airport,
            deal.inbound.origin,
            deal.outbound.carrier,
            deal.outbound.flight_number,
            deal.outbound.departure_local,
            deal.inbound.carrier,
            deal.inbound.flight_number,
            deal.inbound.departure_local,
        )
        prev = dedup.get(key)
        if prev is None or (
            deal.total_price,
            deal.is_separate_tickets,
            deal.pattern_name == "all-week",
            deal.tolerance_minutes_used,
        ) < (
            prev.deal.total_price,
            prev.deal.is_separate_tickets,
            prev.deal.pattern_name == "all-week",
            prev.deal.tolerance_minutes_used,
        ):
            dedup[key] = rec

    unique = list(dedup.values())
    if discovery:
        return _rank_global(unique, windows, discovery, metro_map)
    max_hours = max(r.deal.usable_hours for r in unique) or 1.0
    scored: list[_CandidateRecord] = []
    for rec in unique:
        d = rec.deal
        price_score = max(0.0, 1.0 - (d.total_price / profile.max_budget))
        time_score = d.usable_hours / max_hours
        pref_bonus = 0.05 if d.total_price <= profile.preferred_budget else 0.0
        tol_penalty = 0.03 * (d.tolerance_minutes_used / max(1, profile.tolerance_minutes))
        score = round(
            profile.price_weight * price_score
            + profile.time_weight * time_score
            + pref_bonus
            - tol_penalty,
            4,
        )
        scored.append(replace(rec, deal=replace(d, score=score)))

    all_offers = sorted(
        (_to_full_offer(rec) for rec in scored),
        key=lambda o: (o.outbound_date, o.return_date, o.price, -o.score, o.destination),
    )

    per_dest_cap = profile.max_deals_per_destination
    per_weekend_cap = profile.max_deals_per_weekend

    if per_weekend_cap is not None:
        by_weekend: dict[tuple[int, int], list[_CandidateRecord]] = {}
        for rec in scored:
            by_weekend.setdefault(rec.weekend_key, []).append(rec)

        selected: list[TripDeal] = []
        counts_by_metro: dict[str, int] = {}
        for wk in sorted(by_weekend):
            wk_recs = sorted(
                by_weekend[wk],
                key=lambda r: (r.deal.total_price, -r.deal.score, -r.deal.usable_hours),
            )
            wk_count = 0
            picked_indices: set[int] = set()
            seen_wk_metros: set[str] = set()

            # Pass 1: prefer distinct destination metros within a weekend so one city's
            # multiple patterns don't consume both its weekend slots and global destination cap.
            for idx, rec in enumerate(wk_recs):
                dest_key = metro_map.get(
                    rec.destination_airport.upper(), rec.destination_airport.upper()
                )
                if dest_key in seen_wk_metros:
                    continue
                if per_dest_cap is not None and counts_by_metro.get(dest_key, 0) >= per_dest_cap:
                    continue
                seen_wk_metros.add(dest_key)
                counts_by_metro[dest_key] = counts_by_metro.get(dest_key, 0) + 1
                selected.append(rec.deal)
                picked_indices.add(idx)
                wk_count += 1
                if len(selected) >= profile.top_deals_limit:
                    return selected, [], all_offers
                if wk_count >= per_weekend_cap:
                    break

            # Pass 2: if fewer than per_weekend_cap distinct metros existed, fill remaining slots.
            if wk_count < per_weekend_cap:
                for idx, rec in enumerate(wk_recs):
                    if idx in picked_indices:
                        continue
                    dest_key = metro_map.get(
                        rec.destination_airport.upper(), rec.destination_airport.upper()
                    )
                    if (
                        per_dest_cap is not None
                        and counts_by_metro.get(dest_key, 0) >= per_dest_cap
                    ):
                        continue
                    counts_by_metro[dest_key] = counts_by_metro.get(dest_key, 0) + 1
                    selected.append(rec.deal)
                    wk_count += 1
                    if len(selected) >= profile.top_deals_limit:
                        return selected, [], all_offers
                    if wk_count >= per_weekend_cap:
                        break
        return selected, [], all_offers

    scored_recs = sorted(
        scored,
        key=lambda r: (-r.deal.score, r.deal.total_price, -r.deal.usable_hours),
    )
    if per_dest_cap is None:
        return [r.deal for r in scored_recs[: profile.top_deals_limit]], [], all_offers

    selected = []
    counts_by_metro = {}
    for rec in scored_recs:
        dest_key = metro_map.get(rec.destination_airport.upper(), rec.destination_airport.upper())
        if counts_by_metro.get(dest_key, 0) >= per_dest_cap:
            continue
        counts_by_metro[dest_key] = counts_by_metro.get(dest_key, 0) + 1
        selected.append(rec.deal)
        if len(selected) >= profile.top_deals_limit:
            break
    return selected, [], all_offers


def build_trip_deals_and_offers(
    profile: ProfileConfig,
    baggage_rules: BaggageRulesConfig,
    windows: list[PatternWindow],
    quotes: list[Quote],
    *,
    discovery: Discovery | None = None,
) -> tuple[list[TripDeal], list[FullOffer]]:
    """Pair verified outbound and return quotes into top TripDeals and all FullOffers."""
    deals, _, offers = build_trip_report_deals(
        profile, baggage_rules, windows, quotes, discovery=discovery
    )
    return deals, offers


def _rank_global(
    records: list[_CandidateRecord],
    windows: list[PatternWindow],
    scan: Discovery,
    metros: dict[str, str],
) -> tuple[list[TripDeal], list[TripDeal], list[FullOffer]]:
    p = scan.profile
    patterns = {
        w.pattern.name: w.pattern for w in windows if not w.unrestricted and w.pattern is not None
    }
    offers = []
    pools: dict[str, list[tuple[TripDeal, tuple[int, int], str]]] = {
        "exact": [],
        "flexible": [],
        "exceptional": [],
    }
    cheap_pool: list[tuple[TripDeal, tuple[int, int], str]] = []
    exc_budget = max(p.max_budget, p.exceptional_budget, EXCEPTIONAL_BUDGET)
    for rec in records:
        d = rec.deal
        out, back = d.outbound, d.inbound
        info = (
            dict(rec.compare_info)
            if rec.compare_info is not None
            else scan.compare(
                rec.destination_airport,
                back.origin,
                out.departure_local,
                back.departure_local,
                d.total_price,
            )
        )
        info.update(work_impact(out.departure_local, rec.return_arrival))
        pat = patterns.get(d.pattern_name)
        deviations = list(rec.deviations) if pat and d.tolerance_minutes_used else []
        match = "history_only"
        if pat and d.total_price <= p.preferred_budget and info["vacation_days"] <= 1:
            match = "flexible" if d.tolerance_minutes_used else "exact"
        elif info["exceptional_reason"]:
            match = "exceptional"
        info.update(match=match, deviations=deviations)
        budget_cap = (
            exc_budget if (match == "exceptional" or info["exceptional_reason"]) else p.max_budget
        )
        value = p.price_weight * max(0, 1 - d.total_price / budget_cap) + p.time_weight * min(
            d.usable_hours / 72, 1
        )
        pos_discount = max(0.0, float(info["discount_pct"] or 0.0))
        score = value + pos_discount / 100 - 0.05 * info["vacation_days"]
        d = replace(d, insights=info, score=round(score, 4))
        offers.append(_to_full_offer(replace(rec, deal=d)))
        if match in pools and rec.baggage_included:
            pools[match].append((d, rec.weekend_key, rec.destination_airport))
        if info["exceptional_reason"] and rec.baggage_included:
            cheap_pool.append((d, rec.weekend_key, rec.destination_airport))

    def _pick_cheap(max_count: int) -> list[TripDeal]:
        picked: list[TripDeal] = []
        if max_count <= 0:
            return picked
        cheap_cities: Counter[str] = Counter()
        for deal, _, airport in sorted(
            cheap_pool,
            key=lambda item: (
                -item[0].score,
                item[0].total_price,
                item[0].outbound.departure_local,
            ),
        ):
            if len(picked) >= max_count:
                break
            city_key = metros.get(airport, airport)
            if (
                p.max_deals_per_destination is not None
                and cheap_cities[city_key] >= p.max_deals_per_destination
            ):
                continue
            cheap_cities[city_key] += 1
            picked.append(deal)
        return picked

    selected = []
    cities = Counter()
    weeks = Counter()

    def pick(group: str, limit: int):
        for deal, week, airport in sorted(
            pools[group],
            key=lambda item: (
                -item[0].score,
                item[0].total_price,
                item[0].outbound.departure_local,
            ),
        ):
            if len(selected) >= limit:
                break
            exceptional = group == "exceptional"
            city = (exceptional, metros.get(airport, airport))
            if (
                p.max_deals_per_destination is not None
                and cities[city] >= p.max_deals_per_destination
            ):
                continue
            if (
                p.max_deals_per_weekend is not None
                and weeks[exceptional, week] >= p.max_deals_per_weekend
            ):
                continue
            cities[city] += 1
            weeks[exceptional, week] += 1
            selected.append(deal)

    # When patterns exist, keep weekend-first `selected` plus a separate uncapped `cheap_deals`;
    # when patterns are empty (worldwide cheap-deals profile), `selected` IS the cheap-deals list.
    limit = p.top_deals_limit
    if not p.patterns:
        selected = _pick_cheap(limit)
        cheap_deals: list[TripDeal] = []
    else:
        cheap_deals = _pick_cheap(p.cheap_deals_limit)
        reserve = min(limit // 5, len(pools["exceptional"]))
        for group in ("exact", "flexible"):
            pick(group, limit - reserve)
        pick("exceptional", limit)
        if len(selected) < limit and reserve:
            for group in ("exact", "flexible"):
                pools[group] = [row for row in pools[group] if row[0] not in selected]
                pick(group, limit)
    return (
        selected,
        cheap_deals,
        sorted(offers, key=lambda o: (o.outbound_date, o.return_date, o.price)),
    )


def build_trip_deals(
    profile: ProfileConfig,
    baggage_rules: BaggageRulesConfig,
    windows: list[PatternWindow],
    quotes: list[Quote],
) -> list[TripDeal]:
    """Pair verified outbound and return quotes into ranked TripDeals under budget."""
    deals, _ = build_trip_deals_and_offers(profile, baggage_rules, windows, quotes)
    return deals
