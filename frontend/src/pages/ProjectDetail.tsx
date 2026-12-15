import { useParams, Link, useNavigate } from 'react-router-dom';
import { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { AnimatePresence, motion } from 'framer-motion';
import { RebuildModal } from '../components/shared/RebuildModal';
import { VersionPanel } from '../components/shared/VersionPanel';
import { PublishModal } from '../components/shared/PublishModal';
import { VerificationBadges } from '../components/shared/VerificationBadges';
import { BuildReports } from '../components/shared/BuildReports';
import { useAuth } from '../auth/useAuth';
import {
  ArrowLeft, Download, RefreshCw, Trash2, FileCode2,
  Star, Shield, FlaskConical, Zap, ChevronRight,
  AlertTriangle, Globe,
} from 'lucide-react';
import { useProjectDetail } from '../hooks/useQueries';
import { api, ApiError, isDownloadable, isTerminal } from '../api/client';
import type { RebuildMode } from '../api/client';
import { describeLimitError } from '../api/limits';
import { parseScorePct } from '../lib/scores';
import { formatTokens, formatCost, costOf } from '../lib/pricing';
import { StatusBadge } from '../components/shared/StatusBadge';
import { appItem, appStagger, disclose, EASE, DURATION } from '../lib/motion';
import './ProjectDetail.css';
import { parseServerTime } from '../lib/time';
import { stripBuildIds } from '../lib/hideIds';
import { summariseStep } from '../lib/stepSummary';

/**
 * ProjectDetail — the build report.
 *
 * Restructured from a vertical stack of eight equally-weighted cards into
 * three tiers:
 *
 *   1. Header    — what this is, and the three things you can do with it.
 *   2. Readout   — timings, scores and tokens, all in one instrument panel.
 *   3. Evidence  — step logs and the file tree, both collapsed by default.
 *
 * The old page gave a timestamp its own bordered card, the same visual weight
 * as the review score, which flattened the whole screen. Timings are now a
 * mono strip, scores share one panel, and the actions sit in a horizontal
 * toolbar instead of a stacked column pinned to the right of the title.
 */

// ── Score helpers ─────────────────────────────────────────────────────────────
// parseScorePct / scoreColor now live in lib/scores.ts — BuildCard needs the
// same interpretation, and two copies had already drifted apart.

function ScoreGauge({ label, value, icon, unsetNote }: {
  label: string;
  value: string | number | undefined;
  icon: React.ReactNode;
  /** Why there is no score, shown only when there is none. A bare dash reads
   *  as broken; refines never run the AI review, and the page should say so. */
  unsetNote?: string;
}) {
  const pct     = parseScorePct(value);
  // Carbon, never green or red: a score is the agents' own rating, not a
  // check result (DESIGN.md: The Inks Mean Results Rule). A green 9/9 beside
  // "does not run" read as a pass (critique F3).
  const color   = 'var(--text-primary)';
  const display = value != null && value !== '' ? String(value) : '—';
  const unset   = display === '—';

  return (
    <div className="score">
      <div className="score__head">
        <span className="score__icon">{icon}</span>
        <span className="ulabel">{label}</span>
      </div>
      <div
        className="score__value figure figure--lg"
        style={unset ? undefined : { color }}
      >
        {display}
      </div>
      <div
        className="meter"
        role="progressbar"
        aria-label={label}
        aria-valuenow={Math.round(pct)}
        aria-valuemin={0}
        aria-valuemax={100}
      >
        <div className="meter__fill" style={{ width: `${pct}%`, background: color }} />
      </div>
      {unset && unsetNote && <p className="score__note">{unsetNote}</p>}
    </div>
  );
}

/**
 * Says so when this page shows a version that is not the project's current
 * one (critique F8): an old or regressed version looked exactly like the live
 * one. Reads the same `['versions', id]` query as the version panel, so it
 * costs no extra request.
 */
function OldVersionNotice({ buildId }: { buildId: string }) {
  const { data } = useQuery({
    queryKey: ['versions', buildId],
    queryFn: () => api.getVersions(buildId),
    enabled: !!buildId,
  });
  if (!data || !data.current_build_id || data.current_build_id === buildId) return null;
  const here    = data.versions.find(v => v.build_id === buildId);
  const current = data.versions.find(v => v.build_id === data.current_build_id);
  if (!here || !current) return null;
  return (
    <section className="pd-oldversion" role="note" aria-label="Not the current version">
      <p className="pd-oldversion__text">
        You are looking at <strong>version {here.version}</strong>
        {here.regressed ? ', which made a check worse, so it was not made current' : ''}.
        {' '}Version {current.version} is the current one.
      </p>
      <Link to={`/projects/${current.build_id}`} className="btn btn-secondary">
        Open version {current.version} <ChevronRight size={14} />
      </Link>
    </section>
  );
}

// ── Phase 17: Token usage ─────────────────────────────────────────────────────
/**
 * Three display states:
 *   1. All props undefined   → pre-Phase-17 build (no token columns in DB)
 *   2. All props = 0         → build ran after schema migration but no LLM calls recorded
 *   3. total > 0             → normal tracked build — show full stats
 *
 * The hardcoded "llama-3.3-70b" chip that used to sit in this header was
 * removed rather than updated: the frontend receives no model field from the
 * API, so it was asserting a model name it could not know — and that
 * particular one has since been decommissioned. Better to show nothing than
 * to show a confidently wrong label.
 */
function TokenPanel({ promptTokens, completionTokens, totalTokens }: {
  promptTokens?:     number;
  completionTokens?: number;
  totalTokens?:      number;
}) {
  const total      = totalTokens      ?? 0;
  const prompt     = promptTokens     ?? 0;
  const completion = completionTokens ?? 0;

  const prePhase17 = (
    promptTokens     === undefined &&
    completionTokens === undefined &&
    totalTokens      === undefined
  );

  // Rates and formatting are shared with Statistics — see lib/pricing.ts.
  const fmt = (n: number) => formatTokens(n, '—');
  const costLabel = total === 0 ? '—' : formatCost(costOf(prompt, completion));

  const STATS = [
    { label: 'Prompt',     value: fmt(prompt),     accent: false },
    { label: 'Completion', value: fmt(completion), accent: false },
    { label: 'Total',      value: fmt(total),      accent: true  },
    { label: 'Est. cost',  value: costLabel,       accent: false },
  ];

  return (
    <section className="panel panel--pad pd-tokens">
      <header className="pd-tokens__head">
        <Zap size={13} className="pd-tokens__icon" />
        <span className="ulabel">Token usage</span>
        {prePhase17 && <span className="pd-tokens__flag">not tracked</span>}
      </header>

      {prePhase17 ? (
        <p className="pd-empty">
          Token data is recorded for builds run after Phase 17 was deployed.
          Rebuild this project to see usage.
        </p>
      ) : total === 0 ? (
        <p className="pd-empty">
          No tokens recorded — this build may have failed before any LLM calls
          were made, or token tracking was not active for this run.
        </p>
      ) : (
        <dl className="pd-tokens__grid">
          {STATS.map(({ label, value, accent }) => (
            <div key={label} className={`pd-tokens__stat${accent ? ' pd-tokens__stat--accent' : ''}`}>
              <dt className="ulabel">{label}</dt>
              <dd className="figure figure--md">{value}</dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  );
}

// ── Phase 17: Build step log entry ────────────────────────────────────────────
interface StepLog {
  step:   number;
  name:   string;
  status: string;
  at:     string;
  data?:  Record<string, unknown>;
}

/**
 * One step's row. An admin can open it on the raw record (the data the
 * pipeline stored, or the error and its traceback). Everyone else opens it on
 * one plain sentence (`summariseStep`): what the step did, with no internal
 * paths, build ids or tracebacks. The full detail stays in the handoff.
 */
function StepLogEntry({ log, raw }: { log: StepLog; raw: boolean }) {
  const [open, setOpen] = useState(false);
  const errorType = log.data?.error_type != null ? String(log.data.error_type) : 'Error';
  const errorText = log.data?.error != null ? String(log.data.error) : '';
  const traceback = log.data?.traceback != null ? String(log.data.traceback) : '';
  const hasError  = log.status === 'failed' && errorText.length > 0;
  const summary   = raw ? null : summariseStep(log.name, log.status, log.data);
  const hasData   = raw ? !!log.data && Object.keys(log.data).length > 0 : summary != null;
  const elapsed   = log.data?.elapsed_seconds as number | undefined;
  const timedOut  = log.data?.timed_out as boolean | undefined;

  const tone =
    log.status === 'done'    ? 'ok'      :
    log.status === 'failed'  ? 'error'   :
    log.status === 'running' ? 'running' :
    'idle';

  return (
    <div className={`logrow${hasError ? ' logrow--error' : ''}`}>
      <button
        type="button"
        className="logrow__head"
        onClick={() => hasData && setOpen(o => !o)}
        disabled={!hasData}
        aria-expanded={hasData ? open : undefined}
      >
        <span className="logrow__n figure">{String(log.step).padStart(2, '0')}</span>
        <span className={`sdot sdot--${tone}`} aria-hidden />
        <span className="logrow__name">{log.name.replace(/_/g, ' ')}</span>

        {timedOut && (
          <span className="logrow__flag">
            <AlertTriangle size={9} /> timeout
          </span>
        )}
        {elapsed != null && (
          <span className="logrow__elapsed figure">
            {elapsed}<span className="figure__unit">s</span>
          </span>
        )}
        <span className={`logrow__status logrow__status--${tone}`}>{log.status}</span>

        {hasData && (
          <motion.span
            className="logrow__chev"
            animate={{ rotate: open ? 90 : 0 }}
            transition={{ duration: DURATION.fast, ease: EASE.out }}
          >
            <ChevronRight size={13} />
          </motion.span>
        )}
      </button>

      {/* Nested inside the step-logs accordion. Framer measures the child's
          height each frame while the parent is also animating to auto, so the
          two stay in step and a row opened during the parent's own reveal does
          not clip. */}
      <AnimatePresence initial={false}>
      {open && hasData && (
        <motion.div
          key="body"
          className="logrow__reveal"
          variants={disclose}
          initial="hidden"
          animate="visible"
          exit="exit"
        >
        <div className="logrow__body">
          {!raw ? (
            <p className={hasError ? 'logrow__error' : 'logrow__summary'}>{summary}</p>
          ) : hasError ? (
            <div className="logrow__error">
              <strong>{errorType}:</strong> {errorText}
              {traceback && (
                <pre className="logrow__pre logrow__pre--error">{traceback.slice(-800)}</pre>
              )}
            </div>
          ) : (
            <pre className="logrow__pre">
              {JSON.stringify(
                Object.fromEntries(
                  Object.entries(log.data!).filter(([k]) => k !== 'traceback')
                ),
                null,
                2,
              )}
            </pre>
          )}
        </div>
        </motion.div>
      )}
      </AnimatePresence>
    </div>
  );
}

// ── Main page component ────────────────────────────────────────────────────────
export default function ProjectDetail() {
  const { id } = useParams<{ id: string }>();
  const { data: project, isLoading, isError, error, refetch, isFetching } = useProjectDetail(id);
  const navigate = useNavigate();

  // Rebuild modal state — lives here at page level, NOT inside sub-components
  const [isRebuilding,     setIsRebuilding]     = useState(false);
  const [rebuildModalOpen, setRebuildModalOpen] = useState(false);
  const [logsOpen,         setLogsOpen]         = useState(false);

  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [rebuildError, setRebuildError] = useState<string | null>(null);
  const [publishOpen, setPublishOpen] = useState(false);

  // Phase 32: publishing is the OWNER's decision (the server refuses anyone
  // else, admins included), so the control is shown only to them.
  // `isAdmin`: the operator sees build ids and raw step records; everyone else
  // sees the plain version (the handoff below stays complete for both).
  const { user, isAdmin } = useAuth();
  const queryClient = useQueryClient();
  const isOwner = !!user && !!project
    && (project as unknown as { owner_id?: string | null }).owner_id === user.id;
  const { data: publication } = useQuery({
    queryKey: ['publication', id],
    queryFn: () => api.getPublication(id!),
    enabled: !!id && isOwner && isDownloadable(project?.status),
  });

  // A failed build can be REPAIRED: its code is kept and only what its checks
  // found wrong is fixed. Asked only when the dialog opens, and only for the
  // owner (a repair is a new version of their own project). Zero tokens.
  const repairable = !!project
    && ['unusable', 'done_with_context', 'failed'].includes(project.status);
  const { data: repairBrief } = useQuery({
    queryKey: ['failure-brief', id],
    queryFn: () => api.getFailureBrief(id!),
    enabled: !!id && rebuildModalOpen && isOwner && repairable,
    staleTime: 60_000,
  });

  /**
   * The `await` here used to be unguarded: a failed delete threw an unhandled
   * rejection, nothing changed on screen, and the user was left looking at a
   * project they had just asked to remove with no idea whether it worked.
   */
  const handleDelete = async () => {
    if (!id || !confirm('Delete this project permanently?')) return;
    setDeleteError(null);
    try {
      await api.deleteProject(id);
      navigate('/dashboard');
    } catch (err) {
      setDeleteError(
        err instanceof Error ? err.message : 'Could not delete this project.'
      );
    }
  };

  /**
   * Called by RebuildModal when the user confirms.
   * mode 'repair': fix what the failed build got wrong (customPrompt is '').
   * mode 'fresh' + customPrompt === '': "Same prompt".
   * mode 'fresh' + customPrompt !== '': "Custom instructions".
   */
  const handleRebuild = async (customPrompt: string, mode: RebuildMode) => {
    if (!id || isRebuilding) return;
    setIsRebuilding(true);
    setRebuildModalOpen(false);
    setRebuildError(null);
    try {
      const res = await api.rebuildProject(id, customPrompt, mode);
      navigate(`/build/${res.new_build_id}`);
    } catch (err) {
      /* This used to go to `console.error` alone: the modal closed, the button
         came back, and nothing said why. A rebuild refused by a Phase 33 limit
         made that visible — the user is told what to do and when. */
      setRebuildError(
        describeLimitError(err)
        ?? (err instanceof Error ? err.message : 'Could not start the rebuild.'));
      setIsRebuilding(false);
    }
  };

  // ── Loading / error guards ────────────────────────────────────────────────
  if (isLoading) {
    return (
      <div className="project-detail page-wrapper">
        {/* Empty panels at the real heights. The old `.skeleton` shimmered on
            an infinite loop — motion standing in for something that is not
            moving, and the last looping animation left in the app. */}
        <motion.div variants={appStagger(0.06)} initial="hidden" animate="visible" className="pd-skeletons">
          <motion.div variants={appItem} className="panel pd-skeleton" style={{ height: 168 }} />
          <motion.div variants={appItem} className="panel pd-skeleton" style={{ height: 132 }} />
          <motion.div variants={appItem} className="panel pd-skeleton" style={{ height: 200 }} />
        </motion.div>
      </div>
    );
  }

  // Only a 404 means "no such build" (critique F2). Any other failure (the
  // server down, a 500, a dropped connection) said the same thing before,
  // and told the user their build was gone when it was not.
  const notFound = error instanceof ApiError && error.status === 404;
  if (isError && !notFound) {
    return (
      <div className="project-detail page-wrapper">
        <div className="panel panel--pad-lg empty" role="alert">
          <AlertTriangle size={22} strokeWidth={1.5} className="empty__icon" />
          <h3 className="empty__title">The build could not be loaded</h3>
          <p className="empty__body">
            The server did not answer{error instanceof ApiError ? ` (error ${error.status})` : ''}.
            The build itself is not affected. Try again in a moment.
          </p>
          <button type="button" className="btn btn-secondary" onClick={() => void refetch()} disabled={isFetching}>
            <RefreshCw size={15} /> {isFetching ? 'Trying…' : 'Try again'}
          </button>
        </div>
      </div>
    );
  }

  if (isError || !project) {
    return (
      <div className="project-detail page-wrapper">
        {/* Announced: this replaces a page the user navigated to expecting
            content, and the swap happens after the request resolves. */}
        <div className="panel panel--pad-lg empty" role="alert">
          <FileCode2 size={22} strokeWidth={1.5} className="empty__icon" />
          <h3 className="empty__title">Build not found</h3>
          <p className="empty__body">
            No build exists with this id. It may have been deleted, or the link
            may be from a different instance.
          </p>
          <Link to="/dashboard" className="btn btn-secondary">
            <ArrowLeft size={15} /> Back to dashboard
          </Link>
        </div>
      </div>
    );
  }

  // ── Parse build step logs from the API response ───────────────────────────
  const stepLogs: StepLog[] = (project as unknown as {
    build_steps?: Array<{
      step: number; name: string; status: string; timestamp: string; data?: string;
    }>;
  }).build_steps?.map(s => ({
    step:   s.step,
    name:   s.name,
    status: s.status,
    at:     s.timestamp,
    data:   s.data
      ? (() => { try { return JSON.parse(s.data!); } catch { return {}; } })()
      : undefined,
  })) ?? [];

  const fmtDate = (iso: string) =>
    parseServerTime(iso).toLocaleString([], {
      day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit',
    });

  const TIMINGS: Array<{ label: string; value: string }> = [
    { label: 'Created', value: fmtDate(project.created_at) },
    ...(project.completed_at
      ? [{ label: 'Completed', value: fmtDate(project.completed_at) }]
      : []),
    ...(project.duration_seconds != null
      ? [{ label: 'Duration', value: `${Math.round(project.duration_seconds)}s` }]
      : []),
  ];

  const downloadable = isDownloadable(project.status);
  // The reason can name a file inside the build folder (`todo_cli_e26ef741/…`).
  const shownReason = project.completion_reason && !isAdmin
    ? stripBuildIds(project.completion_reason)
    : project.completion_reason;

  // ── Render ────────────────────────────────────────────────────────────────
  return (
    /*
      The report is a stack of independent panels that all arrive together
      when the fetch resolves. Cascading them in reading order — header, then
      banner, then scores, then evidence — turns one wall of boxes into a
      sequence, and it costs 200ms end to end. It runs on mount only; the
      report is static once loaded, so nothing here ever replays.
    */
    <motion.div
      className="project-detail page-wrapper"
      variants={appStagger(0.04)}
      initial="hidden"
      animate="visible"
    >

      <motion.div variants={appItem}>
        <Link to="/dashboard" className="back-link pd-back">
          <ArrowLeft size={14} /> Dashboard
        </Link>
      </motion.div>

      {isTerminal(project.status) && (
        <motion.div variants={appItem}><OldVersionNotice buildId={id!} /></motion.div>
      )}

      {/* ── Header ──────────────────────────────────────────────────────── */}
      <motion.header className="panel panel--pad-lg pd-header" variants={appItem}>
        <div className="pd-header__top">
          <div className="pd-header__id">
            <h1 className="pd-name">{project.app_name || 'Unnamed app'}</h1>
            <div className="pd-meta">
              <StatusBadge status={project.status} />
              {project.app_type   && <span className="tag">{project.app_type}</span>}
              {project.complexity && <span className="tag">{project.complexity}</span>}
            </div>
          </div>

          {/* Horizontal toolbar. Delete is last and ghost-weighted — a
              destructive action should not be the same size as Download. */}
          <div className="toolbar pd-toolbar">
            {downloadable && (
              <button
                className="btn btn-primary"
                onClick={() => api.downloadZip(id!)}
                id="download-zip-btn"
              >
                <Download size={15} /> Download ZIP
              </button>
            )}
            {isOwner && downloadable && (
              <button
                className="btn btn-secondary"
                onClick={() => setPublishOpen(true)}
                id="publish-btn"
              >
                <Globe size={15} />
                {publication?.this_build_is_published ? 'Published' : 'Publish'}
              </button>
            )}
            <button
              className="btn btn-secondary"
              onClick={() => setRebuildModalOpen(true)}
              disabled={isRebuilding}
            >
              {isRebuilding
                ? <><div className="spinner" /> Rebuilding…</>
                : <><RefreshCw size={15} /> Rebuild</>
              }
            </button>
            <button
              className="btn btn-ghost pd-delete"
              onClick={handleDelete}
              aria-label="Delete project"
              title="Delete project"
            >
              <Trash2 size={15} />
            </button>
          </div>
        </div>

        {deleteError && (
          <div className="panel pd-delete-error" role="alert">
            <AlertTriangle size={15} className="pd-delete-error__icon" />
            <p>{deleteError}</p>
          </div>
        )}

        {rebuildError && (
          <div className="panel pd-delete-error" role="alert">
            <AlertTriangle size={15} className="pd-delete-error__icon" />
            <p>{rebuildError}</p>
          </div>
        )}

        {/* The prompt is the thing that produced everything below it, so it is
            set as a quotation rather than as body copy in a grey block. */}
        <blockquote className="pd-prompt">{project.prompt}</blockquote>

        <dl className="pd-timings">
          {TIMINGS.map(({ label, value }) => (
            <div key={label} className="pd-timings__item">
              <dt className="ulabel">{label}</dt>
              <dd className="figure figure--sm">{value}</dd>
            </div>
          ))}
        </dl>
      </motion.header>

      {/* Phase 21: explain a degraded / quota-paused completion */}
      {project.status === 'done_with_context' && (
        <motion.section className="panel panel--pad pd-banner" variants={appItem}>
          <AlertTriangle size={16} className="pd-banner__icon" />
          <div className="pd-banner__body">
            <p className="pd-banner__title">Delivered, with open issues.</p>
            <p className="pd-banner__text">
              {shownReason ||
                'The build produced usable code but did not complete every verification step.'}
              {project.progress_percent != null &&
                ` (${Math.round(project.progress_percent)}% of the pipeline completed.)`}
            </p>
            {/* A refine or repair writes BUILD_REPORT.md and no handoff
                (critique F5): name the document this build actually has. */}
            {project.parent_build_id ? (
              <p className="pd-banner__text">
                The build report below (<code>BUILD_REPORT.md</code>, also in the ZIP)
                says what this version changed and which checks are still open.
              </p>
            ) : (
              <p className="pd-banner__text">
                The handoff below (<code>SESSION_CONTEXT.md</code>, also in the ZIP) lists
                what was generated, what is missing, and how to finish the build.
              </p>
            )}
          </div>
        </motion.section>
      )}

      {/* Downloadable, and does not run. Without this the page offered a ZIP
          with no word that the app inside it fails. */}
      {project.status === 'unusable' && (
        <motion.section className="panel panel--pad pd-banner" variants={appItem}>
          <AlertTriangle size={16} className="pd-banner__icon" />
          <div className="pd-banner__body">
            <p className="pd-banner__title">The generated app does not run.</p>
            <p className="pd-banner__text">
              {shownReason ||
                'The build finished, but running the result failed.'}
            </p>
            <p className="pd-banner__text">
              The code is still yours: the {project.parent_build_id
                ? <>build report below (<code>BUILD_REPORT.md</code>, also in the ZIP)</>
                : <>handoff below (<code>SESSION_CONTEXT.md</code>, also in the ZIP)</>} says what failed.
            </p>
          </div>
        </motion.section>
      )}

      {/*
        ── Verification (Phase 32) ──────────────────────────────────────────
        The same badges a gallery visitor would see for this build, computed
        by the same server function. Before this the owner could not see
        their own record at all without reading the ZIP.
      */}
      {isTerminal(project.status) && (
        <motion.section className="panel panel--pad pd-verification" variants={appItem}>
          <span className="ulabel">Verification</span>
          <VerificationBadges record={project.record} badges={project.badges} />
        </motion.section>
      )}

      {/* Phase 35: the handoff documents, readable here instead of only in
          the ZIP. Open by default when the build did not fully succeed,
          because that is when the handoff is the thing to read. */}
      {isTerminal(project.status) && (
        <motion.section className="panel panel--pad" variants={appItem}>
          <BuildReports
            buildId={id!}
            defaultOpen={project.status === 'done_with_context' || project.status === 'unusable'}
            isRefine={!!project.parent_build_id}
          />
        </motion.section>
      )}

      {/* ── Readout ─────────────────────────────────────────────────────── */}
      {downloadable && (
        <motion.section className="panel panel--pad pd-scores" variants={appItem}>
          <ScoreGauge label="Review"  value={project.review_score} icon={<Star size={13} />}
                      unsetNote={project.parent_build_id
                        ? 'Not reviewed: changes to an existing build are checked against the previous version instead (see Build report).'
                        : undefined} />
          <ScoreGauge label="Debug"   value={project.debug_score}  icon={<Shield size={13} />} />
          <ScoreGauge label="Tests"   value={project.test_score}   icon={<FlaskConical size={13} />} />
          {project.status === 'unusable' && (
            <p className="pd-scores__note">
              These are the agents' own ratings of the code. Running the app failed,
              so none of them is a pass; the verification above is what was proved.
            </p>
          )}
        </motion.section>
      )}

      <motion.div variants={appItem}>
      <TokenPanel
        promptTokens={project.prompt_tokens}
        completionTokens={project.completion_tokens}
        totalTokens={project.total_tokens}
      />
      </motion.div>

      {/* ── Evidence ────────────────────────────────────────────────────── */}
      {stepLogs.length > 0 && (
        <motion.section className="panel pd-logs" variants={appItem}>
          <button
            type="button"
            className="pd-disclosure"
            onClick={() => setLogsOpen(o => !o)}
            aria-expanded={logsOpen}
          >
            <span className="ulabel">Step logs</span>
            <span className="pd-disclosure__count figure">{stepLogs.length}</span>
            {/* One chevron rotated, not two glyphs swapped. A chevron that
                turns is the disclosure's state made continuous — the user can
                see it is the same control pointing somewhere else, which two
                separate icons cross-fading never quite communicates. */}
            <motion.span
              className="pd-disclosure__chev"
              animate={{ rotate: logsOpen ? 90 : 0 }}
              transition={{ duration: DURATION.fast, ease: EASE.out }}
            >
              <ChevronRight size={15} />
            </motion.span>
          </button>

          {/* The one true accordion on this screen. `disclose` animates height
              to auto, so the panel below is pushed down rather than being
              jumped down — with 9 step logs that is several hundred pixels of
              movement, and without it the page appears to teleport. */}
          <AnimatePresence initial={false}>
            {logsOpen && (
              <motion.div
                key="logs"
                className="pd-logs__reveal"
                variants={disclose}
                initial="hidden"
                animate="visible"
                exit="exit"
              >
                <div className="pd-logs__body">
                  {stepLogs.map(log => <StepLogEntry key={log.step} log={log} raw={isAdmin} />)}
                </div>
              </motion.div>
            )}
          </AnimatePresence>
        </motion.section>
      )}

      {/*
        ── Versions (Phase 31) ───────────────────────────────────────────────
        Above the file tree and below the evidence: a refine is something you
        ask for after reading the report, and the report is what tells you
        whether it is worth asking. Rendered for every finished build — a
        project with one version still has history to start.
      */}
      {isTerminal(project.status) && (
        <motion.div variants={appItem}>
          <VersionPanel buildId={id!} />
        </motion.div>
      )}

      {project.files && project.files.length > 0 && (
        <motion.section className="panel pd-files" variants={appItem}>
          <header className="pd-files__head">
            <FileCode2 size={13} className="pd-files__icon" />
            <span className="ulabel">Generated files</span>
            <span className="pd-disclosure__count figure">{project.files.length}</span>
          </header>
          {/* It scrolls past 420px, so it takes focus: a keyboard user
              could not otherwise reach the files below the fold (axe
              scrollable-region-focusable). */}
          <div className="pd-tree" tabIndex={0} role="region" aria-label="Generated files">
            {project.files.map((f, i) => {
              const stored = typeof f === 'string'
                ? f
                : (f as { file_path?: string }).file_path ?? String(f);
              const path = isAdmin ? stored : stripBuildIds(stored);
              const slash = path.lastIndexOf('/');
              const dir   = slash >= 0 ? path.slice(0, slash + 1) : '';
              const name  = slash >= 0 ? path.slice(slash + 1) : path;

              return (
                // Directory prefix is dimmed and the filename is not, so a
                // 60-file tree can be scanned by name instead of by full path.
                <code key={i} className="pd-tree__row">
                  {dir && <span className="pd-tree__dir">{dir}</span>}
                  <span className="pd-tree__file">{name}</span>
                </code>
              );
            })}
          </div>
        </motion.section>
      )}

      {/*
        ── RebuildModal ──────────────────────────────────────────────────────
        Rendered at the PAGE ROOT — never inside a sub-component like ScoreGauge.
        This is what caused the black screen: the modal was inside ScoreGauge
        but referenced state (rebuildModalOpen, handleRebuild, project, isRebuilding)
        that only exists in ProjectDetail's scope.
      */}
      <PublishModal
        isOpen={publishOpen}
        onClose={() => setPublishOpen(false)}
        buildId={id!}
        publication={publication}
        defaultTitle={project.app_name || 'Untitled project'}
        onChanged={p => queryClient.setQueryData(['publication', id], p)}
      />

      <RebuildModal
        isOpen={rebuildModalOpen}
        onClose={() => setRebuildModalOpen(false)}
        onRebuild={handleRebuild}
        originalPrompt={project.prompt}
        appName={project.app_name || (isAdmin ? project.build_id.substring(0, 8) : 'Untitled app')}
        isRebuilding={isRebuilding}
        repairBrief={repairBrief}
      />
    </motion.div>
  );
}
