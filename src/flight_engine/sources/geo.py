"""Offline airport geography and timezone helpers backed by airportsdata."""

from __future__ import annotations

from functools import lru_cache

import airportsdata

from flight_engine.config import ProfileConfig

# ISO 3166-1 alpha-2 country codes for geographic Europe (used when regions includes "EU").
EUROPE_COUNTRIES: frozenset[str] = frozenset(
    {
        "AD", "AL", "AT", "BA", "BE", "BG", "BY", "CH", "CY", "CZ",
        "DE", "DK", "EE", "ES", "FI", "FO", "FR", "GB", "GI", "GR",
        "HR", "HU", "IE", "IS", "IT", "LI", "LT", "LU", "LV", "MC",
        "MD", "ME", "MK", "MT", "NL", "NO", "PL", "PT", "RO", "RS",
        "SE", "SI", "SK", "SM", "UA", "VA", "XK",
    }
)

REGION_COUNTRIES: dict[str, frozenset[str]] = {
    "EU": EUROPE_COUNTRIES,
}


@lru_cache(maxsize=1)
def _iata_db() -> dict[str, dict[str, object]]:
    return airportsdata.load("IATA")


def airport_info(iata: str) -> dict[str, object] | None:
    """Return airportsdata metadata for an IATA code, or None if unknown."""
    return _iata_db().get(iata.strip().upper())


def airport_country(iata: str) -> str:
    """Return ISO-2 country code for an IATA airport, or '' if unknown."""
    info = airport_info(iata)
    return str(info.get("country", "")).upper() if info else ""


def airport_city(iata: str) -> str:
    """Return city name for an IATA airport, falling back to the IATA code."""
    info = airport_info(iata)
    if info and info.get("city"):
        return str(info["city"])
    return iata.strip().upper()


def airport_timezone(iata: str) -> str:
    """Return IANA timezone string for an IATA airport, defaulting to 'UTC'."""
    info = airport_info(iata)
    if info and info.get("tz"):
        return str(info["tz"])
    return "UTC"


def is_eligible_destination(iata: str, profile: ProfileConfig) -> bool:
    """Check whether an airport matches the profile's region/country filters."""
    code = iata.strip().upper()
    if len(code) != 3 or not code.isalpha() or code == profile.origin:
        return False

    country = airport_country(code)
    if not country:
        return False

    excluded = {c.strip().upper() for c in profile.exclude_countries}
    if country in excluded:
        return False

    allowed: set[str] = {c.strip().upper() for c in profile.include_countries}
    for region in profile.regions:
        key = region.strip().upper()
        if key not in REGION_COUNTRIES:
            raise ValueError(
                f"Unknown region {region!r}; supported regions: {sorted(REGION_COUNTRIES)}"
            )
        allowed.update(REGION_COUNTRIES[key])

    # Only allow all non-excluded countries when neither regions nor include_countries are set.
    if not profile.regions and not profile.include_countries:
        return True
    return country in allowed
