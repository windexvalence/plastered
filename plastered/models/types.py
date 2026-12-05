from enum import IntEnum, StrEnum
from typing import Annotated, Final

from pydantic import BeforeValidator

from plastered.utils.constants import BYTES_IN_GB


class RedReleaseType(IntEnum):
    """These enum values are reflective of RED's releaseType API search values."""

    ALBUM = 1
    SOUNDTRACK = 3
    EP = 5
    ANTHOLOGY = 6
    COMPILATION = 7
    SINGLE = 9
    LIVE_ALBUM = 11
    REMIX = 13
    BOOTLEG = 14
    INTERVIEW = 15
    MIXTAPE = 16
    DEMO = 17
    CONCERT_RECORDING = 18
    DJ_MIX = 19
    UNKNOWN = 21
    PRODUCED_BY = 1021
    COMPOSITION = 1022
    REMIXED_BY = 1023
    GUEST_APPEARANCE = 1024


# The only RED release types a track is taken to originate from. A track search drops candidate origin releases and
# RED groups of any other type (compilations, live albums, remixes, ...) outright.
TRACK_ORIGIN_RELEASE_TYPES: Final[frozenset[RedReleaseType]] = frozenset(
    {RedReleaseType.ALBUM, RedReleaseType.EP, RedReleaseType.SINGLE, RedReleaseType.SOUNDTRACK}
)
# Artist-page sections RED lists alongside real release types: they name a role relative to an artist, so a release
# group never carries one outside an artist listing.
ARTIST_ROLE_RELEASE_TYPES: Final[frozenset[RedReleaseType]] = frozenset(
    {RedReleaseType.PRODUCED_BY, RedReleaseType.COMPOSITION, RedReleaseType.REMIXED_BY, RedReleaseType.GUEST_APPEARANCE}
)
# MB secondary types RED files under a type of their own (a "Compilation" album is a RED Compilation, not an Album).
RED_RELEASE_TYPE_BY_MB_SECONDARY_TYPE: Final[dict[str, RedReleaseType]] = {
    "compilation": RedReleaseType.COMPILATION,
    "live": RedReleaseType.LIVE_ALBUM,
    "soundtrack": RedReleaseType.SOUNDTRACK,
    "remix": RedReleaseType.REMIX,
    "dj-mix": RedReleaseType.DJ_MIX,
    "mixtape/street": RedReleaseType.MIXTAPE,
    "demo": RedReleaseType.DEMO,
    "interview": RedReleaseType.INTERVIEW,
}


def red_release_type_from_mb_types(
    primary_type: str | None, secondary_types: tuple[str, ...] = ()
) -> RedReleaseType | None:
    """
    The RED release type of an MB release group: a RED-mapped secondary type (compilation, live, ...) wins over the
    primary type. `None` when unknown or unmapped (a null primary type, "Broadcast", "Other").
    """
    for secondary_type in secondary_types:
        if (red_release_type := RED_RELEASE_TYPE_BY_MB_SECONDARY_TYPE.get(secondary_type.casefold())) is not None:
            return red_release_type
    if not primary_type:
        return None
    try:
        return RedReleaseType[primary_type.upper()]
    except KeyError:
        return None


class EncodingEnum(StrEnum):
    """Enum class to map to the supported encoding search fields on the RED API"""

    TWO_FOUR_BIT_LOSSLESS = "24bit+Lossless"
    LOSSLESS = "Lossless"
    MP3_320 = "320"
    MP3_V0 = "V0+(VBR)"


class MediaEnum(StrEnum):
    """Enum class to map to the supported media search fields on the RED API"""

    ANY = "ANY"  # TODO: update search logic to omit media filters if this is the set value
    CASSETTE = "Cassette"
    CD = "CD"
    SACD = "SACD"
    VINYL = "Vinyl"
    WEB = "WEB"


# File formats
class FormatEnum(StrEnum):
    """Enum class to map to the supported file format search fields on the RED API"""

    FLAC = "FLAC"
    MP3 = "MP3"


def coerce_to_float_value(raw_value: str | int) -> float:
    if isinstance(raw_value, str):
        raw_value = int(raw_value)
    return float(raw_value)


def coerce_to_gb_value(bytes_value: str | int) -> float:
    if isinstance(bytes_value, str):
        bytes_value = int(bytes_value)
    if bytes_value < 0:
        raise ValueError("Invalid bytes value. Cannot be negative.")
    return float(bytes_value) / BYTES_IN_GB


GigaBytesValue = Annotated[float, BeforeValidator(coerce_to_gb_value)]


class EntityType(StrEnum):
    """Enum representing the type of entity the search relates to (album or track)."""

    ALBUM = "album"
    TRACK = "track"
