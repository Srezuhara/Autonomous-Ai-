import { useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { motion } from 'framer-motion';
import { ArrowLeft, GitFork, History, Flag } from 'lucide-react';
import { useGalleryEntry } from '../hooks/useQueries';
import { useAuth } from '../auth/useAuth';
import { api, ApiError } from '../api/client';
import { describeLimitError } from '../api/limits';
import { VerificationBadges } from '../components/shared/VerificationBadges';
import { PublicHeader } from '../components/layout/PublicHeader';
import { appItem, appStagger } from '../lib/motion';
import { shapeLabel } from './Explore';
import './Explore.css';
import { parseServerTime } from '../lib/time';

/**
 * One published project (Phase 32). Works signed out.
 *
 * **Remix** is the one action, and where it goes depends on who is asking:
 *
 *   signed out          → /login?next=/explore/:id
 *   signed in, no key   → /setup-key?next=/explore/:id
 *   otherwise           → the copy is made, and the new project opens with its
 *                         refine box focused (`#refine-request`), because
 *                         changing it is the reason to remix.
 *
 * A remix never inherits badges: the copy's verification is re-run on the
 * copy, and the page it lands on shows ITS record.
 */

function fmtDate(iso: string | null): string {
  if (!iso) return '';
  return parseServerTime(iso).toLocaleDateString([], { day: 'numeric', month: 'short', year: 'numeric' });
}

export default function ExploreDetail() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const { status, user } = useAuth();
  const { data: entry, isLoading, isError } = useGalleryEntry(id);

  const [remixing, setRemixing] = useState(false);
  const [remixError, setRemixError] = useState<string | null>(null);
  const [reportOpen, setReportOpen] = useState(false);
  const [reason, setReason] = useState('');
  const [reportState, setReportState] = useState<'idle' | 'sending' | 'sent' | 'error'>('idle');

  const here = `/explore/${id}`;
  const needsKey = !!user?.groq_key?.required && !user.groq_key.ready;

  const onRemix = async () => {
    if (status !== 'authenticated' || !user) {
      navigate(`/login?next=${encodeURIComponent(here)}`);
      return;
    }
    if (needsKey) {
      navigate(`/setup-key?next=${encodeURIComponent(here)}`);
      return;
    }
    setRemixing(true);
    setRemixError(null);
    try {
      const res = await api.remixEntry(id!);
      navigate(`/projects/${res.build_id}#refine-request`);
    } catch (e) {
      // The key was revoked since the page loaded: the server said so, and the
      // key page is where that gets fixed.
      if (e instanceof ApiError && e.status === 403 && e.code.startsWith('groq_key')) {
        navigate(`/setup-key?next=${encodeURIComponent(here)}`);
        return;
      }
      setRemixError(
        describeLimitError(e)
        ?? 'The remix could not be started. Try again in a moment.');
      setRemixing(false);
    }
  };

  const onReport = async () => {
    if (reason.trim().length < 3) return;
    setReportState('sending');
    try {
      await api.reportEntry(id!, reason.trim());
      setReportState('sent');
    } catch {
      setReportState('error');
    }
  };

  if (isLoading) {
    return (
      <div className="explore">
        <PublicHeader />
        <div className="page-wrapper"><div className="panel explore__loading" aria-busy /></div>
      </div>
    );
  }

  if (isError || !entry) {
    return (
      <div className="explore">
        <PublicHeader />
        <div className="page-wrapper">
          <div className="panel panel--pad-lg empty" role="alert">
            <h3 className="empty__title">Not found</h3>
            <p className="empty__body">
              This project is not published, or never existed.
            </p>
            <Link to="/explore" className="btn btn-secondary">
              <ArrowLeft size={15} /> Back to the gallery
            </Link>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="explore">
      <PublicHeader />
      <motion.div
        className="page-wrapper xd"
        variants={appStagger(0.04)}
        initial="hidden"
        animate="visible"
      >
        <motion.div variants={appItem}>
          <Link to="/explore" className="back-link">
            <ArrowLeft size={14} /> Gallery
          </Link>
        </motion.div>

        <div className="xd__grid">
          <motion.header className="xd__header" variants={appItem}>
            <h1 className="xd__title">{entry.title || 'Untitled project'}</h1>
            <p className="xd__byline">
              <span>by {entry.author}</span>
              <span className="tag">{shapeLabel(entry.shape)}</span>
              {entry.published_at && <span>Published {fmtDate(entry.published_at)}</span>}
            </p>
            {entry.description && <p className="xd__desc">{entry.description}</p>}
            <div className="xd__prompt-block">
              <span className="ulabel">Prompt</span>
              <blockquote className="xd__prompt">{entry.prompt}</blockquote>
            </div>
            <div className="toolbar">
              <button
                type="button"
                className="btn btn-primary xd__remix"
                onClick={onRemix}
                disabled={remixing}
                id="remix-btn"
              >
                {remixing
                  ? <><div className="spinner" /> Copying…</>
                  : <><GitFork size={15} /> Remix</>}
              </button>
            </div>
            {remixError && <p className="xd__error" role="alert">{remixError}</p>}
            {status === 'anonymous' && (
              <p className="xd__note">Sign in to remix: you get your own copy to change.</p>
            )}
          </motion.header>

          {/* The project's own inspection tag: its record, as check lines. */}
          <motion.section className="ptag xd__tag" variants={appItem} aria-labelledby="xd-record">
            <span className="ptag__eyelet" aria-hidden />
            <p className="ptag__imprint" aria-hidden><span>Srezix</span><span>Inspection tag</span></p>
            <h2 className="xd__tag-title" id="xd-record">Verification</h2>
            <VerificationBadges record={entry.record} badges={entry.badges} />
            <ul className="xd__ledger">
              <li><History size={13} aria-hidden /> {entry.version_count} version{entry.version_count === 1 ? '' : 's'}</li>
              <li><GitFork size={13} aria-hidden /> Remixed {entry.remix_count} time{entry.remix_count === 1 ? '' : 's'}</li>
            </ul>
            <p className="xd__legend">
              “Passed” means something ran the app and it worked. A static check only
              read the source. “Not checked” is not a pass. A remix re-runs all of
              these on its own copy.
            </p>
          </motion.section>
        </div>

        <motion.section className="xd__section xd__report" variants={appItem}>
          {status !== 'authenticated' ? (
            <p className="xd__note">
              <Link to={`/login?next=${encodeURIComponent(here)}`}>Sign in</Link> to report this project.
            </p>
          ) : reportState === 'sent' ? (
            <p className="xd__note" role="status">Thanks. An admin will review this project.</p>
          ) : !reportOpen ? (
            <button type="button" className="btn btn-ghost" onClick={() => setReportOpen(true)}>
              <Flag size={14} /> Report this project
            </button>
          ) : (
            <>
              <label htmlFor="report-reason" className="ulabel">Why should this not be public?</label>
              <textarea
                id="report-reason"
                value={reason}
                maxLength={500}
                onChange={e => setReason(e.target.value)}
              />
              {reportState === 'error' && (
                <p className="xd__error" role="alert">The report could not be sent.</p>
              )}
              <div className="xd__report-actions">
                <button
                  type="button"
                  className="btn btn-secondary"
                  onClick={onReport}
                  disabled={reason.trim().length < 3 || reportState === 'sending'}
                >
                  Send report
                </button>
                <button type="button" className="btn btn-ghost" onClick={() => setReportOpen(false)}>
                  Cancel
                </button>
              </div>
            </>
          )}
        </motion.section>
      </motion.div>
    </div>
  );
}
