from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed, env-driven settings.

    The base uses Postgres only. Scraping settings are inert unless the
    discovery module's routes and handler are registered; the Playwright
    package itself is optional and imported lazily.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "development"
    app_name: str = "BidKaro API"
    api_prefix: str = "/api"

    database_url: str = "postgresql+psycopg://postgres@127.0.0.1:55432/bidkaro_v2"

    jwt_secret: str = "replace-with-a-long-random-string-at-least-32-characters"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 10080

    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_username: str = ""
    smtp_app_password: str = ""
    smtp_from_name: str = "BidKaro"
    smtp_timeout_seconds: int = 20
    otp_expire_minutes: int = 10
    otp_resend_cooldown_seconds: int = 60
    otp_max_sends_per_hour: int = 5
    otp_max_attempts: int = 5

    cors_origins: str = "http://localhost:5173"

    storage_dir: Path = Path("./storage")
    max_upload_mb: int = 25

    # The scraping module is included in this tree. A deployment that removes
    # it sets FEATURES_DISCOVERY=false so the frontend hides its affordances.
    features_discovery: bool = True

    # The internal recall-review surface. Off by default and removable: the
    # final product ships without it, and every review route returns 404 while
    # this is false. It exists to audit false negatives and false positives
    # during development, never as a customer feature.
    features_review: bool = False

    # Human relevance feedback (saved / not relevant / review decisions) is
    # used as a small weight, never a ban. The master switch stops both
    # collecting and using it. A decision stops counting once it has not been
    # re-affirmed for the rolling window; re-affirming resets the clock. The
    # window is configurable because it is a product policy, not a scoring
    # constant.
    feedback_enabled: bool = True
    feedback_expiry_days: int = Field(default=182, ge=1)

    ai_provider: str = "auto"
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.6-flash"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    ai_request_timeout_seconds: int = 60
    ai_max_output_tokens: int = 4000
    # In `auto` mode a prompt larger than this goes to Gemini first (larger
    # context window), a smaller one goes to Groq first (faster, cheaper). The
    # other provider is the fallback on any failure, so one provider's 429 or
    # 503 does not stall a batch.
    ai_large_context_chars: int = 24000

    pdf_max_pages: int = 200
    ocr_enabled: bool = True
    ocr_language: str = "eng"
    ocr_dpi: int = 300
    ocr_max_pages: int = 40
    ocr_timeout_seconds: int = 45
    tesseract_cmd: str = ""

    ai_extraction_max_chunk_chars: int = 4000
    ai_extraction_max_pages_per_chunk: int = 3
    ai_extraction_max_chunks: int = 12
    ai_extraction_max_pages: int = 80

    # Similarity judging is bounded per call and per batch action. The model is
    # asked in batches of ids so a bad answer can only affect the ids it named.
    similarity_batch_size: int = Field(default=8, ge=1, le=25)
    similarity_max_tenders: int = Field(default=40, ge=1, le=200)

    # The automatic AI review drain. It is a durable background job, not a
    # browser timer: one global limiter, one batch at a time, with a floor
    # between calls so a free provider tier is not hammered. The interval is a
    # floor, not a promise: a provider's Retry-After or a failure backs off
    # further. ``idle_seconds`` is how long the scheduler waits after a fully
    # drained queue before looking again; a new tender or profile edit is
    # picked up on that check. ``max_batches`` of 0 means "drain the queue in
    # this job"; a positive value bounds one invocation and the next job
    # continues from what is still stale.
    similarity_drain_enabled: bool = True
    similarity_drain_interval_seconds: int = Field(default=30, ge=0)
    similarity_drain_idle_seconds: int = Field(default=120, ge=0)
    similarity_drain_backoff_seconds: int = Field(default=60, ge=0)
    similarity_drain_scan_limit: int = Field(default=1000, ge=1)
    similarity_drain_max_batches: int = Field(default=0, ge=0)

    # The AI budget is a fairness and cost ceiling, not a ranking knob. It is
    # counted in provider calls because a call is the unit the provider meters,
    # and it is per company because a busy company must not starve the others.
    # The provider quota is per API key, though, so the global guard is also
    # enforced and the effective allowance is the smaller of the two. Both
    # windows reset at the top of the hour and at local midnight; nothing rolls
    # over, because unused calls are protection that was not needed, not money
    # to spend later.
    similarity_budget_enabled: bool = True
    similarity_budget_hourly_calls: int = Field(default=30, ge=1)
    similarity_budget_daily_calls: int = Field(default=50, ge=1)
    similarity_budget_global_hourly_calls: int = Field(default=40, ge=1)
    similarity_budget_global_daily_calls: int = Field(default=45, ge=1)
    similarity_budget_timezone: str = "Asia/Kolkata"
    # Call events only matter for the two windows the budget reads. The rest is
    # pruned in small batches so the table stays bounded without a cleanup job.
    similarity_budget_retention_days: int = Field(default=7, ge=1)
    # A provider's Retry-After is honoured, but never for longer than this: a
    # background pass resumes on its own rather than sleeping out an afternoon.
    similarity_drain_max_backoff_seconds: int = Field(default=900, ge=0)

    # The learned note is rewritten in batches, at local midnight, instead of on
    # every feedback click: one decision rarely changes the lesson, and a note
    # written per click would re-open the whole judged queue for no new signal.
    # The company's own "regenerate" action stays available and immediate.
    digest_batch_threshold: int = Field(default=25, ge=1)
    digest_schedule_timezone: str = "Asia/Kolkata"
    # Companies are spread across this many minutes after midnight so every
    # digest in the corpus does not start on the same second.
    digest_schedule_stagger_minutes: int = Field(default=60, ge=0)
    # How many requirements one experience comparison may carry. The model is
    # asked once per run, id in and id out; a skipped id stays "unknown".
    requirement_match_max_requirements: int = Field(default=40, ge=1, le=200)

    # Durable jobs and the single browser lane.
    jobs_enabled: bool = True
    job_workers: int = Field(default=2, ge=1, le=8)
    job_poll_seconds: float = Field(default=0.5, gt=0)
    job_lease_seconds: int = Field(default=120, ge=10)
    job_max_attempts: int = Field(default=3, ge=1)
    scheduler_enabled: bool = True
    scheduler_tick_seconds: int = Field(default=60, ge=1)

    # Refuse to start against a database stamped behind the migration head.
    # Deliberately booting a stale database is a bug, not a deployment mode.
    schema_check: bool = True

    # Scraping-module knobs. They are optional in the base and are only used
    # once the module is installed. The base never imports a browser.
    scrape_interval_hours: int = 24
    agent_challenge_wait_seconds: int = 600
    doc_fetch_auto_on: bool = False
    doc_fetch_max_parallel: int = Field(default=1, ge=1, le=1)

    # Reading the portal captcha. Off by default, and a development aid only:
    # the rule that the software never solves a challenge is narrowed here, not
    # repealed. The reader produces a guess; a human still confirms it.
    #   captcha_ocr_enabled  - run the reader at all
    #   captcha_ocr_autofill - type the guess into the box (never submits)
    #   captcha_ocr_autosubmit - send the guess without a human, confident or
    #                            not, until `captcha_max_strikes` refusals stop
    #                            the run; requires autofill and a non-production
    #                            build
    captcha_ocr_enabled: bool = False
    captcha_ocr_autofill: bool = False
    captcha_ocr_autosubmit: bool = False
    captcha_ocr_bank_path: Path = Path("./storage/captcha_bank.json")
    #: The leash on the automatic path: a refused answer is a strike, and the
    #: reader stops at this many. The run does not: a person is asked to read the
    #: picture (see ``human_strikes``), and only then does the pass end.
    captcha_max_strikes: int = Field(default=3, ge=1)

    # The only browser left in discovery is the document fetch, because the
    # portal ties a file to the session that opened the notice. While it reads,
    # the window is minimized and covered so a restored window shows BidKaro's
    # loading state rather than the portal. False (the default) leaves the
    # window where it is, uncovered, so a person can watch the fetch work.
    blur_sweep_screen: bool = False

    # The portal's JSON API. The browser is not needed for any of it: one
    # unauthenticated call is the whole entry ticket, and the rest is ordinary
    # HTTP carrying the session cookie it returns. Paths are relative to the
    # base URL, so a portal that moves its service root is a setting, not a
    # code change.
    portal_base_url: str = "https://etenders.gov.in"
    portal_mint_path: str = "/nggepnic_home_service/home/getToken"
    portal_timeout_seconds: int = Field(default=30, ge=1)
    # The tender detail is a POST by work item id and is not metered: it has
    # never drawn a captcha, from a bare client or from a second page. Both
    # halves are settings because the portal owns its own paths.
    portal_detail_path: str = "/nggepnic_home_service/home/tender-info-details"
    portal_detail_more_path: str = (
        "/nggepnic_home_service/home/tender-info-details-view-more"
    )
    # The server's own cap on a listing page. Asking for more is a validation
    # error, and asking for less wastes the allowance: one captcha buys a fixed
    # number of calls, so a bigger page is strictly more corpus per answer.
    portal_page_size: int = Field(default=70, ge=1, le=70)
    #: How many listing pages one pass may read. 0 means the whole feed; the
    #: value exists only as a runaway ceiling for a first run on a huge corpus.
    sweep_max_pages: int = Field(default=0, ge=0)
    #: How many details one detail job reads. Depth is paced, not sprinted: the
    #: call is free but it is still a request, and a detail is read once only.
    portal_detail_batch: int = Field(default=30, ge=0)

    # Portal walk. These are the knobs that explain a 4-8 tender run: they are
    # caps, not bugs, and the status endpoint reports them.
    discovery_directory_url: str = (
        "https://etenders.gov.in/eprocure/app"
        "?page=FrontEndTendersByOrganisation&service=page"
    )
    agent_walk_max_pages: int = Field(default=5, ge=1)
    agent_walk_max_notices: int = Field(default=10, ge=1)
    agent_walk_max_notices_per_org: int = Field(default=4, ge=0)
    agent_walk_max_org_pages: int = Field(default=4, ge=1)
    discovery_max_tenders: int = Field(default=25, ge=1)
    # The nightly sweep reads the whole directory and every list page. Zero
    # means "no cap", which is the point of a sweep: the corpus is built from
    # the portal, not from the profile. The caps below exist only to stop a
    # runaway portal from looping forever, and to keep a manual run bounded.
    sweep_max_organisations: int = Field(default=0, ge=0)
    sweep_max_pages_per_org: int = Field(default=0, ge=0)
    # How many ambiguous titles one adjudication call may carry. The agent is
    # asked in batches, id in and id out, so a bad answer sinks one batch, not
    # the run.
    classification_batch_size: int = Field(default=50, ge=1, le=200)
    classification_max_batches: int = Field(default=20, ge=0)
    browser_headless: bool = True
    browser_timeout_ms: int = Field(default=60_000, ge=1_000)
    browser_proxy_server: str = ""

    @field_validator("cors_origins")
    @classmethod
    def strip_origins(cls, value: str) -> str:
        return value.strip()

    @field_validator("portal_base_url")
    @classmethod
    def portal_origin(cls, value: str) -> str:
        """Keep the origin and drop everything a browser address bar adds.

        Copying the address of the page you are looking at yields
        ``https://etenders.gov.in/#/ActiveTenders``: the fragment is never sent
        to a server, so it happens not to break the call, while a path such as
        ``/eprocure`` would silently prefix every endpoint the client asks for.
        Every portal path is its own setting, so only scheme and host are kept
        and nothing is left to guess at.
        """

        parts = urlsplit(str(value or "").strip())
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError(
                "PORTAL_BASE_URL must be an absolute http(s) origin, "
                "for example https://etenders.gov.in"
            )
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def discovery_enabled(self) -> bool:
        return self.features_discovery

    @property
    def captcha_autosubmit_allowed(self) -> bool:
        """Auto-submit needs all three switches *and* a non-production build.

        A wrong captcha answer destroys the image and costs a fresh challenge,
        so the blind path is deliberately hard to reach: it has to be asked for
        explicitly, on a machine that is not production.
        """
        return (
            self.captcha_ocr_enabled
            and self.captcha_ocr_autofill
            and self.captcha_ocr_autosubmit
            and self.app_env.lower() != "production"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
