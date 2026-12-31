from typing import Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.db_url import SslMode, build_connect_args, build_database_url, check_schema_name

# Roles a person can hold (BRD 2.3, decision E7). An Admin gives each person theirs (story A-02).
ROLES = ("Admin", "Operator", "OnCall", "SecOps", "CodeOwner")

# Words the example secrets in .env.example are made of; a real secret has none of them.
_PLACEHOLDER_WORDS = (
    "change",
    "insecure",
    "example",
    "placeholder",
    "dev_secret",
    "your_",
    "your-",
)


# Hosts that are this machine or the built-in database container: no TLS needed to reach them.
_LOCAL_DB_HOSTS = ("localhost", "127.0.0.1", "::1", "database")
# `allow` and `prefer` (libpq's words) may fall back to no TLS, so they count as none.
_UNENCRYPTED_SSLMODES = ("disable", "allow", "prefer")


def _looks_like_a_placeholder(secret: str, min_length: int = 0) -> bool:
    lowered = secret.lower()
    return len(secret) < min_length or any(word in lowered for word in _PLACEHOLDER_WORDS)


class SdlcRepository(BaseModel):
    """The GitHub repository a product's code fixes go to (Aegis v2 Phase 6). Written the way
    GitHub names it; the SDLC Service checks it against the repositories it is allowed to touch."""

    owner: str = Field(min_length=1, max_length=39, pattern=r"^[A-Za-z0-9]+(-[A-Za-z0-9]+)*$")
    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
    base_branch: str = Field(
        default="main", min_length=1, max_length=255, pattern=r"^[A-Za-z0-9._/-]+$"
    )


class Settings(BaseSettings):
    """Every deployment setting comes from the environment or the repository's .env file.

    No setting has a built-in fallback: if one is missing, the app refuses to start and
    names it. Inside Docker, Compose passes the .env values in as environment variables;
    run from backend/, the file is read from the repository root.
    """

    model_config = SettingsConfigDict(
        env_file=("../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Fixed parts of the app, not deployment settings.
    app_name: str = "Aegis Coordination Service"
    api_v1_prefix: str = "/api/v1"

    # Application
    app_env: str
    debug: bool
    log_level: str
    log_format: Literal["json", "console"]
    cors_allowed_origins: list[str]

    # Database (PostgreSQL only). DATABASE_URL, when set, replaces the parts below.
    postgres_user: str
    postgres_password: str
    postgres_db: str
    postgres_host: str
    postgres_port: int
    db_pool_size: int
    db_max_overflow: int
    database_url_override: str | None = Field(default=None, validation_alias="DATABASE_URL")
    # TLS to PostgreSQL: disable (the built-in container), require or verify-full
    # (docs/external-database.md).
    postgres_sslmode: SslMode = "disable"
    # The CA certificate file for verify-full, a path inside the container; empty: the system's.
    postgres_sslrootcert: str | None = None
    # The schema Aegis's tables live in; empty: the database's default (public). Each connection
    # sets it as search_path, and the migrations create it (db_url.py).
    postgres_schema: str | None = None

    @field_validator("postgres_schema")
    @classmethod
    def _schema_name(cls, value: str | None) -> str | None:
        return check_schema_name(value) if value else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def database_url(self) -> str:
        if self.database_url_override:
            return self.database_url_override
        return build_database_url(
            user=self.postgres_user,
            password=self.postgres_password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )

    @property
    def database_connect_args(self) -> dict[str, Any]:
        """`connect_args` for every engine made from `database_url`: TLS and the schema."""
        return build_connect_args(
            self.postgres_sslmode, self.postgres_sslrootcert, self.postgres_schema
        )

    # Redis: console sign-in sessions, which it expires by itself (decision E3, revised).
    redis_host: str
    redis_port: int
    redis_password: str
    redis_db: int = Field(ge=0)
    # How long a Redis call may take before sign-in answers 503 rather than hanging.
    redis_timeout_ms: int = Field(gt=0)
    # TLS to Redis, for one that is not the container next to Aegis. The server's certificate is
    # always checked: against this CA file (a path inside the container), or the system's.
    redis_tls: bool = False
    redis_sslrootcert: str | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def redis_url(self) -> str:
        scheme = "rediss" if self.redis_tls else "redis"
        address = f"{self.redis_host}:{self.redis_port}/{self.redis_db}"
        return f"{scheme}://:{self.redis_password}@{address}"

    @property
    def redis_ssl_args(self) -> dict[str, Any]:
        """What every client of `redis_url` is also given; empty without REDIS_TLS."""
        if not self.redis_tls:
            return {}
        args: dict[str, Any] = {"ssl_cert_reqs": "required", "ssl_check_hostname": True}
        if self.redis_sslrootcert:
            args["ssl_ca_certs"] = self.redis_sslrootcert
        return args

    # Kafka event bus (decision G2)
    kafka_bootstrap_servers: str
    detections_topic: str
    consumer_group_id: str
    event_consumer_enabled: bool
    # Per product, topics are <prefix>.<product in lower case> (detection plan section 5).
    signals_raw_topic_prefix: str = Field(min_length=1)
    signals_norm_topic_prefix: str = Field(min_length=1)
    signals_dlq_topic_prefix: str = Field(min_length=1)
    candidates_topic_prefix: str = Field(min_length=1)
    # The signals service makes each registered product's topics with these (story M-04).
    kafka_topic_partitions: int = Field(gt=0)
    kafka_topic_replication: int = Field(gt=0)
    signals_raw_retention_hours: int = Field(gt=0)  # raw and dead-letter topics
    signals_norm_retention_hours: int = Field(gt=0)  # normalised and candidates topics

    # The models the agents call are set up by an Admin in the console and linked to each agent
    # (story M-05); log sources come from each environment's saved System Map (story M-04).
    # How the gateway treats outages stays here, as Aegis's own behaviour: after this many in a
    # row a model is taken as down, and for LLM_BREAKER_SECONDS calls answer 'model_down' at
    # once, so decisions go straight to the fallback (story 14).
    llm_breaker_failures: int = Field(gt=0)
    llm_breaker_seconds: int = Field(gt=0)

    # The signals service (decision G1, story 03).
    signals_state_dir: str = Field(min_length=1)  # Loki cursors, one file per instance
    signals_metrics_port: int = Field(gt=0)
    # How often the saved System Maps are read again for Loki changes (story M-04); each Loki's
    # own map sets how often it is read.
    signals_sources_refresh_seconds: float = Field(gt=0)
    # A map component's probe failing this many times in a row opens an incident (story M-07).
    # 1: the first failed probe opens it; an operator can raise it to ride out blips.
    probe_failures_before_incident: int = Field(default=1, gt=0)
    # Database monitoring: a database box's response is "slow" at db_slow_factor times its usual
    # and at least db_slow_min_extra_ms above it, and `db_slow` opens after db_slow_probes probes
    # in a row; `db_pool` opens when the sessions in use reach db_pool_warn_pct percent of the
    # limit for two probes in a row. These four have defaults, so a .env written before them
    # still starts.
    db_slow_factor: float = Field(default=3.0, gt=1)
    db_slow_min_extra_ms: int = Field(default=100, ge=0)
    db_slow_probes: int = Field(default=3, gt=0)
    db_pool_warn_pct: float = Field(default=85.0, gt=0, le=100)
    # The Assistant agent's health commentary per environment, and its shift reports, which also
    # cover this many hours (stories C-07, C-08).
    commentary_every_minutes: int = Field(gt=0)
    shift_report_every_hours: int = Field(gt=0, le=24)
    # Security (story S-01): how often each environment is checked, how many sign-in failures
    # from one component in a check open a finding, and the most lines one check reads.
    security_sweep_minutes: int = Field(gt=0)
    security_sign_in_failures: int = Field(gt=0)
    security_lines_per_sweep: int = Field(gt=0)
    # Ask Aegis (story C-09): one turn's time, and its read-only tool steps at most.
    ask_turn_seconds: int = Field(gt=0, le=120)
    ask_max_tool_steps: int = Field(ge=0, le=8)
    signals_dedupe_minutes: int = Field(gt=0)  # ingest drops a signal id seen this recently
    signals_ingest_group: str = Field(min_length=1)  # Kafka consumer group of ingest
    signals_prefilter_group: str = Field(min_length=1)  # Kafka consumer group of the pre-filter
    signals_rules_refresh_seconds: int = Field(gt=0)  # how often the pre-filter reloads rules
    # Recent normalised lines kept in Postgres for the console's log stream (console plan C2):
    # how long, how often they're written, and how many may wait in memory between writes.
    signal_lines_retention_hours: int = Field(gt=0)
    signal_lines_flush_seconds: float = Field(gt=0)
    signal_lines_buffer: int = Field(gt=0)
    # Deciding on candidates (story 08, decision G7).
    detection_agent_timeout_seconds: int = Field(gt=0)  # then the fallback decides
    # off: the fallback decides alone; shadow: the agent decides too, recorded for comparison
    # only; live: the agent decides (story 12), the fallback covers when it can't and is recorded
    # beside it (the shadow week, story 17).
    candidates_consumer_group: str = Field(min_length=1)  # the worker's candidates consumer
    # A detection decided with less confidence than this opens as Suspected (story 11, G10).
    suspected_confidence_below: float = Field(gt=0, le=1)
    # The solution step (story 22, decisions G24-G27): the whole step's budget, inside AC6's
    # 2 minutes, and how many citations a known fault's solution needs before it is no longer
    # marked "thin evidence".
    solution_budget_seconds: int = Field(gt=0, le=120)
    # Aegis v2 B3: how long an incident waits for Diagnose before Planning goes ahead with what it
    # has (the timeline says so). The diagnosis keeps going and is recorded when it is ready.
    diagnose_seconds: int = Field(default=90, gt=0, le=300)
    # Aegis v2 B6: after the product reports a fix worked, Verify watches this long (a quiet
    # window) before it says the incident is resolved: the rule must not fire again, the box's
    # probe must answer, a database's figures must be back within their baseline. Tests use
    # small values.
    verify_window_seconds: int = Field(default=600, gt=0, le=3600)
    # How long Verify's model may take to draft the fix record (then it is drafted from the
    # incident's own data and says so).
    verify_model_seconds: int = Field(default=30, gt=0, le=120)
    # How long the Planning agent's model may take to say whether a plan fits the incident
    # (story R-01); then it proposes without the check. Inside the proposal's 30 s.
    remediation_fit_seconds: int = Field(gt=0, le=20)
    solution_min_citations: int = Field(ge=1)
    # The investigation loop's steps at most, for an unknown anomaly (story 23, G21).
    solution_max_tool_steps: int = Field(ge=0, le=10)
    # Talking a solution through with the agent (story 27a, G36): each turn's budget and its
    # read-only tool steps at most.
    chat_turn_seconds: int = Field(gt=0, le=120)
    chat_max_tool_steps: int = Field(ge=0, le=10)
    # The weekly review of dismissals (story 15): when the sample is taken (cron, UTC), every
    # dismissal below this confidence, and this many more at random.
    dismissal_review_cron: str = Field(min_length=9)
    review_confidence_below: float = Field(gt=0, le=1)
    review_random_sample: int = Field(ge=0)
    # Aegis v2 B7. Oversight reviews every decision, at most this many an hour (the rest wait,
    # oldest first), each model call within this many seconds. The Audit agent's interval review
    # runs on this cron (Temporal schedule, India time) and samples this many closed incidents.
    oversight_reviews_per_hour: int = Field(default=120, ge=1, le=10_000)
    oversight_review_seconds: int = Field(default=45, gt=0, le=120)
    audit_review_cron: str = Field(default="0 6 * * 1", min_length=9)
    audit_review_sample: int = Field(default=20, ge=1, le=100)
    # The knowledge base (story 18, decision G11): the catalog, runbooks and past incidents, by
    # similarity. The backend signs a short-lived token for each call with the secret kb checks.
    # The base URL (scheme, host and port) is the setting; the routes are fixed in code.
    kb_base_url: str = Field(pattern=r"^https?://")
    kb_jwt_secret: str = Field(min_length=32)
    kb_jwt_issuer: str = Field(min_length=1)
    kb_jwt_audience: str = Field(min_length=1)
    kb_timeout_seconds: float = Field(gt=0)  # then the catalog files and Postgres answer instead
    # The rule-free checks (story 07, detection plan 6.2).
    new_error_lookback_hours: int = Field(gt=0)  # a template first seen this recently is new
    new_error_min_lines: int = Field(gt=0)  # ...and must reach this many lines to count
    # Quiet start: for this long after Aegis first sees an environment's errors it only learns
    # their patterns, then raises the ones it hasn't seen. 0 raises from the first error. Optional
    # (unset is 0), so an existing .env or deployment needs no change; per application in Settings.
    new_error_quiet_hours: int = Field(default=0, ge=0)
    rate_spike_factor: float = Field(gt=1)  # errors per minute over this × baseline
    rate_spike_min_per_minute: int = Field(gt=0)  # ...and at least this many errors a minute
    silence_seconds: int = Field(gt=0)  # a component that normally logs is silent this long
    anomaly_min_baseline_days: int = Field(gt=0)  # days of history before spike/silence warm up
    anomaly_persist_minutes: int = Field(gt=0)  # a condition still holding is re-raised at this
    anomaly_group_minutes: int = Field(gt=0)  # anomalies group per component per this window
    # A storm (story 13, G9): this many unclassified anomalies on one product within the window
    # make the next ones a single U02 incident.
    anomaly_storm_count: int = Field(gt=0)
    anomaly_storm_minutes: int = Field(gt=0)
    anomaly_tick_seconds: int = Field(gt=0)  # how often time-based checks run
    anomaly_flush_seconds: int = Field(gt=0)  # how often learned state is saved

    # System Map integrations (console plan, system-map-design.md): the key that encrypts their
    # secrets in the database, and the hosts a component may reach over plain http (Aegis's own
    # services in its stack); everything else must be https.
    integration_keys_file: str = Field(min_length=1)
    integration_http_allowed_hosts: str
    # Where people open the console, for the "Open in Aegis" link in Teams cards and emails
    # (for example https://aegis.rite.digital). Empty: messages carry no link.
    console_base_url: str = Field(default="", pattern=r"^(https?://\S+)?$")
    # Which code-fix messages the notification boxes send (each on by default; the box's own
    # minimum priority and its On/Off switch on the System Map still apply). "Watch closed" is a
    # low-priority message, so only a box set to tell about LOW priority gets it.
    notify_code_fix_pr_ready: bool = True
    notify_code_fix_environment_issue: bool = True
    notify_code_fix_question: bool = True
    notify_code_fix_failed: bool = True
    notify_watch_closed: bool = True
    notify_watch_reopened: bool = True

    # Email notifications, next to Teams (app.services.email_settings). An Admin sets these in
    # the console (Settings, Notifications), which wins; these apply where nothing is saved
    # there. Empty SMTP_HOST or SMTP_FROM: email is off. SMTP_PASSWORD is a secret: keep it out
    # of git (an .env that is not committed, or the console's password field).
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["STARTTLS", "TLS", "None"] = "STARTTLS"
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    # Comma-separated addresses told about every event the email channel sends.
    smtp_recipients: str = ""

    # Who may approve or reject a plan (decision G29): every role for now, comma-separated.
    # Narrowing it is this one setting. The requester never may (G30).
    approval_roles: str = Field(min_length=1)

    @property
    def approver_roles(self) -> tuple[str, ...]:
        known = ("Admin", "Operator", "OnCall", "SecOps", "CodeOwner")
        roles = tuple(r.strip() for r in self.approval_roles.split(",") if r.strip())
        unknown = [r for r in roles if r not in known]
        if unknown or not roles:
            raise ValueError(f"APPROVAL_ROLES: {unknown or 'none'} not among {', '.join(known)}")
        return roles

    # Decision gate (Open Policy Agent)
    opa_url: str
    opa_timeout_ms: int

    # Core orchestrator (Temporal)
    core_host: str
    core_namespace: str

    # Worker
    worker_metrics_port: int
    heartbeat_interval_seconds: int

    # Observability. An empty OTLP endpoint means traces are not exported.
    otel_service_name: str
    otel_exporter_otlp_endpoint: str

    # How people sign in (story A-02): with an email and password, with Microsoft Entra ID, or
    # either. Both only let in the people an Admin has added, with the roles the Admin gave them.
    sign_in_methods: list[Literal["password", "microsoft"]] = Field(min_length=1)
    # The first Admin, added when Aegis starts with no active Admin. They choose their own
    # password at their first sign-in; the one here works once.
    admin_email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$")
    admin_name: str = Field(min_length=1, max_length=128)
    admin_initial_password: str = Field(min_length=12)
    password_min_length: int = Field(ge=12)
    # How long a set-your-password link an Admin hands out works, once.
    password_link_hours: int = Field(gt=0)
    # Wrong passwords in a row before an account is locked, and for how long.
    sign_in_max_failures: int = Field(gt=0)
    sign_in_lock_minutes: int = Field(gt=0)
    # Throttles on the unauthenticated credential endpoints (password sign-in, set-password
    # links), kept in Redis: attempts per client address and, across everyone, per minute. Over
    # either, the answer is 429 with Retry-After. Without Redis they answer 503.
    sign_in_ip_per_minute: int = Field(default=10, gt=0)
    sign_in_global_per_minute: int = Field(default=300, gt=0)
    # How many reverse proxies (nginx) sit in front of the API and append to X-Forwarded-For.
    # 0: the connection's own address is the client's; X-Forwarded-For is ignored. 1: the last
    # entry, which the proxy added, is.
    trusted_proxy_hops: int = Field(default=0, ge=0, le=5)

    # Console sign-in sessions (TRD 16.1, decision E3). The browser holds only a cookie.
    session_secret: str = Field(min_length=32)
    # True everywhere except a console reached over plain http from another machine; browsers
    # treat http://localhost as secure, so local Docker keeps it true.
    session_cookie_secure: bool
    session_idle_minutes: int = Field(gt=0)
    session_absolute_hours: int = Field(gt=0)
    # Approving, releasing the kill switch and resuming an agent need a sign-in this recent
    # (BR-AUTH-06).
    step_up_minutes: int = Field(gt=0)
    # Whether someone signed in with Microsoft is also asked to confirm it's them for those steps.
    # On by default: they re-confirm for sensitive steps just as password sign-ins do. Turn it
    # off to let their Microsoft sign-in count for as long as the session lives.
    step_up_for_sso: bool = True
    # The browser Microsoft sign-in refuses an ID token Entra issued longer ago than this.
    sso_id_token_max_age_seconds: int = Field(default=600, gt=0)

    # Microsoft Entra ID (decision E4). Required, and must be non-empty, when SIGN_IN_METHODS
    # has microsoft.
    entra_tenant_id: str
    entra_client_id: str
    entra_client_secret: str
    entra_redirect_uri: str

    # The executor (decision E5, E9). The signing key file is created with
    # `python -m app.cli generate-signing-key`. Each environment's action endpoint, its
    # authentication and timeout are set on its System Map (story M-06).
    action_signing_key_file: str
    action_signing_key_id: str = Field(min_length=1)
    action_max_runtime_seconds: int = Field(gt=0)

    # The SDLC service (contracts/sdlc-service.v1.yaml): what Aegis accepts from it. Each call is
    # a compact EdDSA token signed by the service, checked against the key set at
    # SDLC_INBOUND_JWKS_URL. These have defaults, so a .env written before them still starts.
    sdlc_inbound_jwks_url: str = Field(
        default="http://sdlc-api:8000/.well-known/jwks.json", pattern=r"^https?://\S+$"
    )
    # The token's `iss` (the service's id) and `aud` (Aegis's id) that are accepted. Left empty
    # they are the ids set below, so each has one name: `iss` is SDLC_SERVICE_ID and `aud` is
    # SDLC_CLIENT_ID (the service reads them as its SDLC_SERVICE_ID and SDLC_AEGIS_AUDIENCE).
    sdlc_inbound_issuer: str = Field(default="", max_length=128)
    sdlc_inbound_audience: str = Field(default="", max_length=128)
    # The clock difference tolerated, the longest a token may live (exp - iat), how long a fetched
    # key set is reused, and the largest request body read before refusing it.
    sdlc_inbound_skew_seconds: int = Field(default=30, ge=0, le=120)
    sdlc_inbound_max_lifetime_seconds: int = Field(default=60, ge=1, le=300)
    sdlc_inbound_jwks_cache_seconds: int = Field(default=300, ge=0, le=3600)
    sdlc_inbound_max_body_bytes: int = Field(default=2_097_152, ge=1024, le=16_777_216)
    # Model calls the service may make for each of its agents in a minute.
    sdlc_llm_calls_per_minute: int = Field(default=60, ge=1, le=10_000)

    # Approvals (decision E6): escalate, then expire, if nobody decides.
    approval_escalate_hours: int = Field(gt=0)
    approval_expire_hours: int = Field(gt=0)

    # The SDLC Service (Aegis v2 Phase 6, contracts/sdlc-service.v1.yaml): where an approved code
    # fix is sent as a signed work item. Empty URL: code fixes cannot be approved (409). Aegis signs
    # with the action signing key above (`iss` is SDLC_CLIENT_ID, `aud` is SDLC_SERVICE_ID) and the
    # service reads its public key at /.well-known/jwks.json.
    sdlc_service_url: str = Field(default="", pattern=r"^(https?://\S+)?$")
    sdlc_client_id: str = Field(default="aegis", min_length=1)
    sdlc_service_id: str = Field(default="aegis-sdlc", min_length=1)
    sdlc_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    # A work item that could not be delivered is tried again after 30 s, doubling each time (at
    # most 30 minutes apart), this many times in all; then it is SUBMIT_FAILED on the incident.
    sdlc_submit_max_attempts: int = Field(default=8, ge=1, le=20)
    # Oversight's watch after the service reports a fix `resolved` (SDLC v5): the incident stays
    # open this long (default 7 days), and Oversight looks for the error coming back every
    # SDLC_WATCH_CHECK_SECONDS (default daily). Tests and demos shorten both.
    sdlc_watch_seconds: int = Field(default=604_800, ge=1, le=2_592_000)
    sdlc_watch_check_seconds: int = Field(default=86_400, ge=1, le=604_800)
    # Which repository each product's code fixes go to: a JSON object keyed by product key, for
    # example {"RITESYNC": {"owner": "rite-digital", "name": "ritesync", "base_branch": "main"}}.
    sdlc_repositories: dict[str, SdlcRepository] = Field(default_factory=dict)

    @property
    def sdlc_inbound_issuer_id(self) -> str:
        """The `iss` accepted on the service's tokens: its own setting, else `SDLC_SERVICE_ID`."""
        return self.sdlc_inbound_issuer or self.sdlc_service_id

    @property
    def sdlc_inbound_audience_id(self) -> str:
        """The `aud` required on the service's tokens: its own setting, else `SDLC_CLIENT_ID`."""
        return self.sdlc_inbound_audience or self.sdlc_client_id

    @model_validator(mode="after")
    def _entra_settings_when_used(self) -> Self:
        if "microsoft" in self.sign_in_methods:
            missing = [
                name.upper()
                for name in (
                    "entra_tenant_id",
                    "entra_client_id",
                    "entra_client_secret",
                    "entra_redirect_uri",
                )
                if not getattr(self, name).strip()
            ]
            if missing:
                raise ValueError(f"Signing in with Microsoft needs {', '.join(missing)}")
        if len(self.admin_initial_password) < self.password_min_length:
            raise ValueError("ADMIN_INITIAL_PASSWORD must be at least PASSWORD_MIN_LENGTH long")
        if self.approval_escalate_hours >= self.approval_expire_hours:
            raise ValueError("APPROVAL_ESCALATE_HOURS must be less than APPROVAL_EXPIRE_HOURS")
        if self.is_production:
            self._production_settings()
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in ("production", "prod")

    def _production_settings(self) -> None:
        """What a production deployment copied from .env.example must change (review S1-04)."""
        # Signing secrets need 32 characters; the passwords only mustn't be the examples.
        checks = {
            "session_secret": 32,
            "kb_jwt_secret": 32,
            "postgres_password": 0,
            "admin_initial_password": 0,
        }
        weak = [
            name.upper()
            for name, min_length in checks.items()
            if _looks_like_a_placeholder(getattr(self, name), min_length)
        ]
        if weak:
            raise ValueError(
                f"{', '.join(weak)} still look like the example values; set real secrets "
                "when APP_ENV=production"
            )
        if (problem := self.database_tls_problem) is not None:
            raise ValueError(f"{problem} (APP_ENV=production)")

    @property
    def database_host(self) -> str:
        """The PostgreSQL host in use: the one in DATABASE_URL when that is set."""
        if self.database_url_override:
            return urlsplit(self.database_url_override).hostname or ""
        return self.postgres_host

    @property
    def database_tls_problem(self) -> str | None:
        """Why the link to PostgreSQL is not protected, or None: no TLS (POSTGRES_SSLMODE
        disable, allow or prefer) to a host that is not this machine or the built-in
        `database` container sends the credentials and every approval over the network in the
        clear, where anyone on the path could read or change them."""
        host = self.database_host.strip().lower().strip("[]")
        if self.postgres_sslmode not in _UNENCRYPTED_SSLMODES or host in _LOCAL_DB_HOSTS:
            return None
        return (
            f"PostgreSQL at {host or 'an unnamed host'} is reached without TLS "
            f"(POSTGRES_SSLMODE={self.postgres_sslmode}); set POSTGRES_SSLMODE=verify-full "
            "(docs/external-database.md)"
        )


# Values come from the environment and .env, which mypy cannot see.
settings = Settings()  # type: ignore[call-arg]
