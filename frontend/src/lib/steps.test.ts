import { describe, it, expect } from 'vitest';
import cases from './steps.cases.json';
import {
  FRESH_PLAN, REFINE_PLAN, REMIX_PLAN, FRESH_REQUIRED,
  labelFor, planFor, stepSummary, type PlanStep, type StepEvent,
} from './steps';

/**
 * The same cases test_step_plan.py runs against api_platform/step_plan.py.
 * If one side changes its rule, the other side's test fails too.
 */

const asKeys = (plan: readonly PlanStep[]) => plan.map(s => s.key + (s.optional ? '?' : ''));

function toEvents(raw: unknown[]): StepEvent[] {
  return (raw as [number, string, string][]).map(([step, step_name, status], i) => ({
    step, step_name, status, timestamp: `2026-12-13T10:00:${String(i).padStart(2, '0')}.000Z`,
  }));
}

describe('step plans match the server', () => {
  it('fresh', () => expect(asKeys(FRESH_PLAN)).toEqual(cases.plans.fresh));
  it('refine', () => expect(asKeys(REFINE_PLAN)).toEqual(cases.plans.refine));
  it('remix', () => expect(asKeys(REMIX_PLAN)).toEqual(cases.plans.remix));
  it('labels', () => {
    for (const [key, label] of Object.entries(cases.labels)) expect(labelFor(key)).toBe(label);
  });
  it('a fresh build always runs 9 steps', () => expect(FRESH_REQUIRED).toHaveLength(9));
});

describe('visible rows and counts', () => {
  for (const c of cases.cases) {
    it(c.name, () => {
      const events = toEvents(c.events);
      // The server's plan, as /jobs/{id}/status would send it for this build.
      const serverPlan = 'parent_build_id' in c && c.parent_build_id ? REFINE_PLAN : FRESH_PLAN;
      const { rows, total, finished } = stepSummary(events, serverPlan);
      expect(rows.map(r => r.key)).toEqual(c.rows);
      expect(total).toBe(c.rows.length);
      expect(finished).toBe(c.finished);
      expect(rows.map(r => r.position)).toEqual(c.rows.map((_, i) => i + 1));
    });
  }
});

describe('planFor', () => {
  it('trusts the events over a stale server plan', () => {
    const events = toEvents([[1, 'remix_copy', 'done']]);
    expect(planFor(events, FRESH_PLAN)).toBe(REMIX_PLAN);
  });
  it('uses the fresh plan with nothing to go on', () => {
    expect(planFor([], null)).toBe(FRESH_PLAN);
  });
});

describe('the two counters on the page', () => {
  it('agree at every point of a build', () => {
    // The header and the summary box both call stepSummary; replaying the
    // screenshot build event by event, they can never disagree, and the
    // finished count never exceeds the total (the "12 / 9" bug).
    const full = toEvents(cases.cases[2].events);
    for (let n = 0; n <= full.length; n++) {
      const { total, finished } = stepSummary(full.slice(0, n), FRESH_PLAN);
      expect(finished).toBeLessThanOrEqual(total);
    }
    const end = stepSummary(full, FRESH_PLAN);
    expect(`${end.finished} of ${end.total}`).toBe('12 of 12');
  });
});
