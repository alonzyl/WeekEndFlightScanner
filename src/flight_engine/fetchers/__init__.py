"""Phase 2 flight-quote fetcher adapters."""

from flight_engine.fetchers.google_ssr import (
    GoogleSsrFetcher,
    build_booking_url,
    build_search_tfs,
    parse_google_ssr_html,
)
from flight_engine.fetchers.kiwi_graphql import (
    KiwiQuoteFetcher,
    build_kiwi_batch_tasks,
    build_kiwi_date_tasks,
    build_kiwi_destination_ids,
    build_kiwi_round_trip_tasks,
    split_kiwi_task,
)

__all__ = [
    "GoogleSsrFetcher",
    "KiwiQuoteFetcher",
    "build_booking_url",
    "build_kiwi_batch_tasks",
    "build_kiwi_date_tasks",
    "build_kiwi_destination_ids",
    "build_kiwi_round_trip_tasks",
    "build_search_tfs",
    "parse_google_ssr_html",
    "split_kiwi_task",
]
