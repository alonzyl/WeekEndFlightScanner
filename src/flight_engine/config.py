"""TOML configuration loader and Pydantic trust-boundary validation."""

from __future__ import annotations

import re
import tomllib
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

WEEKDAY_MAP: dict[str, int] = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}
_CLOCK_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_CODE3_RE = re.compile(r"^[A-Z]{3}$")


def clock_to_minutes(clock: str) -> int:
    """Convert 'HH:MM' to minutes since midnight."""
    m = _CLOCK_RE.match(clock.strip())
    if not m:
        raise ValueError(f"Invalid HH:MM clock: {clock!r}")
    return int(m.group(1)) * 60 + int(m.group(2))


class RateLimitConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    concurrency: int = Field(default=3, ge=1, le=10)
    min_interval_seconds: float = Field(default=1.4, ge=0.1)
    jitter_seconds: float = Field(default=0.5, ge=0.0)
    cooldown_seconds: float = Field(default=180.0, ge=5.0)
    max_retries: int = Field(default=2, ge=0, le=5)


class TravelPattern(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    outbound_day: str
    outbound_after: str
    outbound_before: str = "23:59"
    return_day: str
    return_depart_after: str = "18:00"
    return_arrive_before_next_day: str = "04:00"

    @field_validator("outbound_day", "return_day")
    @classmethod
    def _valid_weekday(cls, v: str) -> str:
        low = v.strip().lower()
        if low not in WEEKDAY_MAP:
            raise ValueError(f"Weekday must be one of {sorted(WEEKDAY_MAP)}, got {v!r}")
        return low

    @field_validator(
        "outbound_after", "outbound_before", "return_depart_after", "return_arrive_before_next_day"
    )
    @classmethod
    def _valid_clock(cls, v: str) -> str:
        cleaned = v.strip()
        clock_to_minutes(cleaned)
        return cleaned

    @model_validator(mode="after")
    def _check_outbound_order(self) -> TravelPattern:
        if clock_to_minutes(self.outbound_after) > clock_to_minutes(self.outbound_before):
            raise ValueError(
                f"outbound_after ({self.outbound_after}) cannot be after "
                f"outbound_before ({self.outbound_before})"
            )
        return self

    @property
    def outbound_weekday(self) -> int:
        return WEEKDAY_MAP[self.outbound_day]

    @property
    def return_weekday(self) -> int:
        return WEEKDAY_MAP[self.return_day]


class BlackoutDateRange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: date
    end: date

    @model_validator(mode="after")
    def _check_order(self) -> BlackoutDateRange:
        if self.start > self.end:
            raise ValueError(f"blackout start ({self.start}) cannot be after end ({self.end})")
        return self

    def overlaps(self, trip_start: date, trip_end: date) -> bool:
        """Return True if inclusive [trip_start, trip_end] overlaps inclusive [start, end]."""
        return trip_start <= self.end and self.start <= trip_end


class ProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    origin: str
    regions: list[str] = Field(default_factory=lambda: ["EU"])
    include_countries: list[str] = Field(default_factory=list)
    exclude_countries: list[str] = Field(default_factory=list)

    horizon_months: int = Field(default=5, ge=1, le=11)
    all_week: bool = False
    exceptional_budget: float = Field(default=500, gt=0)
    history_min_days: int = Field(default=7, ge=2)
    new_low_discount: float = Field(default=20, ge=0, le=100)
    adults: int = Field(default=1, ge=1, le=9)
    cabin: Literal["economy", "premium-economy", "business", "first"] = "economy"
    max_stops: int = Field(default=0, ge=0, le=2)
    currency: str = "USD"
    preferred_budget: float = Field(default=300.0, gt=0)
    max_budget: float = Field(default=350.0, gt=0)
    baggage: Literal["personal_item", "cabin_bag"] = "personal_item"

    allow_mixed_airlines: bool = True
    allow_same_city_airports: bool = True
    tolerance_minutes: int = Field(default=120, ge=0, le=360)
    price_weight: float = Field(default=0.55, ge=0.0, le=1.0)
    time_weight: float = Field(default=0.45, ge=0.0, le=1.0)

    save_history: bool = True
    fetcher: Literal["google", "kiwi", "both"] = "google"
    data_dir: str = "data"
    report_dir: str = "reports"
    negative_cache_days: int = Field(default=7, ge=0, le=30)
    discovery_cache_days: int = Field(default=45, ge=0, le=365)
    seed_airports: list[str] = Field(default_factory=list)
    top_deals_limit: int = Field(default=25, ge=1, le=100)
    max_deals_per_destination: int | None = Field(default=2, ge=0, le=20)
    max_deals_per_weekend: int | None = Field(default=3, ge=0, le=20)
    blackout_dates: list[BlackoutDateRange] = Field(default_factory=list)

    legacy_rt_hubs: list[str] = Field(default_factory=list)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)
    metro_groups: dict[str, list[str]] = Field(default_factory=dict)
    patterns: list[TravelPattern] = Field(min_length=1)

    @field_validator("origin")
    @classmethod
    def _valid_origin(cls, v: str) -> str:
        code = v.strip().upper()
        if not _CODE3_RE.match(code):
            raise ValueError(f"origin must be a 3-letter IATA code, got {v!r}")
        return code

    @field_validator("currency")
    @classmethod
    def _valid_currency(cls, v: str) -> str:
        code = v.strip().upper()
        if not _CODE3_RE.match(code):
            raise ValueError(f"currency must be a 3-letter ISO code, got {v!r}")
        return code

    @field_validator("seed_airports")
    @classmethod
    def _valid_seed_airports(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in v:
            code = raw.strip().upper()
            if not _CODE3_RE.match(code):
                raise ValueError(f"seed_airports must contain 3-letter IATA codes, got {raw!r}")
            if code not in seen:
                seen.add(code)
                cleaned.append(code)
        return cleaned

    @field_validator("max_deals_per_destination", "max_deals_per_weekend")
    @classmethod
    def _zero_disables_cap(cls, v: int | None) -> int | None:
        return None if v == 0 else v

    @model_validator(mode="after")
    def _check_budget(self) -> ProfileConfig:
        if self.preferred_budget > self.max_budget:
            raise ValueError("preferred_budget cannot exceed max_budget")
        return self


class CarrierBaggageRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    personal_item_included: bool = True
    cabin_trolley_fee_usd: float = Field(default=35.0, ge=0.0)
    note: str = "1 personal item included"


class BaggageRulesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default: CarrierBaggageRule = Field(default_factory=CarrierBaggageRule)
    carriers: dict[str, CarrierBaggageRule] = Field(default_factory=dict)

    @field_validator("carriers")
    @classmethod
    def _upper_carrier_keys(cls, v: dict[str, CarrierBaggageRule]) -> dict[str, CarrierBaggageRule]:
        return {k.strip().upper(): rule for k, rule in v.items()}

    def for_carrier(self, carrier_code: str) -> CarrierBaggageRule:
        return self.carriers.get(carrier_code.strip().upper(), self.default)


def load_profile(path: str | Path) -> ProfileConfig:
    """Load and validate a travel profile TOML file."""
    with Path(path).open("rb") as f:
        return ProfileConfig.model_validate(tomllib.load(f))


def load_baggage_rules(path: str | Path) -> BaggageRulesConfig:
    """Load carrier baggage rules, falling back to safe defaults if file is absent."""
    p = Path(path)
    if not p.exists():
        return BaggageRulesConfig()
    with p.open("rb") as f:
        return BaggageRulesConfig.model_validate(tomllib.load(f))
