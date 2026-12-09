"""Kiwi.com keyless umbrella/v2/graphql adapter for continent-wide nonstop route discovery."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import date, datetime, timedelta

import httpx

from flight_engine.models import RouteHint
from flight_engine.sources.geo import REGION_COUNTRIES

logger = logging.getLogger(__name__)

KIWI_GRAPHQL_URL = (
    "https://api.skypicker.com/umbrella/v2/graphql?featureName=SearchOneWayItinerariesQuery"
)
_KIWI_LIMIT = 50
_KIWI_TRUNCATION_THRESHOLD = 45
_DEFAULT_COUNTRY_BATCH_SIZE = 5
_DISCOVERY_CONCURRENCY = 4

REGION_TO_KIWI_ID: dict[str, str] = {
    "EU": "Continent:europe",
}

_QUERY = """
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
          sector {
            sectorSegments {
              segment {
                source { localTime }
                destination { station { code } }
                carrier { code }
              }
            }
          }
        }
      }
    }
  }
}
"""


class KiwiGraphqlSource:
    """Discovers active nonstop destinations + operating weekdays via Kiwi GraphQL."""

    name = "kiwi_graphql"

    def __init__(
        self,
        regions: list[str] | None = None,
        include_countries: list[str] | None = None,
        exclude_countries: list[str] | None = None,
        max_stops: int = 0,
        sample_offsets_days: tuple[int, ...] = (14, 45, 90, 125),
        country_batch_size: int = _DEFAULT_COUNTRY_BATCH_SIZE,
        client: httpx.AsyncClient | None = None,
        timeout: float = 25.0,
        today: date | None = None,
    ) -> None:
        self._regions = ["EU"] if regions is None else list(regions)
        self._include_countries = list(include_countries or ())
        self._exclude_countries = {c.strip().upper() for c in (exclude_countries or ())}
        self._max_stops = max_stops
        self._sample_offsets_days = sample_offsets_days
        self._country_batch_size = max(1, country_batch_size)
        self._client = client
        self._timeout = timeout
        self._today = today

    def _build_destination_batches(self) -> list[list[str]]:
        countries: set[str] = set()
        for region in self._regions:
            key = region.strip().upper()
            if key in REGION_COUNTRIES:
                countries.update(REGION_COUNTRIES[key])
        for country in self._include_countries:
            code = country.strip().upper()
            if len(code) == 2 and code.isalpha():
                countries.add(code)
        countries -= self._exclude_countries
        if not countries:
            return []
        ordered = sorted(countries)
        return [
            [f"Country:{c}" for c in ordered[i : i + self._country_batch_size]]
            for i in range(0, len(ordered), self._country_batch_size)
        ]

    async def discover(self, origin: str, horizon_days: int) -> list[RouteHint]:
        origin_code = origin.strip().upper()
        dest_batches = self._build_destination_batches()
        if not dest_batches:
            return []

        base_day = self._today or date.today()
        offsets = [d for d in self._sample_offsets_days if d < horizon_days] or [
            min(7, max(1, horizon_days - 1))
        ]

        carriers_by_airport: dict[str, set[str]] = {}
        weekdays_by_airport: dict[str, set[int]] = {}

        close_after = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=self._timeout,
            headers={
                "Content-Type": "application/json",
                "Origin": "https://www.kiwi.com",
                "Referer": "https://www.kiwi.com/",
            },
        )
        sem = asyncio.Semaphore(_DISCOVERY_CONCURRENCY)

        async def _query_batch(
            dest_ids: list[str], win_start: date, win_end: date
        ) -> list[dict[str, object]]:
            variables = {
                "search": {
                    "itinerary": {
                        "source": {"ids": [f"Station:airport:{origin_code}"]},
                        "destination": {"ids": dest_ids},
                        "outboundDepartureDate": {
                            "start": f"{win_start.isoformat()}T00:00:00",
                            "end": f"{win_end.isoformat()}T23:59:59",
                        },
                    },
                    "passengers": {"adults": 1, "children": 0, "infants": 0},
                    "cabinClass": {"cabinClass": "ECONOMY", "applyMixedClasses": False},
                },
                "filter": {"maxStopsCount": self._max_stops, "limit": _KIWI_LIMIT},
                "options": {
                    "currency": "USD",
                    "locale": "en",
                    "partner": "skypicker",
                    "sortBy": "PRICE",
                },
            }
            async with sem:
                resp = await client.post(
                    KIWI_GRAPHQL_URL, json={"query": _QUERY, "variables": variables}
                )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise RuntimeError("Kiwi GraphQL returned non-object JSON payload")
            if payload.get("errors"):
                raise RuntimeError(f"Kiwi GraphQL errors: {payload['errors']}")

            block = (payload.get("data") or {}).get("onewayItineraries") or {}
            if block.get("__typename") == "AppError":
                raise RuntimeError(f"Kiwi GraphQL AppError: {block.get('error')}")

            itineraries = block.get("itineraries") or []
            if len(itineraries) >= _KIWI_TRUNCATION_THRESHOLD:
                if len(dest_ids) > 1:
                    mid = len(dest_ids) // 2
                    left, right = await asyncio.gather(
                        _query_batch(dest_ids[:mid], win_start, win_end),
                        _query_batch(dest_ids[mid:], win_start, win_end),
                    )
                    return [*left, *right]
                logger.warning(
                    "kiwi_graphql hit cap (%d >= %d) for %s -> %s (%s..%s); "
                    "pricier routes may be omitted",
                    len(itineraries),
                    _KIWI_TRUNCATION_THRESHOLD,
                    origin_code,
                    dest_ids[0],
                    win_start.isoformat(),
                    win_end.isoformat(),
                )
            return itineraries

        try:
            jobs = []
            for offset in offsets:
                win_start = base_day + timedelta(days=offset)
                win_end = min(
                    base_day + timedelta(days=horizon_days),
                    win_start + timedelta(days=6),
                )
                for batch in dest_batches:
                    jobs.append(_query_batch(batch, win_start, win_end))

            results = await asyncio.gather(*jobs)
            for itineraries in results:
                for itin in itineraries:
                    segs = (itin.get("sector") or {}).get("sectorSegments") or []
                    if not segs or (len(segs) - 1) > self._max_stops:
                        continue
                    first_seg = segs[0].get("segment") or {}
                    last_seg = segs[-1].get("segment") or {}
                    dest = str(
                        ((last_seg.get("destination") or {}).get("station") or {}).get("code") or ""
                    ).strip().upper()
                    if len(dest) != 3 or not dest.isalpha() or dest == origin_code:
                        continue

                    carriers = carriers_by_airport.setdefault(dest, set())
                    wds = weekdays_by_airport.setdefault(dest, set())

                    for entry in segs:
                        seg = entry.get("segment") or {}
                        carrier = str((seg.get("carrier") or {}).get("code") or "").strip().upper()
                        if carrier:
                            carriers.add(carrier)

                    local_time = str(
                        (first_seg.get("source") or {}).get("localTime") or ""
                    ).strip()
                    if local_time:
                        with contextlib.suppress(ValueError):
                            wds.add(datetime.fromisoformat(local_time).weekday())
        finally:
            if close_after:
                await client.aclose()

        hints = [
            RouteHint(
                airport=code,
                source=self.name,
                operating_weekdays=frozenset(weekdays_by_airport[code]),
                carriers=frozenset(carriers_by_airport[code]),
            )
            for code in sorted(carriers_by_airport)
        ]
        logger.info("kiwi_graphql discovered %d routes from %s", len(hints), origin_code)
        return hints
