import { CheckCircle, XCircle, Clock, Loader, AlertTriangle, MinusCircle } from 'lucide-react';

interface StatusBadgeProps {
  status: string;
}

const STATUS_MAP: Record<string, { icon: typeof Clock; cls: string; label: string }> = {
  done:      { icon: CheckCircle, cls: 'badge-success', label: 'Done'      },
  // Phase 21: delivered, with open issues named in a handoff document. It
  // counts as a success (the starter bar); the ochre "open issue" ink says
  // what is left, and the label says it in words instead of "with context".
  done_with_context: {
    icon: AlertTriangle, cls: 'badge-warning', label: 'Done, open issues',
  },
  // Finished, downloadable, and does not run. Error styling: the artifact is
  // broken, even though the pipeline did not crash.
  unusable:  { icon: XCircle,     cls: 'badge-error',   label: 'Does not run' },
  failed:    { icon: XCircle,     cls: 'badge-error',   label: 'Failed'    },
  // Neutral, not error. A user-stopped build did not fail, and status colour is
  // reserved vocabulary — spending "critical" red on it both overstates the
  // outcome and disagrees with the charts, where cancelled is achromatic.
  cancelled: { icon: MinusCircle, cls: 'badge-neutral', label: 'Cancelled' },
  // Carbon, the same ink as the chart's running segment. Not info-blue: the
  // chart palette has no blue, so a blue badge would disagree with the chart.
  running:   { icon: Loader,      cls: 'badge-accent',  label: 'Running'   },
  // Neutral: waiting is not an open issue.
  queued:    { icon: Clock,       cls: 'badge-neutral', label: 'Queued'    },
  // The backend emits `pending` for a build that exists but has not been
  // picked up yet. It had no mapping, so it fell through to the default and
  // rendered as a raw lowercase chip reading "pending" — the only badge in the
  // product that was not a designed one.
  pending:   { icon: Clock,       cls: 'badge-neutral', label: 'Pending'   },
};

/**
 * The running badge used to spin its icon on an infinite loop — and the icon
 * was a Play triangle, so it read as a rotating triangle rather than as
 * progress. On the dashboard that meant one loop per running build in the
 * list. The glyph is now a loader (the right shape for indeterminate work) and
 * it holds still: a badge reports state, and the one place live work should
 * actually animate is the active step marker on BuildProgress.
 */
export function StatusBadge({ status }: StatusBadgeProps) {
  const config = STATUS_MAP[status] ?? { icon: Clock, cls: 'badge-neutral', label: status };
  const { icon: Icon, cls, label } = config;

  return (
    <span className={`badge ${cls}`}>
      <Icon size={11} />
      {label}
    </span>
  );
}
