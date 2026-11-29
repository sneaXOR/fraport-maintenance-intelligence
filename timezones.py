"""Use the bundled IANA data when the host has no usable zoneinfo database."""
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo as SystemZoneInfo, ZoneInfoNotFoundError

BUNDLED = Path(__file__).resolve().parent / "runtime-timezones"


@lru_cache(maxsize=None)
def ZoneInfo(key):
    try:
        return SystemZoneInfo(key)
    except ZoneInfoNotFoundError:
        path = BUNDLED / key
        if not path.is_file():
            raise
        with path.open("rb") as data:
            return SystemZoneInfo.from_file(data, key=key)
