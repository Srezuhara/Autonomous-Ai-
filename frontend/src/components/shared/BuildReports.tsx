import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api, ApiError, type ReportName } from '../../api/client';
import { renderMarkdown } from '../../lib/markdown';
import './BuildReports.css';

/**
 * A build's handoff documents, on the page that shows the build (Phase 35).
 *
 * Before this, `SESSION_CONTEXT.md`, the one document that explains a
 * `done_with_context` or `unusable` build, was only inside the ZIP. Closed by
 * default and fetched on first open, so a page view costs nothing extra. A 404
 * means the build wrote no such document, which is stated rather than shown as
 * an error.
 */
const TABS: Array<[ReportName, string]> = [
  ['SESSION_CONTEXT', 'Handoff'],
  ['BUILD_REPORT', 'Build report'],
];

export function BuildReports({ buildId, defaultOpen = false, isRefine = false }: {
  buildId: string;
  defaultOpen?: boolean;
  /** A refine or repair writes BUILD_REPORT.md and no handoff, so it opens on
   *  the report it has, and its empty Handoff tab points there. */
  isRefine?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const [tab, setTab] = useState<ReportName>(isRefine ? 'BUILD_REPORT' : 'SESSION_CONTEXT');

  const { data, error, isLoading } = useQuery({
    queryKey: ['report', buildId, tab],
    queryFn: () => api.getReport(buildId, tab),
    enabled: open,
    retry: (count, err) => !(err instanceof ApiError && err.status === 404) && count < 2,
    staleTime: 5 * 60_000,
  });

  const missing = error instanceof ApiError && error.status === 404;

  return (
    <details className="build-reports" open={open}
             onToggle={e => setOpen((e.currentTarget as HTMLDetailsElement).open)}>
      {/* A real h2: on the project page the report's own headings come
          next, and without this they followed the h1 directly (A9). */}
      <summary><h2 className="build-reports__title">Reports</h2></summary>
      <div className="build-reports__tabs" role="tablist">
        {TABS.map(([name, label]) => (
          <button key={name} type="button" role="tab" aria-selected={tab === name}
                  className="chip"
                  onClick={() => setTab(name)}>
            {label}
          </button>
        ))}
      </div>
      {/* Focusable because it scrolls: a keyboard user must be able to reach
          and scroll it (axe: scrollable-region-focusable). */}
      <div className="build-reports__body" role="tabpanel" tabIndex={0}
           aria-label={TABS.find(([n]) => n === tab)?.[1]}>
        {isLoading && <p className="build-reports__note">Loading…</p>}
        {missing && (isRefine && tab === 'SESSION_CONTEXT' ? (
          <p className="build-reports__note">
            Changes to an existing build do not write a handoff. What changed,
            what was compared with the previous version and what is still open
            are in the{' '}
            <button type="button" className="build-reports__link"
                    onClick={() => setTab('BUILD_REPORT')}>
              Build report
            </button>.
          </p>
        ) : (
          <p className="build-reports__note">This build did not write this document.</p>
        ))}
        {error && !missing && (
          <p className="build-reports__note" role="alert">Could not load the report: {error.message}</p>
        )}
        {data && (
          <>
            {renderMarkdown(data.content)}
            {data.truncated && (
              <p className="build-reports__note">
                The report is longer than this page shows. The full file is in the ZIP.
              </p>
            )}
          </>
        )}
      </div>
    </details>
  );
}
