import { AnimatePresence, motion } from 'framer-motion';
import { AlertTriangle, Clock3 } from 'lucide-react';
import { useHealth } from '../../hooks/useHealth';
import { popIn, appItem, EASE, DURATION } from '../../lib/motion';
import './FloatingStatus.css';

/**
 * FloatingStatus — the persistent backend health pill.
 *
 * Behaviour (Phase 20, unchanged) consumes the exhausted_70b / exhausted_8b /
 * fully_exhausted breakdown from /health:
 *
 *   fully_exhausted > 0 AND == total_keys → "All keys exhausted" (error)
 *   exhausted_70b only                    → heavy model exhausted (warn)
 *   exhausted_8b only                     → fast model exhausted (warn)
 *   both                                  → N keys exhausted (warn)
 *   none                                  → healthy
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

  // The operator's keys are NOT described here any more. This component reads
  // the public `/health`, which since Phase 28 returns only `{status, version,
  // timestamp, llm: {status}}` — so every `groq_keys_*` read below resolved to
  // `undefined ?? 0` and the whole key-exhaustion branch had been dead code
  // rendering nothing for two phases. It lives on the admin page (Phase 30),
  // fed by `/admin/health`, which is the only endpoint that still has it.
  const rateLimitModels = health?.llm?.rate_limits?.models ?? [];

  const waitingModel = [...rateLimitModels]
    .filter((model) => model.cooldown_seconds > 0)
    .sort((a, b) => b.cooldown_seconds - a.cooldown_seconds)[0];
  const dailyLimitedModel = rateLimitModels.find((model) => model.daily_limited);

  const activeWorkers   = health?.worker_pool?.active ?? 0;

  const rateLimitMessage = (): { text: string; severity: 'warn' | 'error' | null } => {
    if (dailyLimitedModel) {
      return {
        text: `Groq daily quota reached (${dailyLimitedModel.model})`,
        severity: 'error',
      };
    }
    if (waitingModel) {
      const seconds = Math.ceil(waitingModel.cooldown_seconds);
      return { text: `Groq waiting ${seconds}s for token reset`, severity: 'warn' };
    }
    return { text: '', severity: null };
  };

  // `keyStatusMessage` lived here and described the operator's key pool in five
  // branches. Every one of them was unreachable: it began
  // `if (exhaustedKeys === 0 || totalKeys === 0) return {text: ''}` and both
  // were always 0, because the fields it read are not in public `/health`.
  // Deleted rather than repaired — a signed-in user is not the operator and
  // their build does not run on the operator's keys (Phase 29, BYOK).
  const { text: rateMsg, severity: rateSeverity } = rateLimitMessage();

  const hasError   = rateSeverity === 'error';
  const hasWarning = !hasError && rateSeverity === 'warn';

  const tone = !health ? 'idle' : hasError ? 'error' : hasWarning ? 'warn' : isHealthy ? 'ok' : 'warn';

  /**
   * Collapsed when nothing is wrong. The detail rows are always in the DOM so
   * screen readers and the hover-expand both get them without a re-render; CSS
   * decides whether they occupy space.
   */
  const isExpanded = !!rateMsg;

  const headline = !health
    ? 'Connecting…'
    : hasError
    ? 'Backend degraded'
    : hasWarning
    ? 'Backend limited'
    : 'Backend online';

  return (
    <motion.div
      className={`fstatus${isExpanded ? ' fstatus--expanded' : ''}`}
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

        {health && (
          <span className="fstatus__meta figure">
            {activeWorkers}
            <span className="figure__unit">active</span>
          </span>
        )}

        {/* The "Reset keys" button was here, behind `exhaustedKeys > 0` — a
            condition that has been permanently false since `/health` stopped
            reporting the pool. It is on the admin page now, where the data to
            decide whether it is needed actually exists. */}
      </div>

      {/* Detail — collapsed to zero height unless something needs attention.
          Hovering the pill reveals it either way. */}
      <div className="fstatus__detail">
        <div className="fstatus__detail-inner">
          <span className="fstatus__line">
            <span className="ulabel">LLM</span>
            {llmStatus}
          </span>

          {/* The severity lines arrive mid-session — a key exhausts, a rate
              limit clears — and each one changes the pill's height. They fade
              in place rather than disclosing, because the container above them
              is already animating its own height in CSS and two height
              animations on nested elements visibly stutter against each
              other. */}
          <AnimatePresence initial={false}>
          {rateMsg && (
            <motion.span
              key={`rate-${rateMsg}`}
              variants={appItem}
              initial="hidden"
              animate="visible"
              exit="exit"
              className={`fstatus__line fstatus__line--${rateSeverity}`}
              title={rateSeverity === 'error'
                ? 'Groq reported a daily organization/model quota limit. Wait for quota reset or use a higher-limit Groq plan.'
                : 'Groq reported a temporary token/request rate limit. The backend is waiting and will retry without rotating keys.'}
            >
              {rateSeverity === 'error' ? <AlertTriangle size={10} /> : <Clock3 size={10} />}
              {rateMsg}
            </motion.span>
          )}
          </AnimatePresence>

        </div>
      </div>
    </motion.div>
  );
}
