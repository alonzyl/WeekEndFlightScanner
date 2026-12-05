"""Report rendering and delivery adapters (Markdown file/console + Telegram Bot API)."""

from __future__ import annotations

import html
import logging
import os
from collections import Counter
from pathlib import Path

import httpx

from flight_engine.models import DailyRunReport

logger = logging.getLogger(__name__)

_TELEGRAM_MAX_CHARS = 4000


def render_markdown_report(report: DailyRunReport) -> str:
    """Render both the Flight Deals Report and Search Coverage Report in Markdown."""
    counts = Counter(a.status for a in report.audits)
    lines: list[str] = [
        f"# Flight Discovery Report — {report.run_date.isoformat()}",
        f"**Profile:** `{report.profile_name}` | **Origin:** `{report.origin}` "
        f"| **Currency:** `{report.currency}`",
        "",
        f"## Top Deals ({len(report.deals)})",
        "",
    ]

    if not report.deals:
        lines.append("_No verified deals matched all budget and schedule constraints today._")
    else:
        for i, d in enumerate(report.deals, start=1):
            airports = "/".join(d.destination_airports)
            tags: list[str] = []
            if d.is_mixed_airlines:
                tags.append("mixed airlines")
            if d.is_different_airports:
                tags.append("multi-airport")
            if d.tolerance_minutes_used > 0:
                tags.append(f"+{d.tolerance_minutes_used}m tol")
            tag_str = f" _({', '.join(tags)})_" if tags else ""
            sav_str = (
                f" (~{d.typical_savings_pct:.0f}% below typical)"
                if d.typical_savings_pct is not None and d.typical_savings_pct > 0
                else ""
            )
            lines.append(
                f"{i}. **{d.destination_city} ({airports}) — "
                f"{d.currency} {d.total_price:.0f}**{sav_str} | "
                f"**{d.usable_hours:.1f}h** usable | `{d.pattern_name}`{tag_str}"
            )
            lines.append(
                f"   - Out: `{d.outbound.carrier} {d.outbound.flight_number}` "
                f"{d.outbound.origin}->{d.outbound.destination} "
                f"{d.outbound.departure_local:%a %d %b %H:%M} -> {d.outbound.arrival_local:%H:%M}"
            )
            lines.append(
                f"   - Ret: `{d.inbound.carrier} {d.inbound.flight_number}` "
                f"{d.inbound.origin}->{d.inbound.destination} "
                f"{d.inbound.departure_local:%a %d %b %H:%M} -> {d.inbound.arrival_local:%H:%M}"
            )
            lines.append(f"   - {d.baggage_note}")
            for label, url in d.booking_links:
                lines.append(f"   - [Book {label}]({url})")

    lines.extend(
        [
            "",
            "## Search Coverage Report",
            "",
            f"- **Discovered airports:** {len(report.discovered_airports)}",
            "- **Source counts:** "
            + ", ".join(f"`{k}`={v}" for k, v in sorted(report.source_counts.items())),
            f"- **Planned tasks:** {len(report.audits)} "
            f"(ok={counts['ok']}, empty={counts['empty']}, "
            f"truncated={counts['truncated']}, "
            f"blocked={counts['blocked']}, error={counts['error']})",
        ]
    )
    if report.iaa_physical_only_airports:
        lines.append(
            "- **IAA physical-only airports (charter/unlisted):** "
            + ", ".join(report.iaa_physical_only_airports)
        )

    failures = [a for a in report.audits if a.status in ("truncated", "blocked", "error")]
    if failures:
        lines.extend(["", f"### Unverified / Failed Searches ({len(failures)})", ""])
        for a in failures[:50]:
            lines.append(f"- `{a.task_id}` [{a.status}]: {a.detail}")
        if len(failures) > 50:
            lines.append(f"- _...and {len(failures) - 50} more failed/blocked tasks._")

    return "\n".join(lines) + "\n"


def _split_oversized_block(block: str, max_chars: int) -> list[str]:
    """Break a single oversized block on newlines so no Telegram chunk exceeds max_chars."""
    if len(block) <= max_chars:
        return [block]
    parts: list[str] = []
    cur = ""
    for line in block.splitlines():
        if len(line) > max_chars:
            # Strip/escape if a single line still exceeds max_chars so we never split mid-tag.
            trimmed = line[: max_chars - 1]
            line = trimmed + "…" if "<" not in line else html.escape(trimmed)[: max_chars - 1] + "…"
        candidate = f"{cur}\n{line}" if cur else line
        if len(candidate) > max_chars and cur:
            parts.append(cur)
            cur = line
        else:
            cur = candidate
    if cur:
        parts.append(cur)
    return parts


def render_telegram_messages(
    report: DailyRunReport, max_chars: int = _TELEGRAM_MAX_CHARS
) -> list[str]:
    """Render Telegram HTML messages chunked safely below Telegram's 4,096-char limit."""
    counts = Counter(a.status for a in report.audits)
    header = (
        f"<b>Flight Deals — {html.escape(report.run_date.isoformat())}</b>\n"
        f"{html.escape(report.origin)} | {len(report.deals)} deals | "
        f"{len(report.discovered_airports)} airports"
    )
    blocks: list[str] = [header]
    if not report.deals:
        blocks.append("<i>No verified deals matched budget and schedule constraints today.</i>")
    else:
        for i, d in enumerate(report.deals, start=1):
            city = html.escape(d.destination_city)
            airports = html.escape("/".join(d.destination_airports))
            out_s = (
                f"{html.escape(d.outbound.carrier)}{html.escape(d.outbound.flight_number)} "
                f"{d.outbound.departure_local:%a %d %b %H:%M}→{d.outbound.arrival_local:%H:%M}"
            )
            ret_s = (
                f"{html.escape(d.inbound.carrier)}{html.escape(d.inbound.flight_number)} "
                f"{d.inbound.departure_local:%a %d %b %H:%M}→{d.inbound.arrival_local:%H:%M}"
            )
            links = " | ".join(
                f'<a href="{html.escape(u, quote=True)}">{html.escape(label)}</a>'
                for label, u in d.booking_links
            )
            footer = f"  {html.escape(d.baggage_note)}" + (f" | {links}" if links else "")
            blocks.append(
                f"<b>{i}. {city} ({airports}) — {html.escape(d.currency)} {d.total_price:.0f}</b> "
                f"({d.usable_hours:.1f}h)\n"
                f"  Out: {out_s}\n"
                f"  Ret: {ret_s}\n"
                f"{footer}"
            )

    coverage = (
        f"<b>Coverage:</b> tasks={len(report.audits)} "
        f"(ok={counts['ok']}, empty={counts['empty']}, "
        f"truncated={counts['truncated']}, "
        f"blocked={counts['blocked']}, error={counts['error']})"
    )
    if report.iaa_physical_only_airports:
        coverage += "\n<i>IAA-only charters:</i> " + html.escape(
            ", ".join(report.iaa_physical_only_airports[:15])
        )
    blocks.append(coverage)

    messages: list[str] = []
    current = ""
    for raw_block in blocks:
        for block in _split_oversized_block(raw_block, max_chars):
            candidate = f"{current}\n\n{block}" if current else block
            if len(candidate) > max_chars and current:
                messages.append(current)
                current = block
            else:
                current = candidate
    if current:
        messages.append(current)
    return messages


class FileAndConsoleNotifier:
    """Writes the full Markdown report atomically to disk and logs a summary."""

    def __init__(self, report_dir: str | Path) -> None:
        self._dir = Path(report_dir)

    async def send(self, report: DailyRunReport) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        out_path = self._dir / f"{report.run_date.isoformat()}.md"
        tmp = out_path.with_suffix(".md.tmp")
        md = render_markdown_report(report)
        tmp.write_text(md, encoding="utf-8")
        os.replace(tmp, out_path)
        logger.info("Wrote Markdown report to %s (%d deals)", out_path, len(report.deals))


class TelegramNotifier:
    """Sends chunked HTML digests via the Telegram Bot API."""

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._token = (
            bot_token if bot_token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
        )
        self._chat_id = (
            chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")
        )
        self._client = client
        self._timeout = timeout

    async def send(self, report: DailyRunReport) -> None:
        if not self._token or not self._chat_id:
            logger.warning("Skipping Telegram: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID unset")
            return

        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        chunks = render_telegram_messages(report)
        close_after = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout)
        try:
            for chunk in chunks:
                resp = await client.post(
                    url,
                    json={
                        "chat_id": self._chat_id,
                        "text": chunk,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                )
                resp.raise_for_status()
        finally:
            if close_after:
                await client.aclose()
        logger.info("Sent %d Telegram message(s)", len(chunks))
