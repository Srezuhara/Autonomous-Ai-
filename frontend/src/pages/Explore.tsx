import { Link, useSearchParams } from 'react-router-dom';
import { motion } from 'framer-motion';
import { Compass, GitFork, Layers, ChevronLeft, ChevronRight, ShieldCheck } from 'lucide-react';
import { useGallery } from '../hooks/useQueries';
import type { GalleryEntry, GallerySort } from '../api/client';
import { VerificationBadges } from '../components/shared/VerificationBadges';
import { PublicHeader } from '../components/layout/PublicHeader';
import { appItem, appStagger } from '../lib/motion';
import './Explore.css';

/**
 * Explore — the public gallery (Phase 32). Works signed out.
 *
 * Filters live in the URL, so a filtered view is a link someone can share and
 * the back button undoes a filter. Every number shown is the server's: `total`
 * is the count of everything matching the filters, never the length of a page.
 */

export const SHAPES: Array<{ value: string; label: string }> = [
  { value: '',                label: 'All' },
  { value: 'web_api',         label: 'Web APIs' },
  { value: 'cli',             label: 'CLI tools' },
  { value: 'static_frontend', label: 'Web pages' },
  { value: 'streamlit',       label: 'Streamlit apps' },
  { value: 'dash',            label: 'Dash apps' },
  { value: 'package',         label: 'Libraries' },
];

const SHAPE_WORDS: Record<string, string> = {
  web_api: 'Web API', cli: 'CLI', static_frontend: 'Web page',
  node_frontend: 'Frontend', streamlit: 'Streamlit app', dash: 'Dash app',
  package: 'Library', unknown: 'Project',
};

/** `web_api+static_frontend` → "Web API + Web page". */
export function shapeLabel(shape: string): string {
  return shape.split('+').map(s => SHAPE_WORDS[s] ?? s).join(' + ');
}

const PAGE_SIZE = 24;

function EntryCard({ entry }: { entry: GalleryEntry }) {
  return (
    <motion.li variants={appItem} className="explore-card-slot">
      {/* Each published project hangs as its own inspection tag. */}
      <Link to={`/explore/${entry.id}`} className="ptag explore-card">
        <span className="ptag__eyelet" aria-hidden />
        <p className="ptag__imprint">
          <span>{shapeLabel(entry.shape)}</span>
          <span>
            {entry.remix_count > 0 && (
              <span className="explore-card__stat" title="Times remixed">
                <GitFork size={12} aria-hidden /> {entry.remix_count} remix{entry.remix_count === 1 ? '' : 'es'}
              </span>
            )}
          </span>
        </p>
        <h2 className="explore-card__title">{entry.title || 'Untitled project'}</h2>
        <p className="explore-card__author">by {entry.author}</p>
        {entry.description && <p className="explore-card__desc">{entry.description}</p>}
        <div className="explore-card__badges">
          <VerificationBadges record={entry.record} badges={entry.badges} compact />
        </div>
      </Link>
    </motion.li>
  );
}

export default function Explore() {
  const [params, setParams] = useSearchParams();
  const shape    = params.get('shape') ?? '';
  const verified = params.get('verified') === '1';
  const sort     = (params.get('sort') === 'remixed' ? 'remixed' : 'newest') as GallerySort;
  const page     = Math.max(1, Number(params.get('page')) || 1);

  const { data, isLoading, isError } = useGallery({ shape, verified, sort, page });

  /** Change one filter; any filter change goes back to page 1. */
  const set = (key: string, value: string | null) => {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value); else next.delete(key);
    if (key !== 'page') next.delete('page');
    setParams(next);
  };

  const total = data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <div className="explore">
      <PublicHeader />
      <div className="page-wrapper explore__body">
        <header className="page-head">
          <div className="page-head__text">
            <p className="page-head__kicker"><Compass size={13} /> Gallery</p>
            <h1 className="page-head__title">Explore published projects</h1>
            <p className="page-head__sub">
              Apps people built here and chose to share. Each badge says what was
              checked and whether anything actually ran the code. Remix one to get
              your own copy.
            </p>
          </div>
        </header>

        <div className="explore__filters" role="group" aria-label="Filters">
          <div className="explore__chips" role="group" aria-label="Kind of project">
            {SHAPES.map(s => (
              <button
                key={s.value || 'all'}
                type="button"
                className="chip"
                aria-pressed={shape === s.value}
                onClick={() => set('shape', s.value || null)}
              >
                {s.label}
              </button>
            ))}
          </div>
          <div className="explore__chips">
            <button
              type="button"
              className="chip"
              aria-pressed={verified}
              onClick={() => set('verified', verified ? null : '1')}
              title="The build finished cleanly, or something ran the app and it worked. Other checks may still have failed; the badges say which."
            >
              <ShieldCheck size={12} /> Verified
            </button>
            <label className="explore__sort">
              <span className="ulabel">Sort</span>
              <select
                value={sort}
                onChange={e => set('sort', e.target.value === 'newest' ? null : e.target.value)}
              >
                <option value="newest">Newest</option>
                <option value="remixed">Most remixed</option>
              </select>
            </label>
          </div>
        </div>

        {isLoading && <div className="panel explore__loading" aria-busy />}

        {isError && (
          <div className="panel panel--pad-lg empty" role="alert">
            <h3 className="empty__title">The gallery could not be loaded</h3>
            <p className="empty__body">Try again in a moment.</p>
          </div>
        )}

        {data && data.entries.length === 0 && (
          <div className="panel panel--pad-lg empty">
            <Layers size={22} strokeWidth={1.5} className="empty__icon" />
            <h3 className="empty__title">Nothing here yet</h3>
            <p className="empty__body">
              {shape || verified
                ? 'No published project matches these filters.'
                : 'No one has published a project yet.'}
            </p>
          </div>
        )}

        {data && data.entries.length > 0 && (
          <>
            <p className="explore__count figure figure--sm" aria-live="polite">
              {total} project{total === 1 ? '' : 's'}
            </p>
            <motion.ul
              className="explore__grid"
              variants={appStagger(0.03)}
              initial="hidden"
              animate="visible"
              key={`${shape}|${verified}|${sort}|${page}`}
            >
              {data.entries.map(e => <EntryCard key={e.id} entry={e} />)}
            </motion.ul>
            {pages > 1 && (
              <nav className="explore__pager" aria-label="Pages">
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={page <= 1}
                  onClick={() => set('page', String(page - 1))}
                >
                  <ChevronLeft size={14} /> Previous
                </button>
                <span className="figure figure--sm">Page {page} of {pages}</span>
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={page >= pages}
                  onClick={() => set('page', String(page + 1))}
                >
                  Next <ChevronRight size={14} />
                </button>
              </nav>
            )}
          </>
        )}
      </div>
    </div>
  );
}
