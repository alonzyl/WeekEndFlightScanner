"""In-memory async smart queue with pacing, jitter, shared circuit breaker, and retries."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace

from flight_engine.config import RateLimitConfig
from flight_engine.models import Quote, QuoteFetcher, SearchTask, TaskAudit

logger = logging.getLogger(__name__)

# shortcut: in-memory asyncio.Queue for a single daily batch process (~1k-2k requests/day);
# upgrade to a persistent broker (SQLite/Redis) only if multiple workers/processes share a queue.


class RateGate:
    """Shared async pacing gate with jitter and global cooldown circuit breaker."""

    def __init__(
        self,
        min_interval_seconds: float,
        jitter_seconds: float = 0.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rand: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._min_interval = min_interval_seconds
        self._jitter = jitter_seconds
        self._clock = clock
        self._sleep = sleep
        self._rand = rand
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0
        self._cooldown_until = 0.0

    async def acquire(self) -> None:
        """Wait until both the pacing interval and any active global cooldown have elapsed."""
        while True:
            async with self._lock:
                now = self._clock()
                target = max(self._next_allowed, self._cooldown_until)
                if now >= target:
                    gap = self._min_interval + (
                        self._rand(0.0, self._jitter) if self._jitter > 0 else 0.0
                    )
                    self._next_allowed = now + gap
                    return
                wait = target - now
            await self._sleep(wait)

    async def trigger_cooldown(self, seconds: float) -> None:
        """Pause all workers for at least `seconds` after a 429 or anti-bot block."""
        async with self._lock:
            until = self._clock() + seconds
            if until > self._cooldown_until:
                self._cooldown_until = until
                logger.warning("RateGate cooldown triggered for %.1fs", seconds)


async def run_search_queue(
    tasks: list[SearchTask],
    fetcher: QuoteFetcher,
    rate_limit: RateLimitConfig,
    *,
    split_on_truncated: Callable[[SearchTask], list[SearchTask]] | None = None,
    stats: dict[str, int] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[list[Quote], list[TaskAudit]]:
    """Execute every SearchTask through the paced queue and return all quotes + 1:1 audits."""
    if not tasks:
        return [], []

    gate = RateGate(
        min_interval_seconds=rate_limit.min_interval_seconds,
        jitter_seconds=rate_limit.jitter_seconds,
        clock=clock,
        sleep=sleep,
    )
    queue: asyncio.Queue[tuple[int, SearchTask, int]] = asyncio.Queue()

    # Queue lifetime is one provider and one scan. Reserve keys before any await,
    # including dynamically split batches. Retries reuse their reservation.
    counts = {} if stats is None else stats
    for metric in ("unique_searches", "cache_hits", "retries", "attempts"):
        counts.setdefault(metric, 0)
    seen: dict[SearchTask, int] = {}
    aliases: dict[int, tuple[int, str]] = {}
    split_children: dict[int, list[int]] = {}
    next_idx = 0

    def enqueue(task: SearchTask) -> int:
        nonlocal next_idx
        idx = next_idx
        next_idx += 1
        key = replace(
            task,
            task_id="",
            metro_code="",
            origins=tuple(sorted(task.origins)),
            destinations=tuple(sorted(task.destinations)),
        )
        if key in seen:
            aliases[idx] = seen[key], task.task_id
            counts["cache_hits"] += 1
            return idx
        seen[key] = idx
        counts["unique_searches"] += 1
        queue.put_nowait((idx, task, 0))
        return idx

    for task in tasks:
        enqueue(task)
    quotes_by_idx: dict[int, list[Quote]] = {}
    audits_by_idx: dict[int, TaskAudit] = {}

    async def _worker() -> None:
        while True:
            idx, task, attempt = await queue.get()
            try:
                try:
                    await gate.acquire()
                    counts["attempts"] += 1
                    task_quotes, audit = await fetcher.fetch(task)
                except Exception as exc:
                    audit = TaskAudit(
                        task_id=task.task_id,
                        direction=task.direction,
                        target=task.metro_code or ",".join(task.destinations),
                        departure_date=task.departure_date.isoformat(),
                        status="error",
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                    task_quotes = []

                # Always pause sibling workers on a block, even if this task exhausted retries.
                if audit.status == "blocked":
                    logger.warning("Task %s blocked (%s)", task.task_id, audit.detail)
                    await gate.trigger_cooldown(rate_limit.cooldown_seconds)

                if audit.status == "truncated" and split_on_truncated is not None:
                    subtasks = split_on_truncated(task)
                    if subtasks:
                        logger.info(
                            "Splitting truncated task %s into %d subtasks (%s)",
                            task.task_id,
                            len(subtasks),
                            audit.detail,
                        )
                        split_children[idx] = [enqueue(sub) for sub in subtasks]
                        continue

                if audit.status in ("blocked", "error") and attempt < rate_limit.max_retries:
                    if audit.status == "error":
                        await sleep(min(5.0, (attempt + 1) * 1.5))
                    counts["retries"] += 1
                    queue.put_nowait((idx, task, attempt + 1))
                else:
                    quotes_by_idx[idx] = task_quotes
                    audits_by_idx[idx] = audit
            except Exception as exc:
                # Guarantee 1:1 audit parity if pacing/sleep itself raises unexpectedly.
                quotes_by_idx.setdefault(idx, [])
                audits_by_idx.setdefault(
                    idx,
                    TaskAudit(
                        task_id=task.task_id,
                        direction=task.direction,
                        target=task.metro_code or ",".join(task.destinations),
                        departure_date=task.departure_date.isoformat(),
                        status="error",
                        detail=f"worker error: {type(exc).__name__}: {exc}",
                    ),
                )
            finally:
                queue.task_done()

    worker_count = min(rate_limit.concurrency, len(tasks))
    workers = [asyncio.create_task(_worker()) for _ in range(worker_count)]
    try:
        await queue.join()
    finally:
        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

    def _collect_leaf_audits(source: int, visited: set[int]) -> list[TaskAudit]:
        if source in visited:
            return []
        visited.add(source)
        if source in audits_by_idx:
            return [audits_by_idx[source]]
        if source in aliases:
            return _collect_leaf_audits(aliases[source][0], visited)
        leaves: list[TaskAudit] = []
        for child in split_children.get(source, ()):
            leaves.extend(_collect_leaf_audits(child, visited))
        return leaves

    def _alias_audit(source: int, task_id: str) -> TaskAudit | None:
        if source in audits_by_idx:
            return replace(audits_by_idx[source], task_id=task_id)
        leaves = _collect_leaf_audits(source, set())
        if not leaves:
            return None
        statuses = {a.status for a in leaves}
        if "truncated" in statuses:
            status = "truncated"
        elif "blocked" in statuses:
            status = "blocked"
        elif "error" in statuses:
            status = "error"
        elif "ok" in statuses:
            status = "ok"
        else:
            status = "empty"
        merged_ap: dict[str, int] = {}
        for leaf in leaves:
            for ap, n in leaf.airport_quotes.items():
                merged_ap[ap] = merged_ap.get(ap, 0) + n
        first = leaves[0]
        return TaskAudit(
            task_id=task_id,
            direction=first.direction,
            target=first.target,
            departure_date=first.departure_date,
            status=status,
            quotes_found=sum(a.quotes_found for a in leaves),
            elapsed_ms=round(sum(a.elapsed_ms for a in leaves), 1),
            airport_quotes=merged_ap,
        )

    all_quotes: list[Quote] = []
    all_audits: list[TaskAudit] = []
    for idx in range(next_idx):
        if idx in aliases:
            source, task_id = aliases[idx]
            resolved = _alias_audit(source, task_id)
            if resolved is not None:
                all_audits.append(resolved)
        if idx in audits_by_idx:
            all_quotes.extend(quotes_by_idx.get(idx, ()))
            all_audits.append(audits_by_idx[idx])
    return all_quotes, all_audits
