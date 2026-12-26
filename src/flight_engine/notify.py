"""Report rendering and delivery adapters (Markdown/HTML files + Telegram Bot API)."""

from __future__ import annotations

import html
import json
import logging
import os
from collections import Counter
from pathlib import Path

import httpx

from flight_engine.models import DailyRunReport, TripDeal

logger = logging.getLogger(__name__)

_TELEGRAM_MAX_CHARS = 4000
_CURRENCY_SYMBOLS: dict[str, str] = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "ILS": "₪",
}


def _format_price(currency: str, amount: float) -> str:
    symbol = _CURRENCY_SYMBOLS.get(currency.upper())
    if symbol:
        return f"{symbol}{amount:.0f}"
    return f"{currency} {amount:.0f}"


def _short_link_label(label: str) -> str:
    lower = label.strip().lower()
    if lower in ("round-trip", "round_trip", "roundtrip", "both"):
        return "Book Trip"
    if lower == "outbound":
        return "Book Out"
    if lower == "return":
        return "Book Ret"
    return f"Book {label}"


def _insight_tags(d: TripDeal) -> list[str]:
    """Extract concise human-readable tags from deal insights (if present)."""
    info = d.insights
    if not info:
        return []
    tags: list[str] = []
    match = info.get("match")
    if match == "exceptional":
        reason = info.get("exceptional_reason")
        reason_labels = {
            "under_100": "under $100",
            "under_threshold": "cheap fare",
            "discount": "deep discount",
            "new_low": "new low",
        }
        suffix = reason_labels.get(str(reason), "")
        tags.append(f"exceptional ({suffix})" if suffix else "exceptional")
    elif match in ("exact", "flexible"):
        tags.append(str(match))

    tier = info.get("deal_tier")
    tier_labels = {
        "error_fare": "error fare",
        "flash_sale": "flash sale",
        "price_drop": "price drop",
    }
    if str(tier) in tier_labels:
        tags.append(tier_labels[str(tier)])
    if info.get("is_new_drop"):
        tags.append("NEW DROP")

    discount = info.get("discount_pct")
    med = info.get("median")
    if isinstance(discount, (int, float)) and discount > 0 and isinstance(med, (int, float)):
        tags.append(f"{discount:.0f}% below {_format_price(d.currency, med)} median")

    vac = info.get("vacation_days")
    if isinstance(vac, int) and vac > 0:
        tags.append(f"{vac} vac day{'s' if vac != 1 else ''}")
    if info.get("leave_work_early"):
        tags.append("leave work early")
    if info.get("late_for_work"):
        tags.append("late for work")
    return tags


def _insight_deviations(d: TripDeal) -> list[str]:
    raw = d.insights.get("deviations") if d.insights else None
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    return []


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
            tags: list[str] = _insight_tags(d)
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
            deviations = _insight_deviations(d)
            if deviations:
                lines.append(f"   - Deviations: {'; '.join(deviations)}")
            lines.append(f"   - {d.baggage_note}")
            for label, url in d.booking_links:
                lines.append(f"   - [Book {label}]({url})")

    if report.cheap_deals and report.cheap_deals != report.deals:
        lines.extend(
            ["", f"## All-Week Cheapest Deals & Price Drops ({len(report.cheap_deals)})", ""]
        )
        for i, d in enumerate(report.cheap_deals, start=1):
            airports = "/".join(d.destination_airports)
            tags = _insight_tags(d)
            tag_str = f" _({', '.join(tags)})_" if tags else ""
            lines.append(
                f"{i}. **{d.destination_city} ({airports}) — "
                f"{d.currency} {d.total_price:.0f}** | "
                f"{d.outbound.departure_local:%a %d %b} -> {d.inbound.departure_local:%a %d %b}"
                f"{tag_str}"
            )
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
    if report.coverage is not None:
        cov = report.coverage
        lines.append(
            f"- **Slot coverage (airport × date × direction × window):** "
            f"{cov.expected_slots} expected "
            f"(queried={cov.queried}, empty={cov.empty}, skipped={cov.skipped}, "
            f"failed={cov.failed}, truncated={cov.truncated})"
        )
        if cov.search_stats:
            ss = cov.search_stats
            lines.append(
                f"- **Queue stats:** unique={ss.get('unique_searches', 0)}, "
                f"cache_hits={ss.get('cache_hits', 0)}, "
                f"attempts={ss.get('attempts', 0)}, retries={ss.get('retries', 0)}"
            )
        if cov.skipped_airports:
            lines.append(
                "- **Completely skipped airports:** " + ", ".join(cov.skipped_airports)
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


def render_html_report(report: DailyRunReport) -> str:
    """Render a self-contained, offline-ready HTML flight deals report."""
    counts = Counter(a.status for a in report.audits)
    best_price = (
        _format_price(report.currency, min(d.total_price for d in report.deals))
        if report.deals
        else "—"
    )
    max_hours = (
        f"{max(d.usable_hours for d in report.deals):.1f}h" if report.deals else "—"
    )

    deals_payload: list[dict[str, object]] = []
    for idx, d in enumerate(report.deals):
        tags: list[str] = _insight_tags(d)
        if d.typical_savings_pct is not None and d.typical_savings_pct > 0:
            tags.append(f"~{d.typical_savings_pct:.0f}% below typical")
        if d.is_mixed_airlines:
            tags.append("mixed airlines")
        if d.is_different_airports:
            tags.append("multi-airport")
        if d.tolerance_minutes_used > 0:
            tags.append(f"+{d.tolerance_minutes_used}m tol")
        deals_payload.append(
            {
                "rank": idx + 1,
                "city": d.destination_city,
                "airports": "/".join(d.destination_airports),
                "price": d.total_price,
                "priceLabel": _format_price(d.currency, d.total_price),
                "usableHours": d.usable_hours,
                "score": d.score,
                "pattern": d.pattern_name,
                "match": str(d.insights.get("match", "")) if d.insights else "",
                "deviations": _insight_deviations(d),
                "tags": tags,
                "baggage": d.baggage_note,
                "outDepIso": d.outbound.departure_local.isoformat(),
                "out": {
                    "carrier": f"{d.outbound.carrier} {d.outbound.flight_number}".strip(),
                    "route": f"{d.outbound.origin} → {d.outbound.destination}",
                    "date": f"{d.outbound.departure_local:%a %d %b}",
                    "time": (
                        f"{d.outbound.departure_local:%H:%M} → "
                        f"{d.outbound.arrival_local:%H:%M}"
                    ),
                },
                "ret": {
                    "carrier": f"{d.inbound.carrier} {d.inbound.flight_number}".strip(),
                    "route": f"{d.inbound.origin} → {d.inbound.destination}",
                    "date": f"{d.inbound.departure_local:%a %d %b}",
                    "time": (
                        f"{d.inbound.departure_local:%H:%M} → "
                        f"{d.inbound.arrival_local:%H:%M}"
                    ),
                },
                "links": [
                    {"label": _short_link_label(label), "url": url}
                    for label, url in d.booking_links
                ],
            }
        )

    safe_json = json.dumps(deals_payload, ensure_ascii=False).replace("</", "<\\/")
    source_cards = "".join(
        f'<div class="stat-pill"><div class="muted">{html.escape(k)}</div>'
        f'<div class="mono strong">{v}</div></div>'
        for k, v in sorted(report.source_counts.items())
    )
    cov_section = ""
    if report.coverage is not None:
        cov = report.coverage
        cov_items: list[tuple[str, int]] = [
            ("Expected Slots", cov.expected_slots),
            ("Queried", cov.queried),
            ("Empty", cov.empty),
            ("Skipped", cov.skipped),
            ("Failed", cov.failed),
            ("Truncated", cov.truncated),
        ]
        if cov.search_stats:
            ss = cov.search_stats
            cov_items.extend(
                [
                    ("Unique Searches", ss.get("unique_searches", 0)),
                    ("Cache Hits", ss.get("cache_hits", 0)),
                    ("Attempts", ss.get("attempts", 0)),
                    ("Retries", ss.get("retries", 0)),
                ]
            )
        cov_cards = "".join(
            f'<div class="stat-pill"><div class="muted">{label}</div>'
            f'<div class="mono strong">{val}</div></div>'
            for label, val in cov_items
        )
        skipped_chips = ""
        if cov.skipped_airports:
            badges = "".join(
                f'<span class="chip mono">{html.escape(code)}</span>'
                for code in cov.skipped_airports
            )
            skipped_chips = (
                f'<div class="muted label" style="margin-top:10px">'
                f"Completely skipped airports ({len(cov.skipped_airports)})</div>"
                f'<div class="chips">{badges}</div>'
            )
        cov_section = (
            '<div class="subblock">'
            '<div class="muted label">Slot Coverage (airport × date × direction × window)</div>'
            f'<div class="stat-grid">{cov_cards}</div>'
            f"{skipped_chips}</div>"
        )

    iaa_badges = "".join(
        f'<span class="chip mono">{html.escape(code)}</span>'
        for code in report.iaa_physical_only_airports
    )
    iaa_section = (
        f'<div class="subblock"><div class="muted label">'
        f"IAA physical-only airports (charter/unlisted — "
        f"{len(report.iaa_physical_only_airports)})</div>"
        f'<div class="chips">{iaa_badges}</div></div>'
        if report.iaa_physical_only_airports
        else ""
    )

    failures = [a for a in report.audits if a.status in ("truncated", "blocked", "error")]
    failure_rows = "".join(
        f"<tr><td class='mono'>{html.escape(a.task_id)}</td>"
        f"<td>{html.escape(a.status)}</td>"
        f"<td>{html.escape(a.detail)}</td></tr>"
        for a in failures[:50]
    )
    failures_section = (
        f'<div class="subblock"><div class="muted label">'
        f"Unverified / Failed Searches ({len(failures)})</div>"
        f'<table class="audit-table"><thead><tr><th>Task</th><th>Status</th>'
        f"<th>Detail</th></tr></thead><tbody>{failure_rows}</tbody></table></div>"
        if failures
        else ""
    )

    controls_html = (
        """
        <div class="controls">
          <input id="filter-input" type="search"
            placeholder="Filter city, airport, airline..." oninput="renderDeals()" />
          <select id="sort-select" onchange="renderDeals()">
            <option value="rank">Best overall</option>
            <option value="price">Lowest price</option>
            <option value="hours">Most usable hours</option>
            <option value="date">Earliest departure</option>
          </select>
        </div>
        """
        if report.deals
        else ""
    )

    title = f"Flight Deals — {report.run_date.isoformat()}"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(title)}</title>
  <style>
    :root {{
      --bg: #f6f7f9;
      --surface: #ffffff;
      --surface-alt: #f0f2f5;
      --border: #dfe3ea;
      --text: #111827;
      --muted: #5b6472;
      --accent: #2563eb;
      --accent-fg: #ffffff;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0e1116;
        --surface: #161b22;
        --surface-alt: #1f2630;
        --border: #2c3440;
        --text: #f3f4f6;
        --muted: #9aa4b2;
        --accent: #3b82f6;
        --accent-fg: #ffffff;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 20px 16px 40px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      line-height: 1.45;
    }}
    .wrap {{ max-width: 920px; margin: 0 auto; }}
    .hero {{
      display: flex; flex-wrap: wrap; justify-content: space-between;
      align-items: flex-end; gap: 12px; margin-bottom: 18px;
    }}
    .eyebrow {{
      font-size: 12px; text-transform: uppercase;
      letter-spacing: 0.05em; color: var(--muted);
    }}
    h1 {{ margin: 4px 0 0; font-size: 24px; line-height: 1.2; }}
    .controls {{ display: flex; flex-wrap: wrap; gap: 8px; }}
    input, select {{
      background: var(--surface); color: var(--text);
      border: 1px solid var(--border); border-radius: 8px;
      padding: 8px 10px; font-size: 13px;
    }}
    input {{ min-width: 210px; }}
    .kpis {{
      display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
      gap: 10px; margin-bottom: 18px;
    }}
    .kpi, .card, details {{
      background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    }}
    .kpi {{ padding: 12px 14px; }}
    .kpi-val {{ font-size: 20px; font-weight: 700; margin-top: 4px; }}
    .muted {{ color: var(--muted); font-size: 12px; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
    .strong {{ font-weight: 600; font-size: 14px; }}
    .deals {{ display: flex; flex-direction: column; gap: 12px; margin-bottom: 18px; }}
    .card {{ padding: 16px; }}
    .card-top {{
      display: flex; flex-wrap: wrap; justify-content: space-between;
      align-items: flex-start; gap: 10px; margin-bottom: 12px;
    }}
    .title-row {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
    .city {{ font-size: 18px; font-weight: 700; margin: 0; }}
    .price {{ font-size: 22px; font-weight: 700; text-align: right; }}
    .chip {{
      display: inline-block; font-size: 12px; padding: 2px 8px;
      border-radius: 999px; background: var(--surface-alt);
      border: 1px solid var(--border); color: var(--muted);
    }}
    .legs {{
      display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
      gap: 10px; margin-bottom: 12px;
    }}
    .leg {{
      background: var(--surface-alt); border: 1px solid var(--border);
      border-radius: 10px; padding: 10px 12px;
    }}
    .leg-time {{ font-size: 15px; font-weight: 700; margin: 2px 0; }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
    .btn {{
      display: inline-block; padding: 7px 12px; border-radius: 8px;
      background: var(--accent); color: var(--accent-fg);
      text-decoration: none; font-size: 13px; font-weight: 600;
    }}
    .btn:hover {{ opacity: 0.9; }}
    .empty {{
      background: var(--surface); border: 1px solid var(--border);
      border-radius: 12px; padding: 24px; text-align: center; color: var(--muted);
    }}
    details {{ padding: 14px 16px; }}
    summary {{ cursor: pointer; font-weight: 600; font-size: 14px; }}
    .subblock {{ margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border); }}
    .label {{ margin-bottom: 8px; font-weight: 600; }}
    .stat-grid {{
      display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 8px;
    }}
    .stat-pill {{
      background: var(--surface-alt); border: 1px solid var(--border);
      border-radius: 8px; padding: 8px 10px;
    }}
    .chips {{ display: flex; flex-wrap: wrap; gap: 6px; }}
    .audit-table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
    .audit-table th, .audit-table td {{
      text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border);
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="hero">
      <div>
        <div class="eyebrow">
          {html.escape(report.profile_name)} · Origin {html.escape(report.origin)}
          · {html.escape(report.currency)}
        </div>
        <h1>✈️ {html.escape(title)}</h1>
      </div>
      {controls_html}
    </header>

    <section class="kpis">
      <div class="kpi">
        <div class="muted">Verified Deals</div>
        <div class="kpi-val mono">{len(report.deals)}</div>
      </div>
      <div class="kpi">
        <div class="muted">Best Price</div>
        <div class="kpi-val mono">{html.escape(best_price)}</div>
      </div>
      <div class="kpi">
        <div class="muted">Max Usable Time</div>
        <div class="kpi-val mono">{html.escape(max_hours)}</div>
      </div>
      <div class="kpi">
        <div class="muted">Airports Scanned</div>
        <div class="kpi-val mono">{len(report.discovered_airports)}</div>
      </div>
    </section>

    <main id="deals-root" class="deals"></main>

    <details>
      <summary>
        📊 Search Coverage &amp; Diagnostics — {len(report.audits)} tasks
        (ok={counts["ok"]}, empty={counts["empty"]}, truncated={counts["truncated"]},
        blocked={counts["blocked"]}, error={counts["error"]})
      </summary>
      <div class="subblock">
        <div class="muted label">Discovery Sources</div>
        <div class="stat-grid">{source_cards}</div>
      </div>
      {cov_section}
      {iaa_section}
      {failures_section}
    </details>
  </div>

  <script>
    const DEALS = {safe_json};
    const ESC_MAP = {{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}};
    function esc(s) {{
      return String(s).replace(/[&<>"']/g, c => ESC_MAP[c]);
    }}
    function renderDeals() {{
      const root = document.getElementById("deals-root");
      if (!DEALS.length) {{
        root.innerHTML =
          '<div class="empty">No verified deals matched all constraints today.</div>';
        return;
      }}
      const q = (document.getElementById("filter-input")?.value || "").trim().toLowerCase();
      const sortBy = document.getElementById("sort-select")?.value || "rank";
      const filtered = DEALS.filter(d => {{
        if (!q) return true;
        const hay = [
          d.city, d.airports, d.out.carrier, d.ret.carrier, d.pattern, d.match
        ].join(" ");
        return hay.toLowerCase().includes(q);
      }});
      filtered.sort((a, b) => {{
        if (sortBy === "price") return a.price - b.price;
        if (sortBy === "hours") return b.usableHours - a.usableHours;
        if (sortBy === "date") return a.outDepIso.localeCompare(b.outDepIso);
        return a.rank - b.rank;
      }});
      if (!filtered.length) {{
        root.innerHTML = '<div class="empty">No deals match your filter.</div>';
        return;
      }}
      root.innerHTML = filtered.map(d => {{
        const tags = d.tags.map(t => `<span class="chip">${{esc(t)}}</span>`).join("");
        const devHtml = (d.deviations && d.deviations.length)
          ? `<div class="muted" style="margin-top:4px">⚠️ ${{esc(d.deviations.join(" · "))}}</div>`
          : "";
        const btns = d.links.map(l =>
          `<a class="btn" href="${{esc(l.url)}}" target="_blank" ` +
          `rel="noopener noreferrer">${{esc(l.label)}}</a>`
        ).join("");
        return `
        <article class="card">
          <div class="card-top">
            <div>
              <div class="title-row">
                <span class="chip mono">#${{d.rank}}</span>
                <h2 class="city">
                  ${{esc(d.city)}} <span class="muted">(${{esc(d.airports)}})</span>
                </h2>
                ${{tags}}
              </div>
              <div class="muted" style="margin-top:4px">
                ${{esc(d.pattern)}} · 🎒 ${{esc(d.baggage)}}
              </div>
              ${{devHtml}}
            </div>
            <div>
              <div class="price mono">${{esc(d.priceLabel)}}</div>
              <div class="muted" style="text-align:right">
                ${{d.usableHours.toFixed(1)}}h usable
              </div>
            </div>
          </div>
          <div class="legs">
            <div class="leg">
              <div class="muted">🛫 Outbound · ${{esc(d.out.date)}}</div>
              <div class="leg-time mono">${{esc(d.out.time)}}</div>
              <div class="muted">
                ${{esc(d.out.route)}} · <span class="mono">${{esc(d.out.carrier)}}</span>
              </div>
            </div>
            <div class="leg">
              <div class="muted">🛬 Return · ${{esc(d.ret.date)}}</div>
              <div class="leg-time mono">${{esc(d.ret.time)}}</div>
              <div class="muted">
                ${{esc(d.ret.route)}} · <span class="mono">${{esc(d.ret.carrier)}}</span>
              </div>
            </div>
          </div>
          <div class="actions">${{btns}}</div>
        </article>`;
      }}).join("");
    }}
    renderDeals();
  </script>
</body>
</html>
"""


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
    deal_word = "deal" if len(report.deals) == 1 else "deals"
    header = (
        f"<b>✈️ Flight Deals — {html.escape(report.run_date.strftime('%a, %d %b %Y'))}</b>\n"
        f"{html.escape(report.origin)} · <b>{len(report.deals)} {deal_word}</b> · "
        f"{len(report.discovered_airports)} airports scanned"
    )
    blocks: list[str] = [header]
    if not report.deals:
        blocks.append("<i>No verified deals matched budget and schedule constraints today.</i>")
    else:
        for i, d in enumerate(report.deals, start=1):
            city = html.escape(d.destination_city)
            airports = html.escape("/".join(d.destination_airports))
            price_str = html.escape(_format_price(d.currency, d.total_price))

            meta_parts: list[str] = [
                f"{d.outbound.departure_local:%a %d %b} → {d.inbound.departure_local:%a %d %b}",
                *_insight_tags(d),
            ]
            if d.typical_savings_pct is not None and d.typical_savings_pct > 0:
                meta_parts.append(f"~{d.typical_savings_pct:.0f}% off")
            if d.is_mixed_airlines:
                meta_parts.append("mixed airlines")
            if d.is_different_airports:
                meta_parts.append("multi-airport")
            if d.tolerance_minutes_used > 0:
                meta_parts.append(f"+{d.tolerance_minutes_used}m tol")
            meta_line = f"<i>{html.escape(' · '.join(meta_parts))}</i>"
            deviations = _insight_deviations(d)
            dev_line = (
                f"\n<i>⚠️ {html.escape('; '.join(deviations))}</i>" if deviations else ""
            )

            out_carrier = html.escape(f"{d.outbound.carrier} {d.outbound.flight_number}".strip())
            ret_carrier = html.escape(f"{d.inbound.carrier} {d.inbound.flight_number}".strip())
            out_s = (
                f"🛫 Out: <code>{out_carrier}</code> {d.outbound.departure_local:%a %d %b} "
                f"<code>{d.outbound.departure_local:%H:%M}→{d.outbound.arrival_local:%H:%M}</code>"
            )
            ret_s = (
                f"🛬 Ret: <code>{ret_carrier}</code> {d.inbound.departure_local:%a %d %b} "
                f"<code>{d.inbound.departure_local:%H:%M}→{d.inbound.arrival_local:%H:%M}</code>"
            )
            links = " · ".join(
                f'<a href="{html.escape(u, quote=True)}">'
                f"{html.escape(_short_link_label(label))}</a>"
                for label, u in d.booking_links
            )
            footer = f"🎒 {html.escape(d.baggage_note)}" + (f" · {links}" if links else "")
            blocks.append(
                f"<b>{i}. {city} ({airports}) — {price_str}</b> ({d.usable_hours:.1f}h usable)\n"
                f"{meta_line}{dev_line}\n"
                f"{out_s}\n"
                f"{ret_s}\n"
                f"{footer}"
            )

    coverage_lines = [
        f"<b>📊 Coverage:</b> {len(report.audits)} tasks "
        f"(ok={counts['ok']}, empty={counts['empty']}, "
        f"truncated={counts['truncated']}, "
        f"blocked={counts['blocked']}, error={counts['error']})"
    ]
    if report.coverage is not None:
        cov = report.coverage
        coverage_lines.append(
            f"<b>Slots:</b> {cov.expected_slots} expected "
            f"(queried={cov.queried}, empty={cov.empty}, skipped={cov.skipped}, "
            f"failed={cov.failed}, truncated={cov.truncated})"
        )
        if cov.search_stats:
            ss = cov.search_stats
            coverage_lines.append(
                f"<b>Queue:</b> unique={ss.get('unique_searches', 0)}, "
                f"cache_hits={ss.get('cache_hits', 0)}, "
                f"attempts={ss.get('attempts', 0)}, retries={ss.get('retries', 0)}"
            )
    if report.source_counts:
        src_str = ", ".join(f"{k}={v}" for k, v in sorted(report.source_counts.items()))
        coverage_lines.append(f"<b>Sources:</b> {html.escape(src_str)}")
    if report.iaa_physical_only_airports:
        coverage_lines.append(
            f"<i>IAA-only charters ({len(report.iaa_physical_only_airports)}):</i> "
            + html.escape(", ".join(report.iaa_physical_only_airports[:20]))
        )
    coverage_inner = "\n".join(coverage_lines)
    coverage_quoted = f"<blockquote expandable>{coverage_inner}</blockquote>"
    blocks.append(coverage_quoted if len(coverage_quoted) <= max_chars else coverage_inner)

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
    """Writes full Markdown and HTML reports atomically to disk and logs a summary."""

    def __init__(self, report_dir: str | Path) -> None:
        self._dir = Path(report_dir)

    async def send(self, report: DailyRunReport) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        stem = report.run_date.isoformat()

        md_path = self._dir / f"{stem}.md"
        md_tmp = md_path.with_suffix(".md.tmp")
        md_tmp.write_text(render_markdown_report(report), encoding="utf-8")
        os.replace(md_tmp, md_path)

        html_path = self._dir / f"{stem}.html"
        html_tmp = html_path.with_suffix(".html.tmp")
        html_tmp.write_text(render_html_report(report), encoding="utf-8")
        os.replace(html_tmp, html_path)

        logger.info("Wrote Markdown & HTML reports to %s (%d deals)", self._dir, len(report.deals))


class TelegramNotifier:
    """Sends chunked HTML digests + an attached interactive HTML report via Telegram Bot API."""

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
        send_html_attachment: bool = True,
        delta_only: bool = False,
    ) -> None:
        self._token = (
            bot_token if bot_token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
        )
        self._chat_id = (
            chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")
        )
        self._client = client
        self._timeout = timeout
        self._send_html_attachment = send_html_attachment
        self._delta_only = delta_only

    async def send(self, report: DailyRunReport) -> None:
        if not self._token or not self._chat_id:
            logger.warning("Skipping Telegram: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID unset")
            return

        if self._delta_only:
            pool = report.cheap_deals or report.deals
            new_drops = tuple(d for d in pool if d.insights.get("is_new_drop"))
            if not new_drops:
                logger.info("Skipping Telegram: no new price drops (delta_only=True)")
                return
            report = DailyRunReport(
                run_date=report.run_date,
                profile_name=f"{report.profile_name} (new drops)",
                origin=report.origin,
                currency=report.currency,
                discovered_airports=report.discovered_airports,
                iaa_physical_only_airports=report.iaa_physical_only_airports,
                deals=new_drops,
                audits=report.audits,
                source_counts=report.source_counts,
                coverage=report.coverage,
                cheap_deals=new_drops,
            )

        msg_url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        doc_url = f"https://api.telegram.org/bot{self._token}/sendDocument"
        chunks = render_telegram_messages(report)
        close_after = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout)
        try:
            for chunk in chunks:
                resp = await client.post(
                    msg_url,
                    json={
                        "chat_id": self._chat_id,
                        "text": chunk,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                )
                resp.raise_for_status()

            if self._send_html_attachment:
                filename = f"flight-deals-{report.run_date.isoformat()}.html"
                deal_word = "deal" if len(report.deals) == 1 else "deals"
                caption = (
                    f"Full interactive report for {report.run_date.isoformat()} "
                    f"({len(report.deals)} {deal_word})"
                )
                html_bytes = render_html_report(report).encode("utf-8")
                doc_resp = await client.post(
                    doc_url,
                    data={"chat_id": self._chat_id, "caption": caption},
                    files={"document": (filename, html_bytes, "text/html")},
                )
                doc_resp.raise_for_status()
        finally:
            if close_after:
                await client.aclose()
        logger.info(
            "Sent %d Telegram message(s)%s",
            len(chunks),
            " + HTML report" if self._send_html_attachment else "",
        )
