# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Required Conventions and Rules

* Never add claude attributions in commit.
* Use comments only where code needs clarification — never narration. Short sentences. RFC 2119 keywords for obligations.


## What this is

`plastered` pulls a user's Last.fm (LFM) album/track recommendations and automatically snatches the matching releases from RED (a private music tracker). It runs as a FastAPI web server (driven entirely through the browser UI), launched via a slim click CLI: `plastered run --config <path-to-config.yaml>` (`plastered/main.py`). It is download-client- and library-agnostic — it only writes `.torrent` files to a configured directory.

## Common commands

All workflows go through the `Makefile` and `uv` (Python 3.14). Run `make` for the full target list.

- `make test` — run all tests (non-containerized). Sets `PYTHONPATH`/`APP_DIR` and calls `tests/tests_entrypoint.sh`. This is not expected to pass coverage checks, since a few slower tests are skipped by this command.
- `make test TEST_TARGET=tests/utils_tests/test_http_utils.py` — run a single test file.
- `make test TEST_TARGET=tests/utils_tests/test_http_utils.py::test_throttle` — run a single test function.
- `SLOW_TESTS=1 make test` will run all unit tests, including some slow running tests.  This SHOULD pass coverage checks.
- `make test PDB=1` — run serially (no `xdist`) and drop into pdb on failure.
- `make fmt` — auto-format + lint (ruff format, `ruff check --fix`, bandit). `make fmt-check` is the check-only variant used in CI.
- `make mypy` — type-check (`mypy --config-file pyproject.toml .`).
- `make docker-server APP_CONFIG_DIR=<dir>` — run the web server locally at http://localhost:8000 (the container's default entrypoint is the app's single-file PEX: `/app/plastered.pex run` → uvicorn; app sources + static/templates are baked into the PEX, so UI changes require an image rebuild). Playwright deps make host-only runs impractical; see `docs/contributing/development_guide.md`.

### Test details

- Test runner config lives in `pyproject.toml` `[tool.pytest.ini_options]`. Coverage `fail_under = 100` — **new code must be fully covered** or use the documented `pragma: no cover` / `exclude_also` patterns already in the codebase.
- Sockets are disabled in tests (`--disable-socket`); HTTP is mocked via `pytest-httpx2` (respx). Tests run in parallel with `pytest -n auto --dist=loadfile`.
- Markers gate optional suites: `slow` (run in CI or with `--slowtests`), `releasetest` (release builds only, `--releasetests`). See also `override_global_httpx_mock` for opting out of the autouse httpx mock fixture.
- `tests/conftest.py` copies `examples/config.yaml` into a per-process temp dir and points `PLASTERED_CONFIG` at the copy before any imports — config loads eagerly at import time, so import order matters. The app DB lives next to that copy, so every xdist worker has a private DB and tests never write into `examples/`.

## Architecture

### Request → snatch flow (scraper run)

1. The server (a scraper-page submission or `POST /api/scrape`) builds an `AppSettings` via `get_app_settings()` (merging `config.yaml` + env vars `PLASTERED_*`) and calls `scrape_action` / `run_lfm_scraper` (`plastered/actions/common_actions.py`).
2. `LFMRecsScraper` (`plastered/scraper/lfm_scraper.py`) uses Playwright (patchright) to scrape recommendation pages into `dict[EntityType, list[LFMRec]]`.
3. `ReleaseSearcher` (`plastered/release_search/release_searcher.py`) is the orchestrator. It owns four httpx2 API clients (LFM, MusicBrainz, RED, RED-snatch) and builds a per-run `SearchState`. It wraps each `LFMRec` in a `SearchItem` and runs them through the processor chain, then snatches matches.

### The processor chain (core of release_search)

`SearchItemProcessorChain` (`processors/chains.py`) defines an **ordered tuple of processors** — separate `album_chain` and `track_chain`. Each `SearchItem` is passed through every processor in order; the first one to reject it short-circuits and drops the item (returns `None`).

Two processor kinds, both defined in `processors/bases.py`:
- **Modifiers** (`SearchItemModifier`, `processors/modifiers.py`) — enrich the `SearchItem` in place (attach search ID, resolve LFM album info, resolve a track's ranked candidate origin releases — `models/origin_release.py`: the LFM album plus the MB recording lookup/search results, albums / EPs / singles / soundtracks only — resolve the MusicBrainz release/MBID with an MB release-*search* fallback when LFM carries no usable MBID, fetch the artist's RED release groups via the `artist` endpoint — or, for an ad-hoc album search without an artist (allowed only with an explicit release type), RED's `browse` title search — and match them client-side). Always return the item.
- **Filters** (`SearchItemFilter`, `processors/filters.py`) — return the item to keep it or `None` to drop it. Filters delegate their actual rules to `SearchState` methods (e.g. already-snatched, required-fields-present, dupe, size limits) and record a `SkipReason`.

When adding/reordering search logic, edit the chain tuples in `chains.py` and add the corresponding modifier/filter.

### SearchState

`SearchState` (`release_search/search_helpers.py`) holds the mutable per-run state and **all the filtering business rules**: RED user ratio/quota limits, prior-snatch dedup (name-based checks need an artist; the post-match torrent-ID check always applies), client-side matching of RED release groups (`match_release_groups`, list-only form `get_candidate_release_groups`: title matching via `utils/text_utils.py` — opt-in fuzzy tiers behind `red.search.fuzzy_search_enabled` — plus release-type/year filters with a year fallback and label/catalogue-number ranking signals; `match_album_release` / `match_track_origin_candidates` rank the candidates' torrents and trace the outcome — an artist-less album search may only match its single best-ranked group, a tie being ambiguous — the latter tries a track's origin candidates in rank order, strict release type first then relaxed to a ranking signal, over album / EP / single / soundtrack groups only — `TRACK_ORIGIN_RELEASE_TYPES`), and `get_search_items_to_snatch()` which sorts candidates largest-first (to optimize FL token use) and caps the cumulative download by the allowed ratio limit. It also writes `SearchRecord` status rows (`IN_PROGRESS` → `GRABBED`/`SKIPPED`/`FAILED`).

### Config (`plastered/config/app_settings.py`)

`AppSettings` is a pydantic-settings `BaseSettings` composed of frozen pydantic sub-models (`SearchConfig`, `SnatchesConfig`, `FormatPreference`, etc.). Sources merge in this precedence: env (`PLASTERED_*`) > YAML. The config doc at `docs/config_reference.md` is **auto-generated** from these models — after changing config fields, regenerate via `make render-config-doc`.

### API clients (`plastered/utils/http_clients/`)

All clients subclass `ThrottledAPIBaseClient` (`base_client.py`), which wraps `httpx2.Client` with a custom retry transport (`HTTPXRetryTransport`, tenacity-based) and per-API rate limiting. The API clients themselves do **not** cache their responses, and the LFM scraper re-scrapes the recommendation pages on every run. The only cache is run-scoped and in-memory: `SearchState` holds the RED artist release-group listings fetched during a run (`cache_artist_release_groups`), so multiple recs by the same artist share one `action=artist` request; nothing is ever persisted across runs.

### Web server (`plastered/api/`)

`api/app.py` holds the FastAPI app factory (`create_fastapi_app`, launched by the `plastered run` CLI in `plastered/main.py`). Its lifespan (`_app_lifespan`) initializes the SQLite DB (`db_startup`) and the app-scoped singletons on `app.state` (`AppSettings`, an APScheduler `AsyncIOScheduler`, the RED user details, and the shared `ReleaseSearcher`), which routes read via the accessor dependencies in `api/fastapi_dependencies.py` (`AppSettingsDep`, `SchedulerDep`, etc.). Routes split into `api/routes/api_routes.py` (JSON API) and `webserver_routes.py` (HTML via jinja2-fragments, with `static/` + `templates/`). The ad-hoc search endpoints call `ReleaseSearcher.adhoc_search()`.

### Scheduled scrapes (`plastered/actions/schedule_actions.py`)

The optional recurring scrape is driven by the app-scoped APScheduler `AsyncIOScheduler` (in-memory job store, one job: `SCRAPE_SCHEDULE_JOB_ID`). The persisted `ScrapeSchedule` row (`db/db_models.py`, at most one) is the source of truth: the lifespan calls `restore_scrape_schedule` to re-register the job from it on every startup, the routes (`/scrape_schedule` HTMX + `/api/scrape_schedule` JSON) replace/remove it via `set_scrape_schedule` / `clear_scrape_schedule`, and the job (`run_scheduled_scrape`) re-reads it at run time before running the same `run_lfm_scraper` a manual scraper-page submission uses (off the event loop via `run_in_threadpool`). Cadences map to triggers in `build_scrape_schedule_trigger`: interval triggers anchored to the first run (so alternating-day/week phase survives restarts) and a cron trigger for monthly. No scheduled scrape exists unless a user saves one.

### Persistence (`plastered/db/`)

SQLModel over SQLite. `SearchRecord` is the main results table; status/skip/fail enums (`Status`, `SkipReason`, `FailReason`) live in `db/db_models.py`. `ResolvedOrigin` records, per track search, the origin release that was resolved / matched and its source, for measuring track-to-release resolution. `AdhocRequest` stores each ad-hoc search's submitted request as JSON so the run-history page can re-submit it (`retry_adhoc_search` in `api/adhoc_helpers.py`). `SearchStep` rows hold every search's trace, ad-hoc and scraper-created alike — one row per chain stage that ran (`models/search_trace.py`, written by `persist_search_trace` as the chain runs) — which the ad-hoc result fragment renders inline and the run-history page opens in a modal ("View search trace", `/search_trace_modal`) so a no-match search shows where it stopped.

## Conventions

- **`from __future__ import annotations`** and heavy use of `TYPE_CHECKING` import blocks — ruff's `flake8-type-checking` (`TC`) rules are enforced; keep runtime-only imports out of `TYPE_CHECKING`.
- ruff line length is 120; `E501`/`E203` are ignored (formatter handles wrapping). Tests are excluded from lint (`[tool.ruff.lint] exclude`).
- Raising bare `Exception` is banned (`TRY002`); use the typed exceptions in `plastered/utils/exceptions.py`.
- Domain models are re-exported from `plastered/models/__init__.py` and clients from `plastered/utils/http_clients/__init__.py` — import from the package, not the submodule.
- `mypy` runs with the pydantic plugin; tests and `build_scripts` are excluded from type-checking.
- **Prefer `anyio` over `asyncio`.** FastAPI/Starlette run on anyio, so avoid the `asyncio` stdlib module (event loop, `asyncio.Lock`/`sleep`/`create_task`, etc.) whenever an anyio equivalent fits — e.g. offload blocking sync work with `starlette.concurrency.run_in_threadpool` (anyio's `to_thread`), use `anyio` sync primitives in async code, and use plain `threading` primitives only for coordinating sync worker-thread code. For async tests, use `@pytest.mark.anyio` with the `anyio_backend` fixture (`tests/conftest.py`), not `pytest-asyncio`.
