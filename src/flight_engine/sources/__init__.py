"""Phase 1 route discovery orchestration and pluggable source exports."""

from __future__ import annotations

import asyncio
import logging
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

__all__ = [
    "DiscoveryResult",
    "IaaGovSource",
    "KiwiGraphqlSource",
    "RyanairFaresSource",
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


def default_route_sources(profile: ProfileConfig) -> list[RouteSource]:
    """Build the default free Phase-1 route discovery source stack."""
    return [
        KiwiGraphqlSource(regions=profile.regions, max_stops=profile.max_stops),
        IaaGovSource(),
        WizzMapSource(),
        RyanairFaresSource(),
    ]


async def discover_all_routes(
    profile: ProfileConfig,
    sources: list[RouteSource] | None = None,
) -> DiscoveryResult:
    """Run all RouteSources concurrently, filter by profile geography, and report coverage."""
    active_sources = sources if sources is not None else default_route_sources(profile)
    horizon_days = profile.horizon_months * 30 + 2

    raw_results = await asyncio.gather(
        *(src.discover(profile.origin, horizon_days) for src in active_sources),
        return_exceptions=True,
    )

    eligible_hints: list[RouteHint] = []
    source_counts: dict[str, int] = {}
    source_errors: dict[str, str] = {}
    iaa_airports: set[str] = set()
    other_airports: set[str] = set()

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
            if src.name == "iaa_gov":
                iaa_airports.add(code)
            else:
                other_airports.add(code)

    all_airports = tuple(sorted(iaa_airports | other_airports))
    iaa_only = tuple(sorted(iaa_airports - other_airports))
    return DiscoveryResult(
        hints=tuple(eligible_hints),
        airports=all_airports,
        iaa_physical_only_airports=iaa_only,
        source_counts=source_counts,
        source_errors=source_errors,
    )
