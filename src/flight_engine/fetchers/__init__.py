"""Phase 2 flight-quote fetcher adapters."""

from flight_engine.fetchers.google_ssr import (
    GoogleSsrFetcher,
    build_booking_url,
    build_search_tfs,
    parse_google_ssr_html,
)

__all__ = [
    "GoogleSsrFetcher",
    "build_booking_url",
    "build_search_tfs",
    "parse_google_ssr_html",
]
