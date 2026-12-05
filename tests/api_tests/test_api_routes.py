from pathlib import Path
from typing import Any
from unittest.mock import patch, ANY

from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient
import pytest

from plastered.api.api_models import (
    AdhocSearchResult,
    RunHistoryItem,
    RunHistoryListResponse,
    ScrapeScheduleRequest,
    ScrapeScheduleResponse,
)
from plastered.api.constants import SUB_CONF_NAMES
from plastered.config.app_settings import AppSettings
from plastered.db.db_models import Grabbed, ScrapeCadence, ScrapeSchedule, SearchRecord, SkipReason, Skipped, Status
from plastered.models.types import EntityType
from plastered.version import get_project_version


def test_healthcheck_endpoint(client: TestClient) -> None:
    expected_json = {"version": f"{get_project_version()}"}
    resp = client.get("/api/healthcheck")
    assert resp.status_code == 200
    assert resp.json() == expected_json


def test_show_config_endpoint(client: TestClient) -> None:
    with patch(
        "plastered.api.routes.api_routes.show_config_action", return_value={"fake-key": "fake-value"}
    ) as mock_show_config_action:
        resp = client.get("/api/config")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/json", f"{resp.headers=}"
        mock_show_config_action.assert_called_once()


@pytest.fixture(scope="session")
def mock_htmx_request_headers() -> dict[str, str]:
    return {"HX-Request": "true"}


@pytest.fixture(scope="session")
def mock_conf_dict() -> dict[str, Any]:
    return {"red": {sub_conf_name: "fake_value" for sub_conf_name in SUB_CONF_NAMES}}


@pytest.mark.parametrize(
    "sub_conf, expected_status_code",
    [(None, 200), ("format_preferences", 200), ("search", 200), ("snatches", 200), ("bad_key", 404)],
)
def test_show_config_endpoint_htmx(
    client: TestClient,
    mock_conf_dict: dict[str, Any],
    mock_htmx_request_headers: dict[str, str],
    sub_conf: str | None,
    expected_status_code: int,
) -> None:
    req_pathstr = "/api/config" + (f"?sub_conf={sub_conf}" if sub_conf else "")
    with (
        patch(
            "plastered.api.routes.api_routes.show_config_action", return_value=mock_conf_dict
        ) as mock_show_config_action,
        patch.object(Jinja2Templates, "TemplateResponse") as mock_template_response_constructor,
    ):
        resp = client.get(req_pathstr, headers=mock_htmx_request_headers)
        assert resp.status_code == expected_status_code
        if expected_status_code == 200:
            mock_template_response_constructor.assert_called_once()
        mock_show_config_action.assert_called_once()


def test_show_config_sub_conf_fragment_renders_a_closable_modal(
    client: TestClient, mock_htmx_request_headers: dict[str, str]
) -> None:
    # Render for real to validate sub_conf_table_fragment.html: an underlay (outside) click + Close button close it.
    resp = client.get("/api/config?sub_conf=search", headers=mock_htmx_request_headers)
    assert resp.status_code == 200
    assert 'id="modal"' in resp.text
    assert resp.text.count("""hx-on:click="this.closest('#modal').remove()\"""") == 2
    assert '_="' not in resp.text


@pytest.mark.parametrize("mock_record_found", [False, True])
def test_inspect_run_endpoint(client: TestClient, mock_record_found: bool) -> None:
    mock_id = 69
    mock_record = (
        SearchRecord(
            id=mock_id,
            submit_timestamp=1759680000,
            is_manual=True,
            entity_type=EntityType.ALBUM,
            artist="Fake Artist",
            entity="Fake Name",
        )
        if mock_record_found
        else None
    )
    with patch("plastered.api.routes.api_routes.inspect_run_action", return_value=mock_record) as mock_inspect_fn:
        resp = client.get(f"/api/inspect_run?run_id={mock_id}")
        if mock_record_found:
            assert resp.status_code == 200
            assert resp.json() == mock_record.model_dump()
        else:
            assert resp.status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"search": {"artist": "Fake Artist", "release": "Fake Album"}},
        {"search": {"artist": "Fake Artist", "track": "Fake Track"}, "overrides": {"snatch": True}},
        {"search": {"release": "Pulp Fiction", "release_type": 3}},
    ],
)
def test_adhoc_search_endpoint(client: TestClient, body: dict) -> None:
    with patch("plastered.api.routes.api_routes.schedule_adhoc_search", return_value=69) as mock_schedule:
        resp = client.post("/api/adhoc_search", json=body)
        assert resp.status_code == 202
        data = resp.json()
        assert data["search_id"] == 69
        assert data["status"] == "in_progress"
        assert data["result_url"] == "/api/adhoc_result?search_id=69"
        mock_schedule.assert_called_once()


@pytest.mark.parametrize(
    "search",
    [
        pytest.param({"artist": "Fake Artist"}, id="neither-release-nor-track"),
        pytest.param({"artist": "", "release": "Pulp Fiction", "release_type": 3}, id="empty-artist"),
        pytest.param({"release": "Pulp Fiction"}, id="no-artist-no-release-type"),
        pytest.param({"track": "Misirlou", "release_type": 3}, id="track-without-artist"),
    ],
)
def test_adhoc_search_endpoint_invalid(client: TestClient, search: dict) -> None:
    """Request-body validation rejects (422) a search the `AdhocSearch` rules don't allow."""
    with patch("plastered.api.routes.api_routes.schedule_adhoc_search") as mock_schedule:
        resp = client.post("/api/adhoc_search", json={"search": search})
    assert resp.status_code == 422
    mock_schedule.assert_not_called()


@pytest.mark.parametrize("record_found", [True, False])
def test_adhoc_result_endpoint(client: TestClient, record_found: bool) -> None:
    mock_result = (
        AdhocSearchResult(
            searchrecord=SearchRecord(
                id=69,
                submit_timestamp=1759680000,
                is_manual=True,
                entity_type=EntityType.ALBUM,
                artist="Fake Artist",
                entity="Fake Album",
                status=Status.MATCHED,
            )
        )
        if record_found
        else None
    )
    with patch("plastered.api.routes.api_routes.adhoc_result_action", return_value=mock_result):
        resp = client.get("/api/adhoc_result?search_id=69")
        assert resp.status_code == (200 if record_found else 404)


@pytest.mark.parametrize("record_found", [True, False])
def test_adhoc_snatch_endpoint(client: TestClient, record_found: bool) -> None:
    mock_result = (
        AdhocSearchResult(
            searchrecord=SearchRecord(
                id=69,
                submit_timestamp=1759680000,
                is_manual=True,
                entity_type=EntityType.ALBUM,
                artist="Fake Artist",
                entity="Fake Album",
                status=Status.GRABBED,
            )
        )
        if record_found
        else None
    )
    with patch("plastered.api.routes.api_routes.adhoc_snatch_action", return_value=mock_result) as mock_snatch:
        resp = client.post("/api/adhoc_snatch?search_id=69")
        assert resp.status_code == (200 if record_found else 404)
        mock_snatch.assert_called_once()


@pytest.mark.parametrize("snatch", [False, True])
@pytest.mark.parametrize(
    "rec_type, expected_rt_cli_override_arg",
    [
        (EntityType("track"), [EntityType("track")]),
        (EntityType("album"), [EntityType("album")]),
        (None, [EntityType("album"), EntityType("track")]),
    ],
)
def test_scrape_endpoint(
    client: TestClient, snatch: bool, rec_type: EntityType | None, expected_rt_cli_override_arg: list[EntityType]
) -> None:
    request_path = f"/api/scrape?snatch={str(snatch).lower()}"
    if rec_type is not None:
        request_path += f"&rec_type={rec_type}"
    with patch("plastered.api.routes.api_routes.scrape_action", return_value=None) as mock_scrape_action:
        resp = client.post(request_path)
        assert resp.status_code == 200
        mock_scrape_action.assert_called_once_with(
            app_settings=ANY, rec_types_to_scrape_override=expected_rt_cli_override_arg, snatch_override=snatch
        )


@pytest.mark.parametrize(
    "mock_response_model",
    [
        pytest.param(RunHistoryListResponse(runs=[], since_timestamp=1759680000), id="no-history"),
        pytest.param(
            RunHistoryListResponse(
                runs=[
                    RunHistoryItem(
                        searchrecord=SearchRecord(
                            id=69,
                            submit_timestamp=1759680001,
                            is_manual=True,
                            entity_type=EntityType.ALBUM,
                            artist="Fake Artist",
                            entity="Fake Album",
                        ),
                        skipped=Skipped(id=420, s_result_id=69, skip_reason=SkipReason.NO_MATCH_FOUND),
                    )
                ],
                since_timestamp=1759680000,
            ),
            id="single-history-entry",
        ),
        pytest.param(
            RunHistoryListResponse(
                runs=[
                    RunHistoryItem(
                        searchrecord=SearchRecord(
                            id=69,
                            submit_timestamp=1759680001,
                            is_manual=True,
                            entity_type=EntityType.ALBUM,
                            artist="Fake Artist",
                            entity="Fake Album",
                        ),
                        skipped=Skipped(id=420, s_result_id=69, skip_reason=SkipReason.NO_MATCH_FOUND),
                    ),
                    RunHistoryItem(
                        searchrecord=SearchRecord(
                            id=666,
                            submit_timestamp=1759680001,
                            is_manual=True,
                            entity_type=EntityType.TRACK,
                            artist="Faker Artist",
                            entity="Fake Track",
                        ),
                        grabbed=Grabbed(id=421, g_result_id=666, fl_token_used=False, tid=69420),
                    ),
                ],
                since_timestamp=1759680000,
            ),
            id="multi-history-entry",
        ),
    ],
)
def test_run_history_endpoint(client: TestClient, mock_response_model: RunHistoryListResponse) -> None:
    mock_since = 1759680000
    with patch(
        "plastered.api.routes.api_routes.run_history_action", return_value=mock_response_model
    ) as mock_run_history_action:
        resp = client.get(f"/api/run_history?since_timestamp={mock_since}")
        assert resp.status_code == 200
        mock_run_history_action.assert_called_once_with(
            since_timestamp=mock_since, session=ANY, final_state=None, search_id=None
        )


def _scrape_schedule_response() -> ScrapeScheduleResponse:
    return ScrapeScheduleResponse(
        schedule=ScrapeSchedule(
            id=1,
            cadence=ScrapeCadence.DAILY,
            hour=3,
            minute=0,
            snatch_enabled=False,
            start_timestamp=1759680000,
            created_timestamp=1759670000,
        ),
        next_run_timestamp=1759680000,
    )


@pytest.mark.parametrize("configured", [True, False])
def test_get_scrape_schedule_endpoint(client: TestClient, configured: bool) -> None:
    mock_response = _scrape_schedule_response() if configured else None
    with patch("plastered.api.routes.api_routes.get_scrape_schedule_response", return_value=mock_response):
        resp = client.get("/api/scrape_schedule")
    if configured:
        assert resp.status_code == 200
        data = resp.json()
        assert data["schedule"]["cadence"] == "daily" and data["next_run_timestamp"] == 1759680000
        assert data["last_run"] is None
    else:
        assert resp.status_code == 404


def test_set_scrape_schedule_endpoint(client: TestClient) -> None:
    body = {"cadence": "every_other_week", "hour": 4, "minute": 30, "rec_type": "album", "snatch": True}
    with patch(
        "plastered.api.routes.api_routes.set_scrape_schedule", return_value=_scrape_schedule_response()
    ) as mock_set:
        resp = client.put("/api/scrape_schedule", json=body)
    assert resp.status_code == 200
    assert resp.json()["schedule"]["id"] == 1
    assert mock_set.call_args.kwargs["schedule_request"] == ScrapeScheduleRequest(**body)


@pytest.mark.parametrize(
    "body",
    [
        {"cadence": "hourly"},  # not a pre-defined cadence
        {"cadence": "daily", "hour": 24},  # out-of-range hour
        {"cadence": "daily", "minute": -1},  # out-of-range minute
        {"cadence": "daily", "rec_type": "artist"},  # not a rec type
        {"cadence": "daily", "bogus": True},  # unknown field
    ],
)
def test_set_scrape_schedule_endpoint_invalid(client: TestClient, body: dict) -> None:
    with patch("plastered.api.routes.api_routes.set_scrape_schedule") as mock_set:
        resp = client.put("/api/scrape_schedule", json=body)
    assert resp.status_code == 422
    mock_set.assert_not_called()


def test_delete_scrape_schedule_endpoint(client: TestClient) -> None:
    with patch("plastered.api.routes.api_routes.clear_scrape_schedule") as mock_clear:
        resp = client.delete("/api/scrape_schedule")
    assert resp.status_code == 204
    mock_clear.assert_called_once()
