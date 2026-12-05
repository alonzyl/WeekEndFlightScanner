"""Direct airline public route-map adapters (Wizz Air asset/map + Ryanair FareFinder)."""

from __future__ import annotations

import contextlib
import logging
import re
from datetime import date, datetime, timedelta

import httpx

from flight_engine.models import RouteHint

logger = logging.getLogger(__name__)

_WIZZ_HOME_URL = "https://wizzair.com/en-gb"
_WIZZ_API_RE = re.compile(r"https://be\.wizzair\.com/[0-9.]+/Api")
_WIZZ_FALLBACK_API = "https://be.wizzair.com/29.29.0/Api"
_RYANAIR_FARES_URL = "https://services-api.ryanair.com/farfnd/v4/oneWayFares"
_RYANAIR_PAGE_LIMIT = 200
_RYANAIR_MAX_PAGES = 5
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class WizzMapSource:
    """Wizz Air public route-network map (no Kasada challenge on GET asset/map)."""

    name = "wizz_map"

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._client = client
        self._timeout = timeout

    async def discover(self, origin: str, horizon_days: int) -> list[RouteHint]:
        del horizon_days
        origin_code = origin.strip().upper()
        close_after = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=self._timeout, headers={"User-Agent": _UA}
        )
        try:
            api_base = _WIZZ_FALLBACK_API
            detected = False
            try:
                home = await client.get(_WIZZ_HOME_URL, follow_redirects=True)
                if home.status_code == 200:
                    match = _WIZZ_API_RE.search(home.text)
                    if match:
                        api_base = match.group(0)
                        detected = True
            except httpx.HTTPError:
                pass
            if not detected:
                logger.warning("wizz_map fell back to hardcoded API base %s", api_base)

            resp = await client.get(f"{api_base}/asset/map", params={"languageCode": "en-gb"})
            resp.raise_for_status()
            payload = resp.json()
        finally:
            if close_after:
                await client.aclose()

        if not isinstance(payload, dict):
            raise RuntimeError("Wizz asset/map returned non-object JSON payload")

        airports: set[str] = set()
        for city in payload.get("cities") or []:
            if not isinstance(city, dict):
                continue
            if str(city.get("iata") or "").strip().upper() != origin_code:
                continue
            for conn in city.get("connections") or []:
                if not isinstance(conn, dict):
                    continue
                code = str(conn.get("iata") or "").strip().upper()
                if len(code) == 3 and code.isalpha() and code != origin_code:
                    airports.add(code)
            break

        hints = [
            RouteHint(airport=code, source=self.name, carriers=frozenset({"W6"}))
            for code in sorted(airports)
        ]
        logger.info("wizz_map discovered %d routes from %s", len(hints), origin_code)
        return hints


class RyanairFaresSource:
    """Ryanair public FareFinder v4 endpoint (auto-detects active/resumed routes)."""

    name = "ryanair_farfnd"

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
        today: date | None = None,
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._today = today

    async def discover(self, origin: str, horizon_days: int) -> list[RouteHint]:
        origin_code = origin.strip().upper()
        start = self._today or date.today()
        end = start + timedelta(days=horizon_days)

        weekdays_by_airport: dict[str, set[int]] = {}
        close_after = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=self._timeout, headers={"User-Agent": _UA}
        )
        try:
            offset = 0
            for _ in range(_RYANAIR_MAX_PAGES):
                resp = await client.get(
                    _RYANAIR_FARES_URL,
                    params={
                        "departureAirportIataCode": origin_code,
                        "outboundDepartureDateFrom": start.isoformat(),
                        "outboundDepartureDateTo": end.isoformat(),
                        "currency": "USD",
                        "limit": _RYANAIR_PAGE_LIMIT,
                        "offset": offset,
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
                if not isinstance(payload, dict):
                    raise RuntimeError("Ryanair FareFinder returned non-object JSON payload")

                fares = payload.get("fares") or []
                if not isinstance(fares, list) or not fares:
                    break

                for fare in fares:
                    if not isinstance(fare, dict):
                        continue
                    ob = fare.get("outbound") or {}
                    dest = str(
                        (ob.get("arrivalAirport") or {}).get("iataCode") or ""
                    ).strip().upper()
                    if len(dest) != 3 or not dest.isalpha() or dest == origin_code:
                        continue
                    wds = weekdays_by_airport.setdefault(dest, set())
                    dep_str = str(ob.get("departureDate") or "").strip()
                    if dep_str:
                        with contextlib.suppress(ValueError):
                            wds.add(datetime.fromisoformat(dep_str).weekday())

                offset += len(fares)
                total = payload.get("total")
                if total is not None and offset >= int(total):
                    break
                if len(fares) < _RYANAIR_PAGE_LIMIT:
                    break
        finally:
            if close_after:
                await client.aclose()

        hints = [
            RouteHint(
                airport=code,
                source=self.name,
                operating_weekdays=frozenset(wds),
                carriers=frozenset({"FR"}),
            )
            for code, wds in sorted(weekdays_by_airport.items())
        ]
        logger.info("ryanair_farfnd discovered %d active routes from %s", len(hints), origin_code)
        return hints
