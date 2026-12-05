import logging
import os
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from plastered.actions.api_actions import (
    adhoc_result_action,
    adhoc_snatch_action,
    get_latest_rec_download_batch,
    get_scraper_run_action,
    run_history_page_action,
    run_rec_download_batch_action,
    scraper_run_matched_rec_ids,
    scraper_run_recs_action,
)
from plastered.actions.common_actions import run_lfm_scraper
from plastered.actions.schedule_actions import clear_scrape_schedule, get_scrape_schedule_response, set_scrape_schedule
from plastered.api.adhoc_helpers import build_adhoc_request_from_form, retry_adhoc_search, schedule_adhoc_search
from plastered.api.auth_sessions import SESSION_COOKIE_NAME, credentials_valid, set_session_cookie
from plastered.api.constants import STATIC_DIRPATH, TEMPLATES
from plastered.api.fastapi_dependencies import (
    AppSettingsDep,
    RedUserDetailsDep,
    ReleaseSearcherDep,
    SchedulerDep,
    SessionDep,
)
from plastered.api.schedule_helpers import (
    SCRAPE_SCHEDULE_FRAGMENT,
    build_scrape_schedule_request_from_form,
    scrape_schedule_template_context,
)
from plastered.db.db_models import RecDownloadBatchStatus, Status
from plastered.db.db_utils import create_rec_download_batch, create_scraper_run
from plastered.models.types import EntityType, RedReleaseType

_LOGGER = logging.getLogger(__name__)
plastered_web_router = APIRouter(prefix="")


@plastered_web_router.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    return FileResponse(os.fspath(STATIC_DIRPATH / "images" / "favicon.ico"))


def _safe_next_url(next_url: str) -> str:
    """Only same-site absolute paths are allowed as post-login redirect targets (no `//host` or external URLs)."""
    return next_url if next_url.startswith("/") and not next_url.startswith("//") else "/"


# /login?next=<path>  (browser login page; unauthenticated HTML requests are redirected here by the middleware)
@plastered_web_router.get("/login")
async def login_page(request: Request, next_url: Annotated[str, Query(alias="next")] = "/") -> HTMLResponse:
    return TEMPLATES.TemplateResponse(
        request=request, name="login.html", context={"next_url": _safe_next_url(next_url), "error": None}
    )


# POST /login  (browser login form submission -> sets the session cookie and redirects to the requested page)
@plastered_web_router.post("/login")
async def login_submit(
    request: Request,
    app_settings: AppSettingsDep,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    next_url: Annotated[str, Form(alias="next")] = "/",
) -> Response:
    auth_config = app_settings.server.auth
    if not credentials_valid(auth_config=auth_config, username=username, password=password):
        return TEMPLATES.TemplateResponse(
            request=request,
            name="login.html",
            context={"next_url": _safe_next_url(next_url), "error": "Invalid username or password."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    token = request.app.state.token_store.issue_token(session_ttl_hours=auth_config.session_ttl_hours)
    redirect = RedirectResponse(url=_safe_next_url(next_url), status_code=status.HTTP_303_SEE_OTHER)
    set_session_cookie(response=redirect, raw_token=token, auth_config=auth_config)
    return redirect


# POST /logout  (nav-bar logout control -> revokes the session cookie's token and redirects to the login page)
@plastered_web_router.post("/logout")
async def logout_submit(request: Request) -> RedirectResponse:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token is not None:
        request.app.state.token_store.revoke_token(token)
    redirect = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    redirect.delete_cookie(key=SESSION_COOKIE_NAME)
    return redirect


# https://fastapi.tiangolo.com/async/#in-a-hurry
@plastered_web_router.get("/")
async def root_endpoint(request: Request) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(
        request=request, name="index.html", context={"plastered_version": request.app.version}
    )


# /config
@plastered_web_router.get("/config")
async def show_config_endpoint(request: Request) -> HTMLResponse:
    _LOGGER.debug(f"/config endpoint called at {datetime.now().timestamp()}")
    return TEMPLATES.TemplateResponse(request=request, name="config.html")


# /adhoc  (the dedicated ad-hoc release search page)
@plastered_web_router.get("/adhoc")
async def adhoc_search_page(request: Request) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(
        request=request, name="adhoc_search.html", context={"release_types": list(RedReleaseType)}
    )


# POST /adhoc_search  (HTMX form submission -> schedules the search and returns the polling result fragment)
@plastered_web_router.post("/adhoc_search")
async def adhoc_search_submit(
    session: SessionDep,
    background_tasks: BackgroundTasks,
    request: Request,
    release_searcher: ReleaseSearcherDep,
    artist: Annotated[str | None, Form()] = None,
    release: Annotated[str | None, Form()] = None,
    track: Annotated[str | None, Form()] = None,
    mbid: Annotated[str | None, Form()] = None,
    release_type: Annotated[str | None, Form()] = None,
    release_year: Annotated[str | None, Form()] = None,
    record_label: Annotated[str | None, Form()] = None,
    catalog_number: Annotated[str | None, Form()] = None,
    max_size_gb: Annotated[str | None, Form()] = None,
    snatch: Annotated[bool, Form()] = False,
) -> HTMLResponse:
    try:
        adhoc_request = build_adhoc_request_from_form(
            artist=artist,
            release=release,
            track=track,
            mbid=mbid,
            release_type=release_type,
            release_year=release_year,
            record_label=record_label,
            catalog_number=catalog_number,
            snatch=snatch,
            max_size_gb=max_size_gb,
        )
    except HTTPException as ex:
        # The page's before-swap handler swaps this 422 into #adhoc-result, so the user sees why nothing ran.
        return TEMPLATES.TemplateResponse(
            request=request,
            name="fragments/adhoc_form_error_fragment.html",
            context={"detail": ex.detail},
            status_code=ex.status_code,
        )
    search_id = schedule_adhoc_search(
        session=session, background_tasks=background_tasks, release_searcher=release_searcher, req=adhoc_request
    )
    return TEMPLATES.TemplateResponse(
        request=request, name="fragments/adhoc_result_fragment.html", context={"search_id": search_id, "result": None}
    )


# GET /adhoc_result?search_id=<int>  (HTMX polling fragment; re-renders until the search completes)
@plastered_web_router.get("/adhoc_result")
async def adhoc_result_fragment(session: SessionDep, request: Request, search_id: int) -> HTMLResponse:
    result = adhoc_result_action(search_id=search_id, session=session)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No ad-hoc search record matching search_id={search_id}."
        )
    return TEMPLATES.TemplateResponse(
        request=request, name="fragments/adhoc_result_fragment.html", context={"search_id": search_id, "result": result}
    )


# POST /adhoc_snatch  (HTMX per-result "Download" button -> snatch the already-matched release, return the result fragment)
@plastered_web_router.post("/adhoc_snatch")
async def adhoc_snatch_submit(
    session: SessionDep, request: Request, release_searcher: ReleaseSearcherDep, search_id: Annotated[int, Form()]
) -> HTMLResponse:
    # Run the snatch (which makes a throttled, busy-waiting RED request) off the event loop so it never blocks it.
    result = await run_in_threadpool(
        adhoc_snatch_action, release_searcher=release_searcher, search_id=search_id, session=session
    )
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No ad-hoc search record matching search_id={search_id}."
        )
    return TEMPLATES.TemplateResponse(
        request=request, name="fragments/adhoc_result_fragment.html", context={"search_id": search_id, "result": result}
    )


# POST /adhoc_retry  (run-history "Retry search" button -> re-submits a no-match ad-hoc search, returns the polling fragment)
@plastered_web_router.post("/adhoc_retry")
async def adhoc_retry_submit(
    session: SessionDep,
    background_tasks: BackgroundTasks,
    request: Request,
    release_searcher: ReleaseSearcherDep,
    search_id: Annotated[int, Form()],
) -> HTMLResponse:
    try:
        new_search_id = retry_adhoc_search(
            session=session, background_tasks=background_tasks, release_searcher=release_searcher, search_id=search_id
        )
    except HTTPException as ex:
        if ex.status_code != status.HTTP_422_UNPROCESSABLE_CONTENT:
            raise
        # The retry container's before-swap handler swaps this 422 in, so the user sees why nothing ran.
        return TEMPLATES.TemplateResponse(
            request=request,
            name="fragments/adhoc_form_error_fragment.html",
            context={"detail": ex.detail},
            status_code=ex.status_code,
        )
    return TEMPLATES.TemplateResponse(
        request=request,
        name="fragments/adhoc_retry_fragment.html",
        context={"search_id": new_search_id, "result": None},
    )


# /lfm_recommendations_scraper  (page: scraper controls + a status container)
@plastered_web_router.get("/lfm_recommendations_scraper")
async def lfm_scraper_page(request: Request) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(request=request, name="lfm_scraper.html")


# POST /lfm_scraper_run  (start a scrape in the background, return the polling status fragment)
@plastered_web_router.post("/lfm_scraper_run")
async def lfm_scraper_run_submit(
    session: SessionDep,
    background_tasks: BackgroundTasks,
    request: Request,
    app_settings: AppSettingsDep,
    release_searcher: ReleaseSearcherDep,
    rec_type: Annotated[str | None, Form()] = None,
    snatch: Annotated[bool, Form()] = False,
) -> HTMLResponse:
    rec_types_override = [EntityType(rec_type)] if rec_type in {member.value for member in EntityType} else None
    effective_rec_types = (
        [member.value for member in rec_types_override] if rec_types_override else app_settings.lfm.rec_types_to_scrape
    )
    run_id = create_scraper_run(
        snatch_enabled=snatch, rec_types=effective_rec_types, submit_timestamp=int(datetime.now(tz=UTC).timestamp())
    )
    background_tasks.add_task(
        func=run_lfm_scraper,
        app_settings=app_settings,
        release_searcher=release_searcher,
        run_id=run_id,
        rec_types_to_scrape_override=rec_types_override,
        snatch_enabled=snatch,
    )
    return TEMPLATES.TemplateResponse(
        request=request,
        name="fragments/lfm_scraper_status_fragment.html",
        context={"run": get_scraper_run_action(run_id=run_id, session=session)},
    )


# GET /lfm_scraper_status?run_id=<int>  (HTMX polling fragment for an in-flight scrape)
@plastered_web_router.get("/lfm_scraper_status")
async def lfm_scraper_status_fragment(session: SessionDep, request: Request, run_id: int) -> HTMLResponse:
    run = get_scraper_run_action(run_id=run_id, session=session)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No scraper run matching run_id={run_id}.")
    return TEMPLATES.TemplateResponse(
        request=request, name="fragments/lfm_scraper_status_fragment.html", context={"run": run}
    )


# GET /scrape_schedule  (HTMX fragment: the configured scheduled scrape + the form to set/replace it)
@plastered_web_router.get("/scrape_schedule")
async def scrape_schedule_fragment(session: SessionDep, request: Request, scheduler: SchedulerDep) -> HTMLResponse:
    schedule = get_scrape_schedule_response(scheduler=scheduler, session=session)
    return TEMPLATES.TemplateResponse(
        request=request, name=SCRAPE_SCHEDULE_FRAGMENT, context=scrape_schedule_template_context(schedule)
    )


# POST /scrape_schedule  (save/replace the scheduled scrape from the form, return the refreshed fragment)
@plastered_web_router.post("/scrape_schedule")
async def scrape_schedule_submit(
    request: Request,
    scheduler: SchedulerDep,
    app_settings: AppSettingsDep,
    release_searcher: ReleaseSearcherDep,
    cadence: Annotated[str, Form()],
    run_at: Annotated[str, Form()] = "03:00",
    rec_type: Annotated[str | None, Form()] = None,
    snatch: Annotated[bool, Form()] = False,
) -> HTMLResponse:
    schedule_request = build_scrape_schedule_request_from_form(
        cadence=cadence, run_at=run_at, rec_type=rec_type, snatch=snatch
    )
    schedule = set_scrape_schedule(
        scheduler=scheduler,
        app_settings=app_settings,
        release_searcher=release_searcher,
        schedule_request=schedule_request,
    )
    return TEMPLATES.TemplateResponse(
        request=request, name=SCRAPE_SCHEDULE_FRAGMENT, context=scrape_schedule_template_context(schedule)
    )


# DELETE /scrape_schedule  (remove the scheduled scrape, return the refreshed fragment)
@plastered_web_router.delete("/scrape_schedule")
async def scrape_schedule_delete(request: Request, scheduler: SchedulerDep) -> HTMLResponse:
    clear_scrape_schedule(scheduler=scheduler)
    return TEMPLATES.TemplateResponse(
        request=request, name=SCRAPE_SCHEDULE_FRAGMENT, context=scrape_schedule_template_context(None)
    )


# /run_history  (page shell: filter/sort controls + a results container that loads the fragment below)
@plastered_web_router.get("/run_history")
async def runs_page(request: Request, search_id: int | None = None) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(request=request, name="run_history_page.html", context={"search_id": search_id})


# /run_history_list  (HTMX fragment: a single paginated page of run-history accordion rows)
@plastered_web_router.get("/run_history_list")
async def run_history_list_fragment(
    session: SessionDep,
    request: Request,
    page: int = 1,
    status: str | None = None,
    q: str | None = None,
    sort: str = "desc",
    search_id: int | None = None,
) -> HTMLResponse:
    status_filter = Status(status) if status in {member.value for member in Status} else None
    page_response = run_history_page_action(
        session=session,
        page=page,
        status_filter=status_filter,
        query=q or None,
        sort_desc=(sort != "asc"),
        search_id=search_id,
    )
    return TEMPLATES.TemplateResponse(
        request=request, name="fragments/run_history_list_fragment.html", context={"page": page_response}
    )


def _scraper_recs_response(request: Request, session: SessionDep, run_id: int) -> HTMLResponse:
    """Renders the scraper-run recs sub-fragment (recs table + download controls + batch progress)."""
    run_recs = scraper_run_recs_action(session=session, run_id=run_id)
    if run_recs is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No scraper run matching run_id={run_id}.")
    run, recs, batch = run_recs
    return TEMPLATES.TemplateResponse(
        request=request,
        name="fragments/scraper_run_recs_fragment.html",
        context={"run": run, "recs": recs, "batch": batch},
    )


# GET /scraper_run_recs?run_id=<int>  (recs sub-fragment; also the HTMX poll target while a download batch runs)
@plastered_web_router.get("/scraper_run_recs")
async def scraper_run_recs_fragment(session: SessionDep, request: Request, run_id: int) -> HTMLResponse:
    return _scraper_recs_response(request=request, session=session, run_id=run_id)


# POST /scraper_run_snatch  (download selected/all matched recs of a downloads-disabled scraper run, in the background)
@plastered_web_router.post("/scraper_run_snatch")
async def scraper_run_snatch_submit(
    session: SessionDep,
    background_tasks: BackgroundTasks,
    request: Request,
    release_searcher: ReleaseSearcherDep,
    run_id: Annotated[int, Form()],
    search_ids: Annotated[list[int] | None, Form()] = None,
    download_all: Annotated[bool, Form()] = False,
) -> HTMLResponse:
    run = get_scraper_run_action(run_id=run_id, session=session)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No scraper run matching run_id={run_id}.")
    # Resolve the recs to download to this run's currently-matched (un-downloaded) recs, honoring the selection.
    matched_ids = scraper_run_matched_rec_ids(session=session, run=run)
    selected = matched_ids if download_all else [rec_id for rec_id in (search_ids or []) if rec_id in matched_ids]
    # Don't start a second batch while one is already running for this run; ignore empty/no-op requests.
    latest_batch = get_latest_rec_download_batch(session, run_id)
    already_running = latest_batch is not None and latest_batch.status == RecDownloadBatchStatus.IN_PROGRESS
    if selected and not already_running:
        batch_id = create_rec_download_batch(
            scraper_run_id=run_id, total=len(selected), submit_timestamp=int(datetime.now(tz=UTC).timestamp())
        )
        background_tasks.add_task(
            func=run_rec_download_batch_action,
            release_searcher=release_searcher,
            batch_id=batch_id,
            search_ids=selected,
        )
    return _scraper_recs_response(request=request, session=session, run_id=run_id)


@plastered_web_router.get("/user_details")
async def user_details_page(request: Request, red_user_details: RedUserDetailsDep) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(
        request=request,
        name="user_details.html",
        context={"user_id": red_user_details.user_id, "available_fl_tokens": red_user_details.available_fl_tokens},
    )


# /help_modal  (HTMX fragment for the header/home-page Help button: doc links pinned to this build's release tag)
@plastered_web_router.get("/help_modal")
async def help_modal(request: Request) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(
        request=request, name="fragments/help_modal.html", context={"plastered_version": request.app.version}
    )


# GET /search_trace_modal?search_id=<int>  (run-history "View search trace" link: any search's trace in a modal)
@plastered_web_router.get("/search_trace_modal")
async def search_trace_modal(session: SessionDep, request: Request, search_id: int) -> HTMLResponse:
    result = adhoc_result_action(search_id=search_id, session=session)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No search record matching search_id={search_id}."
        )
    return TEMPLATES.TemplateResponse(
        request=request, name="fragments/search_trace_modal.html", context={"result": result}
    )


# /result_modal?<final-state-specific query parameters created by HTMX>
@plastered_web_router.get("/result_modal")
async def result_modal(request: Request) -> HTMLResponse:
    _LOGGER.debug(f"endpoint /result_modal called with params: {request.query_params}")
    return TEMPLATES.TemplateResponse(
        request=request, name="fragments/result_modal.html", context={"params": request.query_params}
    )
