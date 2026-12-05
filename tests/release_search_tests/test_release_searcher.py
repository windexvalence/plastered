from typing import NamedTuple
from unittest.mock import MagicMock, patch

import pytest

from plastered.config.app_settings import AppSettings, RedSearchOverrides
from plastered.models import (
    AdhocSearch,
    EntityType as et,
    LFMRec,
    MBRelease,
    RedUserDetails,
    SearchItem,
    TorrentEntry as te,
)
from plastered.release_search.processors import SearchItemProcessorChain
from plastered.release_search.release_searcher import ReleaseSearcher, _dedupe_recs
from plastered.release_search.search_helpers import SearchState
from plastered.snatch import Snatcher
from plastered.utils.http_clients import LFMAPIClient, MusicBrainzAPIClient, RedAPIClient, RedSnatchAPIClient


@pytest.fixture(scope="function")
def initial_search_state(valid_app_settings: AppSettings) -> SearchState:
    return SearchState(app_settings=valid_app_settings)


@pytest.fixture(scope="function")
def mock_mbr() -> MBRelease:
    return MBRelease(
        mbid="1234",
        title="Bar",
        artist="Foo",
        primary_type="Album",
        release_date="2017-05-19",
        first_release_year=2016,
        label="Get On Down",
        catalog_number="58010",
        release_group_mbid="b38e21f6-8f76-3f87-a021-e91afad9e7e5",
    )


@pytest.fixture(scope="function")
def mock_best_te() -> te:
    return te(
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
    )


class _MockRsKwargs(NamedTuple):
    """Collection of ReleaseSearcher mock instance attr classes which are expensive to generate."""

    app_settings: AppSettings
    red_api_client: MagicMock
    red_snatch_client: MagicMock
    lfm_client: MagicMock
    musicbrainz_client: MagicMock


@pytest.fixture(scope="function")
def mock_kwargs(valid_app_settings: AppSettings) -> _MockRsKwargs:
    """Fixture for mocking the ReleaseSeacher instance attr classes which are expensive to generate."""
    return _MockRsKwargs(
        app_settings=valid_app_settings,
        red_api_client=MagicMock(spec=RedAPIClient),
        red_snatch_client=MagicMock(spec=RedSnatchAPIClient),
        lfm_client=MagicMock(spec=LFMAPIClient),
        musicbrainz_client=MagicMock(spec=MusicBrainzAPIClient),
    )


@pytest.mark.parametrize(
    "ent_to_recs",
    [
        {},
        {et.ALBUM: []},
        {et.TRACK: []},
        {et.ALBUM: [LFMRec("artist1", "ent1", et.ALBUM)]},
        {et.TRACK: [LFMRec("artist2", "ent2", et.TRACK)]},
        {et.ALBUM: [LFMRec("artist3", "ent3", et.ALBUM)], et.TRACK: [LFMRec("artist4", "ent4", et.TRACK)]},
        {et.ALBUM: [LFMRec("a", "e", et.ALBUM), LFMRec("a2", "e2", et.ALBUM)]},
        {et.TRACK: [LFMRec("a", "e", et.TRACK), LFMRec("a2", "e2", et.TRACK)]},
    ],
)
def test_search_for_recs(mock_kwargs: _MockRsKwargs, ent_to_recs: dict[et, list[LFMRec]]) -> None:
    with ReleaseSearcher(**mock_kwargs._asdict()) as rs:
        with (
            patch.object(rs, "_apply_si_processor_chain") as mock_apply_si_processor_chain_method,
            patch.object(Snatcher, "snatch_matches") as mock_snatch_matches_method,
        ):
            rs.search_for_recs(entity_to_recs_list=ent_to_recs)
            mock_apply_si_processor_chain_method.assert_called_once()
            mock_snatch_matches_method.assert_called_once()


def test_search_for_recs_with_snatch_override_and_progress_callback(mock_kwargs: _MockRsKwargs) -> None:
    """search_for_recs honors a snatch override and threads the progress callback to the processor chain."""

    def _callback() -> None:
        return None

    with ReleaseSearcher(**mock_kwargs._asdict()) as rs:
        with (
            patch.object(rs, "_apply_si_processor_chain") as mock_apply,
            patch.object(Snatcher, "snatch_matches") as mock_snatch,
        ):
            rs.search_for_recs(
                {et.ALBUM: [LFMRec("a", "e", et.ALBUM)]}, snatch_override=True, progress_callback=_callback
            )
            mock_apply.assert_called_once()
            assert mock_apply.call_args.kwargs["progress_callback"] is _callback
            mock_snatch.assert_called_once()


def test_search_for_recs_records_matches_when_downloads_disabled(mock_kwargs: _MockRsKwargs) -> None:
    """With snatching disabled, matches are recorded as MATCHED rows (for later download) instead of being snatched."""
    with ReleaseSearcher(**mock_kwargs._asdict()) as rs:
        with (
            patch.object(rs, "_apply_si_processor_chain"),
            patch.object(Snatcher, "snatch_matches") as mock_snatch,
            patch.object(SearchState, "record_matched_result_rows") as mock_record,
        ):
            rs.search_for_recs({et.ALBUM: [LFMRec("a", "e", et.ALBUM)]}, snatch_override=False)
        mock_snatch.assert_not_called()
        mock_record.assert_called_once_with()


def test_dedupe_recs_preserves_order_and_drops_dupes() -> None:
    """`_dedupe_recs` drops recs equal by `LFMRec.__eq__` while preserving first-seen order."""
    r1 = LFMRec("a", "e", et.ALBUM)
    r2 = LFMRec("a", "e", et.ALBUM)  # duplicate of r1
    r3 = LFMRec("a", "e", et.TRACK)  # distinct: track vs album
    r4 = LFMRec("b", "e", et.ALBUM)  # distinct artist
    deduped = _dedupe_recs([r1, r2, r3, r4])
    assert deduped == [r1, r3, r4]


def test_search_for_recs_dedupes_identical_recs(mock_kwargs: _MockRsKwargs) -> None:
    """Duplicate recs mapping to the same release are collapsed before the processor chain runs."""
    recs = [
        LFMRec("a", "e", et.ALBUM),
        LFMRec("a", "e", et.ALBUM),  # duplicate
        LFMRec("b", "e2", et.ALBUM),
    ]
    with ReleaseSearcher(**mock_kwargs._asdict()) as rs:
        with patch.object(rs, "_apply_si_processor_chain") as mock_apply, patch.object(Snatcher, "snatch_matches"):
            rs.search_for_recs(entity_to_recs_list={et.ALBUM: recs})
        si_list = mock_apply.call_args.kwargs["entity_to_si_list"][et.ALBUM]
    assert len(si_list) == 2


@pytest.mark.parametrize("snatch_enabled", [True, False])
@pytest.mark.parametrize(
    "adhoc_search",
    [AdhocSearch(artist="Some Artist", release="Some Album"), AdhocSearch(artist="Some Artist", track="Some Track")],
)
def test_adhoc_search(mock_kwargs: _MockRsKwargs, adhoc_search: AdhocSearch, snatch_enabled: bool) -> None:
    """
    Ensures the ad-hoc flow runs the item through the chain, then snatches when snatching is enabled, or records the
    matched release (search-only) when it is not.
    """
    overrides = RedSearchOverrides(snatch=snatch_enabled)
    with ReleaseSearcher(**mock_kwargs._asdict()) as rs:
        with (
            patch.object(rs, "_apply_si_processor_chain") as mock_apply_si_processor_chain_method,
            patch.object(Snatcher, "snatch_matches") as mock_snatch_matches_method,
            patch.object(SearchState, "record_matched_result_row") as mock_record_matched_method,
        ):
            rs.adhoc_search(adhoc_search=adhoc_search, search_id=69, overrides=overrides)
            mock_apply_si_processor_chain_method.assert_called_once()
            if snatch_enabled:
                mock_snatch_matches_method.assert_called_once_with(manual_run=True)
                mock_record_matched_method.assert_not_called()
            else:
                mock_record_matched_method.assert_called_once_with()
                mock_snatch_matches_method.assert_not_called()


def test_adhoc_search_without_artist_end_to_end(
    valid_app_settings: AppSettings, no_snatch_user_details: RedUserDetails
) -> None:
    """
    An artist-less soundtrack search runs the real chain against the mocked APIs: no Last.fm or MusicBrainz request,
    a RED title search instead of the artist lookup, and the client-side match records the best torrent.
    """
    from sqlalchemy.pool import StaticPool
    from sqlmodel import Session, SQLModel, create_engine

    from plastered.actions.api_actions import adhoc_result_action
    from plastered.db.db_models import SearchRecord, Status
    from plastered.models import RedReleaseType, SearchStage

    adhoc_search = AdhocSearch(
        release="Pulp Fiction: Music From the Motion Picture", release_type=RedReleaseType.SOUNDTRACK
    )
    record = SearchRecord(
        is_manual=True,
        artist="",
        entity=adhoc_search.get_human_readable_entity_str(),
        entity_type=adhoc_search.entity_type,
        submit_timestamp=adhoc_search.submit_timestamp,
        status=Status.IN_PROGRESS,
    )
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(record)
        session.commit()
        session.refresh(record)
    assert record.id is not None
    with (
        patch("plastered.db.db_utils.get_engine", return_value=engine),
        patch.object(LFMAPIClient, "get_album_info") as mock_lfm_album_info,
        patch.object(LFMAPIClient, "get_track_info") as mock_lfm_track_info,
        patch.object(MusicBrainzAPIClient, "request_release_details") as mock_mb_release_details,
        patch.object(MusicBrainzAPIClient, "search_release_mbid") as mock_mb_release_search,
        patch.object(RedAPIClient, "get_artist_release_groups") as mock_red_artist,
        ReleaseSearcher(app_settings=valid_app_settings, red_user_details=no_snatch_user_details) as rs,
    ):
        rs.adhoc_search(adhoc_search=adhoc_search, search_id=record.id, overrides=RedSearchOverrides(snatch=False))
    for mock_lookup in (
        mock_lfm_album_info,
        mock_lfm_track_info,
        mock_mb_release_details,
        mock_mb_release_search,
        mock_red_artist,
    ):
        mock_lookup.assert_not_called()
    with Session(engine) as session:
        result = adhoc_result_action(search_id=record.id, session=session)
    engine.dispose()
    assert result is not None
    assert result.searchrecord.status == Status.MATCHED
    # Of the two soundtrack groups RED's title search returns, only the exactly-titled one matches; its 24-bit WEB
    # torrent is the top format preference available.
    assert result.matched is not None and result.matched.tid == 1501002
    assert [step.stage for step in result.steps] == [
        SearchStage.MB_RELEASE,
        SearchStage.RED_BROWSE,
        SearchStage.RED_MATCH,
    ]


@pytest.mark.parametrize("snatch_raises", [False, True])
def test_snatch_recorded_match(mock_kwargs: _MockRsKwargs, snatch_raises: bool) -> None:
    """Per-result Download: snatches the recorded tid and writes GRABBED on success or FAILED on error."""
    from plastered.db.db_models import FailReason, Matched, Status

    matched = Matched(
        m_result_id=69,
        tid=420,
        red_permalink="https://red/x",
        matched_mbid="mbid",
        size_gb=1.0,
        media="CD",
        format="FLAC",
        encoding="Lossless",
    )
    with ReleaseSearcher(**mock_kwargs._asdict()) as rs:
        rs._red_snatch_client.tid_snatched_with_fl_token.return_value = False
        if snatch_raises:
            rs._red_snatch_client.snatch.side_effect = OSError("boom")
        else:
            rs._red_snatch_client.snatch.return_value = b"torrent-bytes"
        with (
            patch("plastered.release_search.release_searcher.set_result_status") as mock_set_status,
            patch("plastered.release_search.release_searcher.Path.write_bytes") as mock_write_bytes,
            # On failure, simulate a partial .torrent artifact so the cleanup (os.remove) branch is exercised.
            patch("plastered.release_search.release_searcher.os.path.exists", return_value=snatch_raises),
            patch("plastered.release_search.release_searcher.os.remove") as mock_remove,
        ):
            rs.snatch_recorded_match(search_id=69, matched=matched)

        rs._red_snatch_client.snatch.assert_called_once_with(tid="420", can_use_token=False)
        mock_set_status.assert_called_once()
        status_kwarg = mock_set_status.call_args.kwargs["status"]
        model_kwargs = mock_set_status.call_args.kwargs["status_model_kwargs"]
        if snatch_raises:
            assert status_kwarg == Status.FAILED
            assert model_kwargs["fail_reason"] == FailReason.FILE_ERROR
            mock_write_bytes.assert_not_called()
            mock_remove.assert_called_once()
        else:
            assert status_kwarg == Status.GRABBED
            assert model_kwargs["tid"] == 420
            mock_write_bytes.assert_called_once_with(b"torrent-bytes")


@pytest.mark.parametrize(
    "ent_to_cnt",
    [
        {et.ALBUM: 0, et.TRACK: 0},
        {et.ALBUM: 1, et.TRACK: 0},
        {et.ALBUM: 0, et.TRACK: 1},
        {et.ALBUM: 1, et.TRACK: 1},
        {et.ALBUM: 2, et.TRACK: 2},
    ],
)
def test_apply_si_processor_chain(
    mock_kwargs: _MockRsKwargs, initial_search_state: SearchState, ent_to_cnt: dict[et, int]
) -> None:
    n_alb, n_track = ent_to_cnt.get(et.ALBUM, 0), ent_to_cnt.get(et.TRACK, 0)
    ent_to_sis = {
        et.ALBUM: [SearchItem(initial_info=LFMRec("artist", "ent", et.ALBUM)) for _ in range(n_alb)],
        et.TRACK: [SearchItem(initial_info=LFMRec("artist", "ent", et.ALBUM)) for _ in range(n_track)],
    }
    mock_processed = []
    for si_list in ent_to_sis.values():
        mock_processed.extend([si_list])
    with ReleaseSearcher(**mock_kwargs._asdict()) as rs:
        with patch.object(SearchItemProcessorChain, "batch_process", return_value=mock_processed):
            actual = rs._apply_si_processor_chain(entity_to_si_list=ent_to_sis, search_state=initial_search_state)
            assert actual == mock_processed


def test_exit_closes_clients(valid_app_settings: AppSettings) -> None:
    """On __exit__ the ReleaseSearcher closes each of its API clients."""
    rs = ReleaseSearcher(app_settings=valid_app_settings)
    for attr in ("_red_client", "_red_snatch_client", "_lfm_client", "_musicbrainz_client"):
        setattr(getattr(rs, attr), "close_client", MagicMock())
    with rs:
        pass
    for attr in ("_red_client", "_red_snatch_client", "_lfm_client", "_musicbrainz_client"):
        getattr(rs, attr).close_client.assert_called_once()
