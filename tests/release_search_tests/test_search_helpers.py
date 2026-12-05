from copy import deepcopy
from pathlib import Path
import re
from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from sqlmodel import Session

from plastered.config.app_settings import AppSettings, FormatPreference, get_app_settings
from plastered.db.db_models import SearchRecord, Status, SkipReason
from plastered.models.adhoc_search_models import AdhocSearch
from plastered.models.lfm_models import LFMAlbumInfo
from plastered.models.red_models import CdOnlyExtras, RedFormat, ReleaseEntry, TorrentEntry
from plastered.models.search_item import SearchItem
from plastered.models.types import RedReleaseType
from plastered.release_search.search_helpers import ReleaseGroupMatches, SearchState, _required_search_kwargs
from plastered.models.lfm_models import LFMRec
from plastered.models.types import EntityType as rt
from plastered.utils.constants import (
    RED_PARAM_CATALOG_NUMBER,
    RED_PARAM_RECORD_LABEL,
    RED_PARAM_RELEASE_TYPE,
    RED_PARAM_RELEASE_YEAR,
)
from plastered.models import (
    MBRelease,
    OriginRelease,
    OriginSource,
    SearchStage,
    SearchStepOutcome,
    TorrentMatch,
    TraceStep,
    torrent_label,
)
from plastered.models.types import EncodingEnum as ee
from plastered.models.types import FormatEnum as fe
from plastered.models.types import MediaEnum as me
from plastered.models.red_models import RedUserDetails
from plastered.utils.exceptions import SearchItemException, SearchStateException

# TODO: add remainder of SearchState test cases


@pytest.fixture(scope="function")
def mock_torrent_entry() -> TorrentEntry:
    return TorrentEntry(
        torrent_id=69,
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
    )


def _make_search_state(
    valid_config_raw_data: dict[str, Any], valid_config_filepath: str, search_settings: dict[str, bool]
) -> SearchState:
    """Builds a `SearchState` from the valid example config with the given `red.search` settings applied."""
    mock_settings_data = deepcopy(valid_config_raw_data)
    for raw_k, raw_v in search_settings.items():
        mock_settings_data["red"]["search"][raw_k] = raw_v
    mock_settings_data["src_yaml_filepath"] = Path(valid_config_filepath)
    with patch("plastered.config.app_settings._get_settings_data", return_value=mock_settings_data):
        app_settings = get_app_settings(src_yaml_filepath=Path(valid_config_filepath))
    return SearchState(app_settings=app_settings)


def _group(
    group_id: int,
    group_name: str,
    group_year: int | None = None,
    release_type: RedReleaseType = RedReleaseType.ALBUM,
    record_labels: frozenset[str] = frozenset(),
    catalogue_numbers: frozenset[str] = frozenset(),
) -> ReleaseEntry:
    return ReleaseEntry(
        group_id=group_id,
        group_name=group_name,
        group_year=group_year,
        release_type=release_type,
        record_labels=record_labels,
        catalogue_numbers=catalogue_numbers,
    )


_ALL_SEARCH_FIELDS_DISABLED = {
    "use_release_type": False,
    "use_first_release_year": False,
    "use_record_label": False,
    "use_catalog_number": False,
}


class TestGetCandidateReleaseGroups:
    """Client-side matching of an artist's release groups: title match + type/year filters + label/catno ranking."""

    def _si(self, mock_search_kwargs: dict[str, Any] | None = None, is_manual: bool = False) -> SearchItem:
        initial_info: LFMRec | AdhocSearch = (
            AdhocSearch(artist="Some Artist", release="Some Bad Album")
            if is_manual
            else LFMRec(lfm_artist_str="Some+Artist", lfm_entity_str="Some+Bad+Album", recommendation_type=rt.ALBUM)
        )
        return SearchItem(initial_info=initial_info, _search_kwargs=mock_search_kwargs or {})  # type: ignore[arg-type]

    def test_title_matching_default_mode(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        """Exact (normalization-insensitive) and word-subset group names match; unrelated titles do not."""
        state = _make_search_state(valid_config_raw_data, valid_config_filepath, _ALL_SEARCH_FIELDS_DISABLED)
        exact = _group(1, "Some Bad Album")
        punctuated = _group(2, "Some Bad Album!")
        superset = _group(3, "Some Bad Album (Deluxe Edition)")
        unrelated = _group(4, "A Different Album")
        actual = state.get_candidate_release_groups(
            si=self._si(), release_entries=[unrelated, superset, punctuated, exact]
        )
        # Exact-scored groups first (in listing order), then the word-subset match; the unrelated group is dropped.
        assert [re.group_id for re in actual] == [2, 1, 3]

    def test_title_matching_fuzzy_mode(self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str) -> None:
        """Fuzzy mode additionally accepts near-identical titles and candidate-subset names, ranked below exact."""
        state = _make_search_state(
            valid_config_raw_data, valid_config_filepath, {**_ALL_SEARCH_FIELDS_DISABLED, "fuzzy_search_enabled": True}
        )
        wanted = "Some Bad Album (Deluxe Edition)"
        si = SearchItem(
            initial_info=LFMRec(
                lfm_artist_str="Some+Artist", lfm_entity_str=wanted.replace(" ", "+"), recommendation_type=rt.ALBUM
            )
        )
        exact = _group(1, "Some Bad Album (Deluxe Edition)")
        subset = _group(2, "Some Bad Album")
        near = _group(3, "Some Bad Album (Deluxe Editions)")
        unrelated = _group(4, "Completely Different")
        actual = state.get_candidate_release_groups(si=si, release_entries=[near, subset, unrelated, exact])
        assert [re.group_id for re in actual] == [1, 3, 2]

    def test_fuzzy_disabled_drops_near_matches(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        state = _make_search_state(valid_config_raw_data, valid_config_filepath, _ALL_SEARCH_FIELDS_DISABLED)
        near = _group(1, "Some Bad Albums")  # not an exact/word-subset match
        actual = state.get_candidate_release_groups(si=self._si(), release_entries=[near])
        assert actual == []

    def test_release_type_filter(self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str) -> None:
        state = _make_search_state(
            valid_config_raw_data, valid_config_filepath, {**_ALL_SEARCH_FIELDS_DISABLED, "use_release_type": True}
        )
        album = _group(1, "Some Bad Album", release_type=RedReleaseType.ALBUM)
        single = _group(2, "Some Bad Album", release_type=RedReleaseType.SINGLE)
        si = self._si(mock_search_kwargs={RED_PARAM_RELEASE_TYPE: RedReleaseType.ALBUM.value})
        actual = state.get_candidate_release_groups(si=si, release_entries=[single, album])
        assert [re.group_id for re in actual] == [1]

    def test_release_type_ignored_when_disabled_for_scraper_item(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        state = _make_search_state(valid_config_raw_data, valid_config_filepath, _ALL_SEARCH_FIELDS_DISABLED)
        single = _group(2, "Some Bad Album", release_type=RedReleaseType.SINGLE)
        si = self._si(mock_search_kwargs={RED_PARAM_RELEASE_TYPE: RedReleaseType.ALBUM.value})
        actual = state.get_candidate_release_groups(si=si, release_entries=[single])
        assert [re.group_id for re in actual] == [2]

    def test_year_filter_narrows(self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str) -> None:
        state = _make_search_state(
            valid_config_raw_data,
            valid_config_filepath,
            {**_ALL_SEARCH_FIELDS_DISABLED, "use_first_release_year": True},
        )
        right_year = _group(1, "Some Bad Album", group_year=1998)
        wrong_year = _group(2, "Some Bad Album", group_year=2005)
        si = self._si(mock_search_kwargs={RED_PARAM_RELEASE_YEAR: 1998})
        actual = state.get_candidate_release_groups(si=si, release_entries=[wrong_year, right_year])
        assert [re.group_id for re in actual] == [1]

    def test_year_filter_falls_back_when_it_would_eliminate_all(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        """A year mismatch must narrow the match, never kill it: zero year-matching groups -> yearless candidates."""
        state = _make_search_state(
            valid_config_raw_data,
            valid_config_filepath,
            {**_ALL_SEARCH_FIELDS_DISABLED, "use_first_release_year": True},
        )
        off_by_one = _group(1, "Some Bad Album", group_year=1999)
        si = self._si(mock_search_kwargs={RED_PARAM_RELEASE_YEAR: 1998})
        actual = state.get_candidate_release_groups(si=si, release_entries=[off_by_one])
        assert [re.group_id for re in actual] == [1]

    def test_label_and_catalog_number_rank_but_never_drop(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        state = _make_search_state(
            valid_config_raw_data,
            valid_config_filepath,
            {**_ALL_SEARCH_FIELDS_DISABLED, "use_record_label": True, "use_catalog_number": True},
        )
        label_only = _group(1, "Some Bad Album", record_labels=frozenset({"Fake Label"}))
        label_and_catno = _group(
            2,
            "Some Bad Album",
            record_labels=frozenset({"fake label"}),  # label comparison is case-insensitive
            catalogue_numbers=frozenset({"FL 69420"}),
        )
        no_signals = _group(3, "Some Bad Album")
        si = self._si(mock_search_kwargs={RED_PARAM_RECORD_LABEL: "Fake Label", RED_PARAM_CATALOG_NUMBER: "FL 69420"})
        actual = state.get_candidate_release_groups(si=si, release_entries=[no_signals, label_only, label_and_catno])
        # All three stay (ranking signals never drop a group); best signal match first.
        assert [re.group_id for re in actual] == [2, 1, 3]

    def test_manual_item_uses_all_present_kwargs(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        """Ad-hoc items apply every attribute present on the item even when the scraper config disables them."""
        state = _make_search_state(valid_config_raw_data, valid_config_filepath, _ALL_SEARCH_FIELDS_DISABLED)
        right_year = _group(1, "Some Bad Album", group_year=1998)
        wrong_year = _group(2, "Some Bad Album", group_year=2005)
        # The user-supplied ad-hoc field is seeded into the item's search kwargs by SearchItem.__post_init__.
        si = SearchItem(initial_info=AdhocSearch(artist="Some Artist", release="Some Bad Album", release_year=1998))
        actual = state.get_candidate_release_groups(si=si, release_entries=[wrong_year, right_year])
        assert [re.group_id for re in actual] == [1]


def _make_te(fmt: str, encoding: str, media: str, size_gb: float, tid: int = 1) -> TorrentEntry:
    """Build a `TorrentEntry` (with its derived `red_format`) of a given format/encoding/media and size (GB)."""
    return TorrentEntry(
        torrent_id=tid,
        media=media,
        format=fmt,
        encoding=encoding,
        size=size_gb * 1e9,
        scene=False,
        trumpable=False,
        has_snatched=False,
        has_log=False,
        log_score=0,
        has_cue=False,
        can_use_token=False,
    )


def _release_entry(torrent_entries: list[TorrentEntry]) -> ReleaseEntry:
    return ReleaseEntry(
        group_id=69, group_name="Some Album", release_type=RedReleaseType.ALBUM, torrent_entries=torrent_entries
    )


# Preferences: highest priority first.
_FLAC_24_WEB = FormatPreference(format=fe.FLAC, encoding=ee.TWO_FOUR_BIT_LOSSLESS, media=me.WEB)
_FLAC_LL_CD = FormatPreference(
    format=fe.FLAC, encoding=ee.LOSSLESS, media=me.CD, cd_only_extras=CdOnlyExtras(log=100, has_cue=True)
)
_FLAC_24_SACD = FormatPreference(format=fe.FLAC, encoding=ee.TWO_FOUR_BIT_LOSSLESS, media=me.SACD)


@pytest.mark.parametrize(
    "prefs, release_entries_factory, max_size_gb, expected_tid, expected_above_max",
    [
        # Highest-priority preference wins even when its torrent isn't first in the browse results.
        pytest.param(
            [_FLAC_24_WEB, _FLAC_LL_CD],
            lambda: (
                [_release_entry([_make_te("FLAC", "Lossless", "CD", 10.0, tid=1)])]
                + [_release_entry([_make_te("FLAC", "24bit Lossless", "WEB", 5.0, tid=2)])]
            ),
            50.0,
            2,
            False,
            id="highest-priority-pref-wins",
        ),
        # Top preference absent -> fall through to a lower preference's match.
        pytest.param(
            [_FLAC_24_SACD, _FLAC_LL_CD],
            lambda: [_release_entry([_make_te("FLAC", "Lossless", "CD", 10.0, tid=3)])],
            50.0,
            3,
            False,
            id="falls-through-to-lower-pref",
        ),
        # A format-matching torrent exists but is above the size limit -> no match, above_max flagged.
        pytest.param(
            [_FLAC_24_WEB],
            lambda: [_release_entry([_make_te("FLAC", "24bit Lossless", "WEB", 100.0, tid=4)])],
            50.0,
            None,
            True,
            id="format-match-above-max-size",
        ),
        # No torrent matches any preference's format -> no match, above_max not flagged.
        pytest.param(
            [_FLAC_24_WEB],
            lambda: [_release_entry([_make_te("MP3", "320", "WEB", 1.0, tid=5)])],
            50.0,
            None,
            False,
            id="no-format-match",
        ),
        # Within one preference, an oversized candidate is skipped in favor of a later size-acceptable one.
        pytest.param(
            [_FLAC_24_WEB],
            lambda: [
                _release_entry(
                    [
                        _make_te("FLAC", "24bit Lossless", "WEB", 100.0, tid=6),
                        _make_te("FLAC", "24bit Lossless", "WEB", 5.0, tid=7),
                    ]
                )
            ],
            50.0,
            7,
            False,
            id="prefers-size-acceptable-within-pref",
        ),
        # No browse results at all.
        pytest.param([_FLAC_24_WEB], list, 50.0, None, False, id="empty-results"),
    ],
)
def test_select_best_torrent(
    valid_app_settings: AppSettings,
    prefs: list[FormatPreference],
    release_entries_factory: Any,
    max_size_gb: float,
    expected_tid: int | None,
    expected_above_max: bool,
) -> None:
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._red_format_preferences = prefs
    search_state._max_size_gb = max_size_gb
    match = search_state.select_best_torrent(release_entries=release_entries_factory())
    if expected_tid is None:
        assert match.torrent_entry is None
    else:
        assert match.torrent_entry is not None
        assert match.torrent_entry.torrent_id == expected_tid
    assert match.above_max_size_found is expected_above_max


@pytest.mark.parametrize(
    "is_manual, require_mbid, expected",
    [(False, False, False), (False, True, True), (True, False, True), (True, True, True)],
)
def test_mb_resolution_would_be_used(
    valid_app_settings: AppSettings, is_manual: bool, require_mbid: bool, expected: bool
) -> None:
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._require_mbid_resolution = require_mbid
    si = MagicMock(spec=SearchItem)
    type(si).is_manual = PropertyMock(return_value=is_manual)
    type(si).top_origin = PropertyMock(return_value=None)
    assert search_state.mb_resolution_would_be_used(si=si) is expected


@pytest.mark.parametrize(
    "skip_prior_snatches, mock_has_snatched_release, expected",
    [(False, False, None), (False, True, None), (True, False, None), (True, True, SkipReason.ALREADY_SNATCHED)],
)
def test_pre_search_rule_skip_prior_snatch(
    valid_app_settings: AppSettings,
    skip_prior_snatches: bool,
    mock_has_snatched_release: bool,
    expected: SkipReason | None,
) -> None:
    si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM))
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._red_user_details = MagicMock(
        name="_red_user_details.has_snatched_release", create=True, return_value=mock_has_snatched_release
    )
    search_state._red_user_details.has_snatched_release.return_value = mock_has_snatched_release
    search_state._skip_prior_snatches = skip_prior_snatches
    actual = search_state._pre_mbid_reso_rule_not_previously_snatched(si=si)
    assert actual == expected


def test_pre_search_rule_skip_prior_snatch_uses_resolved_release_name(valid_app_settings: AppSettings) -> None:
    """
    Regression: the prior-snatch check must compare the (resolved) release name, not a track's name. For a track,
    initial_info.get_human_readable_entity_str() is the track name, while release_name is the origin-release name.
    """
    si = SearchItem(initial_info=AdhocSearch(artist="Queen", track="Bohemian Rhapsody"))
    si.release_name = "A Night at the Opera"  # as set by track resolution earlier in the chain
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._red_user_details = MagicMock()
    search_state._red_user_details.has_snatched_release.return_value = False
    search_state._skip_prior_snatches = True

    search_state._pre_mbid_reso_rule_not_previously_snatched(si=si)

    search_state._red_user_details.has_snatched_release.assert_called_once_with(
        artist="Queen", release="A Night at the Opera"
    )


def test_pre_search_rule_skip_prior_snatch_without_artist(valid_app_settings: AppSettings) -> None:
    """An artist-less search skips the name-based check; its snatch is deduped by torrent ID after the RED match."""
    si = SearchItem(initial_info=AdhocSearch(release="Pulp Fiction", release_type=RedReleaseType.SOUNDTRACK))
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._red_user_details = MagicMock()
    search_state._red_user_details.has_snatched_release.return_value = True
    search_state._skip_prior_snatches = True
    assert search_state._pre_mbid_reso_rule_not_previously_snatched(si=si) is None
    assert search_state._previously_snatched_release(si=si, release_name="Pulp Fiction") is False
    search_state._red_user_details.has_snatched_release.assert_not_called()


def test_pre_search_rule_skip_prior_snatch_user_details_not_initialized(valid_app_settings: AppSettings) -> None:
    si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM))
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._red_user_details = None
    with pytest.raises(SearchStateException, match=re.escape("Red User Details not initialized")):
        _ = search_state._pre_mbid_reso_rule_not_previously_snatched(si=si)


@pytest.mark.parametrize("initialized, expected", [(False, False), (True, True)])
def test_red_user_details_is_initialized(valid_app_settings: AppSettings, initialized: bool, expected: bool) -> None:
    search_state = SearchState(app_settings=valid_app_settings)
    if initialized:
        search_state._red_user_details = MagicMock(spec=RedUserDetails)
    actual = search_state.red_user_details_is_initialized()
    assert actual == expected


def test_set_search_state_red_user_details(
    valid_app_settings: AppSettings, no_snatch_user_details: RedUserDetails
) -> None:
    expected_max_dl = 6.942
    search_state = SearchState(app_settings=valid_app_settings)
    with patch.object(
        RedUserDetails, "calculate_max_download_allowed_gb", return_value=expected_max_dl
    ) as rud_calc_method:
        search_state.set_red_user_details(red_user_details=no_snatch_user_details)
        assert search_state._max_download_allowed_gb == expected_max_dl
        assert search_state._red_user_details is no_snatch_user_details
        rud_calc_method.assert_called_once_with(min_allowed_ratio=valid_app_settings.red.snatches.min_allowed_ratio)


def test_search_state_init_with_user_details_computes_download_cap(
    valid_app_settings: AppSettings, no_snatch_user_details: RedUserDetails
) -> None:
    """
    Regression test: a `SearchState` constructed with already-fetched `RedUserDetails` (the reused-`ReleaseSearcher`
    path, i.e. every run after the first) must compute `_max_download_allowed_gb` just like the
    `set_red_user_details` path — previously it stayed at 0.0 and every candidate snatch was skipped as
    MIN_RATIO_LIMIT.
    """
    expected_max_dl = 6.942
    with patch.object(
        RedUserDetails, "calculate_max_download_allowed_gb", return_value=expected_max_dl
    ) as rud_calc_method:
        search_state = SearchState(app_settings=valid_app_settings, red_user_details=no_snatch_user_details)
        assert search_state._max_download_allowed_gb == expected_max_dl
        assert search_state._red_user_details is no_snatch_user_details
        rud_calc_method.assert_called_once_with(min_allowed_ratio=valid_app_settings.red.snatches.min_allowed_ratio)


@pytest.mark.parametrize(
    "require_mbid_resolution, has_required_fields, expected",
    [
        (False, False, None),
        (False, True, None),
        (True, False, SkipReason.UNRESOLVED_REQUIRED_SEARCH_FIELDS),
        (True, True, None),
    ],
)
def test_post_mbid_reso_rule_has_required_fields(
    valid_app_settings: AppSettings,
    require_mbid_resolution: bool,
    has_required_fields: bool,
    expected: SkipReason | None,
) -> None:
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._require_mbid_resolution = require_mbid_resolution
    with patch.object(
        SearchItem, "search_kwargs_has_all_required_fields", return_value=has_required_fields
    ) as mock_si_method:
        si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM))
        actual = search_state.post_mbid_reso_rule_has_required_fields(si=si)
        assert actual == expected
        if require_mbid_resolution:
            mock_si_method.assert_called_once()


@pytest.mark.parametrize(
    "lfm_request_failed, mb_request_failed, expected",
    [
        (False, False, SkipReason.UNRESOLVED_REQUIRED_SEARCH_FIELDS),
        (True, False, SkipReason.LFM_REQUEST_FAILURE),
        (False, True, SkipReason.MB_REQUEST_FAILURE),
        (True, True, SkipReason.LFM_REQUEST_FAILURE),  # LFM resolves earlier in the chain, so it wins the attribution
    ],
)
def test_post_mbid_reso_rule_attributes_request_failures(
    valid_app_settings: AppSettings, lfm_request_failed: bool, mb_request_failed: bool, expected: SkipReason
) -> None:
    """Missing required fields are attributed to a failed LFM/MB request when one occurred during resolution."""
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._require_mbid_resolution = True
    with patch.object(SearchItem, "search_kwargs_has_all_required_fields", return_value=False):
        si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM))
        si.lfm_request_failed = lfm_request_failed
        si.mb_request_failed = mb_request_failed
        assert search_state.post_mbid_reso_rule_has_required_fields(si=si) == expected


@pytest.mark.parametrize(
    "found_red_match, above_max_size_found, expected",
    [(False, True, SkipReason.ABOVE_MAX_ALLOWED_SIZE), (False, False, SkipReason.NO_MATCH_FOUND), (True, False, None)],
)
def test_post_red_search_rule_found_match_with_allowed_size(
    valid_app_settings: AppSettings, found_red_match: bool, above_max_size_found: bool, expected: SkipReason | None
) -> None:
    search_state = SearchState(app_settings=valid_app_settings)
    with patch.object(SearchItem, "found_red_match", return_value=found_red_match) as mock_si_method:
        si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM))
        si.above_max_size_te_found = above_max_size_found
        actual = search_state.post_red_search_rule_found_match_with_allowed_size(si=si)
        assert actual == expected
        mock_si_method.assert_called_once()


@pytest.mark.parametrize(
    "mock_tids_to_snatch, mock_pre_snatched, expected",
    [([], False, None), ([69], False, SkipReason.DUPE_OF_ANOTHER_REC), ([], True, SkipReason.ALREADY_SNATCHED)],
)
def test_post_search_rule_dupe_snatch(
    valid_app_settings: AppSettings,
    mock_torrent_entry: TorrentEntry,
    no_snatch_user_details: RedUserDetails,
    mock_tids_to_snatch: set[int],
    mock_pre_snatched: bool,
    expected: SkipReason | None,
) -> None:
    with patch.object(RedUserDetails, "has_snatched_tid", return_value=mock_pre_snatched) as mock_rud_has_snatched:
        si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM))
        si.torrent_entry = mock_torrent_entry
        search_state = SearchState(app_settings=valid_app_settings)
        search_state._tids_to_snatch = mock_tids_to_snatch
        search_state._red_user_details = no_snatch_user_details
        actual = search_state._post_red_search_rule_not_dupe_snatch(si=si)
        assert actual == expected
        if expected == SkipReason.ALREADY_SNATCHED:
            mock_rud_has_snatched.assert_called_once()


def test_post_search_rule_dupe_snatch_user_details_not_initialized(valid_app_settings: AppSettings) -> None:
    si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM))
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._red_user_details = None
    with pytest.raises(SearchStateException, match=re.escape("Red user details not initialized")):
        _ = search_state._post_red_search_rule_not_dupe_snatch(si=si)


def test_post_search_rule_dupe_snatch_no_torrent_entry(
    valid_app_settings: AppSettings, no_snatch_user_details: RedUserDetails
) -> None:
    si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM), torrent_entry=None)
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._red_user_details = no_snatch_user_details
    with pytest.raises(SearchItemException, match=re.escape("SearchItem instance has not torrent_entry")):
        _ = search_state._post_red_search_rule_not_dupe_snatch(si=si)


@pytest.mark.parametrize("mock_exc_name", [None, "FakeException"])
def test_add_snatch_final_status_row(
    valid_app_settings: AppSettings, mock_torrent_entry: TorrentEntry, mock_exc_name: str
) -> None:
    si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM))
    si.torrent_entry = mock_torrent_entry
    with (
        patch.object(SearchState, "_add_failed_snatch_row") as mock_add_failed_snatch_row,
        patch.object(SearchState, "_add_grabbed_row") as mock_add_grabbed_row,
    ):
        search_state = SearchState(app_settings=valid_app_settings)
        search_state.add_snatch_final_status_row(
            si=si, snatched_with_fl=True, snatch_path="/fake/path", exc_name=mock_exc_name
        )
        if mock_exc_name:
            mock_add_failed_snatch_row.assert_called_once_with(si=si, exc_name=mock_exc_name)
            mock_add_grabbed_row.assert_not_called()
        else:
            mock_add_failed_snatch_row.assert_not_called()
            mock_add_grabbed_row.assert_called_once_with(si=si, snatch_path="/fake/path", snatched_with_fl=True)


def test_add_search_item_to_snatch(valid_app_settings: AppSettings, mock_torrent_entry: TorrentEntry) -> None:
    si = SearchItem(
        initial_info=LFMRec("a", "e", rt.ALBUM), above_max_size_te_found=False, torrent_entry=mock_torrent_entry
    )
    search_state = SearchState(app_settings=valid_app_settings)
    assert len(search_state._search_items_to_snatch) == 0, (
        "Expect initial search state to have 0 items in to_snatch list"
    )
    assert len(search_state._tids_to_snatch) == 0, "Expect initial search state to have 0 items in _tids_to_snatch"
    search_state.add_search_item_to_snatch(si=si)
    assert search_state._search_items_to_snatch == [si]
    assert search_state._tids_to_snatch == set([si.torrent_entry.torrent_id])  # type: ignore[union-attr]


def test_get_search_items_to_snatch_hit_size_limit(
    valid_app_settings: AppSettings, mock_torrent_entry: TorrentEntry
) -> None:
    mock_items_to_snatch = [
        SearchItem(
            initial_info=LFMRec("a", "e", rt.ALBUM), above_max_size_te_found=False, torrent_entry=mock_torrent_entry
        )
    ]
    with patch.object(SearchState, "_add_skipped_snatch_row") as mock_add_skipped_snatch_row_fn:
        search_state = SearchState(app_settings=valid_app_settings)
        search_state._max_download_allowed_gb = mock_torrent_entry.get_size("GB") / 2.0
        search_state._search_items_to_snatch = mock_items_to_snatch
        actual = search_state.get_search_items_to_snatch()
        assert actual == []
        mock_add_skipped_snatch_row_fn.assert_called_once_with(
            si=mock_items_to_snatch[0], reason=SkipReason.MIN_RATIO_LIMIT
        )


def test_get_search_items_to_snatch_manual_run(valid_app_settings: AppSettings) -> None:
    search_state = SearchState(app_settings=valid_app_settings)
    mock_si = SearchItem(initial_info=AdhocSearch(artist="fake", release="faker"))
    search_state._manual_search_item_to_snatch = mock_si
    actual = search_state.get_search_items_to_snatch(manual_run=True)
    assert isinstance(actual, list)
    assert len(actual) == 1
    assert actual[0] is mock_si


def test_get_search_items_to_snatch_manual_run_none(valid_app_settings: AppSettings) -> None:
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._manual_search_item_to_snatch = None
    actual = search_state.get_search_items_to_snatch(manual_run=True)
    assert isinstance(actual, list)
    assert len(actual) == 0


@pytest.mark.parametrize(
    "cum_size, te_size, max_size, expected",
    [
        (0.0, 1.0, 1.5, 1.0),
        (0.0, 2.0, 1.5, -1.0),
        (1.0, 0.25, 1.5, 0.25),
        (1.25, 0.25, 1.5, 0.25),
        (1.25, 0.26, 1.5, -1.0),
    ],
)
def test_te_size_acceptable(
    valid_app_settings: AppSettings,
    mock_torrent_entry: TorrentEntry,
    cum_size: float,
    te_size: float,
    max_size: float,
    expected: float,
) -> None:
    with patch.object(SearchState, "_add_skipped_snatch_row") as mock_add_skipped_snatch_row_fn:
        ss = SearchState(app_settings=valid_app_settings)
        si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM))
        mock_torrent_entry.size = te_size * 1e9
        si.torrent_entry = mock_torrent_entry
        ss._max_download_allowed_gb = max_size
        actual = ss._te_size_acceptable(cumulative_dl_size_gb=cum_size, si=si)
        assert actual == expected
        if expected < 0:
            mock_add_skipped_snatch_row_fn.assert_called_once_with(si=si, reason=SkipReason.MIN_RATIO_LIMIT)


def test_artist_release_groups_cache_roundtrip(valid_app_settings: AppSettings) -> None:
    """The run-scoped artist cache: miss -> None, then the cached listing (case-insensitively keyed) is returned."""
    state = SearchState(app_settings=valid_app_settings)
    assert state.get_cached_artist_release_groups(artist_name="Some Artist") is None
    cached_entries = [_group(1, "Some Album")]
    state.cache_artist_release_groups(artist_name="Some Artist", release_entries=cached_entries)
    assert state.get_cached_artist_release_groups(artist_name="Some Artist") is cached_entries
    assert state.get_cached_artist_release_groups(artist_name="some artist") is cached_entries
    assert state.get_cached_artist_release_groups(artist_name="Another Artist") is None


def test_artist_release_groups_cache_stores_empty_listing(valid_app_settings: AppSettings) -> None:
    """An empty listing (artist unknown to RED) is a cacheable result, distinct from a not-yet-fetched miss."""
    state = SearchState(app_settings=valid_app_settings)
    state.cache_artist_release_groups(artist_name="No Such Artist", release_entries=[])
    assert state.get_cached_artist_release_groups(artist_name="No Such Artist") == []


def test_artist_release_groups_cache_is_per_state_instance(valid_app_settings: AppSettings) -> None:
    """Each run builds a fresh `SearchState`, so a new state starts with an empty cache."""
    first_state = SearchState(app_settings=valid_app_settings)
    first_state.cache_artist_release_groups(artist_name="Some Artist", release_entries=[_group(1, "Some Album")])
    second_state = SearchState(app_settings=valid_app_settings)
    assert second_state.get_cached_artist_release_groups(artist_name="Some Artist") is None


@pytest.mark.parametrize(
    "use_release_type, use_first_release_year, expected",
    [
        (False, False, set()),
        (False, True, {RED_PARAM_RELEASE_YEAR}),
        (True, False, {RED_PARAM_RELEASE_TYPE}),
        (True, True, {RED_PARAM_RELEASE_TYPE, RED_PARAM_RELEASE_YEAR}),
    ],
)
def test_required_search_kwargs(use_release_type: bool, use_first_release_year: bool, expected: set[str]) -> None:
    """Only the filter fields (release type / year) are ever required; label/catalogue-number are ranking-only."""
    actual = _required_search_kwargs(use_release_type=use_release_type, use_first_release_year=use_first_release_year)
    assert actual == expected


@pytest.mark.parametrize(
    "search_settings, expected_required, expected_require_mbid",
    [
        (_ALL_SEARCH_FIELDS_DISABLED, set(), False),
        ({**_ALL_SEARCH_FIELDS_DISABLED, "use_first_release_year": True}, {RED_PARAM_RELEASE_YEAR}, True),
        # Ranking-only fields still require MB resolution (their values come from MB) but gate nothing.
        ({**_ALL_SEARCH_FIELDS_DISABLED, "use_record_label": True}, set(), True),
        ({**_ALL_SEARCH_FIELDS_DISABLED, "use_catalog_number": True}, set(), True),
    ],
)
def test_search_state_required_kwargs_and_mbid_resolution(
    valid_config_raw_data: dict[str, Any],
    valid_config_filepath: str,
    search_settings: dict[str, bool],
    expected_required: set[str],
    expected_require_mbid: bool,
) -> None:
    state = _make_search_state(valid_config_raw_data, valid_config_filepath, search_settings)
    assert state._required_red_search_kwargs == expected_required
    assert state._require_mbid_resolution is expected_require_mbid


@pytest.mark.parametrize(
    "mock_search_kwargs, required_kwargs, expected",
    [
        ({}, set(), True),
        ({RED_PARAM_RELEASE_TYPE: "track"}, set(), True),
        ({}, {RED_PARAM_RELEASE_TYPE}, False),
        ({RED_PARAM_RELEASE_TYPE: "track"}, {RED_PARAM_RELEASE_TYPE}, True),
        ({RED_PARAM_RELEASE_TYPE: "track"}, {RED_PARAM_RECORD_LABEL}, False),
        ({RED_PARAM_RELEASE_TYPE: "track"}, {RED_PARAM_RELEASE_TYPE, RED_PARAM_RECORD_LABEL}, False),
        (
            {RED_PARAM_RELEASE_TYPE: "track", RED_PARAM_RECORD_LABEL: "LabelX"},
            {RED_PARAM_RELEASE_TYPE, RED_PARAM_RECORD_LABEL},
            True,
        ),
    ],
)
def test_search_kwargs_has_all_required_fields(
    mock_search_kwargs: dict[str, Any], required_kwargs: set[str], expected: bool
) -> None:
    test_si = SearchItem(
        initial_info=LFMRec("artist", "Title", rt.ALBUM),
        _search_kwargs=mock_search_kwargs,  # type: ignore[arg-type]
    )
    actual = test_si.search_kwargs_has_all_required_fields(required_kwargs=required_kwargs)
    assert actual == expected


@pytest.mark.parametrize(
    "rec_type, info_field_present, expected",
    [(rt.ALBUM, False, None), (rt.TRACK, False, None), (rt.ALBUM, True, "mock-mbid"), (rt.TRACK, True, "mock-mbid")],
)
def test_search_item_get_matched_mbid(rec_type: rt, info_field_present: bool, expected: str | None) -> None:
    mock_mbid = "mock-mbid"
    si = SearchItem(initial_info=LFMRec("a", "e", rec_type))
    if info_field_present:
        if rec_type == rt.ALBUM:
            si._lfm_album_info = LFMAlbumInfo("art", "album", "", mock_mbid)
        else:
            si.set_origin_candidates(
                [OriginRelease(release_name="release", source=OriginSource.LFM, release_mbid=mock_mbid)]
            )
    actual = si.get_matched_mbid()
    assert actual == expected


@pytest.mark.parametrize(
    "has_te, above_max_size, expected",
    [(False, False, False), (True, False, True), (True, True, False), (False, True, False)],
)
def test_search_item_found_red_match(
    mock_torrent_entry: TorrentEntry, has_te: bool, above_max_size: bool, expected: bool
) -> None:
    si = SearchItem(
        initial_info=LFMRec("a", "e", rt.ALBUM),
        torrent_entry=mock_torrent_entry if has_te else None,
        above_max_size_te_found=above_max_size,
    )
    actual = si.found_red_match()
    assert actual == expected


@pytest.mark.parametrize(
    "mock_rec_type, mock_origin, expected_get_human_readable_entity_str_call_cnt, expected_result",
    [
        pytest.param(rt.ALBUM, None, 1, "Title", id="album rec"),
        pytest.param(rt.TRACK, None, 0, "None", id="track-no-origin"),
        pytest.param(
            rt.TRACK,
            OriginRelease(release_name="Title", source=OriginSource.LFM, release_mbid="abc"),
            0,
            "Title",
            id="track-with-origin",
        ),
    ],
)
def test_search_item_release_name(
    mock_rec_type: rt,
    mock_origin: OriginRelease | None,
    expected_get_human_readable_entity_str_call_cnt: int,
    expected_result: str,
) -> None:
    with patch.object(
        LFMRec, "get_human_readable_entity_str", return_value=expected_result
    ) as mock_lfm_rec_get_human_readable_track_str_method:
        si = SearchItem(
            initial_info=LFMRec("artist", "Title", mock_rec_type),
            origin_candidates=[mock_origin] if mock_origin else [],
        )
        actual = si.release_name
        assert actual == expected_result
        assert (
            len(mock_lfm_rec_get_human_readable_track_str_method.mock_calls)
            == expected_get_human_readable_entity_str_call_cnt
        )


def test_post_mbid_required_fields_skipped_for_adhoc(valid_app_settings: AppSettings) -> None:
    """Ad-hoc searches never get dropped for a missing optional field, even when the config marks fields required."""
    state = SearchState(app_settings=valid_app_settings)
    si = SearchItem(initial_info=AdhocSearch(artist="a", release="b"))
    assert state.post_mbid_reso_rule_has_required_fields(si=si) is None


def test_add_search_item_to_snatch_adhoc_sets_pending_match(valid_app_settings: AppSettings) -> None:
    state = SearchState(app_settings=valid_app_settings)
    si = SearchItem(initial_info=AdhocSearch(artist="a", release="b"))
    si.torrent_entry = MagicMock(spec=TorrentEntry)
    state.add_search_item_to_snatch(si=si)
    assert state._manual_search_item_to_snatch is si


def test_record_matched_result_row_writes_matched(valid_app_settings: AppSettings) -> None:
    state = SearchState(app_settings=valid_app_settings)
    si = SearchItem(initial_info=AdhocSearch(artist="a", release="b"))
    mock_te = MagicMock(spec=TorrentEntry)
    mock_te.torrent_id = 420
    mock_te.get_permalink_url.return_value = "https://red/x"
    mock_te.get_size.return_value = 1.0
    mock_te.media, mock_te.format, mock_te.encoding = "WEB", "FLAC", "Lossless"
    si.torrent_entry = mock_te
    si.search_id = 7
    state._manual_search_item_to_snatch = si
    with patch("plastered.release_search.search_helpers.set_result_status") as mock_set_result_status:
        state.record_matched_result_row()
    mock_set_result_status.assert_called_once()
    kwargs = mock_set_result_status.call_args.kwargs
    assert kwargs["status"] == Status.MATCHED
    assert kwargs["search_id"] == 7
    assert kwargs["status_model_kwargs"]["tid"] == 420


@pytest.mark.parametrize("has_pending_item_without_te", [False, True])
def test_record_matched_result_row_noop_when_no_match(
    valid_app_settings: AppSettings, has_pending_item_without_te: bool
) -> None:
    state = SearchState(app_settings=valid_app_settings)
    if has_pending_item_without_te:
        si = SearchItem(initial_info=AdhocSearch(artist="a", release="b"))
        si.torrent_entry = None
        state._manual_search_item_to_snatch = si
    with patch("plastered.release_search.search_helpers.set_result_status") as mock_set_result_status:
        state.record_matched_result_row()
    mock_set_result_status.assert_not_called()


def test_record_matched_result_rows_writes_one_per_matched_item(valid_app_settings: AppSettings) -> None:
    """The scraper (downloads-disabled) flow records a MATCHED row for every matched search item."""
    state = SearchState(app_settings=valid_app_settings)
    for tid in (10, 20, 30):
        si = SearchItem(initial_info=LFMRec("a", "e", rt.ALBUM))
        mock_te = MagicMock(spec=TorrentEntry)
        mock_te.torrent_id = tid
        mock_te.get_permalink_url.return_value = f"https://red/{tid}"
        mock_te.get_size.return_value = 1.0
        mock_te.media, mock_te.format, mock_te.encoding = "WEB", "FLAC", "Lossless"
        si.torrent_entry = mock_te
        si.search_id = tid
        state._search_items_to_snatch.append(si)
    with patch("plastered.release_search.search_helpers.set_result_status") as mock_set_result_status:
        state.record_matched_result_rows()
    assert mock_set_result_status.call_count == 3
    assert {call.kwargs["status_model_kwargs"]["tid"] for call in mock_set_result_status.call_args_list} == {10, 20, 30}
    assert all(call.kwargs["status"] == Status.MATCHED for call in mock_set_result_status.call_args_list)


# ---- track items: origin candidates ------------------------------------------------------------------------------


def _origin(
    name: str,
    primary_type: str | None = "Album",
    date: str | None = "2000",
    mbid: str | None = None,
    source: OriginSource = OriginSource.MB_RECORDING_LOOKUP,
    first_release_date: str | None = None,
) -> OriginRelease:
    return OriginRelease(
        release_name=name,
        source=source,
        release_mbid=mbid,
        primary_type=primary_type,
        release_date=date,
        first_release_date=first_release_date,
    )


def _track_si(is_manual: bool = False, **adhoc_kwargs: Any) -> SearchItem:
    initial_info: LFMRec | AdhocSearch = (
        AdhocSearch(artist="Some Artist", track="Some Track", **adhoc_kwargs)
        if is_manual
        else LFMRec(lfm_artist_str="Some+Artist", lfm_entity_str="Some+Track", recommendation_type=rt.TRACK)
    )
    return SearchItem(initial_info=initial_info)


class TestGetCandidateReleaseGroupsForOrigin:
    """Matching one origin candidate of a track item: its title and type/year drive the match."""

    def test_origin_title_and_type_drive_matching(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        state = _make_search_state(
            valid_config_raw_data, valid_config_filepath, {**_ALL_SEARCH_FIELDS_DISABLED, "use_release_type": True}
        )
        si = _track_si()
        si.set_origin_candidates([_origin("Some Album"), _origin("Some Single", primary_type="Single")])
        album = _group(1, "Some Album", release_type=RedReleaseType.ALBUM)
        single = _group(2, "Some Single", release_type=RedReleaseType.SINGLE)
        single_titled_album = _group(3, "Some Single", release_type=RedReleaseType.ALBUM)
        remixes_single = _group(4, "Some Single (Remixes)", release_type=RedReleaseType.SINGLE)
        live_album = _group(5, "Some Single (Live)", release_type=RedReleaseType.ALBUM)
        entries = [live_album, remixes_single, single_titled_album, single, album]
        strict = state.get_candidate_release_groups(si=si, release_entries=entries, origin=si.origin_candidates[1])
        assert [re.group_id for re in strict] == [2, 4]
        lenient = state.get_candidate_release_groups(
            si=si, release_entries=entries, origin=si.origin_candidates[1], strict_release_type=False
        )
        # Lenient: a type mismatch only ranks an exactly-titled group below the type-matching ones; a word-subset
        # title with the wrong type (the live album) is still dropped.
        assert [re.group_id for re in lenient] == [2, 3, 4]
        top = state.get_candidate_release_groups(si=si, release_entries=entries, origin=si.origin_candidates[0])
        assert [re.group_id for re in top] == [1]

    def test_non_origin_group_types_are_dropped_for_tracks_only(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        """Whatever the release-type settings, a track never matches a compilation / live album / ... group."""
        state = _make_search_state(valid_config_raw_data, valid_config_filepath, _ALL_SEARCH_FIELDS_DISABLED)
        entries = [
            _group(1, "Some Album", release_type=RedReleaseType.COMPILATION),
            _group(2, "Some Album", release_type=RedReleaseType.LIVE_ALBUM),
            _group(3, "Some Album", release_type=RedReleaseType.ANTHOLOGY),
            _group(4, "Some Album", release_type=RedReleaseType.SOUNDTRACK),
            _group(5, "Some Album", release_type=RedReleaseType.ALBUM),
            _group(6, "Some Album", release_type=RedReleaseType.EP),
            _group(7, "Some Album", release_type=RedReleaseType.SINGLE),
            _group(8, "Some Album", release_type=RedReleaseType.BOOTLEG),
        ]
        si = _track_si()
        si.set_origin_candidates([_origin("Some Album")])
        for strict_release_type in (True, False):
            actual = state.get_candidate_release_groups(
                si=si, release_entries=entries, origin=si.origin_candidates[0], strict_release_type=strict_release_type
            )
            assert [re.group_id for re in actual] == [4, 5, 6, 7]
        # An album item is matched against every group type as before.
        album_rec = LFMRec(lfm_artist_str="Some+Artist", lfm_entity_str="Some+Album", recommendation_type=rt.ALBUM)
        album_actual = state.get_candidate_release_groups(
            si=SearchItem(initial_info=album_rec), release_entries=entries
        )
        assert [re.group_id for re in album_actual] == [1, 2, 3, 4, 5, 6, 7, 8]

    def test_mb_resolved_year_applies_to_the_top_candidate_only(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        state = _make_search_state(
            valid_config_raw_data,
            valid_config_filepath,
            {**_ALL_SEARCH_FIELDS_DISABLED, "use_first_release_year": True},
        )
        si = _track_si()
        si.set_origin_candidates([_origin("A", date=None), _origin("B", date="2005")])
        # The MB-resolved release (first_release_year 2016) describes the top candidate "A" only.
        si.set_mb_release(
            MBRelease(
                mbid="m",
                title="A",
                artist="a",
                primary_type="Album",
                release_date="2016",
                release_group_mbid="rg",
                first_release_year=2016,
            )
        )
        a_entries = [_group(1, "A", group_year=2016), _group(2, "A", group_year=2005)]
        b_entries = [_group(3, "B", group_year=2016), _group(4, "B", group_year=2005)]
        top = state.get_candidate_release_groups(si=si, release_entries=a_entries, origin=si.origin_candidates[0])
        assert [re.group_id for re in top] == [1]
        second = state.get_candidate_release_groups(si=si, release_entries=b_entries, origin=si.origin_candidates[1])
        assert [re.group_id for re in second] == [4]

    def test_user_supplied_year_applies_to_every_candidate(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        state = _make_search_state(valid_config_raw_data, valid_config_filepath, _ALL_SEARCH_FIELDS_DISABLED)
        si = _track_si(is_manual=True, release_year=1998)
        si.set_origin_candidates([_origin("A", date="2005"), _origin("B", date="2006")])
        for origin, title in zip(si.origin_candidates, ("A", "B")):
            entries = [_group(1, title, group_year=2005), _group(2, title, group_year=1998)]
            actual = state.get_candidate_release_groups(si=si, release_entries=entries, origin=origin)
            assert [re.group_id for re in actual] == [2]


class TestMatchTrackOriginCandidates:
    @pytest.fixture
    def state(self, valid_app_settings: AppSettings) -> SearchState:
        return SearchState(app_settings=valid_app_settings)  # release type + year filters on (config defaults)

    @staticmethod
    def _entry(group_id: int, name: str, release_type: RedReleaseType, size_gb: float = 0.1) -> ReleaseEntry:
        te = _make_te("FLAC", "24bit Lossless", "WEB", size_gb, tid=group_id)
        return ReleaseEntry(
            group_id=group_id, group_name=name, release_type=release_type, group_year=2000, torrent_entries=[te]
        )

    def test_first_matching_candidate_wins(self, state: SearchState) -> None:
        si = _track_si()
        si.set_origin_candidates([_origin("A"), _origin("S", primary_type="Single")])
        entries = [self._entry(1, "S", RedReleaseType.SINGLE), self._entry(2, "A", RedReleaseType.ALBUM)]
        actual = state.match_track_origin_candidates(si=si, release_entries=entries)
        assert actual.torrent_entry is not None and actual.torrent_entry.torrent_id == 2
        assert actual.above_max_size_found is False
        assert si.matched_origin == si.origin_candidates[0] and si.release_name == "A"

    def test_falls_through_to_a_later_candidate(self, state: SearchState) -> None:
        si = _track_si()
        si.set_origin_candidates([_origin("A"), _origin("S", primary_type="Single")])
        actual = state.match_track_origin_candidates(
            si=si, release_entries=[self._entry(1, "S", RedReleaseType.SINGLE)]
        )
        assert actual.torrent_entry is not None and actual.torrent_entry.torrent_id == 1
        assert si.matched_origin == si.origin_candidates[1] and si.release_name == "S"

    def test_lenient_pass_relaxes_the_release_type(self, state: SearchState) -> None:
        """A candidate whose type mismatches RED's group type still matches once the strict pass finds nothing."""
        si = _track_si()
        si.set_origin_candidates([_origin("S", primary_type="Single")])
        actual = state.match_track_origin_candidates(si=si, release_entries=[self._entry(5, "S", RedReleaseType.ALBUM)])
        assert actual.torrent_entry is not None and actual.torrent_entry.torrent_id == 5
        assert si.matched_origin == si.origin_candidates[0]

    def test_non_origin_group_types_never_match(self, state: SearchState) -> None:
        """Neither pass considers a compilation / live album group, even as the only same-titled one."""
        si = _track_si()
        si.set_origin_candidates([_origin("A")])
        entries = [self._entry(1, "A", RedReleaseType.COMPILATION), self._entry(2, "A", RedReleaseType.LIVE_ALBUM)]
        actual = state.match_track_origin_candidates(si=si, release_entries=entries)
        assert actual == TorrentMatch(torrent_entry=None, above_max_size_found=False)
        assert si.matched_origin is None

    def test_strict_pass_over_every_candidate_precedes_the_lenient_pass(self, state: SearchState) -> None:
        si = _track_si()
        si.set_origin_candidates([_origin("S", primary_type="Single"), _origin("A")])
        entries = [self._entry(1, "S", RedReleaseType.ALBUM), self._entry(2, "A", RedReleaseType.ALBUM)]
        actual = state.match_track_origin_candidates(si=si, release_entries=entries)
        assert actual.torrent_entry is not None and actual.torrent_entry.torrent_id == 2
        assert si.matched_origin == si.origin_candidates[1]

    @pytest.mark.parametrize("skip_prior_snatches", [True, False])
    def test_previously_snatched_candidate_is_skipped(self, state: SearchState, skip_prior_snatches: bool) -> None:
        """A lower-ranked candidate the user already snatched (by artist + release name) is never matched again."""
        state._skip_prior_snatches = skip_prior_snatches
        state._red_user_details = MagicMock()
        state._red_user_details.has_snatched_release.side_effect = lambda artist, release: release == "S"
        si = _track_si()
        si.set_origin_candidates([_origin("A"), _origin("S", primary_type="Single")])
        actual = state.match_track_origin_candidates(
            si=si, release_entries=[self._entry(1, "S", RedReleaseType.SINGLE)]
        )
        if skip_prior_snatches:
            assert actual == TorrentMatch(torrent_entry=None, above_max_size_found=False)
            assert si.matched_origin is None
        else:
            assert actual.torrent_entry is not None and actual.torrent_entry.torrent_id == 1
            assert si.matched_origin == si.origin_candidates[1]

    def test_no_match_aggregates_above_max_size(self, state: SearchState) -> None:
        si = _track_si()
        si.set_origin_candidates([_origin("A"), _origin("B")])
        entries = [self._entry(1, "A", RedReleaseType.ALBUM, size_gb=50.0)]  # above the configured max_size_gb
        actual = state.match_track_origin_candidates(si=si, release_entries=entries)
        assert actual == TorrentMatch(torrent_entry=None, above_max_size_found=True)
        assert si.matched_origin is None and si.release_name == "A"

    def test_no_candidates(self, state: SearchState) -> None:
        si = _track_si()
        actual = state.match_track_origin_candidates(si=si, release_entries=[self._entry(1, "A", RedReleaseType.ALBUM)])
        assert actual == TorrentMatch(torrent_entry=None, above_max_size_found=False)


class TestMbResolutionWouldBeUsedForTracks:
    def test_top_candidate_with_type_and_first_release_date_skips_the_lookup(
        self, valid_app_settings: AppSettings
    ) -> None:
        state = SearchState(app_settings=valid_app_settings)  # type + year on, label + catalogue number off
        si = _track_si()
        si.set_origin_candidates([_origin("A", primary_type="Album", date="2010", first_release_date="2000")])
        assert state.mb_resolution_would_be_used(si=si) is False

    @pytest.mark.parametrize(
        "primary_type, first_release_date", [(None, "2000"), ("Album", None), ("Broadcast", "2000")]
    )
    def test_top_candidate_missing_type_or_first_release_date_needs_the_lookup(
        self, valid_app_settings: AppSettings, primary_type: str | None, first_release_date: str | None
    ) -> None:
        """A release's own date (all a search-sourced candidate has) may be a reissue's, so it never skips the lookup."""
        state = SearchState(app_settings=valid_app_settings)
        si = _track_si()
        si.set_origin_candidates(
            [_origin("A", primary_type=primary_type, date="2010", first_release_date=first_release_date)]
        )
        assert state.mb_resolution_would_be_used(si=si) is True

    @pytest.mark.parametrize(
        "search_settings, primary_type, first_release_date",
        [
            ({**_ALL_SEARCH_FIELDS_DISABLED, "use_release_type": True}, "Album", None),
            ({**_ALL_SEARCH_FIELDS_DISABLED, "use_first_release_year": True}, None, "2000"),
        ],
    )
    def test_only_the_enabled_fields_are_required(
        self,
        valid_config_raw_data: dict[str, Any],
        valid_config_filepath: str,
        search_settings: dict[str, bool],
        primary_type: str | None,
        first_release_date: str | None,
    ) -> None:
        state = _make_search_state(valid_config_raw_data, valid_config_filepath, search_settings)
        si = _track_si()
        si.set_origin_candidates([_origin("A", primary_type=primary_type, first_release_date=first_release_date)])
        assert state.mb_resolution_would_be_used(si=si) is False

    @pytest.mark.parametrize("search_settings", [{"use_record_label": True}, {"use_catalog_number": True}])
    def test_ranking_fields_need_the_lookup(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str, search_settings: dict[str, bool]
    ) -> None:
        state = _make_search_state(valid_config_raw_data, valid_config_filepath, search_settings)
        si = _track_si()
        si.set_origin_candidates([_origin("A", primary_type="Album", first_release_date="2000")])
        assert state.mb_resolution_would_be_used(si=si) is True

    def test_manual_track_always_resolves(self, valid_app_settings: AppSettings) -> None:
        state = SearchState(app_settings=valid_app_settings)
        si = _track_si(is_manual=True)
        si.set_origin_candidates([_origin("A", primary_type="Album", first_release_date="2000")])
        assert state.mb_resolution_would_be_used(si=si) is True

    def test_nothing_enabled_never_resolves(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        state = _make_search_state(valid_config_raw_data, valid_config_filepath, _ALL_SEARCH_FIELDS_DISABLED)
        si = _track_si()
        si.set_origin_candidates([_origin("A", primary_type=None, date=None)])
        assert state.mb_resolution_would_be_used(si=si) is False


# ---- the search trace: release-group match reporting -------------------------------------------------------------


def _album_si(album: str = "Some Album") -> SearchItem:
    rec = LFMRec(lfm_artist_str="Some+Artist", lfm_entity_str=album.replace(" ", "+"), recommendation_type=rt.ALBUM)
    return SearchItem(initial_info=rec)


class TestReleaseGroupMatchesDescribe:
    @staticmethod
    def _matches(**kwargs: Any) -> ReleaseGroupMatches:
        defaults: dict[str, Any] = {
            "wanted_title": "Some Album",
            "wanted_release_type": RedReleaseType.ALBUM,
            "wanted_year": 2001,
            "entries": [],
        }
        return ReleaseGroupMatches(**{**defaults, **kwargs})

    def test_no_title_match(self) -> None:
        assert self._matches().describe() == 'no release group titled like "Some Album"'

    def test_no_title_match_with_non_origin_types_ignored(self) -> None:
        assert self._matches(non_origin_type_ignored=2).describe() == (
            'only 2 release groups titled like "Some Album", none an album / EP / single / soundtrack'
        )
        assert self._matches(non_origin_type_ignored=1).describe() == (
            'only 1 release group titled like "Some Album", none an album / EP / single / soundtrack'
        )

    def test_title_matches_without_notes(self) -> None:
        matches = self._matches(entries=[_group(1, "Some Album")], title_matched=1)
        assert matches.describe() == '1 release group titled like "Some Album"'

    def test_every_note(self) -> None:
        matches = self._matches(
            entries=[_group(1, "Some Album")],
            title_matched=5,
            type_dropped=1,
            type_mismatched_kept=1,
            year_dropped=2,
            non_origin_type_ignored=1,
        )
        assert matches.describe() == (
            '5 release groups titled like "Some Album" (1 dropped for release type (wanted album); '
            "1 of a different release type (wanted album); 2 dropped for year (wanted 2001); "
            "1 more ignored: not an album / EP / single / soundtrack group); 1 candidate kept"
        )

    def test_year_ignored_note(self) -> None:
        matches = self._matches(entries=[_group(1, "Some Album", 1999)], title_matched=1, year_ignored=True)
        assert matches.describe() == (
            '1 release group titled like "Some Album" (year filter (2001) skipped: no title match from that year); '
            "1 candidate kept"
        )


class TestMatchReleaseGroups:
    """`match_release_groups` reports how the title / type / year rules treated the artist's groups."""

    def test_counts_how_the_rules_treated_the_groups(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        state = _make_search_state(
            valid_config_raw_data,
            valid_config_filepath,
            {**_ALL_SEARCH_FIELDS_DISABLED, "use_release_type": True, "use_first_release_year": True},
        )
        si = _album_si()
        si._search_kwargs = {RED_PARAM_RELEASE_TYPE: RedReleaseType.ALBUM.value, RED_PARAM_RELEASE_YEAR: 2001}
        entries = [
            _group(1, "Some Album", 2001, RedReleaseType.ALBUM),  # kept
            _group(2, "Some Album", 1999, RedReleaseType.ALBUM),  # dropped for year
            _group(3, "Some Album", 2001, RedReleaseType.SINGLE),  # dropped for type (strict) / kept (lenient)
            _group(4, "Other", 2001, RedReleaseType.ALBUM),  # no title match
        ]
        strict = state.match_release_groups(si=si, release_entries=entries)
        assert [entry.group_id for entry in strict.entries] == [1]
        assert (strict.wanted_title, strict.wanted_release_type, strict.wanted_year) == (
            "Some Album",
            RedReleaseType.ALBUM,
            2001,
        )
        assert (strict.title_matched, strict.type_dropped, strict.type_mismatched_kept) == (3, 1, 0)
        assert (strict.year_dropped, strict.year_ignored, strict.non_origin_type_ignored) == (1, False, 0)
        lenient = state.match_release_groups(si=si, release_entries=entries, strict_release_type=False)
        assert [entry.group_id for entry in lenient.entries] == [1, 3]
        assert (lenient.type_dropped, lenient.type_mismatched_kept, lenient.year_dropped) == (0, 1, 1)

    def test_year_fallback_and_non_origin_types_are_reported(
        self, valid_config_raw_data: dict[str, Any], valid_config_filepath: str
    ) -> None:
        state = _make_search_state(
            valid_config_raw_data,
            valid_config_filepath,
            {**_ALL_SEARCH_FIELDS_DISABLED, "use_first_release_year": True},
        )
        si = _track_si()
        si.set_origin_candidates([_origin("Some Album", date="2001")])
        entries = [
            _group(1, "Some Album", 1999, RedReleaseType.ALBUM),
            _group(2, "Some Album", 2001, RedReleaseType.COMPILATION),
        ]
        matches = state.match_release_groups(si=si, release_entries=entries, origin=si.origin_candidates[0])
        assert [entry.group_id for entry in matches.entries] == [1]
        assert matches.wanted_release_type is None and matches.wanted_year == 2001
        assert (matches.title_matched, matches.non_origin_type_ignored) == (1, 1)
        assert (matches.year_dropped, matches.year_ignored) == (0, True)


def test_select_best_torrent_reports_the_matched_group(valid_app_settings: AppSettings) -> None:
    search_state = SearchState(app_settings=valid_app_settings)
    search_state._red_format_preferences = [_FLAC_24_WEB]
    unmatched = _release_entry([_make_te("MP3", "320", "WEB", 1.0, tid=1)])
    matched = _release_entry([_make_te("FLAC", "24bit Lossless", "WEB", 1.0, tid=2)])
    match = search_state.select_best_torrent(release_entries=[unmatched, matched])
    assert match.torrent_entry is not None and match.torrent_entry.torrent_id == 2
    assert match.release_entry is matched
    assert search_state.select_best_torrent(release_entries=[unmatched]).release_entry is None


class TestMatchAlbumRelease:
    """An album item's match is traced as one RED-matching step: the group matching, then the torrent ranking."""

    @pytest.fixture
    def state(self, valid_app_settings: AppSettings) -> SearchState:
        return SearchState(app_settings=valid_app_settings)

    @staticmethod
    def _entry(group_id: int, name: str, te: TorrentEntry) -> ReleaseEntry:
        return ReleaseEntry(
            group_id=group_id, group_name=name, release_type=RedReleaseType.ALBUM, group_year=2000, torrent_entries=[te]
        )

    def test_match_traces_the_matched_torrent(self, state: SearchState) -> None:
        si = _album_si()
        te = _make_te("FLAC", "24bit Lossless", "WEB", 0.5, tid=11)
        entry = self._entry(1, "Some Album", te)
        actual = state.match_album_release(si=si, release_entries=[entry, _group(2, "Other")])
        assert actual.torrent_entry is te and actual.release_entry is entry
        assert si.trace == [
            TraceStep(
                stage=SearchStage.RED_MATCH,
                outcome=SearchStepOutcome.OK,
                detail=(
                    f'1 release group titled like "Some Album"; matched {torrent_label(te)} in '
                    '"Some Album" (album, 2000)'
                ),
            )
        ]

    def test_no_format_match_traces_a_warning(self, state: SearchState) -> None:
        si = _album_si()
        entry = self._entry(1, "Some Album", _make_te("MP3", "320", "WEB", 0.5, tid=11))
        actual = state.match_album_release(si=si, release_entries=[entry])
        assert actual.torrent_entry is None and actual.above_max_size_found is False
        assert si.trace == [
            TraceStep(
                stage=SearchStage.RED_MATCH,
                outcome=SearchStepOutcome.WARNING,
                detail='1 release group titled like "Some Album"; no torrent matched the format preferences',
            )
        ]

    def test_above_max_size_traces_the_limit(self, state: SearchState) -> None:
        si = _album_si()
        entry = self._entry(1, "Some Album", _make_te("FLAC", "24bit Lossless", "WEB", 50.0, tid=11))
        actual = state.match_album_release(si=si, release_entries=[entry])
        assert actual.above_max_size_found is True
        assert si.trace[0].detail == (
            '1 release group titled like "Some Album"; every torrent matching the format preferences exceeds the '
            f"size limit ({state._max_size_gb:g} GB)"
        )

    def test_no_title_match_traces_only_the_group_matching(self, state: SearchState) -> None:
        si = _album_si()
        actual = state.match_album_release(si=si, release_entries=[_group(2, "Other")])
        assert actual.torrent_entry is None
        assert si.trace[0].outcome == SearchStepOutcome.WARNING
        assert si.trace[0].detail == 'no release group titled like "Some Album"'

    @staticmethod
    def _soundtrack(group_id: int, name: str, year: int, te: TorrentEntry) -> ReleaseEntry:
        return ReleaseEntry(
            group_id=group_id,
            group_name=name,
            release_type=RedReleaseType.SOUNDTRACK,
            group_year=year,
            torrent_entries=[te],
        )

    @staticmethod
    def _artistless_si(release_year: int | None = None) -> SearchItem:
        return SearchItem(
            initial_info=AdhocSearch(
                release="Halloween", release_type=RedReleaseType.SOUNDTRACK, release_year=release_year
            )
        )

    def test_artistless_tie_for_the_best_match_is_ambiguous(self, state: SearchState) -> None:
        """Two same-titled soundtracks of unrelated films: without an artist neither may be picked by format."""
        entries = [
            self._soundtrack(1, "Halloween", 1978, _make_te("MP3", "320", "WEB", 0.2, tid=11)),
            self._soundtrack(2, "Halloween", 2018, _make_te("FLAC", "24bit Lossless", "WEB", 0.5, tid=22)),
        ]
        si = self._artistless_si()
        actual = state.match_album_release(si=si, release_entries=entries)
        assert actual.torrent_entry is None and actual.above_max_size_found is False
        assert si.trace == [
            TraceStep(
                stage=SearchStage.RED_MATCH,
                outcome=SearchStepOutcome.WARNING,
                detail=(
                    '2 release groups titled like "Halloween"; 2 of them tie for the best match, so none was picked '
                    "without an artist — add a release year, record label, catalogue number or MusicBrainz release "
                    "ID to single one out"
                ),
            )
        ]

    def test_artistless_year_breaks_the_tie(self, state: SearchState) -> None:
        entries = [
            self._soundtrack(1, "Halloween", 1978, _make_te("FLAC", "24bit Lossless", "WEB", 0.2, tid=11)),
            self._soundtrack(2, "Halloween", 2018, _make_te("FLAC", "24bit Lossless", "WEB", 0.5, tid=22)),
        ]
        actual = state.match_album_release(si=self._artistless_si(release_year=1978), release_entries=entries)
        assert actual.torrent_entry is not None and actual.torrent_entry.torrent_id == 11

    @pytest.mark.parametrize("with_artist, expected_tid", [(True, 22), (False, None)])
    def test_only_an_artistless_search_is_limited_to_the_best_ranked_group(
        self, state: SearchState, with_artist: bool, expected_tid: int | None
    ) -> None:
        """
        A lower-ranked word-subset title ("Halloween II") with a better format wins for a search with an artist
        (format preferences outrank candidate rank), but never for an artist-less one.
        """
        entries = [
            self._soundtrack(1, "Halloween", 1978, _make_te("MP3", "320", "WEB", 0.2, tid=11)),
            self._soundtrack(2, "Halloween II", 1981, _make_te("FLAC", "24bit Lossless", "WEB", 0.5, tid=22)),
        ]
        si = (
            SearchItem(
                initial_info=AdhocSearch(
                    artist="John Carpenter", release="Halloween", release_type=RedReleaseType.SOUNDTRACK
                )
            )
            if with_artist
            else self._artistless_si()
        )
        actual = state.match_album_release(si=si, release_entries=entries)
        assert (actual.torrent_entry.torrent_id if actual.torrent_entry else None) == expected_tid
        if not with_artist:
            assert si.trace[0].detail == (
                '2 release groups titled like "Halloween"; no torrent matched the format preferences'
            )

    def test_describe_torrent_match_without_a_group(self, state: SearchState) -> None:
        te = _make_te("FLAC", "24bit Lossless", "WEB", 0.5, tid=11)
        match = TorrentMatch(torrent_entry=te, above_max_size_found=False)
        assert state._describe_torrent_match(torrent_match=match) == f"matched {torrent_label(te)}"


class TestMatchTrackOriginCandidatesTrace:
    """A track item's per-candidate attempts are traced as one RED-matching step, in candidate rank order."""

    @pytest.fixture
    def state(self, valid_app_settings: AppSettings) -> SearchState:
        return SearchState(app_settings=valid_app_settings)

    _entry = staticmethod(TestMatchTrackOriginCandidates._entry)

    def test_match_traces_each_candidate_tried(self, state: SearchState) -> None:
        si = _track_si()
        si.set_origin_candidates([_origin("A"), _origin("S", primary_type="Single")])
        entry = self._entry(1, "S", RedReleaseType.SINGLE)
        actual = state.match_track_origin_candidates(si=si, release_entries=[entry])
        assert actual.torrent_entry is not None and actual.release_entry is entry
        assert si.trace == [
            TraceStep(
                stage=SearchStage.RED_MATCH,
                outcome=SearchStepOutcome.OK,
                detail=(
                    "Origin candidates tried against RED, best first:\n"
                    '• "A" (album, 2000): no release group titled like "A"\n'
                    f'• "S" (single, 2000): 1 release group titled like "S"; matched '
                    f'{torrent_label(entry.torrent_entries[0])} in "S" (single, 2000)'
                ),
            )
        ]

    def test_no_match_traces_the_lenient_outcomes_only(self, state: SearchState) -> None:
        """Both passes failed: each candidate's lenient outcome supersedes its strict one, so only those are listed."""
        si = _track_si()
        si.set_origin_candidates([_origin("S", primary_type="Single")])
        actual = state.match_track_origin_candidates(
            si=si, release_entries=[self._entry(5, "S", RedReleaseType.ALBUM, size_gb=50.0)]
        )
        assert actual == TorrentMatch(torrent_entry=None, above_max_size_found=True)
        assert si.trace == [
            TraceStep(
                stage=SearchStage.RED_MATCH,
                outcome=SearchStepOutcome.WARNING,
                detail=(
                    "Origin candidates tried against RED, best first (none matched with the release type as a "
                    "filter, so it was relaxed to a ranking signal):\n"
                    '• "S" (single, 2000): 1 release group titled like "S" (1 of a different release type '
                    "(wanted single)); 1 candidate kept; every torrent matching the format preferences exceeds "
                    f"the size limit ({state._max_size_gb:g} GB)"
                ),
            )
        ]

    def test_lenient_match_lists_both_passes(self, state: SearchState) -> None:
        """A lenient-pass match leaves later candidates with strict outcomes only, so the passes are told apart."""
        si = _track_si()
        si.set_origin_candidates([_origin("S", primary_type="Single"), _origin("A")])
        entry = self._entry(5, "S", RedReleaseType.ALBUM)
        actual = state.match_track_origin_candidates(si=si, release_entries=[entry])
        assert actual.torrent_entry is not None and si.matched_origin == si.origin_candidates[0]
        assert si.trace[0].outcome == SearchStepOutcome.OK
        assert si.trace[0].detail.splitlines() == [
            "Origin candidates tried against RED, best first (release type as a filter):",
            '• "S" (single, 2000): 1 release group titled like "S" (1 dropped for release type (wanted single)); '
            "0 candidates kept",
            '• "A" (album, 2000): no release group titled like "A"',
            "Retried with the release type relaxed to a ranking signal:",
            '• "S" (single, 2000): 1 release group titled like "S" (1 of a different release type (wanted single)); '
            f'1 candidate kept; matched {torrent_label(entry.torrent_entries[0])} in "S" (album, 2000)',
        ]

    def test_previously_snatched_candidate_is_traced_as_skipped(self, state: SearchState) -> None:
        state._red_user_details = MagicMock()
        state._red_user_details.has_snatched_release.side_effect = lambda artist, release: release == "S"
        si = _track_si()
        si.set_origin_candidates([_origin("A"), _origin("S", primary_type="Single")])
        state.match_track_origin_candidates(si=si, release_entries=[self._entry(1, "S", RedReleaseType.SINGLE)])
        assert si.trace[0].outcome == SearchStepOutcome.WARNING
        assert si.trace[0].detail.splitlines()[1:] == [
            '• "A" (album, 2000): no release group titled like "A"',
            '• "S" (single, 2000): skipped, already snatched',
        ]
