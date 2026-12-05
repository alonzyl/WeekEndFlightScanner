"""Kiwi.com keyless GraphQL QuoteFetcher (fast continent-wide pricing, works on cloud IPs)."""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta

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

_KIWI_LIMIT = 1000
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
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._profile = profile
        self._gl = gl
        self._timeout = timeout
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

    async def fetch(self, task: SearchTask) -> tuple[list[Quote], TaskAudit]:
        t0 = time.perf_counter()
        target = task.metro_code or "REGION"
        day_iso = task.departure_date.isoformat()
        if not self._dest_ids:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                detail="Kiwi requires at least one configured region or include_country",
            )

        origin_id = f"Station:airport:{self._profile.origin}"
        if task.direction == "outbound":
            src_ids, dst_ids = [origin_id], self._dest_ids
        else:
            src_ids, dst_ids = self._dest_ids, [origin_id]

        variables = {
            "search": {
                "itinerary": {
                    "source": {"ids": src_ids},
                    "destination": {"ids": dst_ids},
                    "outboundDepartureDate": {
                        "start": f"{day_iso}T00:00:00",
                        "end": f"{day_iso}T23:59:59",
                    },
                },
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
                KIWI_GRAPHQL_URL, json={"query": _PRICING_QUERY, "variables": variables}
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

        block = (payload.get("data") or {}).get("onewayItineraries")
        if not isinstance(block, dict):
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                elapsed_ms=elapsed,
                detail="Kiwi returned null/invalid onewayItineraries",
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
        if len(itineraries) >= _KIWI_LIMIT:
            logger.warning(
                "kiwi_graphql hit limit=%d on %s; pricier/later flights may be truncated",
                _KIWI_LIMIT,
                task.task_id,
            )

        quotes: list[Quote] = []
        for itin in itineraries:
            if not isinstance(itin, dict):
                continue
            segs = (itin.get("sector") or {}).get("sectorSegments") or []
            if not segs or (len(segs) - 1) > task.max_stops:
                continue

            legs: list[FlightLeg] = []
            valid = True
            for entry in segs:
                seg = entry.get("segment") or {}
                src_iata = str(
                    ((seg.get("source") or {}).get("station") or {}).get("code") or ""
                ).strip().upper()
                dst_iata = str(
                    ((seg.get("destination") or {}).get("station") or {}).get("code") or ""
                ).strip().upper()
                carrier = str((seg.get("carrier") or {}).get("code") or "").strip().upper()
                carrier_name = str(
                    (seg.get("carrier") or {}).get("name") or carrier
                ).strip()
                fno = str(seg.get("code") or "").strip()
                dep_raw = str((seg.get("source") or {}).get("localTime") or "").strip()
                arr_raw = str((seg.get("destination") or {}).get("localTime") or "").strip()
                if not (src_iata and dst_iata and carrier and fno and dep_raw and arr_raw):
                    valid = False
                    break
                try:
                    dep_dt = datetime.fromisoformat(dep_raw)
                    arr_dt = datetime.fromisoformat(arr_raw)
                except ValueError:
                    valid = False
                    break
                dur_sec = (itin.get("sector") or {}).get("duration") or 0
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
            if not valid or not legs:
                continue

            remote = legs[-1].destination if task.direction == "outbound" else legs[0].origin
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

            legs_tuple = tuple(legs)
            booking_url = build_booking_url(
                legs_tuple,
                is_one_way=True,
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
                    source=self.name,
                    booking_url=booking_url,
                )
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
        )
