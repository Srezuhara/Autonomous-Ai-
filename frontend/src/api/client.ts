import { BASE_URL } from './base';
import { getAccessToken, refreshSession, setSession, updateCurrentUser } from './session';
import type { AuthResponse, AuthUser } from './session';
import { TAB_HEADER, tabId } from './tab';

export { BASE_URL, wsUrl } from './base';
export type { AuthResponse, AuthUser, GroqKeyGate } from './session';

/**
 * Phase 29: `GET /auth/me/groq-key`. The key itself never comes back — only
 * its last four characters. `usage` is an ESTIMATE: it counts only calls that
 * succeeded, and Groq also charges for ones that did not.
 */
export interface GroqKeyStatus {
    required:           boolean;
    present:            boolean;
    ready:              boolean;
    last4:              string | null;
    verified_at:        string | null;
    uses_operator_pool: boolean;
    /** Set on a successful save: e.g. `groq_key_out_of_quota` (valid, but spent for today). */
    warning?:           string | null;
    usage?:             GroqKeyUsage;
    /** How many keys are saved, how many of them work, and the most allowed. */
    count?:             number;
    working?:           number;
    max_keys?:          number;
    /** Every saved key, in fallback order: builds spend the first working one. */
    keys?:              SavedGroqKey[];
    /** On POST /keys: the fingerprint of the key just added. */
    added?:             string;
}

export interface GroqKeyUsage {
    estimate:        true;
    limit_per_model: number;
    models: Record<string, { tokens_used: number; tokens_remaining: number }>;
}

/** One saved key. `key_id` is a fingerprint, never the key; `last4` is all it shows. */
export interface SavedGroqKey {
    key_id:      string;
    last4:       string;
    verified_at: string | null;
    created_at:  string | null;
    /** The key a build spends first: the first one that still verifies. */
    primary:     boolean;
    usage?:      GroqKeyUsage;
}

// ── Build status vocabulary (Phase 21) ─────────────────────────────────────────
// 'done_with_context' = the build produced usable code but was degraded or paused
// by an LLM quota limit. It IS downloadable, and the ZIP carries a
// SESSION_CONTEXT.md explaining what is unfinished.

export type BuildStatus =
    | 'pending'
    | 'queued'
    | 'running'
    | 'done'
    | 'done_with_context'
    | 'unusable'
    | 'failed'
    | 'cancelled';

// 'unusable' = the build finished and its code is downloadable, but the
// artifact does not run at all. It mirrors `api_platform/runner.py`'s
// DOWNLOADABLE_STATUSES / TERMINAL_STATUSES, which this file had drifted from:
// an unusable build was polled forever, offered no download, and read
// "Build complete". It is downloadable and terminal — never a success.
export const DOWNLOADABLE_STATUSES: readonly string[] = [
    'done', 'done_with_context', 'unusable',
];
export const TERMINAL_STATUSES: readonly string[] = [
    'done', 'done_with_context', 'unusable', 'failed', 'cancelled',
];

export const isDownloadable = (status?: string): boolean =>
    !!status && DOWNLOADABLE_STATUSES.includes(status);

export const isTerminal = (status?: string): boolean =>
    !!status && TERMINAL_STATUSES.includes(status);

// ── Project types ──────────────────────────────────────────────────────────────

export interface Project {
    build_id:          string;
    prompt:            string;
    app_name?:         string;
    app_type?:         string;
    complexity?:       string;
    status:            BuildStatus | string;
    debug_score?:      string;
    review_score?:     number;
    test_score?:       string;
    created_at:        string;
    completed_at?:     string;
    duration_seconds?: number;
    // Phase 17: token tracking
    prompt_tokens?:     number;
    completion_tokens?: number;
    total_tokens?:      number;
    // Phase 21: why a build ended as done_with_context, and how far it got
    completion_reason?: string | null;
    progress_percent?:  number | null;
}

export interface ProjectList {
    projects: Project[];
    total:    number;
    limit:    number;
    offset:   number;
}

// ── Verification badges (Phase 32) ─────────────────────────────────────────────

export type BadgeStatus = 'verified' | 'failed' | 'not_run' | 'not_applicable';

/** One check's outcome, as the SERVER computed it (`badges_from_record`).
 *  `executes` is true only for a check that ran the artifact. */
export interface VerificationBadge {
    check:    string;
    status:   BadgeStatus;
    executes: boolean;
}

/** `ok` carries badges; `none` and `unreadable` never do. */
export type RecordState = 'ok' | 'none' | 'unreadable';

// ── The public gallery (Phase 32) ──────────────────────────────────────────────

/** Exactly the allowlisted fields `GET /gallery/` returns. No ids of builds,
 *  no paths, no emails — see `api_platform/routes/gallery.py`. */
export interface GalleryEntry {
    id:            string;
    title:         string;
    description:   string;
    author:        string;
    prompt:        string;
    shape:         string;
    published_at:  string | null;
    version_count: number;
    remix_count:   number;
    record:        RecordState;
    badges:        VerificationBadge[];
}

export interface GalleryList {
    total:     number;
    page:      number;
    page_size: number;
    entries:   GalleryEntry[];
}

export type GallerySort = 'newest' | 'remixed';

/** Phase 35: the two handoff documents a build writes, by name. */
export type ReportName = 'BUILD_REPORT' | 'SESSION_CONTEXT';
export interface BuildReport {
    name:      ReportName;
    content:   string;
    truncated: boolean;
}

export interface GalleryQuery {
    shape?:    string;
    verified?: boolean;
    sort?:     GallerySort;
    page?:     number;
}

export interface Publication {
    lineage_id:              string;
    published:               boolean;
    published_build_id:      string | null;
    this_build_is_published: boolean;
    published_at:            string | null;
    title:                   string;
    description:             string;
}

/** One secret-scan hit. `preview` is at most four characters and a mask. */
export interface SecretFinding {
    where:   string;
    line:    number;
    kind:    string;
    preview: string;
}

export interface GalleryReport {
    id:             number;
    lineage_id:     string;
    reporter_id:    string | null;
    reporter_email: string | null;
    reason:         string;
    created_at:     string;
    resolved_at:    string | null;
    title:          string | null;
    visibility:     string | null;
}

export interface ProjectDetail extends Project {
    files:        string[];
    file_count:   number;
    output_path?: string;
    error?:       string;
    // Phase 31: which version of which project this build is.
    project_id?:      string | null;
    version?:         number | null;
    parent_build_id?: string | null;
    change_request?:  string | null;
    regressed?:       number | boolean | null;
    // Phase 32: the same badges a gallery visitor sees, computed server-side.
    record?:          RecordState;
    badges?:          VerificationBadge[];
}

// ── Versions (Phase 31) ────────────────────────────────────────────────────────

export interface ProjectVersion {
    build_id:         string;
    version:          number;
    parent_build_id?: string | null;
    change_request?:  string | null;
    status:           string;
    created_at:       string;
    completed_at?:    string | null;
    duration_seconds?: number | null;
    total_tokens?:    number | null;
    build_shape?:     string | null;
    /** The version a visitor is shown. Decided by the regression gate, never
     *  by "the highest number" — a refine that regressed is newer and is not
     *  current. */
    is_current:       boolean;
    /** A check that passed on the previous version does not pass here. The
     *  version is KEPT so the change can be read. */
    regressed:        boolean;
}

export interface VersionTimeline {
    project_id:       string;
    current_build_id: string | null;
    root_build_id:    string | null;
    version_count:    number;
    versions:         ProjectVersion[];
}

export interface RefineResponse {
    build_id:        string;
    parent_build_id: string;
    status:          string;
    change_request:  string;
    status_url:      string;
}

// ── Build / job types ──────────────────────────────────────────────────────────

export interface BuildResponse {
    build_id: string;
    status:   string;
    /** Phase 27.2: the label the build was recorded with. */
    preflight?: Preflight | null;
}

/**
 * The pre-build label for an idea (Phase 27.2). Advisory: the server never
 * refuses a build because of it, and computes the same label itself.
 */
export interface Preflight {
    shape_guess:        string;
    profile:            string;
    /** null: not known until the build has a shape. */
    verifiable:         boolean | null;
    /** The idea will be built as something other than what was asked. */
    substituted:        boolean;
    needs_confirmation: boolean;
    reason:             string;
    will_build_as:      string;
    matched:            string[];
}

/**
 * How a rebuild should run (2026-12-12):
 *  - `repair`: keep the failed build's code and fix only what its checks
 *    found wrong — a new version of the same project, far fewer tokens;
 *  - `fresh`: every agent from scratch, the original behaviour;
 *  - `auto`: repair when possible, otherwise fresh (the server's default).
 */
export type RebuildMode = 'auto' | 'repair' | 'fresh';

export interface RebuildResponse {
    message:            string;
    /** Which kind of rebuild actually started, and why. */
    mode:               'repair' | 'fresh';
    reason:             string;
    original_build_id:  string;
    new_build_id:       string;
    prompt:             string;
    used_custom_prompt: boolean;
    status_url:         string;
    /** On a repair: the failing checks it is aimed at. */
    problems?:          string[];
}

/** What a repair rebuild of a build would aim at. Zero tokens to fetch. */
export interface FailureBrief {
    parent_build_id: string;
    status:          string;
    /** False when a repair cannot start; `reason` then says why. */
    eligible:        boolean;
    reason:          string;
    problems:        { check: string; detail: string; findings: string[]; files: string[] }[];
    /** Checks that passed and must keep passing. */
    kept:            string[];
    runtime_errors:  string[];
    causes:          { summary: string; evidence: string; files: string[] }[];
}

export interface JobStatus {
    build_id:                     string;
    status:                       string;
    current_step:                 number;
    /** Rows shown: the plan minus optional steps that never started and skipped ones. */
    total_steps:                  number;
    finished_steps?:              number;
    steps_plan?:                  Array<{ key: string; label: string; optional?: boolean }>;
    step_name:                    string;
    step_status:                  string;
    elapsed_seconds?:             number;
    estimated_remaining_seconds?: number;
    duration_seconds?:            number;
    progress: {
        step:       number;
        step_name:  string;
        percent:    number;
        completed_steps: Array<{
            step:   number;
            name:   string;
            status: string;
            at:     string;
            data?:  Record<string, unknown>;
        }>;
        remaining_steps: string[];
    };
    app_name?:     string;
    app_type?:     string;
    complexity?:   string;
    review_score?: number;
    debug_score?:  string;
    test_score?:   string;
    output_path?:  string;
    // Phase 21
    completion_reason?: string | null;
    progress_percent?:  number | null;
    downloadable?:      boolean;
    /** Present only while queued: 1 = next to start. */
    queue_position?:    number;
}

export interface QueueStats {
    running: number;
    queued:  number;
    workers: {
        max:                 number;
        active:              number;
        available:           number;
        utilization_percent: number;
    };
}

export interface ActiveJobs {
    running: Array<{
        build_id:   string;
        app_name?:  string;
        status:     string;
        created_at: string;
    }>;
    queued: Array<{
        build_id:       string;
        queue_position: number;
        status:         string;
        created_at:     string;
    }>;
    total_active: number;
}

// ── Stats types ────────────────────────────────────────────────────────────────

export interface TokenUsageStats {
    total_prompt_tokens:     number;
    total_completion_tokens: number;
    total_tokens:            number;
    avg_tokens_per_build:    number | null;
}

export interface PlatformStats {
    total_builds:           number;
    avg_duration_seconds:   number | null;
    duration_seconds: {
        average: number | null;
        min:     number | null;
        max:     number | null;
    };
    success_rate_percent:   number;
    builds_today:           number;
    builds_this_week:       number;
    by_status:              Record<string, number>;
    top_app_types:          Array<{ type: string; count: number }>;
    average_review_score:   number | null;
    token_usage:            TokenUsageStats;
    generated_at:           string;
}

/** `/stats/public`: the same aggregates, minus anything about token spend. */
export type PublicStats = Omit<PlatformStats, 'token_usage'> & { token_usage?: TokenUsageStats };

export interface DailyStatsEntry {
    date:          string;
    total:         number;
    success:       number;
    failed:        number;
    cancelled:     number;
    total_tokens:  number;
}

export interface DailyStatsResponse {
    days: number;
    data: DailyStatsEntry[];
}

/**
 * `/health` since Phase 28 is public and says only: up, version, one word for
 * the LLM. Everything else — pool, keys, rate limits, quota — moved to the
 * admin-only `/admin/health`, which returns this full shape. The detail fields
 * are therefore OPTIONAL here, so the compiler makes every consumer handle
 * their absence instead of crashing on `health.worker_pool.available`.
 */
// ── Admin console (Phase 30) ─────────────────────────────────────────────────

export interface AdminBuild {
    build_id:        string;
    app_name:        string | null;
    app_type:        string | null;
    status:          string;
    created_at:      string | null;
    completed_at:    string | null;
    duration_seconds: number | null;
    total_tokens:    number | null;
    progress_percent: number | null;
    completion_reason: string | null;
    build_shape:     string | null;
    smoke_summary:   string | null;
    owner_id:        string | null;
    /** null for a build that predates accounts — not an empty string. */
    owner_email:     string | null;
}

export interface AdminBuildList {
    total:  number;   // every build matching the filter, NOT this page's length
    limit:  number;
    offset: number;
    builds: AdminBuild[];
}

export interface AdminUser {
    id:              string;
    email:           string;
    role:            string;
    display_name:    string | null;
    email_verified_at: string | null;
    disabled:        number;
    token_version:   number;
    created_at:      string;
    build_count:     number;
    last_build_at:   string | null;
    /**
     * `revoked` is a key that was saved and has stopped verifying — a user who
     * must re-enter one. That is not the same as `missing`, and the UI must not
     * merge them.
     */
    key_state:       'ready' | 'revoked' | 'missing';
    key_last4:       string | null;
    key_verified_at: string | null;
}

export interface IntegrityReport {
    records: {
        total:       number;
        with_record: number;
        /** Builds predating the verification record. Not a pass. */
        no_record:   number;
        /** Records that do not parse. Not a pass, and not "no findings". */
        unreadable:  number;
    };
    per_check: Record<string, Record<string, number>>;
    per_shape: Record<string, Record<string, number>>;
    /** Only these checks actually RUN the artifact; the rest only read it. */
    executing_checks: string[];
    record_buckets:   string[];
}

export interface HealthStatus {
    status:      string;
    version:     string;
    timestamp:   string;
    worker_pool?: {
        max:                 number;
        active:              number;
        available:           number;
        utilization_percent: number;
    };
    llm: {
        status:                string;
        provider?:             string;
        groq_keys_total?:      number;
        groq_keys_available?:  number;
        groq_keys_exhausted?:  number;
        exhausted_70b?:        number;
        exhausted_8b?:         number;
        fully_exhausted?:      number;
        rate_limits?: {
            max_cooldown_seconds: number;
            any_daily_limited:    boolean;
            models: Array<{
                model:                  string;
                limit_tokens?:          number | null;
                remaining_tokens?:      number | null;
                reset_tokens_seconds:   number;
                limit_requests?:        number | null;
                remaining_requests?:    number | null;
                reset_requests_seconds: number;
                cooldown_seconds:       number;
                last_rate_limit_reason: string;
                last_wait_seconds:      number;
                daily_limited:          boolean;
                updated_at:             number;
            }>;
        };
        keys?: Array<{ suffix: string; status: string }>;
    };
    features?: Record<string, boolean>;
}

// ── API client ─────────────────────────────────────────────────────────────────

/**
 * A failed API call, with what the server said.
 *
 * `code` is the server's machine-readable `detail` when it sent a string
 * (`invalid_credentials`, `email_not_verified`, `invalid_or_expired_code`…),
 * so a screen can react to the case rather than parse a sentence. The message
 * keeps the old "API Error: …" shape every existing caller already displays.
 */
export class ApiError extends Error {
    readonly status: number;
    readonly code: string;
    /** The server's `detail` when it was an OBJECT (Phase 32: the publish
     *  422 carries its secret-scan findings there). Undefined otherwise. */
    readonly detail?: Record<string, unknown>;
    /** Phase 33: seconds to wait, from the server's `Retry-After`. Present on
     *  a 429 rate limit and on the 503 that means the queue is full. */
    readonly retryAfter?: number;
    constructor(status: number, code: string, message?: string,
                detail?: Record<string, unknown>, retryAfter?: number) {
        super(message ?? `API Error: ${code}`);
        this.name = 'ApiError';
        this.status = status;
        this.code = code;
        this.detail = detail;
        this.retryAfter = retryAfter;
    }
}

async function toApiError(res: Response): Promise<ApiError> {
    let code = `${res.status} ${res.statusText}`;
    let detail: Record<string, unknown> | undefined;
    // The header, not the body: `Retry-After` is where a limit's wait belongs,
    // and it is the one field present on every limited response the server
    // sends — the 429 from slowapi and the 503 from a full queue alike.
    //
    // Optional, deliberately. This function's job is to turn a failed response
    // into an error a screen can read; a response-like object without
    // `headers` must not turn that into a TypeError and hide what went wrong.
    const header = Number(res.headers?.get('Retry-After'));
    const retryAfter = Number.isFinite(header) && header > 0 ? header : undefined;
    try {
        const body = await res.json();
        if (typeof body?.detail === 'string') code = body.detail;
        else if (Array.isArray(body?.detail) && body.detail[0]?.msg) code = String(body.detail[0].msg);
        else if (body?.detail && typeof body.detail === 'object') {
            detail = body.detail as Record<string, unknown>;
            if (typeof detail.code === 'string') code = detail.code;
        }
    } catch { /* not JSON */ }
    return new ApiError(res.status, code, undefined, detail, retryAfter);
}

function withAuth(options: RequestInit): RequestInit {
    const token = getAccessToken();
    return {
        ...options,
        // The refresh cookie lives on /auth; sending credentials is what lets
        // the auth endpoints set and clear it.
        credentials: 'include',
        headers: {
            // Some API URLs are also pages (/projects/<id>, /stats), and the
            // server picks the body by Accept. Asking for JSON explicitly keeps
            // a cached page shell from ever being handed back as data.
            Accept: 'application/json',
            'Content-Type': 'application/json',
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
            // Which tab's refresh cookie /auth sets, reads or clears: a
            // sign-in belongs to one tab (see ./tab.ts).
            [TAB_HEADER]: tabId(),
            ...(options.headers ?? {}),
        },
    };
}

/**
 * Every API call goes through here.
 *
 * On a 401 it makes ONE attempt to refresh the session and retries ONCE. The
 * access token lives 15 minutes, so a page left open simply keeps working; a
 * refresh that fails means the session really is over, and `setSession(null)`
 * (inside refreshSession) is what tells the app to show the sign-in screen.
 */
async function fetchAPI<T>(endpoint: string, options: RequestInit = {}): Promise<T> {
    let res = await fetch(`${BASE_URL}${endpoint}`, withAuth(options));

    if (res.status === 401 && !endpoint.startsWith('/auth/')) {
        const refreshed = await refreshSession();
        if (refreshed) {
            res = await fetch(`${BASE_URL}${endpoint}`, withAuth(options));
        }
    }

    if (!res.ok) throw await toApiError(res);
    if (res.status === 204) return undefined as T;
    return res.json() as Promise<T>;
}

/** A call that establishes a session (login, verify): store it, return it. */
async function signIn(endpoint: string, body: unknown): Promise<AuthResponse> {
    const auth = await fetchAPI<AuthResponse>(endpoint, {
        method: 'POST', body: JSON.stringify(body),
    });
    setSession(auth);
    return auth;
}

// The collection roots are called WITHOUT a trailing slash (`/projects`,
// `/gallery`, `/stats`). On Vercel a rewrite source never matches a path that
// ends in `/`, so `/projects/` was served index.html (POST got 405) and no
// build could start; vercel.json maps each bare root to the exact path the API
// serves. Locally the API's own slash redirect is same-origin and harmless.
export const api = {

    // ── Projects ───────────────────────────────────────────────────────────────

    createProject: (prompt: string) =>
        fetchAPI<BuildResponse>('/projects', {
            method: 'POST',
            body:   JSON.stringify({ prompt }),
        }),

    preflightIdea: (prompt: string) =>
        fetchAPI<Preflight>('/projects/preflight', {
            method: 'POST',
            body:   JSON.stringify({ prompt }),
        }),

    listProjects: (limit = 50, offset = 0, status?: string) => {
        const q = new URLSearchParams({
            limit:  limit.toString(),
            offset: offset.toString(),
        });
        if (status) q.append('status', status);
        return fetchAPI<ProjectList>(`/projects?${q.toString()}`);
    },

    getProject: (id: string) =>
        fetchAPI<ProjectDetail>(`/projects/${id}`),

    deleteProject: (id: string) =>
        fetchAPI<{ message: string; build_id: string; files_deleted: boolean }>(
            `/projects/${id}`,
            { method: 'DELETE' }
        ),

    // ── Versions (Phase 31) ────────────────────────────────────────────────────

    /** Queue the next version of an existing project. */
    refineProject: (id: string, changeRequest: string) =>
        fetchAPI<RefineResponse>(`/projects/${id}/refine`, {
            method: 'POST',
            body:   JSON.stringify({ change_request: changeRequest }),
        }),

    /** The version timeline of the lineage this build belongs to. */
    getVersions: (id: string) =>
        fetchAPI<VersionTimeline>(`/projects/${id}/versions`),

    // ── FIX: accepts customPrompt (empty string = use original prompt) ─────────
    rebuildProject: (id: string, customPrompt: string = '', mode: RebuildMode = 'auto') =>
        fetchAPI<RebuildResponse>(`/projects/${id}/rebuild`, {
            method: 'POST',
            body:   JSON.stringify({ custom_prompt: customPrompt, mode }),
        }),

    /** What a repair rebuild would fix, for the rebuild dialog. */
    getFailureBrief: (id: string) =>
        fetchAPI<FailureBrief>(`/projects/${id}/failure-brief`),

    /**
     * The ZIP is fetched by a browser NAVIGATION (so the browser's own download
     * handling applies), and a navigation cannot carry an Authorization header.
     * So: ask for a one-minute link scoped to this build, then navigate to it.
     * `location.assign` rather than `window.open`: after an `await` the click's
     * user-gesture is gone and popup blockers eat `window.open`; a navigation
     * to an attachment downloads without leaving the page.
     */
    downloadZip: async (id: string) => {
        const { url } = await fetchAPI<{ url: string; expires_in: number }>(
            `/projects/${id}/download-link`, { method: 'POST' },
        );
        window.location.assign(`${BASE_URL}${url}`);
    },

    // ── Gallery (Phase 32) ─────────────────────────────────────────────────────

    /** Public: works signed out. */
    listGallery: (q: GalleryQuery = {}) => {
        const p = new URLSearchParams();
        if (q.shape)    p.set('shape', q.shape);
        if (q.verified) p.set('verified', 'true');
        if (q.sort)     p.set('sort', q.sort);
        if (q.page)     p.set('page', String(q.page));
        const qs = p.toString();
        return fetchAPI<GalleryList>(`/gallery${qs ? `?${qs}` : ''}`);
    },

    getGalleryEntry: (lineageId: string) =>
        fetchAPI<GalleryEntry>(`/gallery/${lineageId}`),

    /** Copy a published project into your account. Zero tokens. */
    remixEntry: (lineageId: string) =>
        fetchAPI<{ build_id: string; status: string; status_url: string }>(
            `/gallery/${lineageId}/remix`, { method: 'POST' }),

    reportEntry: (lineageId: string, reason: string) =>
        fetchAPI<{ reported: boolean }>(`/gallery/${lineageId}/report`, {
            method: 'POST', body: JSON.stringify({ reason }),
        }),

    /** Phase 35: a build's own BUILD_REPORT.md / SESSION_CONTEXT.md. 404 when it wrote none. */
    getReport: (buildId: string, name: ReportName) =>
        fetchAPI<BuildReport>(`/projects/${buildId}/report/${name}`),

    getPublication: (buildId: string) =>
        fetchAPI<Publication>(`/projects/${buildId}/publish`),

    publishBuild: (buildId: string, body: {
        title: string; description: string; acknowledge_prompt_public: boolean;
    }) =>
        fetchAPI<Publication>(`/projects/${buildId}/publish`, {
            method: 'POST', body: JSON.stringify(body),
        }),

    unpublishBuild: (buildId: string) =>
        fetchAPI<Publication>(`/projects/${buildId}/publish`, { method: 'DELETE' }),

    adminGalleryReports: () =>
        fetchAPI<{ reports: GalleryReport[] }>('/admin/gallery/reports'),

    adminUnpublish: (lineageId: string) =>
        fetchAPI<{ unpublished: boolean; reports_resolved: number }>(
            `/admin/gallery/${lineageId}/unpublish`, { method: 'POST' }),

    // ── Jobs ───────────────────────────────────────────────────────────────────

    getJobStatus: (id: string) =>
        fetchAPI<JobStatus>(`/jobs/${id}/status`),

    getQueue: () =>
        fetchAPI<QueueStats>('/jobs/queue'),

    cancelJob: (id: string) =>
        fetchAPI<{ message: string }>(`/jobs/${id}`, { method: 'DELETE' }),

    getActiveJobs: () =>
        fetchAPI<ActiveJobs>('/jobs/active'),

    // ── Stats ──────────────────────────────────────────────────────────────────

    getStats: () =>
        fetchAPI<PlatformStats>('/stats'),

    /** Platform-wide aggregates for the public landing page; no login. */
    getPublicStats: () =>
        fetchAPI<PublicStats>('/stats/public'),

    getDailyStats: (days = 30) =>
        fetchAPI<DailyStatsResponse>(`/stats/daily?days=${days}`),

    // ── Admin ──────────────────────────────────────────────────────────────────

    cleanup: (dry_run = true) =>
        fetchAPI<{ deleted: number; dry_run: boolean }>(
            '/projects/cleanup',
            { method: 'DELETE', body: JSON.stringify({ dry_run }) }
        ),

    resetKeys: () =>
        fetchAPI<{
            message:         string;
            keys_available:  number;
            keys: Array<{ suffix: string; status: string }>;
        }>('/admin/reset-keys', { method: 'POST' }),

    // ── Admin console (Phase 30) ───────────────────────────────────────────────
    // Every one of these 404s for a non-admin, so a failure here is not an error
    // to report — it is the same answer a wrong URL gives.

    /** The full health detail `/health` stopped publishing in Phase 28. */
    getAdminHealth: () =>
        fetchAPI<HealthStatus>('/admin/health'),

    adminBuilds: (limit = 50, offset = 0, status?: string) => {
        const q = new URLSearchParams({
            limit: limit.toString(), offset: offset.toString(),
        });
        if (status) q.append('status', status);
        return fetchAPI<AdminBuildList>(`/admin/builds?${q.toString()}`);
    },

    adminUsers: () =>
        fetchAPI<{ users: AdminUser[] }>('/admin/users'),

    adminSetUserDisabled: (id: string, disabled: boolean) =>
        fetchAPI<{ user: AdminUser }>(`/admin/users/${id}/disable`, {
            method: 'POST', body: JSON.stringify({ disabled }),
        }),

    adminIntegrity: () =>
        fetchAPI<IntegrityReport>('/admin/integrity'),

    // ── Health ─────────────────────────────────────────────────────────────────

    getHealth: () =>
        fetchAPI<HealthStatus>('/health'),

    // ── Accounts (Phase 28) ────────────────────────────────────────────────────
    // register / resend / forgot answer 202 whether or not the address has an
    // account — the server never says which, and neither may the UI.

    // `turnstile_token` (Phase 33) is omitted when Turnstile is not configured
    // for this deployment; the server then does not ask for one.
    register: (email: string, password: string, display_name?: string,
               turnstile_token?: string) =>
        fetchAPI<{ message: string }>('/auth/register', {
            method: 'POST',
            body: JSON.stringify({ email, password, display_name, turnstile_token }),
        }),

    verifyEmail: (email: string, code: string) =>
        signIn('/auth/verify-email', { email, code }),

    resendCode: (email: string) =>
        fetchAPI<{ message: string }>('/auth/resend-code', {
            method: 'POST', body: JSON.stringify({ email }),
        }),

    login: (email: string, password: string) =>
        signIn('/auth/login', { email, password }),

    logout: async () => {
        try {
            await fetchAPI<{ message: string }>('/auth/logout', {
                method: 'POST', headers: { 'X-Requested-With': 'fetch' },
            });
        } finally {
            setSession(null);
        }
    },

    forgotPassword: (email: string, turnstile_token?: string) =>
        fetchAPI<{ message: string }>('/auth/forgot-password', {
            method: 'POST', body: JSON.stringify({ email, turnstile_token }),
        }),

    resetPassword: (email: string, code: string, new_password: string) =>
        fetchAPI<{ message: string }>('/auth/reset-password', {
            method: 'POST', body: JSON.stringify({ email, code, new_password }),
        }),

    me: () => fetchAPI<AuthUser>('/auth/me'),

    // ── Your Groq key (Phase 29) ───────────────────────────────────────────────
    // Saving or removing a key changes `user.groq_key`, which the route guard
    // reads — so both re-fetch /auth/me and update the session in place.

    getGroqKey: () => fetchAPI<GroqKeyStatus>('/auth/me/groq-key'),

    saveGroqKey: async (key: string) => {
        const out = await fetchAPI<GroqKeyStatus>('/auth/me/groq-key', {
            method: 'PUT', body: JSON.stringify({ key }),
        });
        updateCurrentUser(await fetchAPI<AuthUser>('/auth/me'));
        return out;
    },

    deleteGroqKey: async () => {
        await fetchAPI<void>('/auth/me/groq-key', { method: 'DELETE' });
        updateCurrentUser(await fetchAPI<AuthUser>('/auth/me'));
    },

    /** Add a key at the END of the fallback order (the first key, if none yet). */
    addGroqKey: async (key: string) => {
        const out = await fetchAPI<GroqKeyStatus>('/auth/me/groq-key/keys', {
            method: 'POST', body: JSON.stringify({ key }),
        });
        updateCurrentUser(await fetchAPI<AuthUser>('/auth/me'));
        return out;
    },

    /** Forget one key. Removing the last working one brings the key gate back. */
    removeGroqKey: async (keyId: string) => {
        await fetchAPI<void>(`/auth/me/groq-key/keys/${encodeURIComponent(keyId)}`, { method: 'DELETE' });
        updateCurrentUser(await fetchAPI<AuthUser>('/auth/me'));
    },

    /** Move one key to the front: builds spend it first. */
    makeGroqKeyPrimary: (keyId: string) =>
        fetchAPI<GroqKeyStatus>(`/auth/me/groq-key/keys/${encodeURIComponent(keyId)}/primary`, {
            method: 'POST',
        }),

    deleteAccount: async (password: string) => {
        const out = await fetchAPI<{ message: string; projects_deleted: number }>('/auth/me', {
            method: 'DELETE', body: JSON.stringify({ password }),
        });
        setSession(null);
        return out;
    },
};
