/**
 * Which steps a build has, and which of them to show.
 *
 * The pipeline stores step events on SLOT numbers 1..9, and slots 5, 8 and 9
 * each carry two agents. The page used to count slots in the pipeline header
 * and events in the summary box, so a finished build read "9 of 9" in one and
 * "12 / 9" in the other. Every count on the page now goes through this file,
 * matched by `step_name`, never by slot:
 *
 *   - a build has a PLAN: an ordered list of steps, some of them optional;
 *   - a step is shown when it is required, or when it actually started;
 *   - a step whose latest event is `skipped` is not shown and not counted;
 *   - an event whose name is not in the plan is shown after the plan's rows,
 *     so an unknown step is never silently dropped.
 *
 * `api_platform/step_plan.py` implements the same rule for `/jobs/{id}/status`.
 * The two must agree: steps.test.ts and test_step_plan.py pin the same cases.
 */

export interface PlanStep {
  key:       string;
  label:     string;
  optional?: boolean;
}

/** The minimal event shape the rule reads; `ProgressStep` satisfies it. */
export interface StepEvent {
  step:      number;
  step_name: string;
  status:    string;
  timestamp?: string;
}

export interface StepRow<E extends StepEvent = StepEvent> {
  /** 1-based position among the rows shown. */
  position: number;
  key:      string;
  label:    string;
  /** The latest event's status, or `pending` when the step has not started. */
  status:   string;
  event?:   E;
}

export const FINISHED_STATUSES: readonly string[] = ['done', 'done_with_context'];

export const FRESH_PLAN: readonly PlanStep[] = [
  { key: 'intent_analyzer',    label: 'Intent Analyzer' },
  { key: 'planner',            label: 'Planner' },
  { key: 'architect',          label: 'Architect' },
  { key: 'backend_developer',  label: 'Backend Developer' },
  { key: 'frontend_generator', label: 'Frontend Developer' },
  // Runs `tsc` on a frontend/ folder; most builds have none.
  { key: 'frontend_debugger',  label: 'Frontend Type Check', optional: true },
  { key: 'debugger',           label: 'Debugger' },
  { key: 'reviewer',           label: 'Reviewer' },
  { key: 'tester',             label: 'Tester' },
  // Emits only when verification found something to repair.
  { key: 'remediation',        label: 'Remediation', optional: true },
  { key: 'documenter',         label: 'Documenter' },
  // Written only for a build that stopped early or finished with issues.
  { key: 'session_context',    label: 'Session Context', optional: true },
];

export const REFINE_PLAN: readonly PlanStep[] = [
  { key: 'clone_parent',     label: 'Clone Parent' },
  { key: 'change_planner',   label: 'Change Planner' },
  { key: 'refine_generator', label: 'Refine Generator' },
  { key: 'remediation',      label: 'Remediation', optional: true },
  { key: 'regression_gate',  label: 'Regression Gate' },
];

export const REMIX_PLAN: readonly PlanStep[] = [
  { key: 'remix_copy', label: 'Remix Copy' },
  { key: 'reverify',   label: 'Reverify' },
];

/** The steps every fresh build runs, for copy that names a number up front. */
export const FRESH_REQUIRED: readonly PlanStep[] = FRESH_PLAN.filter(s => !s.optional);
export const FRESH_OPTIONAL: readonly PlanStep[] = FRESH_PLAN.filter(s => s.optional);

const REFINE_NAMES = new Set(['clone_parent', 'change_planner', 'refine_generator', 'regression_gate']);
const REMIX_NAMES  = new Set(['remix_copy', 'reverify']);

/** "backend_developer" → "Backend Developer", unless a plan names it. */
export function labelFor(key: string): string {
  for (const plan of [FRESH_PLAN, REFINE_PLAN, REMIX_PLAN]) {
    const hit = plan.find(s => s.key === key);
    if (hit) return hit.label;
  }
  return key.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
}

/**
 * The plan for these events. The server's plan wins when it has sent one: it
 * knows a queued build is a refine before the first event arrives.
 */
export function planFor(events: readonly StepEvent[], serverPlan?: readonly PlanStep[] | null): readonly PlanStep[] {
  const names = new Set(events.filter(e => e.step > 0).map(e => e.step_name));
  if ([...names].some(n => REMIX_NAMES.has(n)))  return REMIX_PLAN;
  if ([...names].some(n => REFINE_NAMES.has(n))) return REFINE_PLAN;
  if (serverPlan && serverPlan.length) return serverPlan;
  return FRESH_PLAN;
}

/** The rows to show, in order. The last event per name is its status. */
export function visibleRows<E extends StepEvent>(events: readonly E[], plan: readonly PlanStep[]): StepRow<E>[] {
  const latest = new Map<string, E>();
  const order: string[] = [];
  for (const e of events) {
    if (!(e.step > 0) || !e.step_name) continue;
    if (!latest.has(e.step_name)) order.push(e.step_name);
    latest.set(e.step_name, e);
  }

  const rows: Omit<StepRow<E>, 'position'>[] = [];
  const planned = new Set<string>();
  for (const entry of plan) {
    planned.add(entry.key);
    const event = latest.get(entry.key);
    if (event?.status === 'skipped') continue;
    if (!event && entry.optional) continue;
    rows.push({ key: entry.key, label: entry.label, status: event?.status ?? 'pending', event });
  }
  for (const name of order) {
    const event = latest.get(name)!;
    if (planned.has(name) || event.status === 'skipped') continue;
    rows.push({ key: name, label: labelFor(name), status: event.status, event });
  }
  return rows.map((r, i) => ({ ...r, position: i + 1 }));
}

export function countFinished(rows: readonly StepRow[]): number {
  return rows.filter(r => FINISHED_STATUSES.includes(r.status)).length;
}

/** Everything the page shows about the steps, from one call. */
export function stepSummary<E extends StepEvent>(events: readonly E[], serverPlan?: readonly PlanStep[] | null) {
  const rows     = visibleRows(events, planFor(events, serverPlan));
  const finished = countFinished(rows);
  const running  = rows.find(r => r.status === 'running') ?? null;
  return { rows, total: rows.length, finished, running };
}
