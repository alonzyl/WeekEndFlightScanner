"""Google Flights public SSR HTML fetcher with tfs hour filters, currency check, and deep links."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from curl_cffi.requests import AsyncSession
from fli.core import extract_currency_from_price_token
from fli.search._proto import (
    LegSpec,
    _length_delim,
    _varint_field,
    build_tfs_token,
    encode_tfs_payload,
)

from flight_engine.models import FlightLeg, Quote, SearchTask, TaskAudit

logger = logging.getLogger(__name__)

# Valid Google consent cookie preventing EU/IL consent-wall redirects on public SSR GETs.
SOCS_COOKIE = (
    "CAISNQgQEitib3FfaWRlbnRpdHlmcm9udGVuZHVpc2VydmVyXzIwMjQwMzE3LjA5X3AwGgJlbiADGgYIgLC_rwY"
)

_CABIN_MAP: dict[str, int] = {
    "economy": 1,
    "premium-economy": 2,
    "business": 3,
    "first": 4,
}
_DS1_MARKER_RE = re.compile(r"AF_initDataCallback\(\{[^}]*?key:\s*'ds:1'[^}]*?data:\s*", re.S)
_JSON_DECODER = json.JSONDecoder()
# Matching fli: /sgsync is a transient cookie-sync redirect (~4% of pages) that clears on fresh
# session + short retry; only escalate to a global 180s cooldown if all 3 attempts hit /sgsync.
_SGSYNC_BACKOFFS: tuple[float, ...] = (0.5, 1.5)


@dataclass(frozen=True)
class HttpHtmlResponse:
    """Minimal HTTP response envelope for dependency-injected testing."""

    status_code: int
    final_url: str
    text: str


HtmlFetcher = Callable[[str, dict[str, str]], Awaitable[HttpHtmlResponse]]


def _encode_segment(
    origins: tuple[str, ...],
    destinations: tuple[str, ...],
    dep_date: str,
    max_stops: int | None = None,
    earliest_dep_hour: int | None = None,
    latest_dep_hour: int | None = None,
) -> bytes:
    """Encode a Google Flights tfs segment including server-side departure hour fields 8 & 9."""
    body = _length_delim(2, dep_date.encode("ascii"))
    if max_stops is not None:
        body += _varint_field(5, max_stops)
    if earliest_dep_hour is not None:
        body += _varint_field(8, earliest_dep_hour)
    if latest_dep_hour is not None:
        body += _varint_field(9, latest_dep_hour)
    for code in origins:
        body += _length_delim(13, _varint_field(1, 1) + _length_delim(2, code.encode("ascii")))
    for code in destinations:
        body += _length_delim(14, _varint_field(1, 1) + _length_delim(2, code.encode("ascii")))
    return _length_delim(3, body)


def build_search_tfs(task: SearchTask) -> str:
    """Build the URL-safe base64 tfs query parameter for a SearchTask."""
    seat = _CABIN_MAP.get(task.cabin, 1)
    passengers = (1,) * task.adults

    seg_out = _encode_segment(
        origins=task.origins,
        destinations=task.destinations,
        dep_date=task.departure_date.isoformat(),
        max_stops=task.max_stops,
        earliest_dep_hour=task.earliest_dep_hour,
        latest_dep_hour=task.latest_dep_hour,
    )
    if task.direction == "round_trip":
        if task.return_date is None:
            raise ValueError(f"round_trip task {task.task_id} is missing return_date")
        seg_ret = _encode_segment(
            origins=task.destinations,
            destinations=task.origins,
            dep_date=task.return_date.isoformat(),
            max_stops=task.max_stops,
        )
        return encode_tfs_payload(
            seg_out + seg_ret, is_one_way=False, passengers=passengers, seat=seat
        )
    return encode_tfs_payload(seg_out, is_one_way=True, passengers=passengers, seat=seat)


def _to_leg_specs(legs: tuple[FlightLeg, ...]) -> list[LegSpec]:
    return [
        LegSpec(
            origin=leg.origin,
            dep_date=leg.departure_local.date().isoformat(),
            dest=leg.destination,
            airline=leg.carrier,
            flight_number=leg.flight_number,
        )
        for leg in legs
    ]


def build_booking_url(
    legs: tuple[FlightLeg, ...],
    *,
    return_legs: tuple[FlightLeg, ...] = (),
    is_one_way: bool = True,
    adults: int = 1,
    cabin: str = "economy",
    currency: str = "USD",
    gl: str = "IL",
) -> str:
    """Build a deterministic, non-expiring Google Flights /booking?tfs=... deep link."""
    if not legs:
        return ""
    seat = _CABIN_MAP.get(cabin, 1)
    passengers = (1,) * adults
    if is_one_way:
        segments = [_to_leg_specs(legs)]
    else:
        if not return_legs:
            raise ValueError("return_legs is required when is_one_way=False")
        segments = [_to_leg_specs(legs), _to_leg_specs(return_legs)]
    tfs = build_tfs_token(segments, is_one_way=is_one_way, passengers=passengers, seat=seat)
    return f"https://www.google.com/travel/flights/booking?tfs={tfs}&hl=en&gl={gl}&curr={currency}"


def _safe_get(obj: object, *indices: int) -> object:
    cur: object = obj
    for idx in indices:
        if isinstance(cur, list) and 0 <= idx < len(cur):
            cur = cur[idx]
        else:
            return None
    return cur


def _extract_ds1(html: str) -> list[object] | None:
    """Extract the AF_initDataCallback ds:1 JSON array via raw_decode (safe for any payload)."""
    match = _DS1_MARKER_RE.search(html)
    if not match:
        return None
    try:
        parsed, _ = _JSON_DECODER.raw_decode(html, match.end())
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, list) else None


def _is_ds1_error_payload(ds1: list[object]) -> bool:
    """Detect Google throttling ErrorResponse (gRPC codes 8/13/14) inside HTTP 200 ds:1."""
    if not ds1 or ds1[0] not in (8, 13, 14):
        return False
    blob = _safe_get(ds1, 2, 0, 0)
    return isinstance(blob, str) and "ErrorResponse" in blob


def _parse_local_dt(date_parts: object, time_parts: object) -> datetime | None:
    if not isinstance(date_parts, list) or len(date_parts) < 3:
        return None
    if not isinstance(time_parts, list) or not time_parts:
        return None
    if not any(part is not None for part in time_parts):
        return None
    try:
        year, month, day = int(date_parts[0]), int(date_parts[1]), int(date_parts[2])
        # Google encodes 00:xx midnight hours as [None, mm] in ds:1 leg arrays.
        hour = int(time_parts[0]) if time_parts[0] is not None else 0
        minute = int(time_parts[1]) if len(time_parts) > 1 and time_parts[1] is not None else 0
        return datetime(year, month, day, hour, minute)
    except (TypeError, ValueError):
        return None


def _parse_leg(raw_leg: object) -> FlightLeg | None:
    if not isinstance(raw_leg, list):
        return None
    origin = str(_safe_get(raw_leg, 3) or "").strip().upper()
    dest = str(_safe_get(raw_leg, 6) or "").strip().upper()
    dep_dt = _parse_local_dt(_safe_get(raw_leg, 20), _safe_get(raw_leg, 8))
    arr_dt = _parse_local_dt(_safe_get(raw_leg, 21), _safe_get(raw_leg, 10))
    carrier = str(_safe_get(raw_leg, 22, 0) or "").strip().upper()
    flight_no = str(_safe_get(raw_leg, 22, 1) or "").strip()
    carrier_name = str(_safe_get(raw_leg, 22, 3) or carrier).strip()
    duration_raw = _safe_get(raw_leg, 11)
    aircraft = str(_safe_get(raw_leg, 17) or "").strip()

    if not (origin and dest and dep_dt and arr_dt and carrier and flight_no):
        return None
    duration = int(duration_raw) if isinstance(duration_raw, (int, float)) else 0
    return FlightLeg(
        carrier=carrier,
        carrier_name=carrier_name,
        flight_number=flight_no,
        origin=origin,
        destination=dest,
        departure_local=dep_dt,
        arrival_local=arr_dt,
        duration_minutes=duration,
        aircraft=aircraft,
    )


def _extract_typical_range(ds1: list[object]) -> tuple[float | None, float | None]:
    rng = _safe_get(ds1, 5, 1)
    if isinstance(rng, list) and len(rng) >= 2:
        lo, hi = rng[0], rng[1]
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
            return float(lo), float(hi)
    return None, None


def parse_google_ssr_html(
    html: str, task: SearchTask, gl: str = "IL"
) -> tuple[list[Quote], bool, bool]:
    """Parse Google Flights SSR HTML. Returns (quotes, has_ds1, is_throttled)."""
    ds1 = _extract_ds1(html)
    if ds1 is None:
        return [], False, False
    if _is_ds1_error_payload(ds1):
        return [], True, True

    typical_min, typical_max = _extract_typical_range(ds1)
    rows: list[object] = []
    for bucket in (2, 3):
        items = _safe_get(ds1, bucket, 0)
        if isinstance(items, list):
            rows.extend(items)

    quotes: list[Quote] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        # Real Google ds:1 layout: row[0] = [airline_code, [airline_names], legs, ...]
        raw_legs = _safe_get(row, 0, 2)
        if not isinstance(raw_legs, list) or not raw_legs:
            continue
        legs = tuple(leg for raw in raw_legs if (leg := _parse_leg(raw)) is not None)
        if len(legs) != len(raw_legs):
            continue
        if (len(legs) - 1) > task.max_stops:
            continue

        price_raw = _safe_get(row, 1, 0, 1)
        if not isinstance(price_raw, (int, float)) or price_raw <= 0:
            continue

        # Require verified price_token currency so raw ILS integers never masquerade as USD.
        price_token = _safe_get(row, 1, 1)
        token_curr = (
            extract_currency_from_price_token(price_token)
            if isinstance(price_token, str)
            else None
        )
        if token_curr is None or token_curr.upper() != task.currency.upper():
            logger.warning(
                "Skipping quote on %s: price_token currency %r != requested %s",
                task.task_id,
                token_curr,
                task.currency,
            )
            continue

        booking_url = (
            build_booking_url(
                legs,
                is_one_way=True,
                adults=task.adults,
                cabin=task.cabin,
                currency=task.currency,
                gl=gl,
            )
            if task.direction != "round_trip"
            else ""
        )
        quotes.append(
            Quote(
                direction=task.direction,
                price=float(price_raw),
                currency=task.currency.upper(),
                legs=legs,
                source="google_ssr",
                typical_min=typical_min,
                typical_max=typical_max,
                booking_url=booking_url,
            )
        )
    return quotes, True, False


def _is_sgsync_redirect(resp: HttpHtmlResponse) -> bool:
    """Detect Google's transient /sgsync cookie-verification redirect on the final URL path."""
    try:
        return "/sgsync" in urlsplit(resp.final_url).path.lower()
    except ValueError:
        return False


def _is_blocked_response(resp: HttpHtmlResponse) -> str | None:
    """Detect HTTP 429/503, consent walls, persistent /sgsync, or CAPTCHA pages."""
    if resp.status_code in (429, 503):
        return f"HTTP {resp.status_code}"
    url_low = resp.final_url.lower()
    if "consent.google." in url_low or _is_sgsync_redirect(resp) or "/sorry/" in url_low:
        return f"redirected to {resp.final_url[:80]}"
    if len(resp.text) < 200_000 and (
        "g-recaptcha" in resp.text or "unusual traffic from your computer" in resp.text.lower()
    ):
        return "anti-bot challenge page"
    return None


@dataclass
class _TrackedSession:
    """Ref-counted session wrapper so retiring a blocked session never kills sibling workers."""

    session: Any
    in_flight: int = 0
    retired: bool = False


class GoogleSsrFetcher:
    """Phase 2 QuoteFetcher hitting public Google Flights SSR with Chrome TLS impersonation."""

    name = "google_ssr"

    def __init__(
        self,
        *,
        gl: str = "IL",
        timeout: float = 25.0,
        fetch_html: HtmlFetcher | None = None,
        session_factory: Callable[[], Any] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._gl = gl
        self._timeout = timeout
        self._fetch_html = fetch_html
        self._session_factory = session_factory or (
            lambda: AsyncSession(impersonate="chrome", timeout=self._timeout, discard_cookies=True)
        )
        self._sleep = sleep
        self._current: _TrackedSession | None = None
        self._retired: list[_TrackedSession] = []

    def _acquire_session(self) -> _TrackedSession:
        if self._current is None:
            self._current = _TrackedSession(session=self._session_factory())
        self._current.in_flight += 1
        return self._current

    async def _release_session(self, tracked: _TrackedSession) -> None:
        tracked.in_flight -= 1
        if tracked.retired and tracked.in_flight <= 0:
            if tracked in self._retired:
                self._retired.remove(tracked)
            await tracked.session.close()

    async def reset_session(self) -> None:
        """Retire the current session safely without aborting sibling workers' in-flight GETs."""
        tracked = self._current
        self._current = None
        if tracked is None:
            return
        tracked.retired = True
        if tracked.in_flight <= 0:
            await tracked.session.close()
        else:
            self._retired.append(tracked)

    async def aclose(self) -> None:
        await self.reset_session()
        pending = list(self._retired)
        self._retired.clear()
        for tracked in pending:
            await tracked.session.close()

    async def fetch(self, task: SearchTask) -> tuple[list[Quote], TaskAudit]:
        t0 = time.perf_counter()
        target = task.metro_code or ",".join(task.destinations)
        tfs = build_search_tfs(task)
        url = (
            f"https://www.google.com/travel/flights?"
            f"tfs={tfs}&hl=en&gl={self._gl}&curr={task.currency}"
        )
        headers = {
            "Cookie": f"SOCS={SOCS_COOKIE}",
            "Accept-Language": "en-US,en;q=0.9",
        }

        resp: HttpHtmlResponse | None = None
        for attempt in range(len(_SGSYNC_BACKOFFS) + 1):
            try:
                if self._fetch_html is not None:
                    resp = await self._fetch_html(url, headers)
                else:
                    tracked = self._acquire_session()
                    try:
                        raw = await tracked.session.get(url, headers=headers, allow_redirects=True)
                        resp = HttpHtmlResponse(
                            status_code=raw.status_code,
                            final_url=str(raw.url),
                            text=raw.text,
                        )
                    finally:
                        await self._release_session(tracked)
            except Exception as exc:
                elapsed = round((time.perf_counter() - t0) * 1000, 1)
                return [], TaskAudit(
                    task_id=task.task_id,
                    direction=task.direction,
                    target=target,
                    departure_date=task.departure_date.isoformat(),
                    status="error",
                    elapsed_ms=elapsed,
                    detail=f"{type(exc).__name__}: {exc}",
                )

            if _is_sgsync_redirect(resp) and attempt < len(_SGSYNC_BACKOFFS):
                logger.info(
                    "Transient /sgsync on %s (attempt %d/%d); resetting session",
                    task.task_id,
                    attempt + 1,
                    len(_SGSYNC_BACKOFFS) + 1,
                )
                await self.reset_session()
                await self._sleep(_SGSYNC_BACKOFFS[attempt])
                continue
            break

        assert resp is not None

        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        block_reason = _is_blocked_response(resp)
        if block_reason is not None:
            await self.reset_session()
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=task.departure_date.isoformat(),
                status="blocked",
                elapsed_ms=elapsed,
                detail=block_reason,
            )

        if resp.status_code != 200:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=task.departure_date.isoformat(),
                status="error",
                elapsed_ms=elapsed,
                detail=f"HTTP {resp.status_code}",
            )

        quotes, has_ds1, is_throttled = parse_google_ssr_html(resp.text, task, gl=self._gl)
        if is_throttled:
            await self.reset_session()
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=task.departure_date.isoformat(),
                status="blocked",
                elapsed_ms=elapsed,
                detail="Google ds:1 ErrorResponse throttling",
            )
        if not has_ds1:
            return [], TaskAudit(
                task_id=task.task_id,
                direction=task.direction,
                target=target,
                departure_date=task.departure_date.isoformat(),
                status="error",
                elapsed_ms=elapsed,
                detail="missing ds:1 payload in SSR HTML",
            )

        remote_codes = (
            task.destinations if task.direction in ("outbound", "round_trip") else task.origins
        )
        airport_counts: dict[str, int] = {
            c.strip().upper(): 0 for c in remote_codes if c.strip()
        }
        for q in quotes:
            if not q.legs:
                continue
            remote = (
                q.legs[-1].destination
                if q.direction in ("outbound", "round_trip")
                else q.legs[0].origin
            )
            remote_code = remote.strip().upper()
            airport_counts[remote_code] = airport_counts.get(remote_code, 0) + 1

        status = "ok" if quotes else "empty"
        return quotes, TaskAudit(
            task_id=task.task_id,
            direction=task.direction,
            target=target,
            departure_date=task.departure_date.isoformat(),
            status=status,
            quotes_found=len(quotes),
            elapsed_ms=elapsed,
            airport_quotes=airport_counts,
        )
