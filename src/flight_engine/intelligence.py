"""Per-scan price observations, historical comparisons and workday estimates."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from statistics import median

from flight_engine.config import ProfileConfig

EXCEPTIONAL_BUDGET = 500.0
HISTORY_MIN_DAYS = 7
NEW_LOW_DISCOUNT = 20.0


def _nights_bucket(nights: int) -> str:
    if nights <= 3:
        return "2-3"
    if nights <= 5:
        return "4-5"
    if nights <= 7:
        return "6-7"
    if nights <= 10:
        return "8-10"
    return "11+"


def _parse_minima_key(key: str) -> tuple[str, int] | None:
    """Extract (destination_airport, nights) from 'DST:RET:YYYY-MM-DD:YYYY-MM-DD'."""
    parts = key.split(":")
    if len(parts) != 4:
        return None
    try:
        dep = date.fromisoformat(parts[2])
        ret = date.fromisoformat(parts[3])
    except ValueError:
        return None
    nights = (ret - dep).days
    if nights < 1:
        return None
    return parts[0].strip().upper(), nights


def work_impact(depart: datetime, land: datetime) -> dict:
    # Local TLV times. Allow 3h to reach/check in at the airport and 4h after landing.
    leave = depart - timedelta(hours=3)
    ready = land + timedelta(hours=4)
    days = 0
    early = False
    for i in range((ready.date() - leave.date()).days + 1):
        day = leave.date() + timedelta(days=i)
        if day.weekday() in (4, 5):
            continue
        start = datetime.combine(day, time(9))
        end = datetime.combine(day, time(17))
        if leave <= start < ready:
            days += 1
        elif start < leave < end:
            early = True
    return {
        "vacation_days": days,
        "leave_work_early": early,
        "late_for_work": land.weekday() not in (4, 5) and time(5) < land.time() < time(9),
    }


class Discovery:
    def __init__(self, profile: ProfileConfig, today: date):
        self.profile = profile
        self.prices: dict[str, float] = {}
        self.history: dict[str, list[float]] = {}
        self.route_history: dict[tuple[str, str], list[float]] = {}
        self.airport_history: dict[str, list[float]] = {}
        self.prev_minima: dict[str, float] = {}
        self.scope = [
            profile.origin,
            profile.currency,
            profile.adults,
            profile.cabin,
            profile.baggage,
            profile.max_stops,
        ]
        if not profile.save_history:
            return
        folder = Path(profile.data_dir) / "history"
        for age in range(1, 91):
            day = today - timedelta(days=age)
            minima_path = folder / f"minima-{day}.json"
            path = minima_path if minima_path.exists() else folder / f"full-{day}.json"
            if not path.exists():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                # Legacy snapshots were budget-censored; never treat those as typical prices.
                if data.get("comparison_scope") != self.scope or data.get("run_date") != str(day):
                    continue
                day_valid: dict[str, float] = {}
                for key, price in data["daily_minima"].items():
                    if (
                        isinstance(price, (int, float))
                        and not isinstance(price, bool)
                        and 0 < price < float("inf")
                    ):
                        fprice = float(price)
                        self.history.setdefault(key, []).append(fprice)
                        day_valid[key] = fprice
                        parsed = _parse_minima_key(key)
                        if parsed is not None:
                            airport, nights = parsed
                            self.route_history.setdefault(
                                (airport, _nights_bucket(nights)), []
                            ).append(fprice)
                            self.airport_history.setdefault(airport, []).append(fprice)
                if not self.prev_minima and day_valid:
                    self.prev_minima = day_valid
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                logging.warning("Skipping invalid flight history %s", path)

    def compare(
        self, airport: str, origin: str, depart: datetime, back: datetime, price: float
    ) -> dict:
        airport_code = airport.strip().upper()
        key = f"{airport_code}:{origin.strip().upper()}:{depart.date()}:{back.date()}"
        self.prices[key] = min(price, self.prices.get(key, price))
        nights = (back.date() - depart.date()).days

        exact_past = self.history.get(key, [])
        route_past = self.route_history.get((airport_code, _nights_bucket(nights)), [])
        airport_past = self.airport_history.get(airport_code, [])

        baseline_source: str | None = None
        past: list[float] = []
        if len(exact_past) >= HISTORY_MIN_DAYS:
            past = exact_past
            baseline_source = "exact"
        elif len(route_past) >= HISTORY_MIN_DAYS:
            past = route_past
            baseline_source = "route_nights"
        elif len(airport_past) >= HISTORY_MIN_DAYS:
            past = airport_past
            baseline_source = "route"

        prev_price = self.prev_minima.get(key)
        result: dict = {
            "history_days": len(exact_past),
            "baseline_source": baseline_source,
            "baseline_samples": len(past),
            "median": None,
            "prior_low": None,
            "discount_pct": None,
            "savings_amount": None,
            "exceptional_reason": None,
            "deal_tier": None,
            "prev_price": prev_price,
            "price_delta": round(price - prev_price, 2) if prev_price is not None else None,
            "is_new_drop": False,
        }

        exc_price = self.profile.exceptional_price
        exc_budget = self.profile.exceptional_budget
        exc_discount = self.profile.exceptional_discount_pct
        new_low_discount = self.profile.new_low_discount_pct

        reason: str | None = None
        if price <= exc_price:
            reason = (
                "under_100"
                if exc_price == 100.0 and self.profile.currency.upper() == "USD"
                else "under_threshold"
            )

        discount: float | None = None
        if past:
            typical = median(past)
            low = min(past)
            discount = (typical - price) * 100.0 / typical
            savings = round(typical - price, 2) if typical > price else None
            result.update(
                median=round(typical, 2),
                prior_low=round(low, 2),
                discount_pct=round(discount, 1),
                savings_amount=savings,
            )
            if discount >= exc_discount:
                reason = "discount"
            elif baseline_source == "exact" and price < low and discount >= new_low_discount:
                reason = "new_low"

        if price <= exc_budget and self.profile.min_nights <= nights <= self.profile.max_nights:
            result["exceptional_reason"] = reason
            if reason is not None:
                if (discount is not None and discount >= 55.0) or price <= exc_price * 0.65:
                    result["deal_tier"] = "error_fare"
                elif (
                    (discount is not None and discount >= exc_discount)
                    or reason in ("under_100", "under_threshold")
                ):
                    result["deal_tier"] = "flash_sale"
                else:
                    result["deal_tier"] = "price_drop"
                result["is_new_drop"] = prev_price is None or price <= prev_price * 0.95

        return result
