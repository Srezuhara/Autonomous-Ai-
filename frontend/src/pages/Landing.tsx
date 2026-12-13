/**
 * pages/Landing.tsx: Srezix, the inspection tag.
 *
 * Every build leaves with an inspection tag, and this page is that tag: what
 * was built, which checks ran, what passed and what is still open. The world
 * and its rules live in the surface brief (`.impeccable/surfaces/`); this file
 * only builds it.
 *
 * What is real here, and where it comes from:
 *   - The hanging tag's check lines are the newest public gallery build's own
 *     verification record (`/gallery/`), failures included.
 *   - The rack of tags is `/stats/public`: one tag per build on record, in the
 *     colours of its real outcome.
 *   - The check list mirrors `EXECUTING_CHECKS` in tools/verification.py.
 * Nothing on the page is a hand-written result. When the API has nothing to
 * say, the parts that depend on it say less rather than invent.
 *
 * Behaviour kept from the previous page: the prompt never submits a build from
 * here. It carries the text to /build through router state, where NewBuild
 * seeds its composer with it. A signed-in visitor sees their own last five
 * builds (`#builds`); a signed-out visitor sees none.
 */
import { useId, useRef, useState, type FormEvent } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { motion, AnimatePresence, useReducedMotion } from 'framer-motion';
import { ArrowRight, ArrowUpRight, Plus } from 'lucide-react';
import { usePublicStats, useBuilds, useGallery } from '@/hooks/useQueries';
import { useAuth } from '@/auth/useAuth';
import { useHangingTag, HOLD_MS, type TagPhase } from '@/hooks/useHangingTag';
import { CHECK_NAMES, EXECUTING, checkName } from '@/lib/checkNames';
import type { GalleryEntry, VerificationBadge, Project } from '@/api/client';
import '@/styles/landing.css';

/* ─────────────────────────────────────────────
   Content
───────────────────────────────────────────── */

const STAGES = [
  {
    word: 'Think',
    says: 'Your sentence is read, turned into a plan, and laid out as files before any code is written.',
    agents: ['Intent Analyzer', 'Planner', 'Architect'],
  },
  {
    word: 'Build',
    says: 'Every file is written: the backend, the frontend, and the pieces that join them.',
    agents: ['Backend Developer', 'Frontend Generator'],
  },
  {
    word: 'Transcend',
    says: 'Where the result is proved. The app is run and checked, repaired where it breaks, and handed over with a list of what is still open.',
    agents: ['Debugger', 'Reviewer', 'Tester', 'Documenter'],
  },
];

/** What every finished build hands back, named as the files are named. */
const DELIVERABLES = [
  ['README.md', 'how to run it'],
  ['tests/', 'the suite that was run'],
  ['requirements.txt', 'or package.json: what it needs'],
  ['Build report', 'every check and its result'],
  ['Handoff', 'what is still open, in words'],
];

/**
 * Kept from the previous page, which wrote them against real behaviour. The
 * first answer no longer names "single-digit minutes": the record further up
 * shows the real average, and a fixed claim beside a live figure is a
 * contradiction waiting to be noticed (critique F11).
 */
const FAQS = [
  { q: 'How long does a build take?',              a: 'It depends on the app and on how much repair it needs. The average on this page is not a marketing figure: it is the mean duration of every build this instance has run, recalculated from the database.' },
  { q: 'What happens when a build fails?',         a: 'Every step is logged with its own error detail, and the build page shows exactly which agent stopped and why. Nothing is hidden behind a generic failure screen. Adjust the prompt and rebuild, or download what was produced up to that point.' },
  { q: 'What if it half-works?',                   a: 'That is a first-class outcome, not an edge case. A build that could not be fully verified finishes as "done with context": you get the code plus a handoff document naming what is unfinished and what to check. It is deliberately not reported as a clean success.' },
  { q: 'What do I actually get at the end?',       a: 'A downloadable repository: source, a generated test suite, a requirements file and a README with real setup steps, plus the build report and the handoff. It is ordinary code on your disk, with no runtime dependency on this platform.' },
  { q: 'How does the review score work?',          a: 'The Reviewer agent scores code quality, architecture and adherence to the plan from 1 to 10, and the Debugger and Tester independently check that the code imports and runs. Scores are recorded per build, so the average you see is measured across real builds rather than asserted.' },
  { q: 'What types of applications can it build?', a: 'Checked by running them: web apps and REST APIs (FastAPI, with an optional plain HTML/JS frontend), command-line tools, Python libraries, Streamlit and Plotly Dash dashboards, and React apps (Vite, JSX). Built, but never marked verified, because nothing here can run them: games (pygame), desktop GUIs, chat bots and mobile apps. Before you spend anything, the build page tells you which of these your idea is.' },
  { q: 'Whose API key pays for a build?',          a: 'Yours. You save your own Groq key under Account, it is stored encrypted, and your builds spend it and nothing else. When the per-minute limit at Groq is reached the build waits and retries rather than failing, and deterministic repairs are tried before any paid retry.' },
];

/** The rack's order and words. Statuses the API adds later fall into "other". */
const OUTCOMES: Array<{ key: string; label: string }> = [
  { key: 'done',              label: 'Runs, every check passed' },
  { key: 'done_with_context', label: 'Runs, with open issues named' },
  { key: 'unusable',          label: 'Does not run' },
  { key: 'failed',            label: 'Failed' },
  { key: 'cancelled',         label: 'Cancelled' },
];

const STATUS_WORDS: Record<string, string> = {
  done: 'Runs',
  done_with_context: 'Runs, open issues',
  unusable: 'Does not run',
  failed: 'Failed',
  cancelled: 'Cancelled',
  running: 'Running',
  queued: 'Queued',
  pending: 'Queued',
};

/* ─────────────────────────────────────────────
   Small helpers
───────────────────────────────────────────── */

/** 659.7 → "11 min", 45 → "45 s", null → "—". */
function formatMinutes(seconds: number | null | undefined): string {
  if (seconds == null || isNaN(seconds)) return '—';
  if (seconds < 60) return `${Math.round(seconds)} s`;
  return `${Math.round(seconds / 60)} min`;
}

function resultWord(b: VerificationBadge): { word: string; tone: 'pass' | 'fail' | 'none' } {
  if (b.status === 'verified') return { word: 'Passed', tone: 'pass' };
  if (b.status === 'failed') return { word: 'Failed', tone: 'fail' };
  return { word: 'Not run', tone: 'none' };
}

/**
 * Four lines for the hanging tag, chosen the way an inspector would read them:
 * checks that ran the app first, then what the code-reading checks found.
 * Every failure is printed; passes give up their room to failures, never the
 * other way round.
 */
function tagLines(entry: GalleryEntry | undefined): VerificationBadge[] {
  if (!entry || entry.record !== 'ok') return [];
  const applicable = entry.badges.filter((b) => b.status !== 'not_applicable');
  const failed = applicable.filter((b) => b.status === 'failed');
  const ran = applicable.filter((b) => b.executes && b.status !== 'failed');
  const read = applicable.filter((b) => !b.executes && b.status !== 'failed');
  const room = Math.max(0, 4 - failed.length);
  const passes = [...ran.slice(0, 2), ...read.slice(0, 1), ...ran.slice(2), ...read.slice(1)];
  return [...passes.slice(0, room), ...failed];
}

/* ─────────────────────────────────────────────
   The prompt, written on a tag's blank line
───────────────────────────────────────────── */

/**
 * The working form the visitor came for. It submits nothing: Build it carries
 * the text to /build, where the real composer (budget, validation, preflight)
 * takes over. A marketing page that spends a first build on an Enter keypress
 * is a trapdoor, not a preview.
 */
function AppLine({ label = 'App', button = 'Build it' }: { label?: string; button?: string }) {
  const [text, setText] = useState('');
  const navigate = useNavigate();
  const id = useId();

  const go = (e: FormEvent) => {
    e.preventDefault();
    const prompt = text.trim();
    navigate('/build', { state: prompt ? { prompt } : undefined });
  };

  return (
    <form className="appline" onSubmit={go}>
      <label className="appline__label" htmlFor={id}>{label}</label>
      <input
        id={id}
        className="appline__input"
        value={text}
        onChange={(e) => setText(e.target.value)}
        maxLength={2000}
        autoComplete="off"
        placeholder="a bookmark manager"
      />
      <button type="submit" className="tg-btn tg-btn--ink">
        {button} <ArrowRight size={16} strokeWidth={2} aria-hidden />
      </button>
    </form>
  );
}

/* ─────────────────────────────────────────────
   Navigation
───────────────────────────────────────────── */

function TagNav() {
  const { status } = useAuth();
  const signedIn = status === 'authenticated';
  return (
    <header className="tg-nav">
      <Link to="/" className="tg-wordmark" aria-label="Srezix home">Srezix</Link>
      <nav className="tg-nav__links" aria-label="Main">
        <Link to="/explore" className="tg-nav__link tg-nav__link--wide">Explore</Link>
        <a href="#checks" className="tg-nav__link tg-nav__link--wide">How it's checked</a>
        {signedIn
          ? <Link to="/dashboard" className="tg-nav__link">Dashboard</Link>
          : <Link to="/login" className="tg-nav__link">Sign in</Link>}
        <Link to="/build" className="tg-btn tg-btn--ink tg-nav__cta">Start building</Link>
      </nav>
    </header>
  );
}

/** The hold-and-pull phases, as the classes landing.css styles. */
const PHASE_CLASS: Record<TagPhase, string> = {
  idle: '',
  charging: 'is-charging',
  held: 'is-held',
  free: 'is-free',
};

/* ─────────────────────────────────────────────
   1. The hanging tag
───────────────────────────────────────────── */

function HeroTag() {
  const reduce = useReducedMotion();
  const { data: gallery } = useGallery({ sort: 'newest' });
  const entry = gallery?.entries.find((e) => e.record === 'ok');
  const lines = tagLines(entry);
  const stamped = lines.length > 0;

  /* Hold the tag to pull it on its string (hooks/useHangingTag). Off under
     reduced motion, like every other motion on the tag. */
  const dragRef = useRef<HTMLDivElement>(null);
  const stringRef = useRef<HTMLSpanElement>(null);
  const { phase, rope } = useHangingTag({ dragRef, stringRef, enabled: !reduce });
  const lifted = phase === 'held' || phase === 'free';

  /* The signature moment, once: the tag swings in on its string and settles,
     its check lines type in, and the stamp lands. With reduced motion every
     part starts in its final state. */
  /* Lines type only once the swing has settled (it settles at about 1.8s,
     measured), so no text appears on a moving tag. When the stamp hits, the
     whole hang takes one small knock about the eyelet. */
  const lineDelay = (i: number) => 1.5 + i * 0.2;
  const stampDelay = lineDelay(lines.length) + 0.15;
  const stampHit = stampDelay + 0.16;

  return (
    <section className="tg-hero" aria-labelledby="tg-hero-title">
      <motion.div
        className={`tg-hero__hang${lifted ? ' is-lifted' : ''}`}
        initial={{ rotate: 0 }}
        animate={reduce || !stamped ? { rotate: 0 } : { rotate: [0, -1.3, 0.45, 0] }}
        transition={reduce || !stamped ? { duration: 0 } : { duration: 0.55, times: [0, 0.18, 0.55, 1], ease: 'easeOut', delay: stampHit }}
      >
      <span className="tg-hero__string" ref={stringRef} aria-hidden />
      <div
        ref={dragRef}
        className={`tg-hero__drag ${PHASE_CLASS[phase]}`}
        style={{ ['--tg-hold' as string]: `${HOLD_MS}ms` }}
      >
      <motion.article
        className="ttag ttag--hero"
        initial={reduce ? false : { rotate: -17 }}
        animate={{ rotate: -3 }}
        transition={{ type: 'spring', stiffness: 42, damping: 5.5, mass: 1.1 }}
      >
        <span className="ttag__eyelet" aria-hidden />
        {/* Fills around the eyelet while the hold charges. */}
        <svg className="ttag__grip" viewBox="0 0 56 56" aria-hidden>
          <circle cx="28" cy="28" r="24" pathLength={100} />
        </svg>
        {/* The maker's imprint across the tag's top band, split by the
            eyelet: part of the object, not a label over the headline. */}
        <p className="ttag__maker"><span>Srezix</span><span>Inspection tag</span></p>
        <h1 id="tg-hero-title" className="ttag__title">
          Think.<br />Build.<br />Transcend.
        </h1>
        <p className="ttag__lede">
          Describe an app. Srezix builds it, runs it and checks it, then writes
          on its tag what passed and what failed.
        </p>

        <AppLine />

        {stamped && entry && (
          <div className="ttag__record">
            <p className="ttag__recordhead">
              Last inspected:{' '}
              <Link to={`/explore/${entry.id}`} className="ttag__recordlink">{entry.title}</Link>
            </p>
            <ul className="checklines" aria-label={`Check results for ${entry.title}`}>
              {lines.map((b, i) => {
                const r = resultWord(b);
                return (
                  <motion.li
                    key={b.check}
                    className={`checkline checkline--${r.tone}`}
                    initial={reduce ? false : { clipPath: 'inset(0 100% 0 0)' }}
                    animate={{ clipPath: 'inset(0 0% 0 0)' }}
                    transition={{ duration: 0.38, ease: [0.16, 1, 0.3, 1], delay: lineDelay(i) }}
                  >
                    <span className="checkline__name">{checkName(b.check)}</span>
                    <span className="checkline__dots" aria-hidden />
                    <span className="checkline__result">{r.word}</span>
                  </motion.li>
                );
              })}
            </ul>
            <motion.span
              className="stamp"
              aria-hidden
              initial={reduce ? false : { scale: 2.4, opacity: 0, rotate: -26 }}
              animate={{ scale: 1, opacity: 0.9, rotate: -13 }}
              transition={{ duration: 0.16, ease: [0.5, 0, 0.75, 0], delay: stampDelay }}
            >
              Inspected
            </motion.span>
          </div>
        )}
      </motion.article>
      </div>
      </motion.div>
      {rope}

      <p className="tg-hero__caption">
        Every build is run and checked. What failed is written on the tag, not
        left for you to find.
        {!reduce && <span className="tg-hero__hint">Hold the tag for two seconds, then pull it on its string.</span>}
      </p>
    </section>
  );
}

/* ─────────────────────────────────────────────
   2. Think. Build. Transcend.
───────────────────────────────────────────── */

function Stages() {
  return (
    <section className="tg-section" id="how" aria-labelledby="tg-how-title">
      <div className="tg-inner">
        <h2 id="tg-how-title" className="tg-h2">What happens to your sentence</h2>
        <ol className="stages">
          {STAGES.map((s) => (
            <li className="stage" key={s.word}>
              <span className="stage__word">{s.word}.</span>
              <div className="stage__body">
                <p className="stage__says">{s.says}</p>
                <p className="stage__agents">Signed: {s.agents.join(', ')}</p>
              </div>
            </li>
          ))}
        </ol>
      </div>
    </section>
  );
}

/* ─────────────────────────────────────────────
   3. What gets checked
───────────────────────────────────────────── */

/**
 * The inspection itself, printed the way the hero tag prints a result: one
 * typewritten line per check, with the kind of build it applies to where a
 * result would go. No count of the code-reading checks: the registry has
 * more than the badge list names (`undeclared_route`, `removed_api`), and a
 * numeral here would drift from it silently.
 */
function Checks() {
  return (
    <section className="tg-section" id="checks" aria-labelledby="tg-checks-title">
      <div className="tg-inner tg-split tg-split--top">
        <div className="tg-split__copy">
          <h2 id="tg-checks-title" className="tg-h2">What gets checked</h2>
          <p className="tg-lede">
            These checks run the app itself. Which ones apply depends on what you
            build; one that cannot apply is marked not applicable, never passed.
          </p>
          <p className="tg-lede">
            Further checks read the code without running it: imports, routes,
            the database schema, data fields, and the calls between functions.
          </p>
        </div>
        <div className="ttag ttag--sheet">
          <span className="ttag__eyelet" aria-hidden />
          <ul className="sheetlines">
            {EXECUTING.map((key) => (
              <li className="sheetline" key={key}>
                <span className="checkline">
                  <span className="checkline__name">{CHECK_NAMES[key].name}</span>
                  <span className="checkline__dots" aria-hidden />
                  <span className="checkline__result">{CHECK_NAMES[key].applies}</span>
                </span>
                <span className="sheetline__proves">{CHECK_NAMES[key].proves}</span>
              </li>
            ))}
          </ul>
        </div>
      </div>
    </section>
  );
}

/* ─────────────────────────────────────────────
   4. The rack: every build on record
───────────────────────────────────────────── */

function Rack() {
  const reduce = useReducedMotion();
  const { data: stats } = usePublicStats();
  if (!stats || stats.total_builds === 0) return null;

  const byStatus = stats.by_status ?? {};
  const known = new Set(OUTCOMES.map((o) => o.key));
  const other = Object.entries(byStatus)
    .filter(([k]) => !known.has(k))
    .reduce((n, [, v]) => n + (v ?? 0), 0);
  const groups = [
    ...OUTCOMES.map((o) => ({ ...o, count: byStatus[o.key] ?? 0 })),
    ...(other > 0 ? [{ key: 'other', label: 'Still running or queued', count: other }] : []),
  ].filter((g) => g.count > 0);
  const tags = groups.flatMap((g) => Array.from({ length: g.count }, (_, i) => `${g.key}-${i}`));
  const delivered = (byStatus.done ?? 0) + (byStatus.done_with_context ?? 0);

  return (
    <section className="tg-section" id="record" aria-labelledby="tg-record-title">
      <div className="tg-inner">
        <h2 id="tg-record-title" className="tg-h2">Every build on record</h2>
        <p className="tg-lede">
          {stats.total_builds} builds have run here. {delivered} were delivered
          working, {byStatus.done_with_context ?? 0} of them with their open
          issues named. The rest are on the rack too.
        </p>

        <div
          className="rack"
          role="img"
          aria-label={groups.map((g) => `${g.count} ${g.label.toLowerCase()}`).join(', ')}
        >
          <span className="rack__rail" aria-hidden />
          {tags.map((t, i) => (
            <motion.span
              key={t}
              className={`rack__tag rack__tag--${t.slice(0, t.lastIndexOf('-'))}`}
              initial={reduce ? false : { y: -26, opacity: 0 }}
              whileInView={{ y: 0, opacity: 1 }}
              viewport={{ once: true, amount: 0.3 }}
              transition={{ duration: 0.34, ease: [0.16, 1, 0.3, 1], delay: Math.min(i * 0.008, 1.4) }}
            />
          ))}
        </div>

        <ul className="rack__legend">
          {groups.map((g) => (
            <li key={g.key}>
              <span className={`rack__swatch rack__tag--${g.key}`} aria-hidden />
              <span className="rack__count">{g.count}</span> {g.label}
            </li>
          ))}
        </ul>

        {/* Typed into the record like the tag's own lines, not set as a row
            of big numbers. */}
        <ul className="ledger" aria-label="Averages">
          <li className="checkline"><span className="checkline__name">Average build</span><span className="checkline__dots" aria-hidden /><span className="checkline__result">{formatMinutes(stats.avg_duration_seconds ?? stats.duration_seconds?.average)}</span></li>
          {stats.average_review_score != null && (
            <li className="checkline"><span className="checkline__name">Average review score</span><span className="checkline__dots" aria-hidden /><span className="checkline__result">{stats.average_review_score.toFixed(1)} / 10</span></li>
          )}
          <li className="checkline"><span className="checkline__name">Builds this week</span><span className="checkline__dots" aria-hidden /><span className="checkline__result">{stats.builds_this_week ?? 0}</span></li>
        </ul>
      </div>
    </section>
  );
}

/* ─────────────────────────────────────────────
   5. Repair, not restart
───────────────────────────────────────────── */

function Repair() {
  return (
    <section className="tg-section" id="repair" aria-labelledby="tg-repair-title">
      <div className="tg-inner tg-split">
        <div className="tg-split__copy">
          <h2 id="tg-repair-title" className="tg-h2">Repair, not restart</h2>
          <p className="tg-lede">
            A build that falls short is repaired from its own recorded failures
            instead of being rebuilt from nothing. The repair gets a new tag,
            stapled over the old one.
          </p>
          <ul className="rules">
            <li>The current version is copied, never edited.</li>
            <li>The new version is checked the same way, check by check.</li>
            <li>If it is worse, the previous version stays current.</li>
          </ul>
        </div>
        <div className="stapled" aria-hidden>
          <div className="ttag ttag--small ttag--under">
            <span className="ttag__eyelet" />
            <p className="ttag__ver">v1</p>
            <p className="ttag__note">Failures recorded</p>
          </div>
          <div className="ttag ttag--small ttag--over">
            <span className="ttag__eyelet" />
            <span className="staple" />
            <p className="ttag__ver">v2</p>
            <p className="ttag__note">Repaired from v1's failures, then inspected again. Current only if no check got worse.</p>
          </div>
        </div>
      </div>
    </section>
  );
}

/* ─────────────────────────────────────────────
   6. Your key, your code: the tear-off stub
───────────────────────────────────────────── */

function TakeAway() {
  return (
    <section className="tg-section" id="keep" aria-labelledby="tg-keep-title">
      <div className="tg-inner tg-split">
        <div className="tg-split__copy">
          <h2 id="tg-keep-title" className="tg-h2">Your key. Your code.</h2>
          <p className="tg-lede">
            Builds run on Groq models with your own API key, stored encrypted:
            they spend your quota and nobody else's. What comes back
            is a complete project you download and keep, not an app locked to
            this site.
          </p>
        </div>
        <div className="stub">
          <p className="stub__head">Tear off and keep</p>
          <ul className="stub__list">
            {DELIVERABLES.map(([file, what]) => (
              <li key={file}><span className="stub__file">{file}</span><span className="stub__what">{what}</span></li>
            ))}
          </ul>
        </div>
      </div>
    </section>
  );
}

/* ─────────────────────────────────────────────
   7. Your own builds (signed in only)
───────────────────────────────────────────── */

function YourBuilds() {
  const { status } = useAuth();
  const signedIn = status === 'authenticated';
  const { data } = useBuilds(undefined, { enabled: signedIn });
  if (!signedIn) return null;
  const builds: Project[] = (data?.projects ?? []).slice(0, 5);
  if (builds.length === 0) return null;

  return (
    <section className="tg-section" id="builds" aria-labelledby="tg-builds-title">
      <div className="tg-inner">
        <h2 id="tg-builds-title" className="tg-h2">Your last five tags</h2>
        <ul className="yours">
          {builds.map((p) => (
            <li key={p.build_id}>
              <Link to={`/projects/${p.build_id}`} className="yours__row">
                <span className="yours__name">{p.app_name ? p.app_name.replace(/_/g, ' ') : p.prompt.slice(0, 60)}</span>
                <span className={`yours__status yours__status--${p.status}`}>{STATUS_WORDS[p.status] ?? p.status}</span>
                <ArrowUpRight size={16} strokeWidth={2} aria-hidden />
              </Link>
            </li>
          ))}
        </ul>
        <Link to="/dashboard" className="tg-textlink">All your builds <ArrowRight size={15} aria-hidden /></Link>
      </div>
    </section>
  );
}

/* ─────────────────────────────────────────────
   8. Questions
───────────────────────────────────────────── */

function Questions() {
  const [open, setOpen] = useState<number | null>(0);
  return (
    <section className="tg-section" id="faq" aria-labelledby="tg-faq-title">
      <div className="tg-inner tg-faq">
        <h2 id="tg-faq-title" className="tg-h2">Questions</h2>
        <ul className="faq">
          {FAQS.map((f, i) => {
            const isOpen = open === i;
            return (
              <li key={f.q} className="faq__item">
                <h3 className="faq__h">
                  <button
                    type="button"
                    className="faq__q"
                    aria-expanded={isOpen}
                    aria-controls={`faq-a-${i}`}
                    onClick={() => setOpen(isOpen ? null : i)}
                  >
                    <span>{f.q}</span>
                    <Plus className="faq__sign" size={18} strokeWidth={2} aria-hidden />
                  </button>
                </h3>
                <AnimatePresence initial={false}>
                  {isOpen && (
                    <motion.div
                      id={`faq-a-${i}`}
                      initial={{ height: 0, opacity: 0 }}
                      animate={{ height: 'auto', opacity: 1 }}
                      exit={{ height: 0, opacity: 0 }}
                      transition={{ duration: 0.26, ease: [0.16, 1, 0.3, 1] }}
                      style={{ overflow: 'hidden' }}
                    >
                      <p className="faq__a">{f.a}</p>
                    </motion.div>
                  )}
                </AnimatePresence>
              </li>
            );
          })}
        </ul>
      </div>
    </section>
  );
}

/* ─────────────────────────────────────────────
   9. A blank tag, waiting
───────────────────────────────────────────── */

function BlankTag() {
  return (
    <section className="tg-section tg-close" aria-labelledby="tg-close-title">
      <div className="ttag ttag--blank">
        <span className="ttag__eyelet" aria-hidden />
        <h2 id="tg-close-title" className="ttag__title ttag__title--md">Your app is next.</h2>
        <AppLine button="Build and inspect it" />
      </div>
    </section>
  );
}

/* ─────────────────────────────────────────────
   Page
───────────────────────────────────────────── */

export default function Landing() {
  /* App wraps every route in `<AnimatePresence initial={false}>` so a cold
     load paints at once. That suppression reaches every motion element mounted
     inside it, so it silently cancelled this page's entrance: measured
     2026-12-13, the tag sat at its final -3deg, already stamped, from the
     first frame. A nested AnimatePresence gives this page its own presence
     context, with initial animations on. Reduced motion is still honoured:
     each element here starts in its final state when it is set. */
  return (
    <AnimatePresence>
    <div className="tg" key="tg">
      <TagNav />
      <HeroTag />
      <Stages />
      <Checks />
      <Rack />
      <Repair />
      <TakeAway />
      <YourBuilds />
      <Questions />
      <BlankTag />
      <footer className="tg-foot">
        <p className="tg-foot__brand"><span className="tg-wordmark tg-wordmark--sm">Srezix</span> Think. Build. Transcend.</p>
        <nav className="tg-foot__links" aria-label="Legal and gallery">
          <Link to="/explore">Explore</Link>
          <Link to="/terms">Terms</Link>
          <Link to="/privacy">Privacy</Link>
          <Link to="/aup">Acceptable use</Link>
        </nav>
      </footer>
    </div>
    </AnimatePresence>
  );
}
