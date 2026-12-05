import re

import pytest
from pydantic import ValidationError

from plastered.models.adhoc_search_models import AdhocSearch
from plastered.models.types import EntityType, RedReleaseType
from plastered.utils.constants import (
    RED_PARAM_CATALOG_NUMBER,
    RED_PARAM_RECORD_LABEL,
    RED_PARAM_RELEASE_TYPE,
    RED_PARAM_RELEASE_YEAR,
)


class TestAdhocSearch:
    def test_requires_release_or_track(self) -> None:
        with pytest.raises(ValidationError, match="at least one of"):
            AdhocSearch(artist="foo")

    def test_requires_non_empty_artist(self) -> None:
        with pytest.raises(ValidationError):
            AdhocSearch(artist="", release="bar", release_type=RedReleaseType.SOUNDTRACK)

    @pytest.mark.parametrize(
        "release_type", [RedReleaseType.SOUNDTRACK, RedReleaseType.COMPILATION, RedReleaseType.ALBUM]
    )
    def test_album_search_without_artist_accepts_a_release_type(self, release_type: RedReleaseType) -> None:
        adhoc = AdhocSearch(release="Pulp Fiction", release_type=release_type)
        assert adhoc.artist is None
        assert adhoc.get_human_readable_artist_str() is None
        assert adhoc.entity_type == EntityType.ALBUM

    @pytest.mark.parametrize(
        "kwargs, expected_message",
        [
            pytest.param({"release": "Pulp Fiction"}, "requires a 'release_type'", id="album-no-release-type"),
            pytest.param({"track": "Misirlou"}, "A track search requires an 'artist'", id="track"),
            pytest.param(
                {"track": "Misirlou", "release_type": RedReleaseType.SOUNDTRACK},
                "A track search requires an 'artist'",
                id="track-with-release-type",
            ),
            *[
                pytest.param(
                    {"release": "Pulp Fiction", "release_type": release_type},
                    f"'{release_type.name}' names a role relative to an artist",
                    id=f"artist-role-{release_type.name}",
                )
                for release_type in (
                    RedReleaseType.PRODUCED_BY,
                    RedReleaseType.COMPOSITION,
                    RedReleaseType.REMIXED_BY,
                    RedReleaseType.GUEST_APPEARANCE,
                )
            ],
        ],
    )
    def test_search_without_artist_rejected(self, kwargs: dict, expected_message: str) -> None:
        with pytest.raises(ValidationError, match=re.escape(expected_message)):
            AdhocSearch(**kwargs)

    def test_artist_role_release_type_accepted_with_artist(self) -> None:
        adhoc = AdhocSearch(artist="Fake Artist", release="x", release_type=RedReleaseType.GUEST_APPEARANCE)
        assert adhoc.release_type == RedReleaseType.GUEST_APPEARANCE

    def test_encoded_artist_str_without_artist_raises(self) -> None:
        adhoc = AdhocSearch(release="Pulp Fiction", release_type=RedReleaseType.SOUNDTRACK)
        with pytest.raises(ValueError, match="Cannot get the artist of an ad-hoc search without one."):
            _ = adhoc.encoded_artist_str

    def test_lfm_entity_url_without_artist_is_none(self) -> None:
        assert AdhocSearch(release="Pulp Fiction", release_type=RedReleaseType.SOUNDTRACK).lfm_entity_url is None

    @pytest.mark.parametrize(
        "release_type", [RedReleaseType.COMPILATION, RedReleaseType.LIVE_ALBUM, RedReleaseType.UNKNOWN]
    )
    def test_track_search_rejects_a_non_origin_release_type(self, release_type: RedReleaseType) -> None:
        with pytest.raises(ValidationError, match="A track search only considers album, EP, single and soundtrack"):
            AdhocSearch(artist="foo", track="bar", release_type=release_type)
        AdhocSearch(artist="foo", release="baz", release_type=release_type)  # an album search accepts any type

    @pytest.mark.parametrize(
        "release_type",
        [RedReleaseType.ALBUM, RedReleaseType.EP, RedReleaseType.SINGLE, RedReleaseType.SOUNDTRACK, None],
    )
    def test_track_search_accepts_an_origin_release_type(self, release_type: RedReleaseType | None) -> None:
        assert AdhocSearch(artist="foo", track="bar", release_type=release_type).release_type == release_type

    @pytest.mark.parametrize(
        "release, track, expected_entity_type, expected_entity",
        [
            ("Some Album", None, EntityType.ALBUM, "Some Album"),
            (None, "Some Track", EntityType.TRACK, "Some Track"),
            # When both are present, the release takes precedence and it is treated as an album search.
            ("Some Album", "Some Track", EntityType.ALBUM, "Some Album"),
        ],
    )
    def test_entity_type_and_entity(
        self, release: str | None, track: str | None, expected_entity_type: EntityType, expected_entity: str
    ) -> None:
        adhoc = AdhocSearch(artist="Some Artist", release=release, track=track)
        assert adhoc.entity_type == expected_entity_type
        assert adhoc.get_human_readable_entity_str() == expected_entity

    def test_human_readable_artist(self) -> None:
        assert AdhocSearch(artist="Fake Artist", release="x").get_human_readable_artist_str() == "Fake Artist"

    def test_encoded_strings(self) -> None:
        adhoc = AdhocSearch(artist="Fake Artist", release="Fake Album")
        assert adhoc.encoded_artist_str == "Fake+Artist"
        assert adhoc.encoded_entity_str == "Fake+Album"

    @pytest.mark.parametrize(
        "release, track, expected_url",
        [
            ("Fake Album", None, "https://www.last.fm/music/Fake+Artist/Fake+Album"),
            (None, "Fake Track", "https://www.last.fm/music/Fake+Artist/_/Fake+Track"),
        ],
    )
    def test_lfm_entity_url(self, release: str | None, track: str | None, expected_url: str) -> None:
        adhoc = AdhocSearch(artist="Fake Artist", release=release, track=track)
        assert adhoc.lfm_entity_url == expected_url

    def test_get_human_track_str_for_track(self) -> None:
        assert AdhocSearch(artist="x", track="My Track").get_human_readable_track_str() == "My Track"

    def test_get_human_track_str_for_album_raises(self) -> None:
        with pytest.raises(ValueError, match=re.escape("Cannot get track name from an album ad-hoc search.")):
            AdhocSearch(artist="x", release="My Album").get_human_readable_track_str()

    def test_get_user_search_kwargs_empty_when_unset(self) -> None:
        assert AdhocSearch(artist="x", release="y").get_user_search_kwargs() == {}

    def test_get_user_search_kwargs_all_set(self) -> None:
        adhoc = AdhocSearch(
            artist="x",
            release="y",
            release_type=RedReleaseType.ALBUM,
            release_year=1996,
            record_label="Get On Down",
            catalog_number="58 010",
        )
        kwargs = adhoc.get_user_search_kwargs()
        # Values are the raw strings: they are compared against RED group fields client-side, not sent as URL params.
        assert kwargs == {
            RED_PARAM_RELEASE_TYPE: RedReleaseType.ALBUM.value,
            RED_PARAM_RELEASE_YEAR: 1996,
            RED_PARAM_RECORD_LABEL: "Get On Down",
            RED_PARAM_CATALOG_NUMBER: "58 010",
        }
