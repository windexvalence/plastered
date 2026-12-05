from typing import Final
from unittest.mock import ANY, MagicMock, patch

from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient
from fastapi import HTTPException
import pytest
from sqlmodel import Session, select

from plastered.api.api_models import (
    AdhocSearchResult,
    RunHistoryItem,
    RunHistoryPageResponse,
    RunHistoryRow,
    ScrapeScheduleRequest,
    ScrapeScheduleResponse,
)
from plastered.api.constants import _format_timestamp, _stage_label, _status_label
from plastered.config.app_settings import AppSettings
from plastered.db.db_models import (
    Failed,
    FailReason,
    Grabbed,
    Matched,
    RecDownloadBatch,
    RecDownloadBatchStatus,
    ScrapeCadence,
    ScraperRun,
    ScraperRunStatus,
    ScrapeSchedule,
    SearchRecord,
    SearchStep,
    Skipped,
    SkipReason,
    Status,
    get_engine,
)
from plastered.models import SearchStage, SearchStepOutcome
from plastered.models.types import EntityType
from plastered.version import get_project_version


_EXPECTED_HTML_CONTENT_TYPE: Final[str] = "text/html; charset=utf-8"


def test_favicon_endpoint(client: TestClient) -> None:
    resp = client.get("/favicon.ico")
    assert resp.status_code == 200
    assert "image" in resp.headers["content-type"]


def test_wood_background_asset_served(client: TestClient) -> None:
    """The wood background image is served and the stylesheet references it via a valid url() (guards the bare-string regression)."""
    img = client.get("/static/images/wood.jpg")
    assert img.status_code == 200
    assert "image" in img.headers["content-type"]
    css = client.get("/static/css/classless.css")
    assert css.status_code == 200
    assert 'url("/static/images/wood.jpg")' in css.text


def test_root_endpoint(client: TestClient) -> None:
    expected_version = get_project_version()
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == _EXPECTED_HTML_CONTENT_TYPE
    assert f"<title>Plastered v{expected_version}</title>" in resp.text
    # Header Help button (from the base template) + the big home-page Help button both reference the help modal.
    assert 'id="header-help-btn"' in resp.text
    assert resp.text.count('hx-get="/help_modal"') == 2
    # Static URLs must be root-relative: an absolute `http://<host>/static/...` URL (what a bare `url_for` renders)
    # breaks behind a reverse proxy, where the server-observed origin differs from the browser's and htmx refuses the
    # cross-origin request (`htmx:invalidPath`).
    assert 'href="/static/css/classless.css"' in resp.text
    assert 'src="/static/js/htmx.min.js"' in resp.text
    assert "http://testserver/static/" not in resp.text


def test_header_help_button_present_on_all_pages(client: TestClient) -> None:
    """The shared header's red Help button (opening the help modal) appears on every base-template page."""
    for path in ("/run_history", "/lfm_recommendations_scraper", "/config"):
        text = client.get(path).text
        assert 'id="header-help-btn"' in text
        assert 'hx-get="/help_modal"' in text
        assert "http://testserver/static/" not in text


def test_help_modal_fragment(client: TestClient) -> None:
    """The help modal's doc links are pinned to this build's release tag; it closes on an underlay (outside) click."""
    expected_version = get_project_version()
    resp = client.get("/help_modal")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == _EXPECTED_HTML_CONTENT_TYPE
    assert 'id="modal"' in resp.text
    assert 'class="modal-underlay" hx-on:click=' in resp.text
    assert '_="' not in resp.text  # no _hyperscript: it is not loaded
    for doc in ("getting_started.md", "FAQ.md", "config_reference.md"):
        assert f'href="https://github.com/windexvalence/plastered/blob/v{expected_version}/docs/{doc}"' in resp.text


def test_show_config_endpoint(valid_app_settings: AppSettings, client: TestClient) -> None:
    resp = client.get("/config")
    assert resp.status_code == 200
    resp.headers["content-type"] == _EXPECTED_HTML_CONTENT_TYPE
    assert "<title>Plastered Config</title>" in resp.text


def test_adhoc_search_page(client: TestClient) -> None:
    # Render for real (no TemplateResponse patch) to validate adhoc_search.html + base_template.html.
    resp = client.get("/adhoc")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == _EXPECTED_HTML_CONTENT_TYPE
    assert "Ad-hoc RED Search" in resp.text


@pytest.mark.parametrize(
    "form_data",
    [
        {"artist": "Fake Artist", "release": "Fake Album"},
        {"artist": "Fake Artist", "track": "Fake Track", "snatch": "true"},
        {"artist": "", "release": "Pulp Fiction", "release_type": "3"},
        {"release": "Pulp Fiction", "release_type": "3"},
    ],
)
def test_adhoc_search_submit(client: TestClient, form_data: dict[str, str]) -> None:
    with (
        patch("plastered.api.routes.webserver_routes.schedule_adhoc_search", return_value=69) as mock_schedule,
        patch.object(Jinja2Templates, "TemplateResponse") as mock_template_response_constructor,
    ):
        resp = client.post("/adhoc_search", data=form_data)
        assert resp.status_code == 200
        mock_schedule.assert_called_once()
        mock_template_response_constructor.assert_called_once()


@pytest.mark.parametrize(
    "form_data, expected_detail",
    [
        ({"artist": "Fake Artist"}, "requires at least one of &#39;release&#39; (album name) or &#39;track&#39;"),
        ({"artist": " ", "release": "Pulp Fiction"}, "requires a &#39;release_type&#39;"),
    ],
)
def test_adhoc_search_submit_invalid(client: TestClient, form_data: dict[str, str], expected_detail: str) -> None:
    """A rejected form renders the error fragment (422), which the page's before-swap handler swaps in."""
    with patch("plastered.api.routes.webserver_routes.schedule_adhoc_search") as mock_schedule:
        resp = client.post("/adhoc_search", data=form_data)
    assert resp.status_code == 422
    assert resp.headers["content-type"] == _EXPECTED_HTML_CONTENT_TYPE
    assert "Search not submitted:" in resp.text
    assert expected_detail in resp.text
    mock_schedule.assert_not_called()


def test_adhoc_search_page_swaps_in_rejections(client: TestClient) -> None:
    """The artist is optional in the form, and a 422 response is swapped into the result area rather than dropped."""
    text = client.get("/adhoc").text
    assert '<input type="text" id="artist" name="artist">' in text
    assert "event.detail.xhr.status === 422" in text


def test_adhoc_result_fragment_missing(client: TestClient) -> None:
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=None):
        resp = client.get("/adhoc_result?search_id=404")
        assert resp.status_code == 404


def _adhoc_result(
    status: Status, is_manual: bool = True, artist: str = "Fake Artist", **status_rows: object
) -> AdhocSearchResult:
    record = SearchRecord(
        id=69,
        submit_timestamp=1759680000,
        is_manual=is_manual,
        entity_type=EntityType.ALBUM,
        artist=artist,
        entity="Fake Album",
        status=status,
    )
    return AdhocSearchResult(searchrecord=record, **status_rows)


@pytest.mark.parametrize(
    "result, expected_snippet",
    [
        (_adhoc_result(Status.IN_PROGRESS), "Searching RED"),
        (
            _adhoc_result(
                Status.MATCHED,
                matched=Matched(
                    m_result_id=69,
                    tid=420,
                    red_permalink="https://red/x",
                    size_gb=1.0,
                    media="WEB",
                    format="FLAC",
                    encoding="Lossless",
                ),
            ),
            "Matched a release",
        ),
        (
            _adhoc_result(
                Status.GRABBED,
                grabbed=Grabbed(g_result_id=69, fl_token_used=False, snatch_path="/d/420.torrent", tid=420),
            ),
            "Downloaded the matched release",
        ),
        (
            _adhoc_result(Status.SKIPPED, skipped=Skipped(s_result_id=69, skip_reason=SkipReason.NO_MATCH_FOUND)),
            "No matching release was snatched",
        ),
        (_adhoc_result(Status.FAILED, failed=Failed(f_result_id=69, fail_reason=FailReason.OTHER)), "Search failed"),
    ],
)
def test_adhoc_result_fragment_renders(client: TestClient, result: AdhocSearchResult, expected_snippet: str) -> None:
    # Render for real to validate the fragment template across the in-progress + each terminal status branch.
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=result):
        resp = client.get("/adhoc_result?search_id=69")
        assert resp.status_code == 200
        assert expected_snippet in resp.text


def test_adhoc_result_fragment_matched_shows_download_button(client: TestClient) -> None:
    """A search-only (MATCHED) result offers a per-result Download button; a downloaded (GRABBED) result does not."""
    matched_result = _adhoc_result(
        Status.MATCHED, matched=Matched(m_result_id=69, tid=420, red_permalink="https://red/x", size_gb=1.0)
    )
    grabbed_result = _adhoc_result(
        Status.GRABBED, grabbed=Grabbed(g_result_id=69, fl_token_used=False, snatch_path="/d/420.torrent", tid=420)
    )
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=matched_result):
        matched_text = client.get("/adhoc_result?search_id=69").text
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=grabbed_result):
        grabbed_text = client.get("/adhoc_result?search_id=69").text
    assert 'hx-post="/adhoc_snatch"' in matched_text
    assert "Download this release" in matched_text
    assert "/adhoc_snatch" not in grabbed_text


@pytest.mark.parametrize("record_found", [True, False])
def test_adhoc_snatch_submit(client: TestClient, record_found: bool) -> None:
    mock_result = (
        _adhoc_result(
            Status.GRABBED, grabbed=Grabbed(g_result_id=69, fl_token_used=False, snatch_path="/d/420.torrent", tid=420)
        )
        if record_found
        else None
    )
    with (
        patch("plastered.api.routes.webserver_routes.adhoc_snatch_action", return_value=mock_result) as mock_snatch,
        patch.object(Jinja2Templates, "TemplateResponse") as mock_template_response_constructor,
    ):
        resp = client.post("/adhoc_snatch", data={"search_id": "69"})
        assert resp.status_code == (200 if record_found else 404)
        mock_snatch.assert_called_once()
        if record_found:
            mock_template_response_constructor.assert_called_once()


def test_adhoc_result_fragment_polls_in_place(client: TestClient) -> None:
    """An in-progress result re-requests and replaces itself, so it works wherever it is rendered (not just #adhoc-result)."""
    in_progress = _adhoc_result(Status.IN_PROGRESS)
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=in_progress):
        text = client.get("/adhoc_result?search_id=69").text
    assert 'hx-get="/adhoc_result?search_id=69"' in text
    assert 'hx-target="this"' in text
    assert 'hx-swap="outerHTML"' in text
    assert "#adhoc-result" not in text


def _step(position: int, stage: SearchStage, outcome: SearchStepOutcome, detail: str) -> SearchStep:
    return SearchStep(search_id=69, position=position, stage=stage, outcome=outcome, detail=detail)


_NO_MATCH_STEPS = [
    _step(0, SearchStage.RED_ARTIST, SearchStepOutcome.OK, 'RED lists 3 release groups for artist "Fake Artist"'),
    _step(1, SearchStage.RED_MATCH, SearchStepOutcome.WARNING, 'no release group titled like "Fake Album"'),
    _step(2, SearchStage.RED_MATCH, SearchStepOutcome.STOPPED, "No RED match found"),
]


def test_adhoc_result_fragment_renders_the_search_trace(client: TestClient) -> None:
    """A no-match result names the stage the search stopped at and shows the trace expanded, one row per step."""
    result = _adhoc_result(
        Status.SKIPPED, skipped=Skipped(s_result_id=69, skip_reason=SkipReason.NO_MATCH_FOUND), steps=_NO_MATCH_STEPS
    )
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=result):
        text = client.get("/adhoc_result?search_id=69").text
    assert "Stopped at <strong>RED release matching</strong>: No RED match found" in text
    assert '<details class="search-trace" open>' in text
    assert text.count('<li class="trace-') == 3
    assert 'class="trace-ok"' in text and 'class="trace-warning"' in text and 'class="trace-stopped"' in text
    assert "RED artist lookup" in text and "RED lists 3 release groups for artist" in text
    assert "no release group titled like" in text
    assert "Reason:" not in text


def test_adhoc_result_fragment_skipped_without_a_trace_shows_the_reason(client: TestClient) -> None:
    """A search recorded before traces existed still shows its skip reason (no stage to name)."""
    result = _adhoc_result(Status.SKIPPED, skipped=Skipped(s_result_id=69, skip_reason=SkipReason.NO_MATCH_FOUND))
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=result):
        text = client.get("/adhoc_result?search_id=69").text
    assert "Reason: No RED match found" in text
    assert "search-trace" not in text


def test_adhoc_result_fragment_trace_is_collapsed_for_a_match(client: TestClient) -> None:
    matched = _adhoc_result(
        Status.MATCHED,
        matched=Matched(m_result_id=69, tid=420, red_permalink="https://red/x", size_gb=1.0),
        steps=[_step(0, SearchStage.RED_MATCH, SearchStepOutcome.OK, "matched torrent 420")],
    )
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=matched):
        text = client.get("/adhoc_result?search_id=69").text
    assert '<details class="search-trace">' in text
    assert "matched torrent 420" in text


def test_adhoc_result_fragment_in_progress_shows_the_trace_so_far(client: TestClient) -> None:
    """While polling, the trace is a plain list (a toggle would be reset by every 2s swap)."""
    in_progress = _adhoc_result(Status.IN_PROGRESS, steps=_NO_MATCH_STEPS[:1])
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=in_progress):
        text = client.get("/adhoc_result?search_id=69").text
    assert 'hx-get="/adhoc_result?search_id=69"' in text
    assert "Search trace so far" in text
    assert "<details" not in text
    assert text.count('<li class="trace-') == 1
    assert "RED lists 3 release groups for artist" in text


def test_artistless_search_renders_without_an_artist(client: TestClient) -> None:
    """An artist-less search's heading names only the release, in the result fragment and in the trace modal."""
    result = _adhoc_result(
        Status.SKIPPED, artist="", skipped=Skipped(s_result_id=69, skip_reason=SkipReason.NO_MATCH_FOUND)
    )
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=result):
        fragment_text = client.get("/adhoc_result?search_id=69").text
        modal_text = client.get("/search_trace_modal?search_id=69").text
    assert '<h3>Result for "Fake Album"</h3>' in fragment_text
    assert '<h3>Search trace for "Fake Album"</h3>' in modal_text
    assert " by " not in fragment_text + modal_text


def test_search_trace_modal_fragment_renders_the_trace(client: TestClient) -> None:
    """The run-history trace modal renders the search's trace with a working underlay (outside) click + Close button."""
    result = _adhoc_result(
        Status.SKIPPED, skipped=Skipped(s_result_id=69, skip_reason=SkipReason.NO_MATCH_FOUND), steps=_NO_MATCH_STEPS
    )
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=result) as mock_action:
        resp = client.get("/search_trace_modal?search_id=69")
    mock_action.assert_called_once_with(search_id=69, session=ANY)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == _EXPECTED_HTML_CONTENT_TYPE
    text = resp.text
    assert 'id="modal"' in text
    assert 'class="modal-content modal-wide"' in text
    assert 'class="modal-underlay" hx-on:click=' in text
    assert ">Close</button>" in text
    assert 'Search trace for "Fake Album" by Fake Artist' in text
    assert "Ad-hoc search" in text
    assert "Stopped at <strong>RED release matching</strong>: No RED match found" in text
    assert text.count('<li class="trace-') == 3
    assert "RED lists 3 release groups for artist" in text
    assert "still in progress" not in text
    assert "hx-trigger" not in text  # the modal does not poll


def test_search_trace_modal_fragment_labels_scraper_records(client: TestClient) -> None:
    result = _adhoc_result(
        Status.SKIPPED,
        is_manual=False,
        skipped=Skipped(s_result_id=69, skip_reason=SkipReason.NO_MATCH_FOUND),
        steps=_NO_MATCH_STEPS,
    )
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=result):
        text = client.get("/search_trace_modal?search_id=69").text
    assert "Scraper recommendation" in text
    assert "Ad-hoc search" not in text


def test_search_trace_modal_fragment_without_steps_shows_empty_state(client: TestClient) -> None:
    """A search recorded before traces were kept (e.g. an old scraper rec) explains that no trace exists."""
    result = _adhoc_result(Status.SKIPPED, skipped=Skipped(s_result_id=69, skip_reason=SkipReason.NO_MATCH_FOUND))
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=result):
        text = client.get("/search_trace_modal?search_id=69").text
    assert "No search trace was recorded for this search" in text
    assert '<ol class="search-trace">' not in text
    assert "Stopped at" not in text
    assert "Skipped: No RED match found" in text  # the reason still shows without a stage to name


@pytest.mark.parametrize(
    "result, expected_reason",
    [
        (
            _adhoc_result(
                Status.SKIPPED,
                skipped=Skipped(s_result_id=69, skip_reason=SkipReason.ABOVE_MAX_ALLOWED_SIZE),
                steps=[_step(0, SearchStage.RED_MATCH, SearchStepOutcome.OK, "matched torrent 420")],
            ),
            f"Skipped: {SkipReason.ABOVE_MAX_ALLOWED_SIZE}",
        ),
        (
            _adhoc_result(
                Status.FAILED,
                failed=Failed(f_result_id=69, fail_reason=FailReason.OTHER),
                steps=[_step(0, SearchStage.RED_MATCH, SearchStepOutcome.OK, "matched torrent 420")],
            ),
            f"Failed: {FailReason.OTHER}",
        ),
    ],
)
def test_search_trace_modal_fragment_shows_the_reason_decided_after_the_chain(
    client: TestClient, result: AdhocSearchResult, expected_reason: str
) -> None:
    """A skip/failure decided after the chain (ratio cap, failed snatch) has no STOPPED step: show its bare reason."""
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=result):
        text = client.get("/search_trace_modal?search_id=69").text
    assert expected_reason in text
    assert "Stopped at" not in text
    assert text.count('<li class="trace-') == 1


def test_search_trace_modal_fragment_in_progress_shows_the_trace_so_far(client: TestClient) -> None:
    in_progress = _adhoc_result(Status.IN_PROGRESS, steps=_NO_MATCH_STEPS[:1])
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=in_progress):
        text = client.get("/search_trace_modal?search_id=69").text
    assert "still in progress" in text
    assert text.count('<li class="trace-') == 1
    assert "hx-trigger" not in text


def test_search_trace_modal_fragment_missing(client: TestClient) -> None:
    with patch("plastered.api.routes.webserver_routes.adhoc_result_action", return_value=None):
        resp = client.get("/search_trace_modal?search_id=69")
    assert resp.status_code == 404


def test_adhoc_retry_submit(client: TestClient) -> None:
    """The run-history Retry button re-submits the search and gets back the new search's polling fragment."""
    with patch("plastered.api.routes.webserver_routes.retry_adhoc_search", return_value=70) as mock_retry:
        resp = client.post("/adhoc_retry", data={"search_id": "69"})
    assert resp.status_code == 200
    assert mock_retry.call_args.kwargs["search_id"] == 69
    assert "Retried as search 70" in resp.text
    assert 'href="/run_history?search_id=70"' in resp.text
    assert 'hx-get="/adhoc_result?search_id=70"' in resp.text


def test_adhoc_retry_submit_end_to_end(client: TestClient) -> None:
    """Unpatched: a stored no-match ad-hoc search is re-submitted as a new IN_PROGRESS search via the app DB."""
    with Session(get_engine()) as session:
        record = SearchRecord(
            submit_timestamp=1,
            is_manual=True,
            entity_type=EntityType.TRACK,
            artist="Retry Artist",
            entity="Retry Track",
            status=Status.SKIPPED,
        )
        session.add(record)
        session.commit()
        session.refresh(record)
        original_id = record.id
    resp = client.post("/adhoc_retry", data={"search_id": str(original_id)})
    assert resp.status_code == 200
    with Session(get_engine()) as session:
        new_record = session.exec(
            select(SearchRecord).where(SearchRecord.artist == "Retry Artist", SearchRecord.id != original_id)
        ).one()
    assert new_record.status == Status.IN_PROGRESS
    assert new_record.entity_type == EntityType.TRACK
    assert new_record.entity == "Retry Track"
    assert f"Retried as search {new_record.id}" in resp.text
    assert f'hx-get="/adhoc_result?search_id={new_record.id}"' in resp.text


def test_adhoc_retry_submit_missing(client: TestClient) -> None:
    resp = client.post("/adhoc_retry", data={"search_id": "999999"})
    assert resp.status_code == 404


def test_adhoc_retry_submit_unrebuildable_renders_the_error(client: TestClient) -> None:
    """A search that cannot be retried renders the error fragment (422), which its container swaps in."""
    detail = "Ad-hoc search id=69 cannot be retried: An album search without an 'artist' requires a 'release_type'"
    with patch(
        "plastered.api.routes.webserver_routes.retry_adhoc_search",
        side_effect=HTTPException(status_code=422, detail=detail),
    ):
        resp = client.post("/adhoc_retry", data={"search_id": "69"})
    assert resp.status_code == 422
    assert "Search not submitted:" in resp.text
    assert "cannot be retried" in resp.text


def test_lfm_scraper_page(client: TestClient) -> None:
    # Render for real to validate lfm_scraper.html + its controls.
    resp = client.get("/lfm_recommendations_scraper")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == _EXPECTED_HTML_CONTENT_TYPE
    assert "Last.fm Recommendations Scraper" in resp.text
    assert 'name="rec_type"' in resp.text and 'name="snatch"' in resp.text
    # The scheduled-scrapes section at the bottom loads its fragment on render.
    assert "Scheduled scrapes" in resp.text
    assert 'id="scrape-schedule"' in resp.text and 'hx-get="/scrape_schedule"' in resp.text


@pytest.mark.parametrize("form_data", [{}, {"rec_type": "album", "snatch": "true"}])
def test_lfm_scraper_run_submit(client: TestClient, form_data: dict[str, str]) -> None:
    """Submitting the scraper form creates a ScraperRun and returns the status fragment (background task stubbed)."""
    with (
        patch("plastered.api.routes.webserver_routes.create_scraper_run", return_value=7) as mock_create,
        patch(
            "plastered.api.routes.webserver_routes.get_scraper_run_action",
            return_value=ScraperRun(id=7, submit_timestamp=1759680000, snatch_enabled=False, rec_types="album"),
        ),
    ):
        resp = client.post("/lfm_scraper_run", data=form_data)
        assert resp.status_code == 200
        mock_create.assert_called_once()


@pytest.mark.parametrize("found", [True, False])
def test_lfm_scraper_status_fragment(client: TestClient, found: bool) -> None:
    run = (
        ScraperRun(
            id=7,
            submit_timestamp=1759680000,
            snatch_enabled=True,
            rec_types="album,track",
            status=ScraperRunStatus.IN_PROGRESS,
            stage="searching",
            progress_current=2,
            progress_total=5,
        )
        if found
        else None
    )
    with patch("plastered.api.routes.webserver_routes.get_scraper_run_action", return_value=run):
        resp = client.get("/lfm_scraper_status?run_id=7")
        assert resp.status_code == (200 if found else 404)
        if found:
            assert "processing recommendation" in resp.text
            assert '<progress value="2" max="5">' in resp.text


@pytest.mark.parametrize(
    "run, expected_snippet",
    [
        (
            ScraperRun(
                id=1,
                submit_timestamp=1,
                snatch_enabled=False,
                rec_types="album",
                status=ScraperRunStatus.IN_PROGRESS,
                stage="scraping",
            ),
            "Scraping Last.fm",
        ),
        (
            ScraperRun(
                id=1,
                submit_timestamp=1,
                snatch_enabled=True,
                rec_types="album,track",
                status=ScraperRunStatus.COMPLETED,
                total_recs=12,
            ),
            "Scrape complete",
        ),
        (
            ScraperRun(
                id=1,
                submit_timestamp=1,
                snatch_enabled=False,
                rec_types="album",
                status=ScraperRunStatus.FAILED,
                error="boom",
            ),
            "Scrape failed",
        ),
    ],
)
def test_lfm_scraper_status_fragment_renders_stages(client: TestClient, run: ScraperRun, expected_snippet: str) -> None:
    with patch("plastered.api.routes.webserver_routes.get_scraper_run_action", return_value=run):
        text = client.get("/lfm_scraper_status?run_id=1").text
    assert expected_snippet in text


def _scrape_schedule_response(last_run: ScraperRun | None = None) -> ScrapeScheduleResponse:
    return ScrapeScheduleResponse(
        schedule=ScrapeSchedule(
            id=1,
            cadence=ScrapeCadence.EVERY_OTHER_WEEK,
            hour=3,
            minute=30,
            rec_type=EntityType.ALBUM,
            snatch_enabled=True,
            start_timestamp=1759680000,
            created_timestamp=1759670000,
            last_run_id=last_run.id if last_run is not None else None,
        ),
        next_run_timestamp=1760889600,
        last_run=last_run,
    )


def test_scrape_schedule_fragment_unconfigured(client: TestClient) -> None:
    with patch("plastered.api.routes.webserver_routes.get_scrape_schedule_response", return_value=None):
        resp = client.get("/scrape_schedule")
    assert resp.status_code == 200
    assert "No scheduled scrape is configured" in resp.text
    assert "Save schedule" in resp.text
    assert "/scrape_schedule" in resp.text and 'hx-delete="/scrape_schedule"' not in resp.text
    # Every pre-defined cadence is offered; the time input defaults to 03:00.
    for cadence in ScrapeCadence:
        assert f'<option value="{cadence.value}">' in resp.text
    assert 'name="run_at" value="03:00"' in resp.text


@pytest.mark.parametrize("with_last_run", [False, True])
def test_scrape_schedule_fragment_configured(client: TestClient, with_last_run: bool) -> None:
    last_run = (
        ScraperRun(
            id=7,
            submit_timestamp=1759680000,
            snatch_enabled=True,
            rec_types="album",
            status=ScraperRunStatus.COMPLETED,
            total_recs=3,
        )
        if with_last_run
        else None
    )
    with patch(
        "plastered.api.routes.webserver_routes.get_scrape_schedule_response",
        return_value=_scrape_schedule_response(last_run=last_run),
    ):
        resp = client.get("/scrape_schedule")
    assert resp.status_code == 200
    assert "A scheduled scrape is configured" in resp.text
    assert "every other week at 03:30" in resp.text
    assert 'hx-delete="/scrape_schedule"' in resp.text and "Remove schedule" in resp.text
    # The form is pre-filled from the current schedule.
    assert "Update schedule" in resp.text
    assert '<option value="every_other_week" selected>' in resp.text
    assert '<option value="album" selected>' in resp.text
    assert 'name="snatch" value="true" checked' in resp.text
    assert 'name="run_at" value="03:30"' in resp.text
    # The last scheduled run (with a run-history link) only renders once one has happened.
    assert ("completed" in resp.text) is with_last_run
    assert ('href="/run_history"' in resp.text) is with_last_run


def test_scrape_schedule_submit(client: TestClient) -> None:
    with patch(
        "plastered.api.routes.webserver_routes.set_scrape_schedule", return_value=_scrape_schedule_response()
    ) as mock_set:
        resp = client.post(
            "/scrape_schedule", data={"cadence": "weekly", "run_at": "04:15", "rec_type": "track", "snatch": "true"}
        )
    assert resp.status_code == 200
    assert "A scheduled scrape is configured" in resp.text
    assert mock_set.call_args.kwargs["schedule_request"] == ScrapeScheduleRequest(
        cadence=ScrapeCadence.WEEKLY, hour=4, minute=15, rec_type=EntityType.TRACK, snatch=True
    )


def test_scrape_schedule_submit_defaults(client: TestClient) -> None:
    """Only the cadence is required: the time defaults to 03:00, all rec types (per config), downloads off."""
    with patch(
        "plastered.api.routes.webserver_routes.set_scrape_schedule", return_value=_scrape_schedule_response()
    ) as mock_set:
        resp = client.post("/scrape_schedule", data={"cadence": "daily"})
    assert resp.status_code == 200
    assert mock_set.call_args.kwargs["schedule_request"] == ScrapeScheduleRequest(cadence=ScrapeCadence.DAILY)


@pytest.mark.parametrize(
    "form_data", [{"cadence": "hourly", "run_at": "03:00"}, {"cadence": "daily", "run_at": "3pm"}, {}]
)
def test_scrape_schedule_submit_invalid(client: TestClient, form_data: dict[str, str]) -> None:
    with patch("plastered.api.routes.webserver_routes.set_scrape_schedule") as mock_set:
        resp = client.post("/scrape_schedule", data=form_data)
    assert resp.status_code == 422
    mock_set.assert_not_called()


def test_scrape_schedule_delete(client: TestClient) -> None:
    with patch("plastered.api.routes.webserver_routes.clear_scrape_schedule") as mock_clear:
        resp = client.delete("/scrape_schedule")
    assert resp.status_code == 200
    mock_clear.assert_called_once()
    assert "No scheduled scrape is configured" in resp.text


def test_runs_page(client: TestClient) -> None:
    # Render for real to validate run_history_page.html + its filter/sort controls.
    resp = client.get("/run_history")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == _EXPECTED_HTML_CONTENT_TYPE
    assert "Plastered Run History" in resp.text
    assert 'id="run-history-controls"' in resp.text
    assert 'id="run-history-list"' in resp.text


def _run_history_page(rows: list[RunHistoryRow], **kwargs: object) -> RunHistoryPageResponse:
    defaults = dict(page=1, page_size=50, total_count=len(rows), total_pages=1, sort_desc=True)
    defaults.update(kwargs)
    return RunHistoryPageResponse(rows=rows, **defaults)  # type: ignore[arg-type]


def _adhoc_row(**rec_kwargs: object) -> RunHistoryRow:
    rec = SearchRecord(**rec_kwargs)  # type: ignore[arg-type]
    return RunHistoryRow(kind="adhoc", sort_timestamp=rec.submit_timestamp, adhoc=RunHistoryItem(searchrecord=rec))


def test_run_history_list_fragment_renders_accordion(client: TestClient) -> None:
    """The fragment renders one accordion row per run with the summary line and a Next page control."""
    grabbed_rec = SearchRecord(
        id=1,
        submit_timestamp=1759680000,
        is_manual=True,
        entity_type=EntityType.ALBUM,
        artist="Aphex Twin",
        entity="Drukqs",
        status=Status.GRABBED,
    )
    rows = [
        RunHistoryRow(
            kind="adhoc",
            sort_timestamp=grabbed_rec.submit_timestamp,
            adhoc=RunHistoryItem(
                searchrecord=grabbed_rec,
                grabbed=Grabbed(g_result_id=1, fl_token_used=True, snatch_path="/d/1.torrent", tid=11),
            ),
        )
    ]
    page = _run_history_page(rows, page=1, page_size=1, total_count=2, total_pages=2)
    with patch("plastered.api.routes.webserver_routes.run_history_page_action", return_value=page):
        text = client.get("/run_history_list").text
    assert "<details" in text
    assert "Artist: <strong>Aphex Twin</strong>" in text
    assert "Status: <strong>snatched</strong>" in text  # grabbed -> snatched label
    assert "Next →" in text  # page 1 of 2 -> Next control present


def test_run_history_list_fragment_renders_an_artistless_search(client: TestClient) -> None:
    rec = SearchRecord(
        id=1,
        submit_timestamp=1759680000,
        is_manual=True,
        entity_type=EntityType.ALBUM,
        artist="",
        entity="Pulp Fiction",
        status=Status.MATCHED,
    )
    rows = [RunHistoryRow(kind="adhoc", sort_timestamp=rec.submit_timestamp, adhoc=RunHistoryItem(searchrecord=rec))]
    page = _run_history_page(rows, page=1, page_size=1, total_count=1, total_pages=1)
    with patch("plastered.api.routes.webserver_routes.run_history_page_action", return_value=page):
        text = client.get("/run_history_list").text
    assert "Artist: <strong>—</strong>" in text
    assert "<tr><td>Artist</td><td>—</td></tr>" in text


def test_run_history_list_fragment_renders_scraper_run_row(client: TestClient) -> None:
    """A scraper run renders as a distinctly-styled accordion row that nests the recs it pulled."""
    scraper_run = ScraperRun(
        id=3,
        submit_timestamp=1759680000,
        finished_timestamp=1759680100,
        snatch_enabled=True,
        rec_types="album,track",
        status=ScraperRunStatus.COMPLETED,
        total_recs=1,
    )
    nested_rec = SearchRecord(
        id=9,
        submit_timestamp=1759680050,
        is_manual=False,
        entity_type=EntityType.ALBUM,
        artist="Scraped Artist",
        entity="Scraped Album",
        status=Status.SKIPPED,
    )
    rows = [
        RunHistoryRow(
            kind="scraper",
            sort_timestamp=scraper_run.submit_timestamp,
            scraper=scraper_run,
            scraper_recs=[RunHistoryItem(searchrecord=nested_rec)],
        )
    ]
    page = _run_history_page(rows)
    with patch("plastered.api.routes.webserver_routes.run_history_page_action", return_value=page):
        text = client.get("/run_history_list").text
    assert 'class="scraper-run"' in text  # distinct styling hook
    assert "LFM scraper run" in text
    assert "Recommendations pulled (1)" in text
    assert "Scraped Artist" in text  # nested rec shown on expand


def test_run_history_list_fragment_links_to_the_search_trace(client: TestClient) -> None:
    """Every ad-hoc row offers a "View search trace" link that opens the trace modal over the page."""
    row = _adhoc_row(
        id=1,
        submit_timestamp=1759680000,
        is_manual=True,
        entity_type=EntityType.ALBUM,
        artist="Aphex Twin",
        entity="Drukqs",
        status=Status.SKIPPED,
    )
    with patch("plastered.api.routes.webserver_routes.run_history_page_action", return_value=_run_history_page([row])):
        text = client.get("/run_history_list").text
    assert "<td>Search trace</td>" in text
    assert 'hx-get="/search_trace_modal?search_id=1"' in text
    assert 'hx-target="body"' in text
    assert 'hx-swap="beforeend"' in text
    assert text.count("View search trace") == 1


def _skipped_item(search_id: int, skip_reason: SkipReason | None, is_manual: bool = True) -> RunHistoryItem:
    rec = SearchRecord(
        id=search_id,
        submit_timestamp=1759680000,
        is_manual=is_manual,
        entity_type=EntityType.ALBUM,
        artist="Skipped Artist",
        entity="Skipped Album",
        status=Status.SKIPPED,
    )
    skipped = Skipped(s_result_id=search_id, skip_reason=skip_reason) if skip_reason is not None else None
    return RunHistoryItem(searchrecord=rec, skipped=skipped)


def test_run_history_item_is_retryable() -> None:
    """Only an ad-hoc search skipped for lack of a RED match is offered for retry."""
    assert _skipped_item(5, SkipReason.NO_MATCH_FOUND).is_retryable is True
    assert _skipped_item(5, SkipReason.ABOVE_MAX_ALLOWED_SIZE).is_retryable is False
    assert _skipped_item(5, SkipReason.NO_MATCH_FOUND, is_manual=False).is_retryable is False
    assert _skipped_item(5, None).is_retryable is False


def test_run_history_list_fragment_offers_retry_for_no_match_skips(client: TestClient) -> None:
    """A skipped ad-hoc row shows a Retry button next to the reason only when no RED match was found."""
    rows = [
        RunHistoryRow(kind="adhoc", sort_timestamp=1759680000, adhoc=_skipped_item(7, SkipReason.NO_MATCH_FOUND)),
        RunHistoryRow(
            kind="adhoc", sort_timestamp=1759680000, adhoc=_skipped_item(8, SkipReason.ABOVE_MAX_ALLOWED_SIZE)
        ),
    ]
    with patch("plastered.api.routes.webserver_routes.run_history_page_action", return_value=_run_history_page(rows)):
        text = client.get("/run_history_list").text
    assert text.count("Retry search") == 1
    assert text.count('hx-post="/adhoc_retry"') == 1
    assert """hx-vals='{"search_id": 7}'""" in text
    assert 'hx-target="#adhoc-retry-7"' in text
    assert 'id="adhoc-retry-7"' in text  # the inline container the retried search's result renders into
    assert "event.detail.xhr.status === 422" in text  # ...which also swaps in a 422 error fragment
    assert "adhoc-retry-8" not in text


def _scraper_recs(snatch_enabled: bool, batch: RecDownloadBatch | None = None):
    run = ScraperRun(
        id=5,
        submit_timestamp=1759680000,
        finished_timestamp=1759680100,
        snatch_enabled=snatch_enabled,
        rec_types="album",
        status=ScraperRunStatus.COMPLETED,
        total_recs=2,
    )
    matched_rec = RunHistoryItem(
        searchrecord=SearchRecord(
            id=10,
            submit_timestamp=1759680010,
            is_manual=False,
            entity_type=EntityType.ALBUM,
            artist="Matched Artist",
            entity="Matched Album",
            status=Status.MATCHED,
        ),
        matched=Matched(m_result_id=10, tid=100, red_permalink="https://red/100", size_gb=1.0),
    )
    skipped_rec = RunHistoryItem(
        searchrecord=SearchRecord(
            id=11,
            submit_timestamp=1759680011,
            is_manual=False,
            entity_type=EntityType.ALBUM,
            artist="Skipped Artist",
            entity="Skipped Album",
            status=Status.SKIPPED,
        )
    )
    return run, [matched_rec, skipped_rec], batch


def test_scraper_run_recs_fragment_interactive_for_disabled_downloads(client: TestClient) -> None:
    """A downloads-disabled run with a matched rec shows the Download Match? column + checkbox + batch controls."""
    with patch("plastered.api.routes.webserver_routes.scraper_run_recs_action", return_value=_scraper_recs(False)):
        text = client.get("/scraper_run_recs?run_id=5").text
    assert "Download Match?" in text
    assert 'name="search_ids" value="10"' in text  # checkbox for the matched rec
    assert "Snatch selected recs" in text
    assert "Download all (1)" in text


def test_scraper_run_recs_fragment_shows_request_failure_skip_reasons(client: TestClient) -> None:
    """Recs skipped due to a failed LFM/MB API request show those distinct skip reasons in the run's recs table."""
    run, _, batch = _scraper_recs(True)
    failure_recs = [
        RunHistoryItem(
            searchrecord=SearchRecord(
                id=12,
                submit_timestamp=1759680012,
                is_manual=False,
                entity_type=EntityType.ALBUM,
                artist="LFM Failure Artist",
                entity="LFM Failure Album",
                status=Status.SKIPPED,
            ),
            skipped=Skipped(s_result_id=12, skip_reason=SkipReason.LFM_REQUEST_FAILURE),
        ),
        RunHistoryItem(
            searchrecord=SearchRecord(
                id=13,
                submit_timestamp=1759680013,
                is_manual=False,
                entity_type=EntityType.TRACK,
                artist="MB Failure Artist",
                entity="MB Failure Track",
                status=Status.SKIPPED,
            ),
            skipped=Skipped(s_result_id=13, skip_reason=SkipReason.MB_REQUEST_FAILURE),
        ),
    ]
    with patch(
        "plastered.api.routes.webserver_routes.scraper_run_recs_action", return_value=(run, failure_recs, batch)
    ):
        text = client.get("/scraper_run_recs?run_id=5").text
    assert SkipReason.LFM_REQUEST_FAILURE.value in text
    assert SkipReason.MB_REQUEST_FAILURE.value in text


def test_scraper_run_recs_fragment_readonly_when_downloads_enabled(client: TestClient) -> None:
    """A downloads-enabled run shows a read-only recs table (no download controls)."""
    with patch("plastered.api.routes.webserver_routes.scraper_run_recs_action", return_value=_scraper_recs(True)):
        text = client.get("/scraper_run_recs?run_id=5").text
    assert "Download Match?" not in text
    assert "Snatch selected recs" not in text


@pytest.mark.parametrize("snatch_enabled", [False, True])
def test_scraper_run_recs_fragment_links_to_the_search_trace(client: TestClient, snatch_enabled: bool) -> None:
    """Both the interactive and the read-only recs tables carry a "Search trace" column linking every rec's trace."""
    with patch(
        "plastered.api.routes.webserver_routes.scraper_run_recs_action", return_value=_scraper_recs(snatch_enabled)
    ):
        text = client.get("/scraper_run_recs?run_id=5").text
    assert text.count("<th>Search trace</th>") == 1
    assert 'hx-get="/search_trace_modal?search_id=10"' in text
    assert 'hx-get="/search_trace_modal?search_id=11"' in text
    assert text.count("View search trace") == 2


def test_scraper_run_recs_fragment_shows_batch_progress(client: TestClient) -> None:
    batch = RecDownloadBatch(id=1, scraper_run_id=5, submit_timestamp=1, total=2, completed=1)
    with patch(
        "plastered.api.routes.webserver_routes.scraper_run_recs_action", return_value=_scraper_recs(False, batch)
    ):
        text = client.get("/scraper_run_recs?run_id=5").text
    assert "Downloading selected recommendations" in text
    assert '<progress value="1" max="2">' in text


def test_scraper_run_recs_fragment_missing(client: TestClient) -> None:
    with patch("plastered.api.routes.webserver_routes.scraper_run_recs_action", return_value=None):
        assert client.get("/scraper_run_recs?run_id=999").status_code == 404


@pytest.mark.parametrize("download_all", [False, True])
def test_scraper_run_snatch_submit_schedules_batch(client: TestClient, download_all: bool) -> None:
    run = _scraper_recs(False)[0]
    with (
        patch("plastered.api.routes.webserver_routes.get_scraper_run_action", return_value=run),
        patch("plastered.api.routes.webserver_routes.scraper_run_matched_rec_ids", return_value=[10]),
        patch("plastered.api.routes.webserver_routes.get_latest_rec_download_batch", return_value=None),
        patch("plastered.api.routes.webserver_routes.create_rec_download_batch", return_value=1) as mock_create,
        patch("plastered.api.routes.webserver_routes.scraper_run_recs_action", return_value=_scraper_recs(False)),
    ):
        data = {"run_id": "5"}
        if download_all:
            data["download_all"] = "true"
        else:
            data["search_ids"] = "10"
        resp = client.post("/scraper_run_snatch", data=data)
        assert resp.status_code == 200
        mock_create.assert_called_once()  # a download batch was created + scheduled


def test_scraper_run_snatch_submit_noop_when_nothing_selected(client: TestClient) -> None:
    run = _scraper_recs(False)[0]
    with (
        patch("plastered.api.routes.webserver_routes.get_scraper_run_action", return_value=run),
        patch("plastered.api.routes.webserver_routes.scraper_run_matched_rec_ids", return_value=[10]),
        patch("plastered.api.routes.webserver_routes.get_latest_rec_download_batch", return_value=None),
        patch("plastered.api.routes.webserver_routes.create_rec_download_batch", return_value=1) as mock_create,
        patch("plastered.api.routes.webserver_routes.scraper_run_recs_action", return_value=_scraper_recs(False)),
    ):
        # No checkbox selected and not download_all -> nothing to snatch.
        resp = client.post("/scraper_run_snatch", data={"run_id": "5"})
        assert resp.status_code == 200
        mock_create.assert_not_called()


def test_scraper_run_snatch_submit_missing_run(client: TestClient) -> None:
    with patch("plastered.api.routes.webserver_routes.get_scraper_run_action", return_value=None):
        assert client.post("/scraper_run_snatch", data={"run_id": "999"}).status_code == 404


def test_run_history_list_fragment_empty(client: TestClient) -> None:
    page = _run_history_page([])
    with patch("plastered.api.routes.webserver_routes.run_history_page_action", return_value=page):
        text = client.get("/run_history_list").text
    assert "No runs found." in text


def test_run_history_list_endpoint_passes_filters(client: TestClient) -> None:
    page = _run_history_page([])
    with patch("plastered.api.routes.webserver_routes.run_history_page_action", return_value=page) as mock_action:
        client.get("/run_history_list?page=3&status=grabbed&q=foo&sort=asc")
    kwargs = mock_action.call_args.kwargs
    assert kwargs["page"] == 3
    assert kwargs["status_filter"] == Status.GRABBED
    assert kwargs["query"] == "foo"
    assert kwargs["sort_desc"] is False


def test_run_history_list_endpoint_ignores_blank_and_invalid_status(client: TestClient) -> None:
    page = _run_history_page([])
    with patch("plastered.api.routes.webserver_routes.run_history_page_action", return_value=page) as mock_action:
        client.get("/run_history_list?status=&q=")
    kwargs = mock_action.call_args.kwargs
    assert kwargs["status_filter"] is None
    assert kwargs["query"] is None


def test_format_timestamp_filter() -> None:
    assert _format_timestamp(None) == "—"
    assert isinstance(_format_timestamp(1759680000), str) and len(_format_timestamp(1759680000)) == len(
        "2025-01-01 00:00:00"
    )


def test_stage_label_filter() -> None:
    assert _stage_label(SearchStage.RED_MATCH) == "RED release matching"
    assert _stage_label("lfm_track_info") == "Last.fm track lookup"


def test_status_label_filter() -> None:
    assert _status_label(None) == "unknown"
    assert _status_label(Status.GRABBED) == "snatched"
    assert _status_label(Status.MATCHED) == "found"
    assert _status_label(Status.IN_PROGRESS) == "in progress"
    assert _status_label("some-unmapped-value") == "some-unmapped-value"


def test_user_details_page(client: TestClient) -> None:
    with patch.object(Jinja2Templates, "TemplateResponse") as mock_template_response_constructor:
        resp = client.get("/user_details")
        assert resp.status_code == 200
        mock_template_response_constructor.assert_called_once_with(
            request=ANY, name="user_details.html", context={"user_id": ANY, "available_fl_tokens": ANY}
        )


def test_result_modal(client: TestClient) -> None:
    with patch.object(Jinja2Templates, "TemplateResponse") as mock_template_response_constructor:
        resp = client.get("/result_modal")
        assert resp.status_code == 200
        mock_template_response_constructor.assert_called_once()


def test_result_modal_fragment_renders_a_closable_modal(client: TestClient) -> None:
    # Render for real to validate result_modal.html: it closes on an underlay (outside) click and the Close button.
    text = client.get("/result_modal?status=done&foo=bar").text
    assert 'id="modal"' in text
    assert "Final State: done" in text
    assert "<td>foo</td>" in text
    assert text.count("""hx-on:click="this.closest('#modal').remove()\"""") == 2
    assert '_="' not in text
