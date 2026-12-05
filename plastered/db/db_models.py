"""
Collection of db models that are compatible with FastAPI, per the docs at the links below:
https://fastapi.tiangolo.com/tutorial/sql-databases/#create-models
https://sqlmodel.tiangolo.com/
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from functools import cache
from typing import TYPE_CHECKING, Self

from sqlmodel import Field, SQLModel, create_engine

from plastered.models import OriginSource, SearchStage, SearchStepOutcome
from plastered.models.types import EncodingEnum, EntityType, FormatEnum, MediaEnum
from plastered.utils.exceptions import RedClientSnatchException

if TYPE_CHECKING:
    from sqlalchemy.engine.base import Engine

    from plastered.models.search_item import SearchItem


class Status(StrEnum):
    FAILED = "failed"
    IN_PROGRESS = "in_progress"
    GRABBED = "grabbed"
    SKIPPED = "skipped"
    # A RED match was found but not snatched (ad-hoc search-only request, i.e. the user did not request a download).
    MATCHED = "matched"


class SkipReason(StrEnum):
    ABOVE_MAX_ALLOWED_SIZE = "Above max allowed size"
    NO_MATCH_FOUND = "No RED match found"
    ALREADY_SNATCHED = "Already snatched from release group"
    DUPE_OF_ANOTHER_REC = "Dupe of other release pending download"
    # No longer produced (rec-context filtering and `lfm.allow_library_items` were removed); retained so
    # historical `Skipped` DB rows written by older versions still deserialize.
    REC_CONTEXT_FILTERING = "LFM Recs with context 'in-library' ignored when 'allow_library_items' = false"
    NO_SOURCE_RELEASE_FOUND = "Could not associate track rec with a release"
    MIN_RATIO_LIMIT = "Snatch would drop ratio below configured 'min_allowed_ratio'"
    MB_REQUEST_FAILURE = "A failed MusicBrainz API request prevented resolving the release"
    LFM_REQUEST_FAILURE = "A failed LFM API request prevented resolving the release"
    UNRESOLVED_REQUIRED_SEARCH_FIELDS = (
        "Could not resolve 1 or more of: first_release_year record_label, catalog_number"
    )


class FailReason(StrEnum):
    RED_API_REQUEST_ERROR = RedClientSnatchException.__name__
    FILE_ERROR = OSError.__name__
    OTHER = "Exception - other"


class SearchRecord(SQLModel, table=True):
    """
    Model for the result table, which contains a record per COMPLETED manual search or scraper search run.
    May contain both failed, skipped, or successful snatch results for each given search.
    Has a foreign key relation to the `SearchRun` records, which correspond to all searches,
    including active ones (i.e. searches not present in this table).

    https://sqlmodel.tiangolo.com/tutorial/connect/create-connected-tables/?h=foreign#create-the-team-table
    """

    id: int | None = Field(default=None, primary_key=True)
    submit_timestamp: int
    is_manual: bool
    entity_type: EntityType
    # Empty for an ad-hoc album search without an artist (the column predates optional artists and is NOT NULL).
    artist: str
    entity: str
    media: MediaEnum | None = Field(default=None)
    encoding: EncodingEnum | None = Field(default=None)
    format: FormatEnum | None = Field(default=None)
    status: Status | None = Field(default=None)

    @classmethod
    def from_search_item(cls, si: SearchItem) -> Self:
        return cls(
            is_manual=si.is_manual,
            artist=si.artist_name or "",
            entity=si.initial_info.get_human_readable_entity_str(),
            submit_timestamp=int(datetime.now(tz=UTC).timestamp()),
            entity_type=si.initial_info.entity_type,
            status=Status.IN_PROGRESS,
        )


class Skipped(SQLModel, table=True):
    """
    Model for the `skipped` table, populated by the SearchState during a scraper run or manual search.
    Each record corresponds to a given entity which was skipped, along with the metadata related to that skip.
    """

    id: int | None = Field(default=None, primary_key=True)
    s_result_id: int | None = Field(default=None, foreign_key="searchrecord.id")
    skip_reason: SkipReason


class Failed(SQLModel, table=True):
    """
    Model for the `failed` table, populated by the SearchState during a scraper run or manual search.
    Each record corresponds to a given entity where searching failed, along with the metadata related to that failure.
    """

    id: int | None = Field(default=None, primary_key=True)
    f_result_id: int | None = Field(default=None, foreign_key="searchrecord.id")
    red_permalink: str | None = Field(default=None)
    matched_mbid: str | None = Field(default=None)
    fail_reason: FailReason


class Grabbed(SQLModel, table=True):
    """
    Model for the `grabbed` table, populated by the SearchState during a scraper run or manual search.
    Each record corresponds to a given entity which was successfully snatched from RED, along with the
    metadata related to the snatch.
    """

    id: int | None = Field(default=None, primary_key=True)
    g_result_id: int | None = Field(default=None, foreign_key="searchrecord.id")
    fl_token_used: bool | None = Field(default=None)
    snatch_path: str | None = Field(default=None)
    tid: int | None = Field(default=None)


class Matched(SQLModel, table=True):
    """
    Model for the `matched` table. Populated for an ad-hoc search that found a RED match the user did NOT request to
    snatch. Captures the matched release's details so the ad-hoc result endpoint can return the matched release(s)
    without a download having taken place.
    """

    id: int | None = Field(default=None, primary_key=True)
    m_result_id: int | None = Field(default=None, foreign_key="searchrecord.id")
    tid: int | None = Field(default=None)
    red_permalink: str | None = Field(default=None)
    matched_mbid: str | None = Field(default=None)
    size_gb: float | None = Field(default=None)
    media: str | None = Field(default=None)
    format: str | None = Field(default=None)
    encoding: str | None = Field(default=None)


class AdhocRequest(SQLModel, table=True):
    """
    The request an ad-hoc `SearchRecord` was submitted with (an `AdhocSearchRequest`, stored as JSON), kept so the
    run-history page can re-submit the identical request ("Retry search"). At most one row per search; scraper-created
    records and ad-hoc searches submitted before this table existed have none.
    """

    id: int | None = Field(default=None, primary_key=True)
    search_id: int | None = Field(default=None, foreign_key="searchrecord.id", unique=True)
    request_json: str


class ResolvedOrigin(SQLModel, table=True):
    """
    The origin release resolved for a track search (`SearchRecord`), kept so track-to-release resolution can be
    measured per source. Written with the top-ranked candidate once resolution completes, then replaced by the
    candidate whose RED release group matched (`matched=True`). `candidate_rank` is the recorded candidate's 0-based
    position in the ranked candidate list of `candidate_count` entries. At most one row per search.
    """

    id: int | None = Field(default=None, primary_key=True)
    search_id: int | None = Field(default=None, foreign_key="searchrecord.id", index=True)
    release_name: str
    source: OriginSource
    release_mbid: str | None = Field(default=None)
    candidate_rank: int
    candidate_count: int
    matched: bool = Field(default=False)


class SearchStep(SQLModel, table=True):
    """
    One step of a search's trace (see `plastered.models.search_trace`), ad-hoc or scraper-created: what a stage of the
    processor chain found, in chain order (`position`, 0-based). Rows are written as the search progresses
    (`persist_search_trace`), so a search that finds no release shows where it stopped: the stopping filter's step
    carries the `STOPPED` outcome.
    """

    id: int | None = Field(default=None, primary_key=True)
    search_id: int | None = Field(default=None, foreign_key="searchrecord.id", index=True)
    position: int
    stage: SearchStage
    outcome: SearchStepOutcome
    detail: str


class ScraperRunStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


class ScraperRun(SQLModel, table=True):
    """
    Represents a single LFM-recommendations scraper run (one invocation: scrape pages, then search/snatch each rec).
    Holds the run's options, live progress (stage + processed/total recs), and a summary. The individual per-rec
    `SearchRecord`s a run produces are associated by their `submit_timestamp` falling within the run's window.
    """

    id: int | None = Field(default=None, primary_key=True)
    submit_timestamp: int
    finished_timestamp: int | None = Field(default=None)
    snatch_enabled: bool
    rec_types: str  # comma-joined EntityType values, e.g. "album,track"
    status: ScraperRunStatus = Field(default=ScraperRunStatus.IN_PROGRESS)
    # Live progress.
    stage: str | None = Field(default=None)  # "scraping" | "searching"
    progress_current: int | None = Field(default=None)
    progress_total: int | None = Field(default=None)
    # Summary, populated once the run completes.
    total_recs: int | None = Field(default=None)
    error: str | None = Field(default=None)


class RecDownloadBatchStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


class RecDownloadBatch(SQLModel, table=True):
    """
    Tracks a post-hoc batch download of a scraper run's matched-but-not-snatched recommendations (initiated from the
    run-history page). Drives the progress UI; the snatches themselves run sequentially through the shared, throttled
    RED snatch client. There is at most one active (IN_PROGRESS) batch per scraper run at a time.
    """

    id: int | None = Field(default=None, primary_key=True)
    scraper_run_id: int | None = Field(default=None, foreign_key="scraperrun.id")
    submit_timestamp: int
    status: RecDownloadBatchStatus = Field(default=RecDownloadBatchStatus.IN_PROGRESS)
    total: int
    completed: int = Field(default=0)


class ScrapeCadence(StrEnum):
    """The pre-defined recurrence options for a scheduled LFM scraper run."""

    DAILY = "daily"
    EVERY_OTHER_DAY = "every_other_day"
    WEEKLY = "weekly"
    EVERY_OTHER_WEEK = "every_other_week"
    MONTHLY = "monthly"

    @property
    def display_name(self) -> str:
        return self.value.replace("_", " ")


class ScrapeSchedule(SQLModel, table=True):
    """
    The user-configured recurring LFM scraper run (at most one row; none by default). The row is the source of truth:
    the app lifespan re-registers the APScheduler job from it on every startup, and the job re-reads it on each run
    (see `plastered.actions.schedule_actions`). `hour`/`minute` are the run's time of day in the server's local
    time zone; `start_timestamp` (the first run) anchors the every-other-day / every-other-week phase across restarts.
    """

    id: int | None = Field(default=None, primary_key=True)
    cadence: ScrapeCadence
    hour: int
    minute: int
    # `None` scrapes every type in `lfm.rec_types_to_scrape` (resolved at run time), else only this one.
    rec_type: EntityType | None = Field(default=None)
    snatch_enabled: bool
    start_timestamp: int
    created_timestamp: int
    last_run_id: int | None = Field(default=None, foreign_key="scraperrun.id")
    last_run_timestamp: int | None = Field(default=None)


@cache
def get_engine() -> Engine:
    from plastered.config.app_settings import get_app_settings

    return create_engine(f"sqlite:///{get_app_settings().get_db_filepath()}", connect_args={"check_same_thread": False})
