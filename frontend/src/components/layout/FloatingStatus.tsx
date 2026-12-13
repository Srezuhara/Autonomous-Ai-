import { AnimatePresence, motion } from 'framer-motion';
import { useHealth } from '../../hooks/useHealth';
import { popIn, EASE, DURATION } from '../../lib/motion';
import './FloatingStatus.css';

/**
 * FloatingStatus — the persistent backend health pill.
 *
 * Reads public `/health`: a dot coloured by `llm.status` (green when
 * `healthy`, amber otherwise, grey until the first answer) and "Backend
 * online". Hovering shows the status word. Nothing else is public, so nothing
 * else is shown (see the note in the component body).
 *
 * ── Redesign notes ────────────────────────────────────────────────────────
 * This element is on screen on every app route, permanently, in the corner of
 * the user's vision. Two things had to change:
 *
 * 1. The dot pulsed on a 2.5s infinite loop. A light that blinks forever is
 *    not a signal — it is ambient noise, and it is the single worst offender
 *    against the "nothing loops" motion rule. The dot is now static and
 *    carries its state in colour alone.
 *
 * 2. It rendered the full "LLM: healthy · 0 active" telemetry line at all
 *    times. When everything is fine, the correct amount of detail is none.
 *    The pill is now a dot plus one word when healthy, and expands to the full
 *    breakdown only when something actually needs attention (or on hover, for
 *    anyone who wants to check).
 *
 * `dot--error` was also missing from the stylesheet entirely, so the "all keys
 * exhausted" state — the one state that blocks builds — rendered with no
 * background colour at all. It is defined now via the shared `.sdot` scale.
 *
 * ── Motion ────────────────────────────────────────────────────────────────
 * Three additions, all tied to a real change of state, none of them looping:
 *
 *   - The pill slides up into the corner once, on first health response. It
 *     used to blink into existence at full opacity in the user's periphery.
 *   - The dot re-pops when the *tone* changes, and only then. Keying it on
 *     `tone` rather than on the health object means the 5-second poll does not
 *     retrigger it while everything is fine.
 *   - The severity lines disclose as they arrive.
 *
 * The hover expansion stays in CSS (`grid-template-rows`). Driving it from
 * React would re-render the widget on every pointer crossing of a fixed
 * element that sits under the cursor's path on every screen.
 */

export function FloatingStatus() {
  const { health } = useHealth();

  const llmStatus = health?.llm?.status ?? 'unknown';
  const isHealthy = llmStatus === 'healthy';

  // This component reads the public `/health`, which since Phase 28 returns
  // only `{status, version, timestamp, llm: {status}}`. Everything else it
  // used to read is gone from that endpoint and lives on `/admin/health`:
  //   - the operator's key pool (`groq_keys_*`): deleted earlier, and it must
  //     never come back here (a signed-in user is not the operator);
  //   - `llm.rate_limits`: the "Groq waiting Ns" / "daily quota reached"
  //     lines, which could therefore never render;
  //   - `worker_pool.active`: the "0 active" counter, always 0.
  // Both dead reads were removed on 2026-12-13. The one word that IS public,
  // `llm.status`, drives the dot and the hover line below.
  const tone = !health ? 'idle' : isHealthy ? 'ok' : 'warn';

  const headline = !health ? 'Connecting…' : 'Backend online';

  return (
    <motion.div
      className="fstatus"
      role="status"
      aria-live="polite"
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: DURATION.normal, ease: EASE.out, delay: 0.15 }}
    >
      <div className="fstatus__row">
        {/* Keyed on tone, so it pops when the backend's health actually
            changes and stays perfectly still through every poll that reports
            the same thing. */}
        <AnimatePresence mode="wait" initial={false}>
          <motion.span
            key={tone}
            className={`sdot sdot--${tone}`}
            variants={popIn}
            initial="hidden"
            animate="visible"
            exit="exit"
            aria-hidden
          />
        </AnimatePresence>

        <AnimatePresence mode="wait" initial={false}>
          <motion.span
            key={headline}
            className="fstatus__headline"
            initial={{ opacity: 0, y: 3 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: -3 }}
            transition={{ duration: DURATION.fast, ease: EASE.out }}
          >
            {headline}
          </motion.span>
        </AnimatePresence>

        {/* The "Reset keys" button was here, behind `exhaustedKeys > 0` — a
            condition that has been permanently false since `/health` stopped
            reporting the pool. It is on the admin page now, where the data to
            decide whether it is needed actually exists. */}
      </div>

      {/* Detail — collapsed to zero height; hovering the pill reveals it. */}
      <div className="fstatus__detail">
        <div className="fstatus__detail-inner">
          <span className="fstatus__line">
            <span className="ulabel">LLM</span>
            {llmStatus}
          </span>

        </div>
      </div>
    </motion.div>
  );
}
