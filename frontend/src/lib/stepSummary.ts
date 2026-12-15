import { stripBuildIds } from './hideIds';

/**
 * The "basic log" a normal user sees for one pipeline step: one plain
 * sentence built from the counts the step recorded. Admins see the raw data
 * instead. The field names are the ones the pipeline stores in
 * `build_progress.data` (read from live builds, 2026-12-15).
 *
 * Returns null when there is nothing worth saying: an unknown step, or a
 * step whose expected fields are missing. The row then shows only its name,
 * status and time.
 */

type Data = Record<string, unknown> | undefined;

const num = (d: Data, k: string): number | null =>
  typeof d?.[k] === 'number' && Number.isFinite(d[k] as number) ? (d[k] as number) : null;

const str = (d: Data, k: string): string | null =>
  typeof d?.[k] === 'string' && (d[k] as string).trim() ? (d[k] as string).trim() : null;

const len = (d: Data, k: string): number | null =>
  Array.isArray(d?.[k]) ? (d![k] as unknown[]).length : null;

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** `web_app` → "web", `cli_tool` → "command-line" — for "a ___ app". */
function appKind(type: string): string {
  const known: Record<string, string> = {
    web_app: 'web', api: 'API', cli_tool: 'command-line', cli: 'command-line',
    library: 'library', static_site: 'static website', dashboard: 'dashboard',
  };
  return known[type] ?? type.replace(/_/g, ' ');
}

export function summariseStep(name: string, status: string, data: Data): string | null {
  if (status === 'failed') {
    const type = str(data, 'error_type') ?? 'Error';
    const text = str(data, 'error');
    if (!text) return null;
    const first = stripBuildIds(text.split('\n')[0]).slice(0, 200);
    return `${type}: ${first}`;
  }
  if (status === 'running') return null;

  switch (name) {
    case 'intent_analyzer': {
      const type = str(data, 'app_type');
      if (!type) return null;
      const complexity = str(data, 'complexity');
      const kind = appKind(type);
      const article = /^[aeiou]/i.test(kind) ? 'an' : 'a';
      return `Read your idea as ${article} ${kind} app${complexity ? ` (${complexity})` : ''}.`;
    }
    case 'planner': {
      const n = num(data, 'steps_count');
      return n == null ? null : `Planned ${plural(n, 'step')}.`;
    }
    case 'architect': {
      const n = num(data, 'files_count');
      return n == null ? null : `Designed ${plural(n, 'file')}.`;
    }
    case 'backend_developer':
    case 'frontend_generator': {
      const n = num(data, 'files_generated');
      if (n == null) return null;
      return n === 0 ? 'No files needed.' : `Wrote ${plural(n, 'file')}.`;
    }
    case 'frontend_debugger': {
      const checked = num(data, 'ts_files_checked');
      if (status === 'skipped' || !checked) return 'Skipped: nothing to check.';
      return `Checked ${plural(checked, 'file')}, fixed ${num(data, 'ts_files_fixed') ?? 0}.`;
    }
    case 'debugger': {
      const passed = num(data, 'passed');
      const total = num(data, 'total');
      return passed == null || total == null ? null
        : `${passed} of ${plural(total, 'file')} ran without errors.`;
    }
    case 'reviewer': {
      const files = num(data, 'files_reviewed');
      const score = num(data, 'avg_score');
      if (files == null) return null;
      return `Reviewed ${plural(files, 'file')}`
        + (score == null ? '.' : `, average score ${Math.round(score * 10) / 10}/10.`);
    }
    case 'tester': {
      const passed = num(data, 'passed');
      const total = num(data, 'total');
      if (passed == null || total == null) return null;
      const skipped = num(data, 'skipped');
      return `${passed} of ${plural(total, 'test')} passed`
        + (skipped ? ` (${skipped} skipped).` : '.');
    }
    case 'remediation': {
      const repaired = len(data, 'repaired_files') ?? 0;
      const open = len(data, 'unresolved');
      if (open == null) return null;
      return `Repaired ${plural(repaired, 'file')}; ${plural(open, 'issue')} left open.`;
    }
    case 'documenter':
      return 'Wrote the README.';
    case 'session_context':
      return 'Wrote the handoff note.';
    default:
      return null;
  }
}
