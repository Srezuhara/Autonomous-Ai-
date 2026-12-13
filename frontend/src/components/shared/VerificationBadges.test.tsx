import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { VerificationBadges, badgeKind } from './VerificationBadges';
import type { VerificationBadge } from '../../api/client';

/**
 * Badge honesty (Phase 32). These are integrity rules, not styling: a badge
 * that looks green says "something ran this and it worked", and only one
 * combination is allowed to say that.
 */

const b = (check: string, status: VerificationBadge['status'], executes: boolean): VerificationBadge =>
  ({ check, status, executes });

function kindOf(container: HTMLElement, label: RegExp) {
  const el = [...container.querySelectorAll<HTMLElement>('.vbadge')]
    .find(x => label.test(x.textContent ?? ''));
  return { kind: el?.dataset.kind, cls: el?.className ?? '' };
}

describe('VerificationBadges', () => {
  it('only an EXECUTING check that passed is a success badge', () => {
    expect(badgeKind(b('runtime_smoke', 'verified', true))).toBe('pass');
    expect(badgeKind(b('sql_schema', 'verified', false))).toBe('static');
  });

  it('a verified static check renders neutral, never success', () => {
    const { container } = render(
      <VerificationBadges record="ok" badges={[b('sql_schema', 'verified', false)]} />);
    const { kind, cls } = kindOf(container, /Database schema/);
    expect(kind).toBe('static');
    expect(cls).toContain('badge-neutral');
    expect(cls).not.toContain('badge-success');
    expect(screen.getByText('static check')).toBeTruthy();
  });

  it('not_run and not_applicable are "not checked", never a pass', () => {
    const { container } = render(
      <VerificationBadges record="ok" badges={[
        b('generated_tests', 'not_run', true),
        b('cli_smoke', 'not_applicable', true),
      ]} />);
    for (const label of [/Generated tests/, /Command runs/]) {
      const { kind, cls } = kindOf(container, label);
      expect(kind).toBe('unchecked');
      expect(cls).not.toContain('badge-success');
    }
    expect(screen.getAllByText('not checked')).toHaveLength(2);
  });

  it('failed is an error badge', () => {
    const { container } = render(
      <VerificationBadges record="ok" badges={[b('runtime_smoke', 'failed', true)]} />);
    expect(kindOf(container, /Starts and answers/).cls).toContain('badge-error');
  });

  it('an unknown status falls to "not checked"', () => {
    expect(badgeKind({ status: 'weird' as never, executes: true })).toBe('unchecked');
  });

  it('an unreadable record says so and shows NO badges', () => {
    const { container } = render(
      <VerificationBadges record="unreadable" badges={[b('runtime_smoke', 'verified', true)]} />);
    expect(screen.getByText(/record unreadable/i)).toBeTruthy();
    expect(container.querySelectorAll('.vbadge')).toHaveLength(0);
  });

  it('no record says so, and is not an empty success', () => {
    const { container } = render(<VerificationBadges record="none" badges={[]} />);
    expect(screen.getByText(/No verification record/)).toBeTruthy();
    expect(container.querySelector('.badge-success')).toBeNull();
  });

  it('compact shows only executing checks and counts the rest', () => {
    const { container } = render(
      <VerificationBadges compact record="ok" badges={[
        b('runtime_smoke', 'verified', true), b('sql_schema', 'verified', false),
        b('call_arity', 'failed', false),
      ]} />);
    expect(container.querySelectorAll('.vbadge')).toHaveLength(1);
    expect(screen.getByText('+2 static')).toBeTruthy();
  });
});
