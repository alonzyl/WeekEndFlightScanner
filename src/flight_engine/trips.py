"""Phase 3 pure trip combiner: pairs outbound/return quotes, enforces rules, and ranks deals."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from flight_engine.calendar_tasks import PatternWindow
from flight_engine.config import BaggageRulesConfig, ProfileConfig, clock_to_minutes
from flight_engine.models import FlightLeg, Quote, TripDeal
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


def _baggage_adjustment(
    profile: ProfileConfig,
    baggage_rules: BaggageRulesConfig,
    out_leg: FlightLeg,
    ret_leg: FlightLeg,
) -> tuple[float, str]:
    """Compute any required baggage fee adjustment and human-readable baggage note."""
    r_out = baggage_rules.for_carrier(out_leg.carrier)
    r_ret = baggage_rules.for_carrier(ret_leg.carrier)
    if profile.baggage == "personal_item":
        if r_out.personal_item_included and r_ret.personal_item_included:
            return 0.0, "Personal item included"
        return 0.0, "Check airline personal-item policy"

    fee = r_out.cabin_trolley_fee_usd + r_ret.cabin_trolley_fee_usd
    if fee <= 0:
        return 0.0, "Cabin trolley included"
    if profile.currency.upper() != "USD":
        return 0.0, f"Est. +USD {fee:.0f} cabin trolley fee (not added to {profile.currency} total)"
    return fee, f"Includes est. +USD {fee:.0f} cabin trolley fee"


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


def build_trip_deals(
    profile: ProfileConfig,
    baggage_rules: BaggageRulesConfig,
    windows: list[PatternWindow],
    quotes: list[Quote],
) -> list[TripDeal]:
    """Pair verified outbound and return quotes into ranked TripDeals under budget."""
    metro_map = _airport_to_metro(profile)
    out_by_key: dict[tuple[str, date], list[Quote]] = {}
    ret_by_key: dict[tuple[str, date], list[Quote]] = {}

    for q in quotes:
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

    metros = sorted({m for m, _ in out_by_key} & {m for m, _ in ret_by_key})
    raw_candidates: list[TripDeal] = []

    for metro in metros:
        for win in windows:
            out_quotes: list[Quote] = []
            for d_off in (-1, 0, 1):
                key = (metro, win.outbound_date + timedelta(days=d_off))
                out_quotes.extend(out_by_key.get(key, ()))
            ret_quotes: list[Quote] = []
            for d_off in (0, 1):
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

            for out_q in out_quotes:
                out_first, out_last = out_q.legs[0], out_q.legs[-1]
                out_tol = _outbound_tolerance_used(
                    out_first.departure_local, win, profile.tolerance_minutes
                )
                if out_tol is None:
                    continue
                arr_utc = _to_utc(out_last.arrival_local, out_last.destination)

                for ret_q, ret_tol in valid_returns:
                    ret_first = ret_q.legs[0]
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

                    bag_fee, bag_note = _baggage_adjustment(
                        profile, baggage_rules, out_first, ret_first
                    )
                    base_total = out_q.price + ret_q.price
                    total_price = round(base_total + bag_fee, 2)
                    if total_price > profile.max_budget:
                        continue

                    tol_used = max(out_tol, ret_tol)
                    dest_airports = tuple(sorted({out_last.destination, ret_first.origin}))
                    booking_links = tuple(
                        (label, url)
                        for label, url in (
                            ("Outbound", out_q.booking_url),
                            ("Return", ret_q.booking_url),
                        )
                        if url
                    )

                    raw_candidates.append(
                        TripDeal(
                            pattern_name=win.pattern.name,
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
                    )

    if not raw_candidates:
        return []

    dedup: dict[tuple[object, ...], TripDeal] = {}
    for deal in raw_candidates:
        key = (
            deal.pattern_name,
            deal.outbound.carrier,
            deal.outbound.flight_number,
            deal.outbound.departure_local,
            deal.inbound.carrier,
            deal.inbound.flight_number,
            deal.inbound.departure_local,
        )
        prev = dedup.get(key)
        if prev is None or deal.total_price < prev.total_price:
            dedup[key] = deal

    unique = list(dedup.values())
    max_hours = max(d.usable_hours for d in unique) or 1.0
    scored: list[TripDeal] = []
    for d in unique:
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
        scored.append(replace(d, score=score))

    scored.sort(key=lambda d: (-d.score, d.total_price, -d.usable_hours))

    per_dest_cap = profile.max_deals_per_destination
    if per_dest_cap is None:
        return scored[: profile.top_deals_limit]

    selected: list[TripDeal] = []
    counts_by_metro: dict[str, int] = {}
    for d in scored:
        dest_key = metro_map.get(d.outbound.destination.upper(), d.outbound.destination.upper())
        if counts_by_metro.get(dest_key, 0) >= per_dest_cap:
            continue
        counts_by_metro[dest_key] = counts_by_metro.get(dest_key, 0) + 1
        selected.append(d)
        if len(selected) >= profile.top_deals_limit:
            break
    return selected
