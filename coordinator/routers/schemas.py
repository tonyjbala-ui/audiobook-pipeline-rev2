from uuid import UUID

from pydantic import BaseModel, Field


class WorkingHoursIn(BaseModel):
    enabled: bool = True
    start: str
    end: str
    timezone: str


class InviteIn(BaseModel):
    node_id: str
    display_name: str = ""
    allowed_queues: list[str]
    working_hours: WorkingHoursIn


class RegisterIn(BaseModel):
    queues: list[str]
    hardware: dict
    working_hours: WorkingHoursIn
    mode: str = Field(default="production", description="prototype | production (#107): prototype nodes only claim pinned jobs")


class PatchIn(BaseModel):
    display_name: str | None = None
    allowed_queues: list[str] | None = None
    working_hours: WorkingHoursIn | None = None


class ProbeIn(BaseModel):
    worker_type: str


class ProbeFailIn(BaseModel):
    result: str
    detail: str = ""


class WorkerRegisterIn(BaseModel):
    worker_id: UUID
    node_id: str
    type: str
    capabilities: dict = Field(default_factory=dict)
    queues: list[str]
    working_hours: dict | None = None
    probe_id: UUID | None = None


class WorkerHeartbeatIn(BaseModel):
    status: str
    current_job: str | None = None
    queue_depth: int | None = None


class JobSubmitIn(BaseModel):
    type: str
    prep_job_id: str | None = Field(
        default=None,
        description="Convert only (#126): the completed prep job whose package is converted; the package is admission-validated before the job is queued",
    )
    input_format: str | None = Field(
        default=None, description="Prep only: source format (pdf, epub, or docx)"
    )
    input_url: str | None = Field(
        default=None, description="Prep only: source file location"
    )
    metadata: dict = Field(default_factory=dict)
    page_range: list[int] | None = Field(default=None, description="Optional 1-based inclusive page range [start, end] for PDF processing")
    target_worker: str | None = Field(
        default=None,
        description="#107 operator-only: worker_id pinned to this job; only that worker may claim it",
    )
    bypass_constraints: list[str] | None = Field(
        default=None,
        description="#107 operator-only: constraints to bypass; valid only on a pinned job ('working_hours' is forward-compatible plumbing, not yet enforced)",
    )
    debug: bool = Field(
        default=False,
        description="#315 per-job debug mode: persist structured logs and intermediate working files/checkpoints under the job's debug prefix on success and failure",
    )
    llm_endpoint: str | None = Field(
        default=None,
        description="#327 optional endpoint_id override; defaults to the coordinator's active/default LLM endpoint (also accepted as metadata.llm_endpoint)",
    )


class JobProgressIn(BaseModel):
    stage: str
    percent: int | None = None
    current_page: int | None = None
    total_pages: int | None = None
    current_chapter: int | None = None
    total_chapters: int | None = None
    current_segment: int | None = None
    total_segments: int | None = None
    estimated_minutes_remaining: int | None = None
    message: str | None = None
    parse_ms: int | None = Field(default=None, ge=0, description="#180: source parse stage duration in integer milliseconds for this attempt")
    analyze_ms: int | None = Field(default=None, ge=0, description="#180: LLM analyze stage duration in integer milliseconds for this attempt")
    convert_ms: int | None = Field(default=None, ge=0, description="#180: convert stage duration in integer milliseconds for this attempt")
    claim_token: str | None = None


class JobStartIn(BaseModel):
    worker_id: str
    stage: str = "prep"
    claim_token: str | None = None


class JobClaimIn(BaseModel):
    worker_id: str


class JobCompleteIn(BaseModel):
    package_url: str | None = None
    output_url: str | None = None
    total_pages: int | None = None
    kept_pages: int | None = None
    skipped_pages: int | None = None
    voice_recipe: dict | None = None
    performance_style: str | None = None
    error: str | None = None
    retryable: bool | None = Field(default=None, description="#317: worker-declared retryability; False fails the job terminally, omitted means True")
    error_code: str | None = Field(default=None, description="#317: structured failure code recorded on the failed attempt")
    parse_ms: int | None = Field(default=None, ge=0, description="#180: source parse stage duration in integer milliseconds for this attempt")
    analyze_ms: int | None = Field(default=None, ge=0, description="#180: LLM analyze stage duration in integer milliseconds for this attempt")
    convert_ms: int | None = Field(default=None, ge=0, description="#180: convert stage duration in integer milliseconds for this attempt")
    claim_token: str | None = None


class PresignObjectIn(BaseModel):
    key: str
    method: str = "get"
    expires_in: int | None = None
    part_number: int | None = None
    upload_id: str | None = None


class PresignIn(BaseModel):
    objects: list[PresignObjectIn] = Field(min_length=1, max_length=50)
    claim_token: str | None = None


class TTSEndpointIn(BaseModel):
    endpoint_id: str | None = Field(
        default=None,
        description="Stable endpoint id; generated when omitted",
    )
    base_url: str = Field(
        description="OpenAI-compatible TTS API base URL (with or without trailing /v1)",
    )
    api_key: str = Field(default="", description="Bearer token for the endpoint")
    model: str | None = Field(
        default=None,
        description="Model id to bind this endpoint to; discovered from /v1/models when omitted",
    )
    response_format: str = Field(default="wav")
    timeout_seconds: int = Field(default=120, ge=1)
    chunk_size: int | None = Field(
        default=None,
        ge=1,
        description="Optional per-endpoint TTS chunk size in characters; overrides the recipe default",
    )


class TTSEndpointOut(BaseModel):
    endpoint_id: str
    base_url: str
    model: str
    voices: list[str]
    response_format: str
    timeout_seconds: int
    chunk_size: int | None = None
    available: bool
    status: str
    last_error: str
    last_checked_at: str | None
    has_api_key: bool


class TTSEndpointListOut(BaseModel):
    endpoints: list[TTSEndpointOut]
    total: int


class TTSEndpointRemovedOut(BaseModel):
    endpoint_id: str
    removed: bool


class LLMEndpointIn(BaseModel):
    endpoint_id: str | None = Field(
        default=None,
        description="Stable endpoint id; generated when omitted",
    )
    base_url: str = Field(
        description="OpenAI-compatible chat-completions API base URL (with or without trailing /v1)",
    )
    api_key: str = Field(default="", description="Bearer token for the endpoint")
    model: str | None = Field(
        default=None,
        description="Optional model id sent in chat completion requests; discovered when omitted",
    )
    reasoning_effort: str | None = Field(
        default=None,
        description="Optional reasoning effort (for example low, medium, high) sent on chat completions",
    )
    timeout_seconds: int = Field(default=120, ge=1)
    slots: int = Field(default=0, ge=0, description="Parallel annotation seats advertised for this endpoint")
    retry_budget_seconds: int = Field(default=600, ge=0)
    is_default: bool | None = Field(
        default=None,
        description="Make this the active/default LLM endpoint; the first registered endpoint is default",
    )
    default: bool | None = Field(
        default=None,
        description="Alias for is_default",
    )
    active: bool | None = Field(default=None, description="Alias for is_default")


class LLMEndpointPatchIn(BaseModel):
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    timeout_seconds: int | None = Field(default=None, ge=1)
    slots: int | None = Field(default=None, ge=0)
    retry_budget_seconds: int | None = Field(default=None, ge=0)
    is_default: bool | None = None
    default: bool | None = None
    active: bool | None = None


class LLMEndpointOut(BaseModel):
    endpoint_id: str
    base_url: str
    model: str
    reasoning_effort: str
    timeout_seconds: int
    slots: int
    retry_budget_seconds: int
    is_default: bool
    default: bool
    active: bool
    available: bool
    status: str
    last_error: str
    last_checked_at: str | None
    has_api_key: bool


class LLMEndpointListOut(BaseModel):
    endpoints: list[LLMEndpointOut]
    total: int


class LLMEndpointRemovedOut(BaseModel):
    endpoint_id: str
    removed: bool


class RecipeManifestOut(BaseModel):
    recipes: list[dict]
