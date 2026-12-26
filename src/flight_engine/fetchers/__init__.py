"""Phase 2 flight-quote fetcher adapters."""

from flight_engine.fetchers.direct_airlines import (
    EasyJetDirectFetcher,
    RyanairDirectFetcher,
    fetch_direct_airline_quotes,
)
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
    build_kiwi_direct_rt_tasks,
    build_kiwi_round_trip_tasks,
    split_kiwi_task,
)
from flight_engine.fetchers.skyscanner import (
    SkyscannerQuoteFetcher,
    build_skyscanner_tasks,
    build_skyscanner_top_deal_tasks,
    build_skyscanner_url,
)

__all__ = [
    "EasyJetDirectFetcher",
    "GoogleSsrFetcher",
    "KiwiQuoteFetcher",
    "RyanairDirectFetcher",
    "SkyscannerQuoteFetcher",
    "build_booking_url",
    "build_kiwi_batch_tasks",
    "build_kiwi_date_tasks",
    "build_kiwi_destination_ids",
    "build_kiwi_direct_rt_tasks",
    "build_kiwi_round_trip_tasks",
    "build_search_tfs",
    "build_skyscanner_tasks",
    "build_skyscanner_top_deal_tasks",
    "build_skyscanner_url",
    "fetch_direct_airline_quotes",
    "parse_google_ssr_html",
    "split_kiwi_task",
]
