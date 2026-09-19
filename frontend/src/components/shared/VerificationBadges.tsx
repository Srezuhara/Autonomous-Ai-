import { CheckCircle, XCircle, MinusCircle, FileSearch, AlertTriangle } from 'lucide-react';
import type { RecordState, VerificationBadge } from '../../api/client';
import './VerificationBadges.css';

/**
 * VerificationBadges — what was checked, and what running it showed (Phase 32).
 *
 * Shared by the public gallery and the owner's own build report, so both read
 * one record the same way. The badges themselves are computed on the SERVER
 * (`badges_from_record`); this only decides how each one looks, and the rules
 * are the product's integrity rules, not styling:
 *
 *   verified + executes → success. Something RAN the artifact and it passed.
 *   verified + static   → neutral "static check". The source reads correctly;
 *                         nothing was executed, so it is never shown as a pass.
 *   failed              → error.
 *   not_run / not_applicable → muted "not checked". NEVER success: a check
 *                         that did not run is a hole in the evidence.
 *   unreadable record   → one "record unreadable" notice and no badges.
 *
 * An unknown status falls to "not checked" — the fallback is the least
 * favourable reading, never a default that happens to look green.
 */

export type BadgeKind = 'pass' | 'static' | 'fail' | 'unchecked';

export function badgeKind(b: Pick<VerificationBadge, 'status' | 'executes'>): BadgeKind {
  if (b.status === 'failed') return 'fail';
  if (b.status === 'verified') return b.executes ? 'pass' : 'static';
  return 'unchecked';
}

const KIND = {
  pass:      { cls: 'badge-success', icon: CheckCircle, word: 'passed' },
  static:    { cls: 'badge-neutral', icon: FileSearch,  word: 'static check' },
  fail:      { cls: 'badge-error',   icon: XCircle,     word: 'failed' },
  unchecked: { cls: 'badge-neutral vbadge--muted', icon: MinusCircle, word: 'not checked' },
} as const;

/** `runtime_smoke` → "Runtime smoke". */
function checkLabel(check: string): string {
  const words = check.replace(/_/g, ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

interface Props {
  record:   RecordState | undefined;
  badges:   VerificationBadge[] | undefined;
  /** Only the executing checks, and a count of the rest — for a grid card. */
  compact?: boolean;
}

export function VerificationBadges({ record, badges, compact = false }: Props) {
  if (record === 'unreadable') {
    return (
      <p className="vbadges__notice" role="note">
        <AlertTriangle size={13} aria-hidden /> Verification record unreadable
      </p>
    );
  }
  if (record !== 'ok' || !badges || badges.length === 0) {
    return (
      <p className="vbadges__notice vbadges__notice--muted" role="note">
        <MinusCircle size={13} aria-hidden /> No verification record
      </p>
    );
  }

  const shown = compact ? badges.filter(b => b.executes) : badges;
  const hidden = badges.length - shown.length;

  return (
    <ul className="vbadges" aria-label="Verification">
      {shown.map(b => {
        const kind = KIND[badgeKind(b)];
        const Icon = kind.icon;
        return (
          <li key={b.check}>
            <span
              className={`badge ${kind.cls} vbadge`}
              data-kind={badgeKind(b)}
              title={`${checkLabel(b.check)}: ${kind.word}`}
            >
              <Icon size={11} aria-hidden />
              <span className="vbadge__check">{checkLabel(b.check)}</span>
              <span className="vbadge__word">{kind.word}</span>
            </span>
          </li>
        );
      })}
      {compact && hidden > 0 && (
        <li className="vbadges__more">+{hidden} static</li>
      )}
    </ul>
  );
}
