"""Skyscanner Phase-2 QuoteFetcher backed by $0 free-tier SerpApi (250 searches/month)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime
from datetime import time as dt_time
from math import isfinite
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from curl_cffi.requests import AsyncSession

from flight_engine.config import ProfileConfig
from flight_engine.models import Direction, FlightLeg, Quote, SearchTask, TaskAudit, TripDeal
from flight_engine.sources.geo import airport_timezone, is_eligible_destination

logger = logging.getLogger(__name__)

SERPAPI_SEARCH_URL = "https://serpapi.com/search.json"
SKYSCANNER_AUTOSUGGEST_URL = (
    "https://www.skyscanner.net/g/autosuggest-search/api/v1/search-flight/{market}/{locale}/{query}"
)
_FLIGHT_CODE_RE = re.compile(r"^([A-Z][A-Z0-9]|[A-Z0-9][A-Z])\s*(\d+)$")
_FOREIGN_DOLLAR_RE = re.compile(r"(?:[A-Z]{1,3}\$)")

_CURRENCY_SYMBOLS: dict[str, str] = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "ILS": "₪",
}
_CABIN_TO_URL: dict[str, str] = {
    "economy": "economy",
    "premium-economy": "premiumeconomy",
    "business": "business",
    "first": "first",
}
_CABIN_TO_SERPAPI: dict[str, str] = {
    "economy": "economy",
    "premium-economy": "premium_economy",
    "business": "business",
    "first": "first",
}

# Pre-seeded common GeoIds to avoid unnecessary autosuggest lookups.
_KNOWN_GEO_IDS: dict[str, str] = {
    "TLV": "95673635",
    "ATH": "95673624",
}

AutosuggestHttpCall = Callable[
    [str, dict[str, str]],
    Awaitable[tuple[int, str]],
]


def _is_skyscanner_blocked(status_code: int, text: str) -> bool:
    if status_code in (403, 429, 503):
        return True
    compact = text[:1500].lower().replace(" ", "")
    return (
        "px/captcha" in compact
        or '"reason":"blocked"' in compact
        or "perimeterx" in compact
        or "px-captcha" in compact
    )


def _autosuggest_headers(*, market: str, locale: str, currency: str) -> dict[str, str]:
    return {
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://www.skyscanner.net",
        "Referer": "https://www.skyscanner.net/",
        "x-skyscanner-channelid": "website",
        "x-skyscanner-market": market,
        "x-skyscanner-locale": locale,
        "x-skyscanner-currency": currency,
        "x-skyscanner-viewid": str(uuid.uuid4()),
    }


def extract_autosuggest_geo_id(payload: object, iata_code: str) -> str | None:
    """Extract Skyscanner numeric GeoId only on an exact IATA PlaceId/IataCode match."""
    if not isinstance(payload, list):
        return None
    target = iata_code.strip().upper()
    for row in payload:
        if not isinstance(row, dict):
            continue
        geo_id = str(row.get("GeoId") or row.get("EntityId") or "").strip()
        if not geo_id:
            continue
        place_id = str(row.get("PlaceId") or row.get("IataCode") or "").strip().upper()
        if place_id == target:
            return geo_id
    return None


def _skyscanner_currency_matches(formatted_value: str, expected_currency: str) -> bool:
    """Require formatted_price (when present) to explicitly match expected_currency."""
    text = formatted_value.strip()
    if not text:
        return True
    expected = expected_currency.strip().upper()
    upper = text.upper()
    if expected in upper:
        return True
    sym = _CURRENCY_SYMBOLS.get(expected)
    if not sym or sym not in text:
        return False
    return not (expected == "USD" and _FOREIGN_DOLLAR_RE.search(upper))


def build_skyscanner_url(
    origin: str,
    destination: str,
    outbound_date: date,
    *,
    return_date: date | None = None,
    adults: int = 1,
    cabin: str = "economy",
    max_stops: int = 0,
    currency: str = "USD",
) -> str:
    """Build a deterministic, non-expiring Skyscanner flight search URL."""
    orig = origin.strip().lower()
    dest = destination.strip().lower()
    out_yymmdd = outbound_date.strftime("%y%m%d")
    path = f"https://www.skyscanner.com/transport/flights/{orig}/{dest}/{out_yymmdd}/"
    if return_date is not None:
        path += f"{return_date.strftime('%y%m%d')}/"
    query = urlencode(
        {
            "adultsv2": max(1, adults),
            "cabinclass": _CABIN_TO_URL.get(cabin, "economy"),
            "preferdirects": "true" if max_stops == 0 else "false",
            "rtn": 1 if return_date is not None else 0,
            "currency": currency.strip().upper(),
        }
    )
    return f"{path}?{query}"


def build_skyscanner_tasks(
    profile: ProfileConfig,
    per_metro_tasks: Sequence[SearchTask],
) -> list[SearchTask]:
    """Expand multi-airport metro SearchTasks into 1-origin x 1-destination Skyscanner tasks."""
    tasks: list[SearchTask] = []
    seen: set[tuple[Direction, str, str, date, date | None, int | None, int | None]] = set()
    origin_code = profile.origin.strip().upper()

    for task in per_metro_tasks:
        remote_codes = (
            task.destinations if task.direction in ("outbound", "round_trip") else task.origins
        )
        for raw in remote_codes:
            code = raw.strip().upper()
            if len(code) != 3 or not code.isalpha() or code == origin_code:
                continue
            orig = origin_code if task.direction in ("outbound", "round_trip") else code
            dest = code if task.direction in ("outbound", "round_trip") else origin_code
            key = (
                task.direction,
                orig,
                dest,
                task.departure_date,
                task.return_date,
                task.earliest_dep_hour,
                task.latest_dep_hour,
            )
            if key in seen:
                continue
            seen.add(key)

            lo_h = task.earliest_dep_hour if task.earliest_dep_hour is not None else 0
            hi_h = task.latest_dep_hour if task.latest_dep_hour is not None else 23
            if task.direction == "round_trip" and task.return_date is not None:
                tid = f"skyscanner:rt:{code}:{task.departure_date}_{task.return_date}"
            else:
                prefix = "out" if task.direction == "outbound" else "ret"
                tid = f"skyscanner:{prefix}:{code}:{task.departure_date.isoformat()}:{lo_h}-{hi_h}"
            tasks.append(
                SearchTask(
                    task_id=tid,
                    direction=task.direction,
                    origins=(orig,),
                    destinations=(dest,),
                    departure_date=task.departure_date,
                    return_date=task.return_date,
                    earliest_dep_hour=task.earliest_dep_hour,
                    latest_dep_hour=task.latest_dep_hour,
                    metro_code=code,
                    currency=task.currency,
                    max_stops=task.max_stops,
                    adults=task.adults,
                    cabin=task.cabin,
                    outbound_window_start=task.outbound_window_start,
                    outbound_window_end=task.outbound_window_end,
                    return_window_start=task.return_window_start,
                    return_window_end=task.return_window_end,
                )
            )
    return tasks


def build_skyscanner_top_deal_tasks(
    profile: ProfileConfig,
    deals: Sequence[TripDeal],
    limit: int,
) -> list[SearchTask]:
    """Build up to `limit` Skyscanner tasks to re-price top finalist deals ($0 free-tier safe)."""
    # shortcut: re-prices already-found deals only; above-budget Kiwi trips are not probed.
    if limit <= 0:
        return []
    origin = profile.origin.strip().upper()
    tasks: list[SearchTask] = []
    seen_rt: set[tuple[str, date, date]] = set()
    seen_ow: set[tuple[Direction, str, date]] = set()

    for deal in deals:
        if len(tasks) >= limit:
            break
        out_dest = deal.outbound.destination.strip().upper()
        ret_orig = deal.inbound.origin.strip().upper()
        out_day = deal.outbound.departure_local.date()
        ret_day = deal.inbound.departure_local.date()

        if out_dest == ret_orig:
            rt_key = (out_dest, out_day, ret_day)
            if rt_key in seen_rt:
                continue
            seen_rt.add(rt_key)
            tasks.append(
                SearchTask(
                    task_id=f"skyscanner:verify:rt:{out_dest}:{out_day}_{ret_day}",
                    direction="round_trip",
                    origins=(origin,),
                    destinations=(out_dest,),
                    departure_date=out_day,
                    return_date=ret_day,
                    metro_code=out_dest,
                    currency=profile.currency,
                    max_stops=profile.max_stops,
                    adults=profile.adults,
                    cabin=profile.cabin,
                    outbound_window_start=datetime.combine(out_day, dt_time.min),
                    outbound_window_end=datetime.combine(out_day, dt_time(23, 59, 59)),
                    return_window_start=datetime.combine(ret_day, dt_time.min),
                    return_window_end=datetime.combine(ret_day, dt_time(23, 59, 59)),
                )
            )
        elif len(tasks) + 2 <= limit:
            ow_out = ("outbound", out_dest, out_day)
            ow_ret = ("return", ret_orig, ret_day)
            for direction, remote, dep_day in (ow_out, ow_ret):
                if (direction, remote, dep_day) in seen_ow:
                    continue
                seen_ow.add((direction, remote, dep_day))
                prefix = "out" if direction == "outbound" else "ret"
                tasks.append(
                    SearchTask(
                        task_id=f"skyscanner:verify:{prefix}:{remote}:{dep_day}:0-23",
                        direction=direction,
                        origins=(origin,) if direction == "outbound" else (remote,),
                        destinations=(remote,) if direction == "outbound" else (origin,),
                        departure_date=dep_day,
                        earliest_dep_hour=0,
                        latest_dep_hour=23,
                        metro_code=remote,
                        currency=profile.currency,
                        max_stops=profile.max_stops,
                        adults=profile.adults,
                        cabin=profile.cabin,
                    )
                )
    return tasks[:limit]


def _parse_dt(node: object, airport_iata: str = "") -> datetime | None:
    if isinstance(node, str):
        raw = node.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is not None:
            if not airport_iata:
                return None
            dt = dt.astimezone(ZoneInfo(airport_timezone(airport_iata))).replace(tzinfo=None)
        return dt
    if not isinstance(node, dict):
        return None
    t_raw = str(node.get("time") or "").strip()
    d_raw = str(node.get("date") or "").strip()
    if "T" in t_raw:
        return _parse_dt(t_raw, airport_iata)
    if d_raw and t_raw:
        return _parse_dt(f"{d_raw}T{t_raw}", airport_iata)
    if all(k in node for k in ("year", "month", "day")):
        try:
            return datetime(
                int(node["year"]),
                int(node["month"]),
                int(node["day"]),
                int(node.get("hour") or 0),
                int(node.get("minute") or 0),
            )
        except (TypeError, ValueError):
            return None
    return None


def _split_carrier_and_fno(
    raw_fno: str,
    airline_name: str,
    airline_codes_by_name: dict[str, str],
    fallback_code: str,
) -> tuple[str, str]:
    cleaned = raw_fno.strip().upper()
    m = _FLIGHT_CODE_RE.match(cleaned)
    if m:
        return m.group(1), m.group(2)
    carrier = airline_codes_by_name.get(airline_name.strip().lower(), fallback_code).strip().upper()
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    return carrier, digits or cleaned


def _fits_task_window(
    task: SearchTask,
    out_legs: tuple[FlightLeg, ...],
    ret_legs: tuple[FlightLeg, ...],
) -> bool:
    out_dep = out_legs[0].departure_local
    if task.direction == "round_trip":
        if not ret_legs:
            return False
        if task.outbound_window_start and out_dep < task.outbound_window_start:
            return False
        if task.outbound_window_end and out_dep > task.outbound_window_end:
            return False
        ret_dep = ret_legs[0].departure_local
        if task.return_window_start and ret_dep < task.return_window_start:
            return False
        # return_window_end bounds inbound departure (matching Kiwi); trips.py checks arrival cutoff
        return not (task.return_window_end and ret_dep > task.return_window_end)

    if out_dep.date() != task.departure_date:
        return False
    if task.earliest_dep_hour is not None and out_dep.hour < task.earliest_dep_hour:
        return False
    return not (task.latest_dep_hour is not None and out_dep.hour > task.latest_dep_hour)


def _parse_serpapi_leg(leg_obj: object, max_stops: int) -> tuple[FlightLeg, ...] | None:
    if not isinstance(leg_obj, dict):
        return None
    stops_val = leg_obj.get("stops")
    if isinstance(stops_val, int) and stops_val > max_stops:
        return None

    airlines = leg_obj.get("airlines") if isinstance(leg_obj.get("airlines"), list) else []
    codes_by_name: dict[str, str] = {}
    fallback_code = ""
    fallback_name = ""
    for a in airlines:
        if not isinstance(a, dict):
            continue
        code = str(a.get("code") or a.get("id") or "").strip().upper()
        name = str(a.get("name") or code).strip()
        if code:
            if not fallback_code:
                fallback_code, fallback_name = code, name
            if name:
                codes_by_name[name.lower()] = code

    flights = leg_obj.get("flights")
    if not isinstance(flights, list) or not flights:
        flights = [leg_obj]
    if (len(flights) - 1) > max_stops:
        return None

    parent_dep = leg_obj.get("departure_airport")
    parent_arr = leg_obj.get("arrival_airport")
    parent_dur = int(leg_obj.get("duration") or leg_obj.get("total_duration") or 0)

    parsed_legs: list[FlightLeg] = []
    for seg in flights:
        if not isinstance(seg, dict):
            return None
        dep_node = seg.get("departure_airport") or (parent_dep if len(flights) == 1 else None)
        arr_node = seg.get("arrival_airport") or (parent_arr if len(flights) == 1 else None)
        if not isinstance(dep_node, dict) or not isinstance(arr_node, dict):
            return None
        src = str(dep_node.get("id") or dep_node.get("code") or "").strip().upper()
        dst = str(arr_node.get("id") or arr_node.get("code") or "").strip().upper()
        dep_dt = _parse_dt(dep_node, src)
        arr_dt = _parse_dt(arr_node, dst)
        airline_name = str(seg.get("airline") or fallback_name).strip()
        raw_fno = str(seg.get("flight_number") or "").strip()
        carrier, fno = _split_carrier_and_fno(
            raw_fno, airline_name, codes_by_name, fallback_code
        )
        if not (
            len(src) == 3
            and len(dst) == 3
            and dep_dt is not None
            and arr_dt is not None
            and carrier
            and fno
        ):
            return None
        dur = int(seg.get("duration") or (parent_dur if len(flights) == 1 else 0))
        parsed_legs.append(
            FlightLeg(
                carrier=carrier,
                carrier_name=airline_name or carrier,
                flight_number=fno,
                origin=src,
                destination=dst,
                departure_local=dep_dt,
                arrival_local=arr_dt,
                duration_minutes=max(0, dur),
                aircraft=str(seg.get("airplane") or ""),
            )
        )
    return tuple(parsed_legs) if parsed_legs else None


class SkyscannerQuoteFetcher:
    """Phase-2 Skyscanner QuoteFetcher backed by $0 free-tier SERPAPI_API_KEY."""

    name = "skyscanner"

    def __init__(
        self,
        profile: ProfileConfig,
        *,
        serpapi_key: str | None = None,
        market: str = "IL",
        locale: str = "en-US",
        timeout: float = 25.0,
        client: httpx.AsyncClient | None = None,
        autosuggest_call: AutosuggestHttpCall | None = None,
        geo_cache_path: Path | None = None,
    ) -> None:
        self._profile = profile
        self._serpapi_key = (
            serpapi_key
            if serpapi_key is not None
            else os.environ.get("SERPAPI_API_KEY", "").strip()
        )
        self._market = market
        self._locale = locale
        self._timeout = timeout
        self._external_client = client
        self._client: httpx.AsyncClient | None = client
        self._autosuggest_call = autosuggest_call
        self._session: AsyncSession | None = None
        self._autosuggest_blocked = False
        self._quota_exhausted = False
        self._geo_cache_path = (
            geo_cache_path
            if geo_cache_path is not None
            else (
                Path(profile.data_dir) / "skyscanner_geo_ids.json"
                if profile.save_history and client is None
                else None
            )
        )
        self._geo_ids: dict[str, str] = dict(_KNOWN_GEO_IDS)
        self._inflight_geo: dict[str, asyncio.Future[str]] = {}
        self._load_geo_cache()

    @property
    def configured(self) -> bool:
        return bool(self._serpapi_key)

    def _load_geo_cache(self) -> None:
        if self._geo_cache_path is None or not self._geo_cache_path.exists():
            return
        try:
            raw = json.loads(self._geo_cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            for k, v in raw.items():
                code = str(k).strip().upper()
                gid = str(v).strip()
                if len(code) == 3 and code.isalpha() and gid:
                    self._geo_ids[code] = gid

    def _save_geo_cache(self) -> None:
        if self._geo_cache_path is None:
            return
        try:
            self._geo_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._geo_cache_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(dict(sorted(self._geo_ids.items())), indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, self._geo_cache_path)
        except OSError as exc:
            logger.warning("Failed to persist Skyscanner GeoId cache: %s", exc)

    def _ensure_httpx(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    def _ensure_session(self) -> AsyncSession:
        if self._session is None:
            self._session = AsyncSession(impersonate="chrome", timeout=self._timeout)
        return self._session

    async def aclose(self) -> None:
        if self._client is not None and self._external_client is None:
            await self._client.aclose()
            self._client = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _lookup_geo_id_once(self, code: str) -> str:
        # Try $0 keyless autosuggest first to preserve SerpApi monthly credits; stop once blocked.
        if not self._autosuggest_blocked and (
            self._autosuggest_call is not None or self._external_client is None
        ):
            auto_url = (
                SKYSCANNER_AUTOSUGGEST_URL.format(
                    market=self._market, locale=self._locale, query=code
                )
                + "?isDestination=true"
            )
            headers = _autosuggest_headers(
                market=self._market, locale=self._locale, currency=self._profile.currency
            )
            try:
                if self._autosuggest_call is not None:
                    status, text = await self._autosuggest_call(auto_url, headers)
                else:
                    resp = await self._ensure_session().request("GET", auto_url, headers=headers)
                    status, text = resp.status_code, resp.text
                if _is_skyscanner_blocked(status, text):
                    self._autosuggest_blocked = True
                elif status == 200:
                    gid = extract_autosuggest_geo_id(json.loads(text), code)
                    if gid:
                        return gid
            except Exception:
                pass

        resp = await self._ensure_httpx().get(
            SERPAPI_SEARCH_URL,
            params={
                "engine": "skyscanner_autocomplete",
                "q": code,
                "gl": self._market.lower(),
                "hl": self._locale,
                "api_key": self._serpapi_key,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        suggestions = data.get("suggestions") if isinstance(data, dict) else None
        if isinstance(suggestions, list):
            for item in suggestions:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or "").strip()
                item_iata = str(item.get("iata_code") or item.get("code") or "").strip().upper()
                if sid and item_iata == code:
                    return sid

        raise RuntimeError(f"Skyscanner autocomplete found no exact match for {code}")

    async def _resolve_geo_id(self, iata: str) -> str:
        code = iata.strip().upper()
        if code in self._geo_ids:
            return self._geo_ids[code]
        inflight = self._inflight_geo.get(code)
        if inflight is not None:
            return await inflight

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._inflight_geo[code] = fut
        try:
            gid = await self._lookup_geo_id_once(code)
            self._geo_ids[code] = gid
            self._save_geo_cache()
            fut.set_result(gid)
            return gid
        except BaseException as exc:
            fut.set_exception(exc)
            # Mark exception retrieved if no sibling awaited `fut` so asyncio never warns.
            fut.exception()
            raise
        finally:
            self._inflight_geo.pop(code, None)

    async def fetch(self, task: SearchTask) -> tuple[list[Quote], TaskAudit]:
        t0 = time.monotonic()
        day_iso = task.departure_date.isoformat()
        is_rt = task.direction == "round_trip"
        remote_codes = (
            task.destinations if task.direction in ("outbound", "round_trip") else task.origins
        )
        target = task.metro_code or ",".join(remote_codes)

        if not self._serpapi_key:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                detail="SERPAPI_API_KEY not set (Skyscanner blocks keyless flight searches)",
            )
        if self._quota_exhausted:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                detail="SerpApi monthly quota exhausted",
            )
        if is_rt and task.return_date is None:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                detail="round_trip task missing return_date",
            )
        if len(task.origins) != 1 or len(task.destinations) != 1:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=day_iso,
                status="error",
                detail="Skyscanner requires 1 origin and 1 destination airport per task",
            )

        orig = task.origins[0].strip().upper()
        dest = task.destinations[0].strip().upper()
        remote = dest if task.direction in ("outbound", "round_trip") else orig

        try:
            dep_id = await self._resolve_geo_id(orig)
            arr_id = await self._resolve_geo_id(dest)
            params: dict[str, str] = {
                "engine": "skyscanner_flights",
                "departure_id": dep_id,
                "arrival_id": arr_id,
                "outbound_date": day_iso,
                "adults": str(task.adults),
                "cabinclass": _CABIN_TO_SERPAPI.get(task.cabin, "economy"),
                "currency": task.currency.upper(),
                "market": self._market.lower(),
                "hl": self._locale,
                "api_key": self._serpapi_key,
            }
            if is_rt and task.return_date is not None:
                params["return_date"] = task.return_date.isoformat()

            resp = await self._ensure_httpx().get(SERPAPI_SEARCH_URL, params=params)
        except Exception as exc:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=remote,
                departure_date=day_iso,
                status="error",
                elapsed_ms=round((time.monotonic() - t0) * 1000.0, 1),
                detail=f"{type(exc).__name__}: {exc}",
            )

        elapsed = round((time.monotonic() - t0) * 1000.0, 1)
        if resp.status_code in (429, 503):
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=remote,
                departure_date=day_iso,
                status="blocked",
                elapsed_ms=elapsed,
                detail=f"SerpApi HTTP {resp.status_code}",
            )
        if resp.status_code >= 400:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=remote,
                departure_date=day_iso,
                status="error",
                elapsed_ms=elapsed,
                detail=f"SerpApi HTTP {resp.status_code}",
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=remote,
                departure_date=day_iso,
                status="error",
                elapsed_ms=elapsed,
                detail=f"invalid JSON: {exc}",
            )

        if not isinstance(payload, dict):
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=remote,
                departure_date=day_iso,
                status="error",
                elapsed_ms=elapsed,
                detail="SerpApi non-object JSON",
            )

        err_msg = str(payload.get("error") or "").strip()
        if err_msg:
            low = err_msg.lower()
            if "hasn't returned any results" in low or "no results" in low:
                return [], TaskAudit(
                    task_id=task.task_id,
                    direction=task.direction,
                    target=remote,
                    departure_date=day_iso,
                    status="empty",
                    elapsed_ms=elapsed,
                    airport_quotes={remote: 0},
                )
            if any(k in low for k in ("run out", "quota", "exceed")):
                self._quota_exhausted = True
                return [], TaskAudit(
                    task_id=task.task_id,
                    direction=task.direction,
                    target=remote,
                    departure_date=day_iso,
                    status="error",
                    elapsed_ms=elapsed,
                    detail=f"SerpApi: {err_msg}",
                )
            is_rate = "rate" in low or "too many" in low
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=remote,
                departure_date=day_iso,
                status="blocked" if is_rate else "error",
                elapsed_ms=elapsed,
                detail=f"SerpApi: {err_msg}",
            )

        search_params = payload.get("search_parameters")
        if isinstance(search_params, dict):
            resp_curr = str(search_params.get("currency") or "").strip().upper()
            if resp_curr and resp_curr != task.currency.upper():
                return [], TaskAudit(
                    task_id=task.task_id,
                    direction=task.direction,
                    target=remote,
                    departure_date=day_iso,
                    status="error",
                    elapsed_ms=elapsed,
                    detail=f"SerpApi currency mismatch: got {resp_curr}, expected {task.currency}",
                )

        default_url = build_skyscanner_url(
            orig,
            dest,
            task.departure_date,
            return_date=task.return_date if is_rt else None,
            adults=task.adults,
            cabin=task.cabin,
            max_stops=task.max_stops,
            currency=task.currency,
        )

        quotes: list[Quote] = []
        for itin in payload.get("itineraries") or []:
            if not isinstance(itin, dict):
                continue
            raw_price = itin.get("price")
            if not isinstance(raw_price, (int, float)) or isinstance(raw_price, bool):
                continue
            price = float(raw_price)
            if not isfinite(price) or price <= 0:
                continue
            formatted = str(itin.get("formatted_price") or "")
            if not _skyscanner_currency_matches(formatted, task.currency):
                continue

            legs_arr = itin.get("legs")
            if not isinstance(legs_arr, list) or len(legs_arr) < (2 if is_rt else 1):
                continue
            out_legs = _parse_serpapi_leg(legs_arr[0], task.max_stops)
            if not out_legs:
                continue
            ret_legs: tuple[FlightLeg, ...] = ()
            if is_rt:
                parsed_ret = _parse_serpapi_leg(legs_arr[1], task.max_stops)
                if not parsed_ret:
                    continue
                ret_legs = parsed_ret

            actual_remote = (
                out_legs[-1].destination
                if task.direction in ("outbound", "round_trip")
                else out_legs[0].origin
            )
            if not is_eligible_destination(actual_remote, self._profile):
                continue
            if not _fits_task_window(task, out_legs, ret_legs):
                continue

            link = default_url
            opts = itin.get("booking_options")
            if isinstance(opts, list):
                best_opt_price: float | None = None
                for opt in opts:
                    if not isinstance(opt, dict):
                        continue
                    cand_link = str(opt.get("link") or opt.get("tracking_link") or "").strip()
                    if not cand_link:
                        continue
                    opt_p = opt.get("price")
                    if (
                        isinstance(opt_p, (int, float))
                        and not isinstance(opt_p, bool)
                        and isfinite(float(opt_p))
                        and float(opt_p) > 0
                    ):
                        if best_opt_price is None or float(opt_p) < best_opt_price:
                            best_opt_price = float(opt_p)
                            link = cand_link
                    elif best_opt_price is None:
                        link = cand_link
                if best_opt_price is not None:
                    price = best_opt_price

            quotes.append(
                Quote(
                    direction=task.direction,
                    price=round(price, 2),
                    currency=task.currency.upper(),
                    legs=out_legs,
                    source=self.name,
                    booking_url=link,
                    return_legs=ret_legs,
                )
            )

        return quotes, TaskAudit(
            task_id=task.task_id,
            direction=task.direction,
            target=remote,
            departure_date=day_iso,
            status="ok" if quotes else "empty",
            quotes_found=len(quotes),
            elapsed_ms=elapsed,
            airport_quotes={remote: len(quotes)},
        )
