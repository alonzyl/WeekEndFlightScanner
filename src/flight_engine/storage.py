"""Option B (atomic JSON files in repo) vs Option A (stateless no-op) persistence."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

from flight_engine.config import ProfileConfig
from flight_engine.models import DailyRunReport, FullOffer, RunStore

logger = logging.getLogger(__name__)

_HISTORY_FILE_RE = re.compile(r"^(?:full-|minima-)?(\d{4}-\d{2}-\d{2})\.json$")


class HistoryIntegrityError(RuntimeError):
    """Raised if a run attempts to overwrite or delete earlier-day history data."""


# shortcut: flat JSON files committed to Git (Option B) for a single personal user;
# upgrade to SQLite/Postgres only if querying multi-year analytics across multiple users.


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    raise TypeError(f"Not JSON serializable: {type(obj).__name__}")


def _atomic_write_json(path: Path, payload: object, *, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    if compact:
        serialized = json.dumps(
            payload, separators=(",", ":"), ensure_ascii=False, default=_json_default
        )
    else:
        serialized = json.dumps(payload, indent=2, ensure_ascii=False, default=_json_default)
    tmp.write_text(serialized, encoding="utf-8")
    os.replace(tmp, path)


def _parse_history_file_date(path: Path) -> date | None:
    m = _HISTORY_FILE_RE.match(path.name)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _snapshot_earlier_history(history_dir: Path, run_date: date) -> dict[Path, str]:
    """Snapshot SHA-256 digests of all history files from dates strictly before run_date."""
    if not history_dir.exists():
        return {}
    snapshot: dict[Path, str] = {}
    for entry in history_dir.iterdir():
        if not entry.is_file():
            continue
        file_date = _parse_history_file_date(entry)
        if file_date is not None and file_date < run_date:
            snapshot[entry] = _sha256_file(entry)
    return snapshot


def _latest_history_date(history_dir: Path) -> date | None:
    if not history_dir.exists():
        return None
    latest: date | None = None
    for entry in history_dir.iterdir():
        if not entry.is_file():
            continue
        file_date = _parse_history_file_date(entry)
        if file_date is not None and (latest is None or file_date > latest):
            latest = file_date
    return latest


def _verify_earlier_history_intact(snapshot: dict[Path, str]) -> None:
    """Assert that no earlier-day history file was deleted or modified."""
    for path, expected_digest in snapshot.items():
        if not path.exists():
            raise HistoryIntegrityError(f"Earlier-day history file was deleted: {path}")
        if _sha256_file(path) != expected_digest:
            raise HistoryIntegrityError(f"Earlier-day history file was modified: {path}")


class NullRunStore:
    """Option A pure stateless store (no files written or read)."""

    def load_dead_weekday_dates(self, origin: str, max_age_days: int) -> dict[str, dict[int, date]]:
        del origin, max_age_days
        return {}

    def load_discovered_airport_dates(self, origin: str, max_age_days: int) -> dict[str, date]:
        del origin, max_age_days
        return {}

    def save_run(
        self,
        report: DailyRunReport,
        dead_weekday_dates: dict[str, dict[int, date]],
        *,
        full_offers: Sequence[FullOffer] | None = None,
        comparison_scope: list | None = None,
        daily_minima: dict[str, float] | None = None,
        discovered_airport_dates: dict[str, date] | None = None,
    ) -> None:
        del (
            report,
            dead_weekday_dates,
            full_offers,
            comparison_scope,
            daily_minima,
            discovered_airport_dates,
        )


class JsonRunStore:
    """Option B lightweight JSON file store (routes_cache.json + history/YYYY-MM-DD.json)."""

    def __init__(self, data_dir: str | Path, *, today: date | None = None) -> None:
        self._dir = Path(data_dir)
        self._cache_path = self._dir / "routes_cache.json"
        self._history_dir = self._dir / "history"
        self._today = today

    def load_dead_weekday_dates(self, origin: str, max_age_days: int) -> dict[str, dict[int, date]]:
        if max_age_days <= 0 or not self._cache_path.exists():
            return {}
        now_day = self._today or date.today()
        try:
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {}
            if str(raw.get("origin", "")).strip().upper() != origin.strip().upper():
                return {}
            raw_dead = raw.get("dead_weekday_dates") or {}
            if not isinstance(raw_dead, dict):
                return {}

            loaded: dict[str, dict[int, date]] = {}
            for airport, wd_map in raw_dead.items():
                if not isinstance(wd_map, dict):
                    continue
                valid_wds: dict[int, date] = {}
                for wd_str, iso_day in wd_map.items():
                    wd = int(wd_str)
                    cached_on = date.fromisoformat(str(iso_day))
                    if 0 <= wd <= 6 and (now_day - cached_on).days <= max_age_days:
                        valid_wds[wd] = cached_on
                if valid_wds:
                    loaded[str(airport).strip().upper()] = valid_wds
            return loaded
        except Exception as exc:
            logger.warning("Ignoring unreadable routes_cache.json: %s", exc)
            return {}

    def load_discovered_airport_dates(self, origin: str, max_age_days: int) -> dict[str, date]:
        if max_age_days <= 0 or not self._cache_path.exists():
            return {}
        now_day = self._today or date.today()
        try:
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {}
            if str(raw.get("origin", "")).strip().upper() != origin.strip().upper():
                return {}

            loaded: dict[str, date] = {}
            raw_dates = raw.get("discovered_airport_dates")
            if isinstance(raw_dates, dict):
                for code, iso_day in raw_dates.items():
                    cleaned = str(code).strip().upper()
                    if len(cleaned) != 3 or not cleaned.isalpha():
                        continue
                    seen_on = date.fromisoformat(str(iso_day))
                    if (now_day - seen_on).days <= max_age_days:
                        loaded[cleaned] = seen_on
                return loaded

            # Backwards compatibility with caches written before discovered_airport_dates existed.
            updated_raw = raw.get("updated_date")
            raw_airports = raw.get("discovered_airports") or []
            if updated_raw and isinstance(raw_airports, list):
                seen_on = date.fromisoformat(str(updated_raw))
                if (now_day - seen_on).days <= max_age_days:
                    for code in raw_airports:
                        cleaned = str(code).strip().upper()
                        if len(cleaned) == 3 and cleaned.isalpha():
                            loaded[cleaned] = seen_on
            return loaded
        except Exception as exc:
            logger.warning("Ignoring unreadable routes_cache.json: %s", exc)
            return {}

    def save_run(
        self,
        report: DailyRunReport,
        dead_weekday_dates: dict[str, dict[int, date]],
        *,
        full_offers: Sequence[FullOffer] | None = None,
        comparison_scope: list | None = None,
        daily_minima: dict[str, float] | None = None,
        discovered_airport_dates: dict[str, date] | None = None,
    ) -> None:
        now_day = self._today or date.today()
        history_path = self._history_dir / f"{report.run_date.isoformat()}.json"
        full_path = self._history_dir / f"full-{report.run_date.isoformat()}.json"
        minima_path = self._history_dir / f"minima-{report.run_date.isoformat()}.json"

        latest_existing = _latest_history_date(self._history_dir)
        is_earlier_day = report.run_date < now_day or (
            latest_existing is not None and report.run_date < latest_existing
        )
        if is_earlier_day:
            targets = (
                [history_path]
                + ([full_path] if full_offers is not None else [])
                + ([minima_path] if daily_minima is not None else [])
            )
            for target in targets:
                if target.exists():
                    raise HistoryIntegrityError(
                        f"Refusing to overwrite existing earlier-day history file: {target}"
                    )

        earlier_snapshot = _snapshot_earlier_history(self._history_dir, report.run_date)

        serialized = {
            airport: {str(wd): cached_on.isoformat() for wd, cached_on in sorted(wd_map.items())}
            for airport, wd_map in sorted(dead_weekday_dates.items())
            if wd_map
        }
        cache_payload: dict[str, object] = {
            "updated_date": report.run_date.isoformat(),
            "origin": report.origin,
            "discovered_airports": list(report.discovered_airports),
            "dead_weekday_dates": serialized,
        }
        if discovered_airport_dates is not None:
            cache_payload["discovered_airport_dates"] = {
                code: seen_on.isoformat()
                for code, seen_on in sorted(discovered_airport_dates.items())
            }
        _atomic_write_json(self._cache_path, cache_payload)
        _atomic_write_json(history_path, asdict(report))

        if full_offers is not None:
            full_payload = {
                "run_date": report.run_date.isoformat(),
                "profile_name": report.profile_name,
                "origin": report.origin,
                "currency": report.currency,
                "comparison_scope": comparison_scope,
                "offer_count": len(full_offers),
                "offers": [asdict(offer) for offer in full_offers],
            }
            _atomic_write_json(full_path, full_payload)

        if daily_minima is not None:
            minima_payload = {
                "run_date": report.run_date.isoformat(),
                "comparison_scope": comparison_scope,
                "daily_minima": daily_minima,
            }
            _atomic_write_json(minima_path, minima_payload, compact=True)

        _verify_earlier_history_intact(earlier_snapshot)


def build_run_store(profile: ProfileConfig) -> RunStore:
    """Select Option B (JsonRunStore) or Option A (NullRunStore) purely from config."""
    if profile.save_history:
        return JsonRunStore(profile.data_dir)
    return NullRunStore()
