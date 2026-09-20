import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { GitBranch, Send, AlertTriangle, Check, Clock } from 'lucide-react';
import { api } from '../../api/client';
import { describeLimitError } from '../../api/limits';
import type { ProjectVersion } from '../../api/client';
import './VersionPanel.css';

/**
 * A project's version history, and the box that asks for the next version.
 *
 * Two things this panel is careful about, both of which are the same mistake
 * in different clothes:
 *
 *  - **"Current" is not "newest".** The regression gate decides which version
 *    a visitor is shown, and a refine that broke something is newer and is not
 *    current. So the badge comes from `is_current`, which the server sends,
 *    and is never derived here from the highest version number.
 *  - **A version that regressed is shown, not hidden.** It is kept precisely
 *    so the user can read what the change did. Hiding it would leave a
 *    timeline that mysteriously did not advance.
 *
 * It also renders nothing rather than something empty when there is only one
 * version and no history to show — see the early return.
 */
export function VersionPanel({ buildId }: { buildId: string }) {
  const [request, setRequest] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { hash } = useLocation();
  const inputRef = useRef<HTMLTextAreaElement>(null);

  // Phase 32: a remix lands on `/projects/{id}#refine-request`, because
  // changing the copy is the reason to make one. The panel only mounts once
  // the build has finished, so this is the moment the box can take focus.
  useEffect(() => {
    if (hash !== '#refine-request') return;
    inputRef.current?.focus();
    inputRef.current?.scrollIntoView?.({ block: 'center' });
  }, [hash]);

  const { data, isLoading, isError } = useQuery({
    queryKey: ['versions', buildId],
    queryFn: () => api.getVersions(buildId),
    enabled: !!buildId,
  });

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    const text = request.trim();
    if (!text || sending) return;
    setSending(true);
    setError(null);
    try {
      const res = await api.refineProject(buildId, text);
      await queryClient.invalidateQueries({ queryKey: ['versions', buildId] });
      navigate(`/build/${res.build_id}`);
    } catch (err) {
      /* The `await` here is guarded deliberately. An unguarded failure throws
         an unhandled rejection, nothing changes on screen, and the user is
         left looking at a box they just submitted with no idea whether it
         worked — the same defect `handleDelete` in ProjectDetail records. */
      setError(describeLimitError(err)
               ?? (err instanceof Error ? err.message
                                        : 'Could not start the refine.'));
      setSending(false);
    }
  };

  if (isError) {
    return (
      <section className="panel panel--pad-lg version-panel">
        <h2 className="version-panel__title">
          <GitBranch size={16} /> Versions
        </h2>
        <p className="version-panel__error">
          The version history could not be loaded.
        </p>
      </section>
    );
  }

  const versions: ProjectVersion[] = data?.versions ?? [];

  return (
    <section className="panel panel--pad-lg version-panel">
      <h2 className="version-panel__title">
        <GitBranch size={16} /> Versions
        {data && (
          <span className="version-panel__count">
            {data.version_count}
          </span>
        )}
      </h2>

      <form className="version-panel__form" onSubmit={submit}>
        <label htmlFor="refine-request" className="version-panel__label">
          What should be different about this project?
        </label>
        <textarea
          id="refine-request"
          ref={inputRef}
          className="version-panel__input"
          value={request}
          onChange={(e) => setRequest(e.target.value)}
          placeholder="Let a bookmark be filtered by several tags at once"
          rows={3}
          maxLength={2000}
          disabled={sending}
        />
        <div className="version-panel__actions">
          <span className="version-panel__hint">
            The current version is copied, never edited. If the change breaks
            something that worked, the previous version stays current.
          </span>
          <button
            type="submit"
            className="btn btn-primary"
            disabled={sending || !request.trim()}
          >
            {sending
              ? <><div className="spinner" /> Starting…</>
              : <><Send size={15} /> Refine</>}
          </button>
        </div>
        {error && <p className="version-panel__error" role="alert">{error}</p>}
      </form>

      {isLoading && <p className="version-panel__muted">Loading history…</p>}

      {!isLoading && versions.length > 0 && (
        <ol className="version-timeline">
          {[...versions].reverse().map((v) => (
            <li
              key={v.build_id}
              className={
                'version-timeline__item'
                + (v.is_current ? ' is-current' : '')
                + (v.regressed ? ' is-regressed' : '')
              }
            >
              <div className="version-timeline__marker" aria-hidden="true" />
              <div className="version-timeline__body">
                <div className="version-timeline__head">
                  <span className="version-timeline__number">
                    Version {v.version}
                  </span>
                  {v.is_current && (
                    <span className="badge badge--current">
                      <Check size={12} /> Current
                    </span>
                  )}
                  {v.regressed && (
                    <span className="badge badge--regressed">
                      <AlertTriangle size={12} /> Regressed
                    </span>
                  )}
                  {!v.is_current && !v.regressed && v.status !== 'done'
                    && v.status !== 'done_with_context' && (
                    <span className="badge badge--pending">
                      <Clock size={12} /> {v.status}
                    </span>
                  )}
                </div>
                {v.change_request && (
                  <p className="version-timeline__request">
                    “{v.change_request}”
                  </p>
                )}
                {!v.change_request && (
                  <p className="version-timeline__request version-timeline__request--origin">
                    The original build
                  </p>
                )}
                {v.regressed && (
                  <p className="version-timeline__note">
                    A check that passed on the previous version does not pass
                    here. This version was kept so the change can be read; the
                    previous one is still current.
                  </p>
                )}
                {/* `/projects/`, plural: the route is `/projects/:id`. This was
                    `/project/` and landed every click on the 404 page. */}
                <Link className="version-timeline__link" to={`/projects/${v.build_id}`}>
                  Open this version
                </Link>
              </div>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
