"""Phase 1 route discovery orchestration and pluggable source exports."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from flight_engine.config import ProfileConfig
from flight_engine.models import RouteHint, RouteSource
from flight_engine.sources.airline_maps import RyanairFaresSource, WizzMapSource
from flight_engine.sources.geo import (
    airport_city,
    airport_country,
    airport_timezone,
    is_eligible_destination,
)
from flight_engine.sources.iaa_gov import IaaGovSource
from flight_engine.sources.kiwi_graphql import KiwiGraphqlSource

logger = logging.getLogger(__name__)

_NON_LIVE_SOURCES = frozenset({"seed_config", "routes_cache"})

__all__ = [
    "DiscoveryResult",
    "IaaGovSource",
    "KiwiGraphqlSource",
    "RyanairFaresSource",
    "StaticAirportsSource",
    "WizzMapSource",
    "airport_city",
    "airport_country",
    "airport_timezone",
    "default_route_sources",
    "discover_all_routes",
    "is_eligible_destination",
]


@dataclass(frozen=True)
class DiscoveryResult:
    """Merged Phase-1 route discovery output across all configured sources."""

    hints: tuple[RouteHint, ...]
    airports: tuple[str, ...]
    iaa_physical_only_airports: tuple[str, ...]
    source_counts: dict[str, int]
    source_errors: dict[str, str]
    live_airports: tuple[str, ...] = ()


class StaticAirportsSource:
    """Zero-network RouteSource backed by config seed_airports or cached discoveries."""

    def __init__(self, name: str, airports: Sequence[str]) -> None:
        self.name = name
        self._airports = tuple(
            sorted(
                {
                    code.strip().upper()
                    for code in airports
                    if len(code.strip()) == 3 and code.strip().isalpha()
                }
            )
        )

    async def discover(self, origin: str, horizon_days: int) -> list[RouteHint]:
        del horizon_days
        origin_code = origin.strip().upper()
        return [
            RouteHint(airport=code, source=self.name)
            for code in self._airports
            if code != origin_code
        ]


def default_route_sources(
    profile: ProfileConfig,
    *,
    cached_airports: Sequence[str] | None = None,
) -> list[RouteSource]:
    """Build the default free Phase-1 route discovery source stack."""
    sources: list[RouteSource] = [
        KiwiGraphqlSource(
            regions=profile.regions,
            include_countries=profile.include_countries,
            exclude_countries=profile.exclude_countries,
            max_stops=profile.max_stops,
        ),
        IaaGovSource(),
        WizzMapSource(),
        RyanairFaresSource(),
    ]
    if profile.seed_airports:
        sources.append(StaticAirportsSource("seed_config", profile.seed_airports))
    if cached_airports:
        sources.append(StaticAirportsSource("routes_cache", cached_airports))
    return sources


async def discover_all_routes(
    profile: ProfileConfig,
    sources: list[RouteSource] | None = None,
    *,
    cached_airports: Sequence[str] | None = None,
) -> DiscoveryResult:
    """Run all RouteSources concurrently, filter by profile geography, and report coverage."""
    active_sources = (
        sources
        if sources is not None
        else default_route_sources(profile, cached_airports=cached_airports)
    )
    horizon_days = profile.horizon_months * 30 + 2

    raw_results = await asyncio.gather(
        *(src.discover(profile.origin, horizon_days) for src in active_sources),
        return_exceptions=True,
    )

    eligible_hints: list[RouteHint] = []
    source_counts: dict[str, int] = {}
    source_errors: dict[str, str] = {}
    iaa_airports: set[str] = set()
    live_other_airports: set[str] = set()
    all_discovered: set[str] = set()

    for src, result in zip(active_sources, raw_results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            logger.warning("Route source %s failed: %s", src.name, result)
            source_counts[src.name] = 0
            source_errors[src.name] = f"{type(result).__name__}: {result}"
            continue

        kept = [h for h in result if is_eligible_destination(h.airport, profile)]
        source_counts[src.name] = len({h.airport.strip().upper() for h in kept})
        eligible_hints.extend(kept)
        for h in kept:
            code = h.airport.strip().upper()
            all_discovered.add(code)
            if src.name == "iaa_gov":
                iaa_airports.add(code)
            elif src.name not in _NON_LIVE_SOURCES:
                live_other_airports.add(code)

    all_airports = tuple(sorted(all_discovered))
    live_airports = tuple(sorted(iaa_airports | live_other_airports))
    iaa_only = tuple(sorted(iaa_airports - live_other_airports))
    return DiscoveryResult(
        hints=tuple(eligible_hints),
        airports=all_airports,
        iaa_physical_only_airports=iaa_only,
        source_counts=source_counts,
        source_errors=source_errors,
        live_airports=live_airports,
    )
