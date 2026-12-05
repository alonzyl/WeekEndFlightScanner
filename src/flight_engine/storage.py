"""Option B (atomic JSON files in repo) vs Option A (stateless no-op) persistence."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

from flight_engine.config import ProfileConfig
from flight_engine.models import DailyRunReport, RunStore

logger = logging.getLogger(__name__)

# shortcut: flat JSON files committed to Git (Option B) for a single personal user;
# upgrade to SQLite/Postgres only if querying multi-year analytics across multiple users.


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    raise TypeError(f"Not JSON serializable: {type(obj).__name__}")


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, default=_json_default),
        encoding="utf-8",
    )
    os.replace(tmp, path)


class NullRunStore:
    """Option A pure stateless store (no files written or read)."""

    def load_dead_weekday_dates(
        self, origin: str, max_age_days: int
    ) -> dict[str, dict[int, date]]:
        del origin, max_age_days
        return {}

    def save_run(
        self, report: DailyRunReport, dead_weekday_dates: dict[str, dict[int, date]]
    ) -> None:
        del report, dead_weekday_dates


class JsonRunStore:
    """Option B lightweight JSON file store (routes_cache.json + history/YYYY-MM-DD.json)."""

    def __init__(self, data_dir: str | Path, *, today: date | None = None) -> None:
        self._dir = Path(data_dir)
        self._cache_path = self._dir / "routes_cache.json"
        self._history_dir = self._dir / "history"
        self._today = today

    def load_dead_weekday_dates(
        self, origin: str, max_age_days: int
    ) -> dict[str, dict[int, date]]:
        if not self._cache_path.exists():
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

    def save_run(
        self, report: DailyRunReport, dead_weekday_dates: dict[str, dict[int, date]]
    ) -> None:
        serialized = {
            airport: {str(wd): cached_on.isoformat() for wd, cached_on in sorted(wd_map.items())}
            for airport, wd_map in sorted(dead_weekday_dates.items())
            if wd_map
        }
        cache_payload = {
            "updated_date": report.run_date.isoformat(),
            "origin": report.origin,
            "discovered_airports": list(report.discovered_airports),
            "dead_weekday_dates": serialized,
        }
        _atomic_write_json(self._cache_path, cache_payload)

        history_path = self._history_dir / f"{report.run_date.isoformat()}.json"
        _atomic_write_json(history_path, asdict(report))


def build_run_store(profile: ProfileConfig) -> RunStore:
    """Select Option B (JsonRunStore) or Option A (NullRunStore) purely from config."""
    if profile.save_history:
        return JsonRunStore(profile.data_dir)
    return NullRunStore()
