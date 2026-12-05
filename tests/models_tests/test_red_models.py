from typing import Any

import pytest

from plastered.models.red_models import CdOnlyExtras, PriorSnatch, RedFormat, RedUserDetails, ReleaseEntry, TorrentEntry
from plastered.models.types import EncodingEnum, FormatEnum, MediaEnum, RedReleaseType


@pytest.mark.parametrize(
    "other, expected",
    [
        ("not-right-type", False),
        (RedFormat(format=FormatEnum.FLAC, encoding=EncodingEnum.TWO_FOUR_BIT_LOSSLESS, media=MediaEnum.WEB), False),
        (RedFormat(format=FormatEnum.MP3, encoding=EncodingEnum.MP3_V0, media=MediaEnum.WEB), True),
    ],
)
def test_red_format_eq(other: Any, expected: bool) -> None:
    test_instance = RedFormat(format=FormatEnum.MP3, encoding=EncodingEnum.MP3_V0, media=MediaEnum.WEB)
    actual = test_instance.__eq__(other)
    assert actual == expected, f"Expected {test_instance}.__eq__(other={other}) to be {expected}, but got {actual}"


@pytest.mark.parametrize(
    "te, expected_cd_only_extras",
    [
        (
            TorrentEntry(
                torrent_id=69420,
                media="WEB",
                format="FLAC",
                encoding="24bit Lossless",
                size=69420,
                scene=False,
                trumpable=False,
                has_snatched=False,
                has_log=False,
                log_score=0,
                has_cue=False,
                can_use_token=False,
                reported=None,
                lossy_web=None,
                lossy_master=None,
            ),
            None,
        ),
        (
            TorrentEntry(
                torrent_id=69420,
                media="CD",
                format="FLAC",
                encoding="Lossless",
                size=69420,
                scene=False,
                trumpable=False,
                has_snatched=False,
                has_log=True,
                log_score=100,
                has_cue=True,
                can_use_token=False,
                reported=None,
                lossy_web=None,
                lossy_master=None,
            ),
            CdOnlyExtras(log=100, has_cue=True),
        ),
    ],
)
def test_torrent_entry_cd_only_extras_constructor(
    te: TorrentEntry, expected_cd_only_extras: "CdOnlyExtras | None"
) -> None:
    actual_cd_only_extras = te.red_format.cd_only_extras
    assert actual_cd_only_extras == expected_cd_only_extras, (
        f"Expected cd_only_extras to be '{expected_cd_only_extras}', but got '{actual_cd_only_extras}'"
    )


def test_torrent_entry_get_permalink_url() -> None:
    mock_tid = 69420
    expected = "https://redacted.sh/torrents.php?torrentid=69420"
    assert (
        TorrentEntry(
            torrent_id=mock_tid,
            media="CD",
            format="FLAC",
            encoding="Lossless",
            size=69420,
            scene=False,
            trumpable=False,
            has_snatched=False,
            has_log=True,
            log_score=100,
            has_cue=True,
            can_use_token=False,
            reported=None,
            lossy_web=None,
            lossy_master=None,
        ).get_permalink_url()
        == expected
    )


@pytest.mark.parametrize(
    "other, expected",
    [
        ("not-right-type", False),
        (
            TorrentEntry(
                torrent_id=69420,
                media="WEB",
                format="FLAC",
                encoding="Lossless",
                size=69420,
                scene=False,
                trumpable=False,
                has_snatched=False,
                has_log=True,
                log_score=100,
                has_cue=True,
                can_use_token=False,
                reported=None,
                lossy_web=None,
                lossy_master=None,
            ),
            False,
        ),
        (
            TorrentEntry(
                torrent_id=69420,
                media="CD",
                format="FLAC",
                encoding="Lossless",
                size=69420,
                scene=False,
                trumpable=False,
                has_snatched=False,
                has_log=True,
                log_score=100,
                has_cue=True,
                can_use_token=False,
                reported=None,
                lossy_web=None,
                lossy_master=None,
            ),
            True,
        ),
    ],
)
def test_eq(other: Any, expected: bool) -> None:
    test_instance = TorrentEntry(
        torrent_id=69420,
        media="CD",
        format="FLAC",
        encoding="Lossless",
        size=69420,
        scene=False,
        trumpable=False,
        has_snatched=False,
        has_log=True,
        log_score=100,
        has_cue=True,
        can_use_token=False,
        reported=None,
        lossy_web=None,
        lossy_master=None,
    )
    actual = test_instance.__eq__(other)
    assert actual == expected, f"Expected {test_instance}.__eq__(other={other}) to be {expected}, but got {actual}"


@pytest.mark.parametrize(
    "unit, expected, should_fail, exception, exception_msg",
    [
        ("B", 3000000.0, False, None, None),
        ("MB", 3.0, False, None, None),
        ("GB", 0.003, False, None, None),
        ("TB", None, True, ValueError, "Unexpected unit_identifier provided"),
    ],
)
def test_torrent_entry_get_size(
    unit: str, expected: float | None, should_fail: bool, exception: Exception | None, exception_msg: str | None
) -> None:
    mock_size_bytes = 3000000.0
    test_instance = TorrentEntry(
        torrent_id=69420,
        media="CD",
        format="FLAC",
        encoding="Lossless",
        size=mock_size_bytes,
        scene=False,
        trumpable=False,
        has_snatched=False,
        has_log=True,
        log_score=100,
        has_cue=True,
        can_use_token=False,
        reported=None,
        lossy_web=None,
        lossy_master=None,
    )
    if should_fail:
        with pytest.raises(exception, match=exception_msg):
            test_instance.get_size(unit=unit)
    else:
        actual = test_instance.get_size(unit=unit)
        assert actual == expected, f"Expected get_size(unit='{unit}') to return {expected}, but got {actual}"


def test_torrent_entry_get_red_format() -> None:
    test_instance = TorrentEntry(
        torrent_id=69420,
        media="CD",
        format="FLAC",
        encoding="Lossless",
        size=666000,
        scene=False,
        trumpable=False,
        has_snatched=False,
        has_log=True,
        log_score=100,
        has_cue=True,
        can_use_token=False,
        reported=None,
        lossy_web=None,
        lossy_master=None,
    )
    expected_red_format = RedFormat(
        format=FormatEnum.FLAC,
        encoding=EncodingEnum.LOSSLESS,
        media=MediaEnum.CD,
        cd_only_extras=CdOnlyExtras(log=100, has_cue=True),
    )
    actual_red_format = test_instance.red_format
    assert actual_red_format == expected_red_format, (
        f"Expected test_instance.get_red_format() to be '{str(expected_red_format)}', but got '{str(actual_red_format)}'"
    )


def test_release_entry_from_artist_torrent_group_json_blob(mock_red_artist_response: dict[str, Any]) -> None:
    mock_json = mock_red_artist_response["response"]["torrentgroup"][0]
    actual = ReleaseEntry.from_artist_torrent_group_json_blob(json_blob=mock_json)
    assert isinstance(actual, ReleaseEntry)
    assert actual.group_id == mock_json["groupId"]
    # The HTML-escaped group name ("&#39;") is unescaped on construction.
    assert actual.group_name == "Much Against Everyone's Advice"
    assert actual.group_year == 1998
    assert actual.release_type == RedReleaseType.ALBUM
    # Group-level and per-torrent remaster labels/catalogue-numbers are all gathered (empty strings dropped).
    assert actual.record_labels == frozenset({"PIAS", "PIAS Recordings"})
    assert actual.catalogue_numbers == frozenset({"BIAS 360", "PIASB 010CD"})
    # The AAC torrent has no supported-format mapping and is skipped rather than failing the group; the surviving
    # torrents are ordered best-seeded-first (CD id 1131958 has 33 seeders vs the WEB torrent's 2).
    assert [te.torrent_id for te in actual.get_torrent_entries()] == [1131958, 4717421]
    assert [te.seeders for te in actual.get_torrent_entries()] == [33, 2]


def test_release_entry_from_artist_torrent_group_unescapes_labels_and_catalogue_numbers() -> None:
    """Label/catalogue-number fields are HTML-escaped in RED's payloads and must be unescaped for ranking."""
    mock_json = {
        "groupId": 1,
        "groupName": "Some Album",
        "groupYear": 2001,
        "groupRecordLabel": "R&amp;S Records",
        "groupCatalogueNumber": "RS&amp;X 1",
        "releaseType": 1,
        "torrent": [],
    }
    actual = ReleaseEntry.from_artist_torrent_group_json_blob(json_blob=mock_json)
    assert actual.record_labels == frozenset({"R&S Records"})
    assert actual.catalogue_numbers == frozenset({"RS&X 1"})


def test_release_entry_from_artist_torrent_group_unknown_release_type(mock_red_artist_response: dict[str, Any]) -> None:
    """An unmapped RED releaseType id degrades to UNKNOWN instead of failing the group."""
    mock_json = dict(mock_red_artist_response["response"]["torrentgroup"][1])
    mock_json["releaseType"] = 9999
    actual = ReleaseEntry.from_artist_torrent_group_json_blob(json_blob=mock_json)
    assert actual.release_type == RedReleaseType.UNKNOWN


def test_release_entry_from_browse_group_json_blob(mock_red_browse_response: dict[str, Any]) -> None:
    mock_json = mock_red_browse_response["response"]["results"][0]
    actual = ReleaseEntry.from_browse_group_json_blob(json_blob=mock_json)
    assert actual.group_id == 72061
    assert actual.group_name == "Pulp Fiction: Music From the Motion Picture"
    assert actual.group_year == 1994
    # The browse endpoint names the release type rather than giving its id.
    assert actual.release_type == RedReleaseType.SOUNDTRACK
    assert actual.record_labels == frozenset()
    # Per-torrent remaster catalogue numbers are gathered and unescaped (empty strings dropped).
    assert actual.catalogue_numbers == frozenset({"MCAD-11103", "B0020&1"})
    # The AAC torrent is skipped; the rest are ordered best-seeded-first and keyed by `torrentId`.
    assert [te.torrent_id for te in actual.get_torrent_entries()] == [1501002, 1501001]
    assert [te.seeders for te in actual.get_torrent_entries()] == [45, 12]


def test_release_entry_from_browse_group_unescapes_group_name(mock_red_browse_response: dict[str, Any]) -> None:
    mock_json = mock_red_browse_response["response"]["results"][1]
    actual = ReleaseEntry.from_browse_group_json_blob(json_blob=mock_json)
    assert actual.group_name == "Pulp Fiction (Collector's Edition)"
    assert [te.torrent_id for te in actual.get_torrent_entries()] == [1501004]


@pytest.mark.parametrize(
    "raw_release_type, expected",
    [
        ("Album", RedReleaseType.ALBUM),
        ("Soundtrack", RedReleaseType.SOUNDTRACK),
        ("EP", RedReleaseType.EP),
        ("Live album", RedReleaseType.LIVE_ALBUM),
        ("DJ Mix", RedReleaseType.DJ_MIX),
        ("Concert Recording", RedReleaseType.CONCERT_RECORDING),
        ("Some New Type", RedReleaseType.UNKNOWN),
        ("7", RedReleaseType.COMPILATION),
        (3, RedReleaseType.SOUNDTRACK),
        (9999, RedReleaseType.UNKNOWN),
        (None, RedReleaseType.UNKNOWN),
    ],
)
def test_release_entry_from_browse_group_release_type(raw_release_type: Any, expected: RedReleaseType) -> None:
    mock_json = {"groupId": 1, "groupName": "Some Album", "releaseType": raw_release_type, "torrents": []}
    assert ReleaseEntry.from_browse_group_json_blob(json_blob=mock_json).release_type == expected


def test_torrent_entry_from_browse_torrent_json_blob(mock_red_browse_response: dict[str, Any]) -> None:
    torrent_blob = mock_red_browse_response["response"]["results"][0]["torrents"][0]
    actual = TorrentEntry.from_browse_torrent_json_blob(json_blob=torrent_blob)
    assert actual.torrent_id == 1501001
    assert actual.media == "CD"
    assert actual.has_log is True
    assert actual.log_score == 100
    assert actual.can_use_token is True
    assert actual.seeders == 12


def test_torrent_entry_from_artist_torrent_json_blob_defaults(mock_red_artist_response: dict[str, Any]) -> None:
    """RED-specific torrent keys absent from the artist endpoint's payload default to conservative values."""
    torrent_blobs = mock_red_artist_response["response"]["torrentgroup"][0]["torrent"]
    with_keys = TorrentEntry.from_artist_torrent_json_blob(json_blob=torrent_blobs[0])
    assert with_keys.can_use_token is True
    without_keys = TorrentEntry.from_artist_torrent_json_blob(json_blob=torrent_blobs[1])
    assert without_keys.can_use_token is False
    assert without_keys.trumpable is False
    assert without_keys.has_snatched is False


@pytest.mark.parametrize(
    "mock_initial_buffer_gb, mock_initial_uploaded_gb, mock_initial_downloaded_gb, min_allowed_ratio, expected",
    [
        (0.0, 0.0, 0.0, 0.0, float("inf")),  # ratio floor of 0 disables the cap
        (0.5, 2.0, 1.0, -1.0, float("inf")),  # the -1.0 config default disables the cap regardless of buffer
        (-3.0, 0.2, 4.0, -1.0, float("inf")),  # disabled cap is unlimited even with a negative buffer
        (0.5, 2.0, 1.0, 0.4, 0.5),  # ratio_max_allowed_run_dl := 4.0
        (7.2, 2.0, 1.0, 0.4, 4.0),  # ratio_max_allowed_run_dl := 4.0
        (2.0, 1.0, 1.0, 1.0, 0.0),  # ratio_max_allowed_run_dl := 0.0
        (2.0, 0.2, 4.0, 1.0, 0.0),  # ratio_max_allowed_run_dl := -0.95
    ],
)
def test_red_user_details_calculate_max_download_allowed_gb(
    mock_red_user_details_fn_scoped: RedUserDetails,
    mock_initial_buffer_gb: float,
    mock_initial_uploaded_gb: float,
    mock_initial_downloaded_gb: float,
    min_allowed_ratio: float,
    expected: float,
) -> None:
    mock_red_user_details_fn_scoped._initial_stats.buffer = mock_initial_buffer_gb
    mock_red_user_details_fn_scoped._initial_stats.uploaded = mock_initial_uploaded_gb
    mock_red_user_details_fn_scoped._initial_stats.downloaded = mock_initial_downloaded_gb
    actual = mock_red_user_details_fn_scoped.calculate_max_download_allowed_gb(min_allowed_ratio=min_allowed_ratio)
    assert actual == expected


@pytest.mark.parametrize(
    "mock_snatched_torrents_list, expected",
    [
        ([], dict()),
        (
            [{"artistName": "fake", "name": "faker", "torrentId": 69, "groupId": 420, "torrentSize": 69420}],
            {
                ("fake", "faker"): PriorSnatch(
                    group_id=420, torrent_id=69, red_artist_name="fake", red_release_name="faker", size=69420
                )
            },
        ),
        (
            [
                {"artistName": "fake", "name": "faker", "torrentId": 69, "groupId": 420, "torrentSize": 69420},
                {"artistName": "fakest", "name": "fakerrr", "torrentId": 69, "groupId": 420, "torrentSize": 69420},
            ],
            {
                ("fake", "faker"): PriorSnatch(
                    group_id=420, torrent_id=69, red_artist_name="fake", red_release_name="faker", size=69420
                ),
                ("fakest", "fakerrr"): PriorSnatch(
                    group_id=420, torrent_id=69, red_artist_name="fakest", red_release_name="fakerrr", size=69420
                ),
            },
        ),
    ],
)
def test_red_user_details_snatched_torrents_dict(
    mock_red_user_details_fn_scoped: RedUserDetails,
    mock_snatched_torrents_list: list[dict[str, Any]],
    expected: dict[tuple[str, str], PriorSnatch],
) -> None:
    mock_red_user_details_fn_scoped.snatched_torrents_list = mock_snatched_torrents_list
    actual = mock_red_user_details_fn_scoped._snatched_torrents_dict
    assert actual == expected


@pytest.mark.parametrize(
    "mock_snatched_torrents_dict, mock_artist, mock_release, expected",
    [
        (dict(), "Fake Artist", "Their Release", False),
        ({("some artist", "a release"): None}, "other artist", "different release", False),
        ({("same artist", "a release"): None}, "same artist", "different release", False),
        ({("other artist", "first release"): None}, "other artist", "second release", False),
        ({("some artist", "a release"): None}, "some artist", "a release", True),
        ({("some artist", "a release"): None}, "Some Artist", "A Release", True),
        (
            {("some artist", "a release"): None, ("another artist", "their release"): None},
            "other artist",
            "a release",
            False,
        ),
        (
            {("some artist", "a release"): None, ("another artist", "their release"): None},
            "some artist",
            "their release",
            False,
        ),
        (
            {("some artist", "a release"): None, ("another artist", "their release"): None},
            "some artist",
            "a release",
            True,
        ),
        (
            {("some artist", "a release"): None, ("another artist", "their release"): None},
            "Some Artist",
            "A Release",
            True,
        ),
    ],
)
def test_red_user_details_has_snatched_release(
    mock_red_user_details_fn_scoped: RedUserDetails,
    mock_snatched_torrents_dict: dict[str, Any],
    mock_artist: str,
    mock_release: str,
    expected: bool,
) -> None:
    mock_red_user_details_fn_scoped._snatched_torrents_dict = mock_snatched_torrents_dict
    actual = mock_red_user_details_fn_scoped.has_snatched_release(artist=mock_artist, release=mock_release)
    assert actual == expected


@pytest.mark.parametrize(
    "mock_snatched_torrents_list, expected",
    [([], set()), ([{"torrentId": 69}], {69}), ([{"torrentId": 69}, {"torrentId": 420}], {69, 420})],
)
def test_red_user_details_snatched_tids(
    mock_red_user_details_fn_scoped: RedUserDetails,
    mock_snatched_torrents_list: list[dict[str, Any]],
    expected: set[int],
) -> None:
    mock_red_user_details_fn_scoped.snatched_torrents_list = mock_snatched_torrents_list
    actual = mock_red_user_details_fn_scoped._snatched_tids
    assert actual == expected


@pytest.mark.parametrize(
    "mock_snatched_tids, tid, expected",
    [({}, 69, False), ({69}, 69, True), ({100, 69}, 69, True), ({100, 200, 300}, 5, False)],
)
def test_red_user_details_has_snatched_tid(
    mock_red_user_details_fn_scoped: RedUserDetails, mock_snatched_tids: set[int], tid: int, expected: bool
) -> None:
    mock_red_user_details_fn_scoped._snatched_tids = mock_snatched_tids
    actual = mock_red_user_details_fn_scoped.has_snatched_tid(tid)
    assert actual == expected


@pytest.mark.parametrize("mock_available_fl_tokens, expected", [(-1, False), (0, False), (1, True), (69, True)])
def test_red_user_details_has_fl_tokens(
    mock_red_user_details_fn_scoped: RedUserDetails, mock_available_fl_tokens: int, expected: bool
) -> None:
    mock_red_user_details_fn_scoped.available_fl_tokens = mock_available_fl_tokens
    actual = mock_red_user_details_fn_scoped.has_fl_tokens
    assert actual == expected
