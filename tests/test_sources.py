"""Focused unit tests for Phase 1 route discovery adapters (offline mock transports)."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from flight_engine.config import ProfileConfig, load_profile
from flight_engine.models import RouteHint
from flight_engine.sources import (
    IaaGovSource,
    KiwiGraphqlSource,
    RyanairFaresSource,
    WizzMapSource,
    airport_city,
    airport_timezone,
    discover_all_routes,
    is_eligible_destination,
)

ROOT = Path(__file__).resolve().parents[1]


def _minimal_profile(**overrides: object) -> ProfileConfig:
    base: dict[str, object] = {
        "name": "test",
        "origin": "TLV",
        "patterns": [
            {
                "name": "p1",
                "outbound_day": "thu",
                "outbound_after": "20:00",
                "return_day": "sat",
            }
        ],
    }
    base.update(overrides)
    return ProfileConfig.model_validate(base)


def test_geo_filters_unknown_region_and_metadata():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    assert is_eligible_destination("ATH", profile) is True
    assert is_eligible_destination("LCA", profile) is True  # CY in include_countries
    assert is_eligible_destination("TBS", profile) is True  # GE in include_countries
    assert is_eligible_destination("JFK", profile) is False  # US excluded by EU region
    assert is_eligible_destination("DXB", profile) is False  # AE excluded by EU region
    assert is_eligible_destination("TLV", profile) is False  # Origin never eligible
    assert is_eligible_destination("ETM", profile) is False  # IL in exclude_countries
    assert is_eligible_destination("ZZZ", profile) is False  # Unknown code

    # Unknown region must fail loudly instead of allowing the entire globe.
    bad_region = _minimal_profile(regions=["EUROPE"], include_countries=[])
    with pytest.raises(ValueError, match="Unknown region"):
        is_eligible_destination("DXB", bad_region)

    # Empty regions + empty include_countries allows all non-excluded countries.
    global_profile = _minimal_profile(regions=[], include_countries=[], exclude_countries=["IL"])
    assert is_eligible_destination("JFK", global_profile) is True
    assert is_eligible_destination("ETM", global_profile) is False

    assert airport_city("ATH") == "Athens"
    assert airport_timezone("TLV") == "Asia/Jerusalem"


async def test_iaa_gov_paginates_filters_canceled_and_raises_on_ckan_error():
    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        if offset == 0:
            body = {
                "success": True,
                "result": {
                    "total": 3,
                    "records": [
                        {
                            "CHLOC1": "ATH",
                            "CHOPER": "A3",
                            "CHRMINE": "ON TIME",
                            "CHSTOL": "2026-12-10T21:15:00",  # Thu (3)
                        },
                        {
                            "CHLOC1": "FCO",
                            "CHOPER": "LY",
                            "CHRMINE": "CANCELED",
                            "CHSTOL": "2026-12-10T22:00:00",
                        },
                    ],
                },
            }
        else:
            body = {
                "success": True,
                "result": {
                    "total": 3,
                    "records": [
                        {
                            "CHLOC1": "RHO",
                            "CHOPER": "6H",
                            "CHRMINE": "DEPARTED",
                            "CHSTOL": "2026-12-11T07:30:00",  # Fri (4)
                        }
                    ],
                },
            }
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        src = IaaGovSource(client=client)
        hints = await src.discover("TLV", horizon_days=150)
        assert {h.airport for h in hints} == {"ATH", "RHO"}
        ath = next(h for h in hints if h.airport == "ATH")
        assert ath.operating_weekdays == frozenset({3})
        assert ath.carriers == frozenset({"A3"})
        assert await src.discover("JFK", horizon_days=150) == []

    def err_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json={"success": False, "error": {"message": "bad resource"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(err_handler)) as client:
        with pytest.raises(RuntimeError, match="IAA CKAN error"):
            await IaaGovSource(client=client).discover("TLV", horizon_days=150)


async def test_wizz_map_redirect_nulls_and_ryanair_pagination():
    def wizz_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://wizzair.com/en-gb":
            return httpx.Response(302, headers={"Location": "https://www.wizzair.com/en-gb"})
        if url == "https://www.wizzair.com/en-gb":
            return httpx.Response(
                200, text='<script>api="https://be.wizzair.com/29.99.0/Api"</script>'
            )
        assert url.startswith("https://be.wizzair.com/29.99.0/Api/asset/map")
        return httpx.Response(
            200,
            json={
                "cities": [
                    {"iata": "LON", "connections": None},
                    {
                        "iata": "TLV",
                        "connections": [{"iata": "BUD"}, {"iata": "LTN"}],
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(wizz_handler)) as client:
        hints = await WizzMapSource(client=client).discover("TLV", horizon_days=150)
        assert [h.airport for h in hints] == ["BUD", "LTN"]

    seen_offsets: list[int] = []

    def ryanair_handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        seen_offsets.append(offset)
        assert limit == 200
        if offset == 0:
            # Return full page (200 items) to trigger pagination onto page 2
            fares = [
                {
                    "outbound": {
                        "arrivalAirport": {"iataCode": "BGY"},
                        "departureDate": "2027-01-14T21:10:00",
                    }
                }
            ] * 200
            return httpx.Response(200, json={"total": 201, "fares": fares})
        return httpx.Response(
            200,
            json={
                "total": 201,
                "fares": [
                    {
                        "outbound": {
                            "arrivalAirport": {"iataCode": "PFO"},
                            "departureDate": "2027-01-15T06:00:00",
                        }
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ryanair_handler)) as client:
        r_hints = await RyanairFaresSource(client=client, today=date(2026, 12, 4)).discover(
            "TLV", horizon_days=150
        )
        assert seen_offsets == [0, 200]
        assert {h.airport for h in r_hints} == {"BGY", "PFO"}


async def test_kiwi_graphql_stops_filtering_top_level_errors_and_empty_regions():
    # Empty/non-EU regions should return [] without making any HTTP calls.
    called = False

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_if_called)) as client:
        assert await KiwiGraphqlSource(regions=[], client=client).discover("TLV", 150) == []
        assert called is False

    # Multi-segment itinerary is skipped for max_stops=0 and uses final destination for max_stops=1.
    multi_leg_payload = {
        "data": {
            "onewayItineraries": {
                "__typename": "Itineraries",
                "itineraries": [
                    {
                        "sector": {
                            "sectorSegments": [
                                {
                                    "segment": {
                                        "source": {"localTime": "2027-01-14T21:00:00"},
                                        "destination": {"station": {"code": "ATH"}},
                                        "carrier": {"code": "GQ"},
                                    }
                                }
                            ]
                        }
                    },
                    {
                        "sector": {
                            "sectorSegments": [
                                {
                                    "segment": {
                                        "source": {"localTime": "2027-01-14T21:00:00"},
                                        "destination": {"station": {"code": "IST"}},
                                        "carrier": {"code": "TK"},
                                    }
                                },
                                {
                                    "segment": {
                                        "source": {"localTime": "2027-01-15T02:00:00"},
                                        "destination": {"station": {"code": "LHR"}},
                                        "carrier": {"code": "TK"},
                                    }
                                },
                            ]
                        }
                    },
                ],
            }
        }
    }

    def ok_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["variables"]["filter"]["limit"] == 50
        return httpx.Response(200, json=multi_leg_payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        nonstop = await KiwiGraphqlSource(
            max_stops=0, client=client, today=date(2026, 12, 4), sample_offsets_days=(14,)
        ).discover("TLV", horizon_days=150)
        assert [h.airport for h in nonstop] == ["ATH"]

        one_stop = await KiwiGraphqlSource(
            max_stops=1, client=client, today=date(2026, 12, 4), sample_offsets_days=(14,)
        ).discover("TLV", horizon_days=150)
        assert [h.airport for h in one_stop] == ["ATH", "LHR"]

    # Top-level GraphQL "errors" array with HTTP 200 must raise RuntimeError.
    def gql_err_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json={"data": None, "errors": [{"message": "schema changed"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(gql_err_handler)) as client:
        with pytest.raises(RuntimeError, match="GraphQL errors"):
            await KiwiGraphqlSource(
                client=client, today=date(2026, 12, 4), sample_offsets_days=(14,)
            ).discover("TLV", horizon_days=150)


async def test_discover_all_routes_isolates_failures_and_propagates_cancellation():
    profile = load_profile(ROOT / "config" / "tlv_europe.toml")

    class _FakeSource:
        def __init__(self, name: str, items: list[RouteHint] | BaseException) -> None:
            self.name = name
            self._items = items

        async def discover(self, origin: str, horizon_days: int) -> list[RouteHint]:
            del origin, horizon_days
            if isinstance(self._items, BaseException):
                raise self._items
            return self._items

    sources = [
        _FakeSource(
            "kiwi_graphql",
            [RouteHint("ATH", "kiwi_graphql"), RouteHint("DXB", "kiwi_graphql")],
        ),
        _FakeSource("iaa_gov", [RouteHint("ATH", "iaa_gov"), RouteHint("RHO", "iaa_gov")]),
        _FakeSource("wizz_map", RuntimeError("network down")),
    ]
    res = await discover_all_routes(profile, sources=sources)
    assert res.airports == ("ATH", "RHO")
    assert res.iaa_physical_only_airports == ("RHO",)
    assert res.source_counts == {"kiwi_graphql": 1, "iaa_gov": 2, "wizz_map": 0}
    assert "wizz_map" in res.source_errors

    # asyncio.CancelledError must propagate instead of being swallowed into source_errors.
    with pytest.raises(asyncio.CancelledError):
        await discover_all_routes(profile, sources=[_FakeSource("c", asyncio.CancelledError())])


async def test_kiwi_discovery_includes_extra_countries_and_splits_saturated_batches():
    seen_dest_batches: list[list[str]] = []

    def _itin(dest: str) -> dict[str, object]:
        return {
            "sector": {
                "sectorSegments": [
                    {
                        "segment": {
                            "source": {"localTime": "2027-01-14T21:00:00"},
                            "destination": {"station": {"code": dest}},
                            "carrier": {"code": "W6"},
                        }
                    }
                ]
            }
        }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        dest_ids = body["variables"]["search"]["itinerary"]["destination"]["ids"]
        seen_dest_batches.append(dest_ids)
        if len(dest_ids) == 2:
            # Simulate hitting the 45-itinerary cap on a 2-country batch (returns only GE).
            itins = [_itin("TBS")] * 45
        elif dest_ids == ["Country:AM"]:
            itins = [_itin("EVN")]
        else:
            itins = [_itin("TBS")]
        return httpx.Response(
            200,
            json={
                "data": {
                    "onewayItineraries": {"__typename": "Itineraries", "itineraries": itins}
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        src = KiwiGraphqlSource(
            regions=[],
            include_countries=["GE", "AM"],
            sample_offsets_days=(14,),
            country_batch_size=2,
            client=client,
            today=date(2026, 12, 8),
        )
        hints = await src.discover("TLV", horizon_days=150)

    # First call was ["Country:AM", "Country:GE"] (45 itins -> split), then each country alone.
    assert seen_dest_batches[0] == ["Country:AM", "Country:GE"]
    assert ["Country:AM"] in seen_dest_batches
    assert ["Country:GE"] in seen_dest_batches
    assert [h.airport for h in hints] == ["EVN", "TBS"]


async def test_seed_airports_and_cached_airports_merge_without_hiding_iaa_only():
    from flight_engine.sources import StaticAirportsSource

    profile = load_profile(ROOT / "config" / "tlv_europe.toml")
    assert len(profile.seed_airports) >= 100
    assert all(is_eligible_destination(c, profile) for c in profile.seed_airports)
    for code in ("BRI", "DEB", "IAS", "BGY", "BLQ", "CFU", "TBS"):
        assert code in profile.seed_airports

    class _StaticLive:
        def __init__(self, name: str, codes: list[str]) -> None:
            self.name = name
            self._codes = codes

        async def discover(self, origin: str, horizon_days: int) -> list[RouteHint]:
            del origin, horizon_days
            return [RouteHint(airport=c, source=self.name) for c in self._codes]

    res = await discover_all_routes(
        profile,
        sources=[
            _StaticLive("iaa_gov", ["BRI"]),
            StaticAirportsSource("seed_config", ["BRI", "CFU"]),
            StaticAirportsSource("routes_cache", ["BLQ"]),
        ],
    )
    assert res.airports == ("BLQ", "BRI", "CFU")
    # BRI is still flagged iaa_physical_only because no live API other than IAA found it.
    assert res.iaa_physical_only_airports == ("BRI",)
    # live_airports only contains airports seen by live sources (not seed/cache).
    assert res.live_airports == ("BRI",)
