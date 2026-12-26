"""Domain data models and replaceable 1-method Protocols."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal, Protocol

Direction = Literal["outbound", "return", "round_trip"]
AuditStatus = Literal["ok", "empty", "truncated", "blocked", "error", "cached_empty"]


@dataclass(frozen=True)
class RouteHint:
    """A nonstop destination discovered in Phase 1."""

    airport: str
    source: str
    # 0=Mon..6=Sun; empty means weekday schedule is unknown.
    operating_weekdays: frozenset[int] = field(default_factory=frozenset)
    carriers: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class SearchTask:
    """One deduplicated flight query to execute in Phase 2."""

    task_id: str
    direction: Direction
    origins: tuple[str, ...]
    destinations: tuple[str, ...]
    departure_date: date
    return_date: date | None = None
    earliest_dep_hour: int | None = None
    latest_dep_hour: int | None = None
    metro_code: str = ""
    currency: str = "USD"
    max_stops: int = 0
    adults: int = 1
    cabin: str = "economy"
    outbound_window_start: datetime | None = None
    outbound_window_end: datetime | None = None
    return_window_start: datetime | None = None
    return_window_end: datetime | None = None


@dataclass(frozen=True)
class FlightLeg:
    """One verified physical nonstop flight segment."""

    carrier: str
    carrier_name: str
    flight_number: str
    origin: str
    destination: str
    departure_local: datetime
    arrival_local: datetime
    duration_minutes: int
    aircraft: str = ""


@dataclass(frozen=True)
class Quote:
    """A live priced one-way or round-trip flight offer."""

    direction: Direction
    price: float
    currency: str
    legs: tuple[FlightLeg, ...]
    source: str
    typical_min: float | None = None
    typical_max: float | None = None
    booking_url: str = ""
    return_legs: tuple[FlightLeg, ...] = ()


@dataclass(frozen=True)
class TaskAudit:
    """Explicit outcome for every planned SearchTask (feeds Coverage Report)."""

    task_id: str
    direction: Direction
    target: str
    departure_date: str
    status: AuditStatus
    quotes_found: int = 0
    elapsed_ms: float = 0.0
    detail: str = ""
    airport_quotes: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class CoverageSummary:
    """Per-(airport, date, direction, time-window) slot coverage counts."""

    expected_slots: int = 0
    queried: int = 0
    empty: int = 0
    skipped: int = 0
    failed: int = 0
    truncated: int = 0
    skipped_airports: tuple[str, ...] = ()
    search_stats: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class TripDeal:
    """A verified, ranked round-trip candidate ready for the Deals Report."""

    pattern_name: str
    destination_city: str
    destination_airports: tuple[str, ...]
    outbound: FlightLeg
    inbound: FlightLeg
    total_price: float
    currency: str
    usable_hours: float
    score: float
    is_separate_tickets: bool
    is_mixed_airlines: bool
    is_different_airports: bool
    tolerance_minutes_used: int
    booking_links: tuple[tuple[str, str], ...]
    baggage_note: str
    fx_warning: str = ""
    typical_savings_pct: float | None = None
    insights: dict = field(default_factory=dict)


@dataclass(frozen=True)
class FullOffer:
    """One verified round-trip offer persisted to full daily history."""

    outbound_date: date
    return_date: date
    destination: str
    destination_city: str
    destination_airports: tuple[str, ...]
    price: float
    currency: str
    airline: str
    outbound_airline: str
    return_airline: str
    outbound_flight_number: str
    return_flight_number: str
    outbound_departure: datetime
    outbound_arrival: datetime
    return_departure: datetime
    return_arrival: datetime
    nonstop: bool
    booking_links: dict[str, str]
    pattern_name: str
    usable_hours: float
    score: float
    insights: dict = field(default_factory=dict)


@dataclass(frozen=True)
class DailyRunReport:
    """Complete output of one daily engine run."""

    run_date: date
    profile_name: str
    origin: str
    currency: str
    discovered_airports: tuple[str, ...]
    iaa_physical_only_airports: tuple[str, ...]
    deals: tuple[TripDeal, ...]
    audits: tuple[TaskAudit, ...]
    source_counts: dict[str, int]
    coverage: CoverageSummary | None = None
    cheap_deals: tuple[TripDeal, ...] = ()


class RouteSource(Protocol):
    """Phase 1 pluggable route discovery source."""

    name: str

    async def discover(self, origin: str, horizon_days: int) -> list[RouteHint]: ...


class QuoteFetcher(Protocol):
    """Phase 2 pluggable flight-quote fetcher."""

    name: str

    async def fetch(self, task: SearchTask) -> tuple[list[Quote], TaskAudit]: ...


class RunStore(Protocol):
    """Option B (JSON) vs Option A (No-Op) persistence boundary."""

    def load_dead_weekday_dates(
        self, origin: str, max_age_days: int
    ) -> dict[str, dict[int, date]]: ...

    def load_discovered_airport_dates(self, origin: str, max_age_days: int) -> dict[str, date]: ...

    def save_run(
        self,
        report: DailyRunReport,
        dead_weekday_dates: dict[str, dict[int, date]],
        *,
        full_offers: Sequence[FullOffer] | None = None,
        comparison_scope: list | None = None,
        daily_minima: dict[str, float] | None = None,
        discovered_airport_dates: dict[str, date] | None = None,
    ) -> None: ...


class Notifier(Protocol):
    """Pluggable report delivery boundary (Telegram, console/file, etc.)."""

    async def send(self, report: DailyRunReport) -> None: ...
