"""Israel Airports Authority (data.gov.il) CKAN open-data route discovery source."""

from __future__ import annotations

import contextlib
import logging
from datetime import datetime

import httpx

from flight_engine.models import RouteHint

logger = logging.getLogger(__name__)

IAA_CKAN_URL = "https://data.gov.il/api/3/action/datastore_search"
IAA_RESOURCE_ID = "e83f763b-b7d7-479e-b172-ae981ddc6de5"
_PAGE_LIMIT = 1000
_MAX_PAGES = 5


def _parse_iaa_records(records: list[dict[str, object]], origin: str) -> list[RouteHint]:
    """Aggregate non-canceled IAA flight records into per-airport RouteHints."""
    carriers_by_airport: dict[str, set[str]] = {}
    weekdays_by_airport: dict[str, set[int]] = {}

    for rec in records:
        if not isinstance(rec, dict):
            continue
        status = str(rec.get("CHRMINE") or "").strip().upper()
        if status == "CANCELED":
            continue
        iata = str(rec.get("CHLOC1") or "").strip().upper()
        if len(iata) != 3 or not iata.isalpha() or iata == origin:
            continue

        carriers = carriers_by_airport.setdefault(iata, set())
        weekdays = weekdays_by_airport.setdefault(iata, set())

        oper = str(rec.get("CHOPER") or "").strip().upper()
        if oper:
            carriers.add(oper)

        sched = str(rec.get("CHSTOL") or "").strip()
        if sched:
            with contextlib.suppress(ValueError):
                weekdays.add(datetime.fromisoformat(sched).weekday())

    return [
        RouteHint(
            airport=iata,
            source="iaa_gov",
            operating_weekdays=frozenset(weekdays_by_airport[iata]),
            carriers=frozenset(carriers_by_airport[iata]),
        )
        for iata in sorted(carriers_by_airport)
    ]


class IaaGovSource:
    """Official Israel Open Data Portal (Ben Gurion Airport live ~4-day schedule)."""

    name = "iaa_gov"

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._client = client
        self._timeout = timeout

    async def discover(self, origin: str, horizon_days: int) -> list[RouteHint]:
        del horizon_days  # IAA open dataset always exposes a fixed ~4-day rolling window.
        origin_code = origin.strip().upper()
        if origin_code != "TLV":
            return []

        records: list[dict[str, object]] = []
        close_after = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout)
        try:
            offset = 0
            for _ in range(_MAX_PAGES):
                resp = await client.get(
                    IAA_CKAN_URL,
                    params={
                        "resource_id": IAA_RESOURCE_ID,
                        "limit": _PAGE_LIMIT,
                        "offset": offset,
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
                if not isinstance(payload, dict):
                    raise RuntimeError("IAA CKAN returned non-object JSON payload")
                if payload.get("success") is False:
                    raise RuntimeError(f"IAA CKAN error: {payload.get('error')}")
                result = payload.get("result") or {}
                if not isinstance(result, dict):
                    raise RuntimeError("IAA CKAN returned invalid result envelope")
                batch = result.get("records") or []
                if not isinstance(batch, list) or not batch:
                    break
                records.extend(batch)
                total = int(result.get("total") or 0)
                offset += len(batch)
                if offset >= total:
                    break
        finally:
            if close_after:
                await client.aclose()

        hints = _parse_iaa_records(records, origin_code)
        logger.info("iaa_gov discovered %d airports from %d records", len(hints), len(records))
        return hints
