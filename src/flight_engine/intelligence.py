"""Per-scan price observations, historical comparisons and workday estimates."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from statistics import median

from flight_engine.config import ProfileConfig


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
                for key, price in data["daily_minima"].items():
                    if (
                        isinstance(price, (int, float))
                        and not isinstance(price, bool)
                        and 0 < price < float("inf")
                    ):
                        self.history.setdefault(key, []).append(price)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                logging.warning("Skipping invalid flight history %s", path)

    def compare(
        self, airport: str, origin: str, depart: datetime, back: datetime, price: float
    ) -> dict:
        key = f"{airport}:{origin}:{depart.date()}:{back.date()}"
        self.prices[key] = min(price, self.prices.get(key, price))
        past = self.history.get(key, [])
        result = {
            "history_days": len(past),
            "median": None,
            "prior_low": None,
            "discount_pct": None,
            "exceptional_reason": None,
        }
        reason = "under_100" if self.profile.currency == "USD" and price < 100 else None
        if len(past) >= self.profile.history_min_days:
            typical = median(past)
            low = min(past)
            discount = (typical - price) * 100 / typical
            result.update(median=typical, prior_low=low, discount_pct=round(discount, 1))
            if discount >= 40:
                reason = "discount"
            elif price < low and discount >= self.profile.new_low_discount:
                reason = "new_low"
        if (
            price <= self.profile.exceptional_budget
            and 2 <= (back.date() - depart.date()).days <= 7
        ):
            result["exceptional_reason"] = reason
        return result
