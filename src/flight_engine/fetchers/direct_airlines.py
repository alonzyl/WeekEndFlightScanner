"""Cloud-safe direct airline fare fetchers (Ryanair FareFinder v4 + easyJet RoutePricing v3)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Sequence
from datetime import date, datetime
from math import isfinite

import httpx

from flight_engine.config import ProfileConfig
from flight_engine.fetchers.google_ssr import build_booking_url
from flight_engine.models import Direction, FlightLeg, Quote, TaskAudit

logger = logging.getLogger(__name__)

_RYANAIR_FARES_URL = "https://services-api.ryanair.com/farfnd/v4/oneWayFares"
_EASYJET_FARES_URL = (
    "https://www.easyjet.com/api/routepricing/v3/searchfares/GetLowestDailyFares"
)
_RYANAIR_PAGE_LIMIT = 200
_RYANAIR_MAX_PAGES = 5
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_FLIGHT_NO_RE = re.compile(r"^([A-Z][A-Z0-9]|[A-Z0-9][A-Z])\s*(\d+)$")

_EASYJET_CANDIDATE_AIRPORTS = frozenset(
    {
        "LTN", "LGW", "MAN", "EDI", "AMS", "CDG", "ORY", "LYS", "NCE", "MRS",
        "BOD", "TLS", "MXP", "FCO", "NAP", "VCE", "GVA", "BSL", "BER", "VIE",
        "PRG", "ATH", "LCA", "PFO", "BCN", "MAD", "LIS", "OPO", "AGP", "PMI",
    }
)


def _split_flight_number(raw: str, default_carrier: str) -> tuple[str, str]:
    cleaned = raw.strip().upper()
    m = _FLIGHT_NO_RE.match(cleaned)
    if m:
        return m.group(1), m.group(2)
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    return default_carrier, digits or cleaned


def _make_direct_quote(
    profile: ProfileConfig,
    *,
    source: str,
    direction: Direction,
    default_carrier: str,
    carrier_name: str,
    flight_number_raw: str,
    src: str,
    dst: str,
    dep_raw: str,
    arr_raw: str,
    raw_price: object,
    start_date: date,
    end_date: date,
) -> Quote | None:
    if not isinstance(raw_price, (int, float)) or isinstance(raw_price, bool):
        return None
    price = float(raw_price)
    if (
        not isfinite(price)
        or price <= 0
        or not (src and dst and dep_raw and arr_raw and flight_number_raw)
    ):
        return None
    try:
        dep_dt = datetime.fromisoformat(dep_raw)
        arr_dt = datetime.fromisoformat(arr_raw)
    except ValueError:
        return None
    if dep_dt.date() < start_date or dep_dt.date() > end_date:
        return None
    carrier, fno = _split_flight_number(flight_number_raw, default_carrier)
    currency = profile.currency.upper()
    leg = FlightLeg(
        carrier=carrier,
        carrier_name=carrier_name,
        flight_number=fno,
        origin=src,
        destination=dst,
        departure_local=dep_dt,
        arrival_local=arr_dt,
        duration_minutes=max(0, int((arr_dt - dep_dt).total_seconds() // 60)),
    )
    booking_url = build_booking_url(
        (leg,),
        is_one_way=True,
        adults=profile.adults,
        cabin=profile.cabin,
        currency=currency,
    )
    return Quote(
        direction=direction,
        price=round(price, 2),
        currency=currency,
        legs=(leg,),
        source=source,
        booking_url=booking_url,
    )


class RyanairDirectFetcher:
    """Fetches direct one-way Ryanair fares from FareFinder v4 (cloud-safe, zero markup)."""

    name = "ryanair_direct"

    def __init__(
        self,
        profile: ProfileConfig,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._profile = profile
        self._client = client
        self._timeout = timeout

    async def _fetch_pages(
        self,
        client: httpx.AsyncClient,
        *,
        origin: str,
        destination: str | None,
        start_date: date,
        end_date: date,
        direction: Direction,
        allowed_airports: set[str],
    ) -> list[Quote]:
        currency = self._profile.currency.upper()
        quotes: list[Quote] = []
        offset = 0
        for _ in range(_RYANAIR_MAX_PAGES):
            params: dict[str, object] = {
                "departureAirportIataCode": origin,
                "outboundDepartureDateFrom": start_date.isoformat(),
                "outboundDepartureDateTo": end_date.isoformat(),
                "currency": currency,
                "limit": _RYANAIR_PAGE_LIMIT,
                "offset": offset,
            }
            if destination:
                params["arrivalAirportIataCode"] = destination
            resp = await client.get(_RYANAIR_FARES_URL, params=params)
            resp.raise_for_status()
            payload = resp.json()
            fares = payload.get("fares") if isinstance(payload, dict) else None
            if not isinstance(fares, list) or not fares:
                break

            for fare in fares:
                if not isinstance(fare, dict):
                    continue
                ob = fare.get("outbound") or {}
                src = str((ob.get("departureAirport") or {}).get("iataCode") or "").strip().upper()
                dst = str((ob.get("arrivalAirport") or {}).get("iataCode") or "").strip().upper()
                remote = dst if direction == "outbound" else src
                if allowed_airports and remote not in allowed_airports:
                    continue
                price_obj = ob.get("price") or {}
                if str(price_obj.get("currencyCode") or "").strip().upper() != currency:
                    continue
                q = _make_direct_quote(
                    self._profile,
                    source=self.name,
                    direction=direction,
                    default_carrier="FR",
                    carrier_name="Ryanair",
                    flight_number_raw=str(ob.get("flightNumber") or "").strip(),
                    src=src,
                    dst=dst,
                    dep_raw=str(ob.get("departureDate") or "").strip(),
                    arr_raw=str(ob.get("arrivalDate") or "").strip(),
                    raw_price=price_obj.get("value"),
                    start_date=start_date,
                    end_date=end_date,
                )
                if q is not None:
                    quotes.append(q)

            offset += len(fares)
            total = payload.get("total")
            if (total is not None and offset >= int(total)) or len(fares) < _RYANAIR_PAGE_LIMIT:
                break
        return quotes

    async def fetch_all(
        self, airports: Sequence[str], start_date: date, end_date: date
    ) -> tuple[list[Quote], list[TaskAudit]]:
        # shortcut: public FareFinder v4 returns 1-adult economy fares only.
        if self._profile.cabin != "economy" or self._profile.adults != 1:
            return [], []
        allowed = {a.strip().upper() for a in airports if a.strip()}
        origin = self._profile.origin.upper()
        close_after = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=self._timeout, headers={"User-Agent": _UA}
        )
        t0 = time.monotonic()
        quotes: list[Quote] = []
        audits: list[TaskAudit] = []
        try:
            out_quotes = await self._fetch_pages(
                client,
                origin=origin,
                destination=None,
                start_date=start_date,
                end_date=end_date,
                direction="outbound",
                allowed_airports=allowed,
            )
            quotes.extend(out_quotes)
            active_dests = sorted({q.legs[-1].destination for q in out_quotes})
            audits.append(
                TaskAudit(
                    task_id=f"direct:ryanair:out:{origin}",
                    direction="outbound",
                    target=",".join(active_dests) if active_dests else origin,
                    departure_date=start_date.isoformat(),
                    status="ok" if out_quotes else "empty",
                    quotes_found=len(out_quotes),
                    elapsed_ms=round((time.monotonic() - t0) * 1000.0, 1),
                )
            )
            sem = asyncio.Semaphore(4)

            async def _fetch_ret(dest: str) -> tuple[list[Quote], TaskAudit]:
                rt0 = time.monotonic()
                async with sem:
                    try:
                        r_quotes = await self._fetch_pages(
                            client,
                            origin=dest,
                            destination=origin,
                            start_date=start_date,
                            end_date=end_date,
                            direction="return",
                            allowed_airports=allowed,
                        )
                        return r_quotes, TaskAudit(
                            task_id=f"direct:ryanair:ret:{dest}",
                            direction="return",
                            target=dest,
                            departure_date=start_date.isoformat(),
                            status="ok" if r_quotes else "empty",
                            quotes_found=len(r_quotes),
                            elapsed_ms=round((time.monotonic() - rt0) * 1000.0, 1),
                        )
                    except Exception as exc:
                        return [], TaskAudit(
                            task_id=f"direct:ryanair:ret:{dest}",
                            direction="return",
                            target=dest,
                            departure_date=start_date.isoformat(),
                            status="error",
                            elapsed_ms=round((time.monotonic() - rt0) * 1000.0, 1),
                            detail=f"{type(exc).__name__}: {exc}",
                        )

            for rq, ra in await asyncio.gather(*(_fetch_ret(d) for d in active_dests)):
                quotes.extend(rq)
                audits.append(ra)
        except Exception as exc:
            logger.warning("Ryanair direct fetcher failed: %s", exc)
            audits.append(
                TaskAudit(
                    task_id=f"direct:ryanair:out:{origin}",
                    direction="outbound",
                    target=origin,
                    departure_date=start_date.isoformat(),
                    status="error",
                    elapsed_ms=round((time.monotonic() - t0) * 1000.0, 1),
                    detail=f"{type(exc).__name__}: {exc}",
                )
            )
        finally:
            if close_after:
                await client.aclose()
        return quotes, audits


class EasyJetDirectFetcher:
    """Fetches direct one-way easyJet fares from RoutePricing v3 (cloud-safe, zero markup)."""

    name = "easyjet_direct"

    def __init__(
        self,
        profile: ProfileConfig,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._profile = profile
        self._client = client
        self._timeout = timeout

    async def _fetch_route(
        self,
        client: httpx.AsyncClient,
        dep_airport: str,
        arr_airport: str,
        direction: Direction,
        start_date: date,
        end_date: date,
    ) -> tuple[list[Quote], TaskAudit]:
        t0 = time.monotonic()
        target = arr_airport if direction == "outbound" else dep_airport
        tid = f"direct:easyjet:{'out' if direction == 'outbound' else 'ret'}:{target}"
        try:
            resp = await client.get(
                _EASYJET_FARES_URL,
                params={
                    "DepartureAirport": dep_airport,
                    "ArrivalAirport": arr_airport,
                    "Currency": self._profile.currency.upper(),
                },
            )
            resp.raise_for_status()
            rows = resp.json()
            quotes: list[Quote] = []
            for row in rows if isinstance(rows, list) else ():
                if not isinstance(row, dict) or row.get("serviceError"):
                    continue
                q = _make_direct_quote(
                    self._profile,
                    source=self.name,
                    direction=direction,
                    default_carrier="U2",
                    carrier_name="easyJet",
                    flight_number_raw=str(row.get("flightNumber") or "").strip(),
                    src=dep_airport,
                    dst=arr_airport,
                    dep_raw=str(row.get("departureDateTime") or "").strip(),
                    arr_raw=str(row.get("arrivalDateTime") or "").strip(),
                    raw_price=row.get("outboundPrice"),
                    start_date=start_date,
                    end_date=end_date,
                )
                if q is not None:
                    quotes.append(q)
            return quotes, TaskAudit(
                task_id=tid,
                direction=direction,
                target=target,
                departure_date=start_date.isoformat(),
                status="ok" if quotes else "empty",
                quotes_found=len(quotes),
                elapsed_ms=round((time.monotonic() - t0) * 1000.0, 1),
            )
        except Exception as exc:
            return [], TaskAudit(
                task_id=tid,
                direction=direction,
                target=target,
                departure_date=start_date.isoformat(),
                status="error",
                elapsed_ms=round((time.monotonic() - t0) * 1000.0, 1),
                detail=f"{type(exc).__name__}: {exc}",
            )

    async def fetch_all(
        self, airports: Sequence[str], start_date: date, end_date: date
    ) -> tuple[list[Quote], list[TaskAudit]]:
        # shortcut: public RoutePricing v3 returns 1-adult economy fares only.
        if self._profile.cabin != "economy" or self._profile.adults != 1:
            return [], []
        origin = self._profile.origin.upper()
        targets = sorted(
            {a.strip().upper() for a in airports if a.strip()} & _EASYJET_CANDIDATE_AIRPORTS
        )
        if not targets:
            return [], []
        close_after = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=self._timeout, headers={"User-Agent": _UA}
        )
        sem = asyncio.Semaphore(4)
        quotes: list[Quote] = []
        audits: list[TaskAudit] = []

        async def _bounded(
            dep: str, arr: str, direction: Direction
        ) -> tuple[list[Quote], TaskAudit]:
            async with sem:
                return await self._fetch_route(client, dep, arr, direction, start_date, end_date)

        try:
            active_dests: list[str] = []
            out_batch = await asyncio.gather(
                *(_bounded(origin, dst, "outbound") for dst in targets)
            )
            for oq, oa in out_batch:
                quotes.extend(oq)
                audits.append(oa)
                if oq:
                    active_dests.append(oa.target)
            for rq, ra in await asyncio.gather(
                *(_bounded(dst, origin, "return") for dst in sorted(set(active_dests)))
            ):
                quotes.extend(rq)
                audits.append(ra)
        finally:
            if close_after:
                await client.aclose()
        return quotes, audits


async def fetch_direct_airline_quotes(
    profile: ProfileConfig,
    airports: Sequence[str],
    start_date: date,
    end_date: date,
) -> tuple[list[Quote], list[TaskAudit]]:
    """Run all configured direct airline fare fetchers concurrently."""
    if not profile.direct_airlines:
        return [], []
    coros = []
    for name in profile.direct_airlines:
        if name == "ryanair":
            coros.append(RyanairDirectFetcher(profile).fetch_all(airports, start_date, end_date))
        elif name == "easyjet":
            coros.append(EasyJetDirectFetcher(profile).fetch_all(airports, start_date, end_date))
    quotes: list[Quote] = []
    audits: list[TaskAudit] = []
    for res in await asyncio.gather(*coros, return_exceptions=True):
        if isinstance(res, BaseException):
            if not isinstance(res, Exception):
                raise res
            logger.warning("Direct airline fetcher raised: %s", res)
            continue
        q_list, a_list = res
        quotes.extend(q_list)
        audits.extend(a_list)
    return quotes, audits
