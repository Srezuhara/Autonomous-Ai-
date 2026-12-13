import { describe, it, expect } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { StepTracker } from './StepTracker';
import type { ProgressStep } from '../../hooks/useBuildProgress';

function step(partial: Partial<ProgressStep> & Pick<ProgressStep, 'step' | 'step_name' | 'status'>): ProgressStep {
  return { timestamp: '2026-08-25T10:00:00.000Z', ...partial };
}

describe('StepTracker', () => {
  it('renders every required step of a fresh build before anything reports', () => {
    render(<StepTracker steps={[]} />);
    expect(screen.getAllByRole('listitem')).toHaveLength(9);
    expect(screen.getByText(/of 9/)).toBeInTheDocument();
  });

  it('draws the plan the server sent, not a fixed list', () => {
    render(
      <StepTracker
        steps={[]}
        plan={[
          { key: 'clone_parent', label: 'Clone Parent' },
          { key: 'change_planner', label: 'Change Planner' },
          { key: 'refine_generator', label: 'Refine Generator' },
          { key: 'remediation', label: 'Remediation', optional: true },
          { key: 'regression_gate', label: 'Regression Gate' },
        ]}
      />
    );
    expect(screen.getAllByRole('listitem')).toHaveLength(4);
    expect(screen.getByText(/of 4/)).toBeInTheDocument();
    expect(screen.getByText('Regression Gate')).toBeInTheDocument();
  });

  describe('step statuses', () => {
    it.each([
      ['running', 'running'],
      ['failed', 'failed'],
      ['done_with_context', 'partial'],
    ])('renders a %s step with its own tag', (status, tag) => {
      render(
        <StepTracker
          steps={[step({ step: 4, step_name: 'backend_developer', status: status as ProgressStep['status'] })]}
         
        />
      );
      expect(screen.getByText(tag)).toBeInTheDocument();
    });

    it('counts done_with_context toward completion, not against it', () => {
      // The step ran and produced something. Excluding it from the count made
      // a degraded-but-finished build look stalled.
      render(
        <StepTracker
          steps={[
            step({ step: 1, step_name: 'intent_analyzer', status: 'done' }),
            step({ step: 2, step_name: 'planner', status: 'done_with_context' }),
          ]}
         
        />
      );
      expect(screen.getByText('2')).toBeInTheDocument();
    });

    it('leaves a slot with no event as pending', () => {
      const { container } = render(<StepTracker steps={[]} />);
      expect(container.querySelectorAll('.srow--pending')).toHaveLength(9);
    });
  });

  describe('two agents on one slot', () => {
    /**
     * Slots 5, 8 and 9 each carry two agents. The tracker used to collapse
     * events onto their slot, so the header counted 9 rows while the page's
     * summary counted 12 events. Every agent that runs now has its own row.
     */
    it('gives each agent on a shared slot its own row', () => {
      render(
        <StepTracker
          steps={[
            step({ step: 5, step_name: 'frontend_generator', status: 'done' }),
            step({ step: 5, step_name: 'frontend_debugger', status: 'running' }),
          ]}
        />
      );
      expect(screen.getByText('Frontend Developer')).toBeInTheDocument();
      expect(screen.getByText('Frontend Type Check')).toBeInTheDocument();
      expect(screen.getAllByRole('listitem')).toHaveLength(10);
    });

    it('hides an optional step until it runs', () => {
      render(<StepTracker steps={[step({ step: 4, step_name: 'backend_developer', status: 'running' })]} />);
      expect(screen.queryByText('Frontend Type Check')).not.toBeInTheDocument();
      expect(screen.queryByText('Remediation')).not.toBeInTheDocument();
      expect(screen.queryByText('Session Context')).not.toBeInTheDocument();
    });

    it('does not show or count a skipped step', () => {
      render(
        <StepTracker
          steps={[
            step({ step: 5, step_name: 'frontend_generator', status: 'done' }),
            step({ step: 5, step_name: 'frontend_debugger', status: 'skipped', data: { reason: 'no frontend/ folder to type-check' } }),
          ]}
        />
      );
      expect(screen.queryByText('Frontend Type Check')).not.toBeInTheDocument();
      expect(screen.getAllByRole('listitem')).toHaveLength(9);
      expect(screen.getByText(/of 9/)).toBeInTheDocument();
    });

    it('reads N of N on a finished build that ran every optional step', () => {
      // `container` because "12" is also the last row's number.
      const names = ['intent_analyzer', 'planner', 'architect', 'backend_developer',
        'frontend_generator', 'frontend_debugger', 'debugger', 'reviewer', 'tester',
        'remediation', 'documenter', 'session_context'];
      const slots = [1, 2, 3, 4, 5, 5, 6, 7, 8, 8, 9, 9];
      const { container } = render(
        <StepTracker
          buildDone
          steps={names.map((n, i) => step({ step: slots[i], step_name: n, status: 'done' }))}
        />
      );
      expect(screen.getAllByRole('listitem')).toHaveLength(12);
      expect(container.querySelector('.steptrack__count')?.textContent).toBe('12of 12');
    });

    it('numbers rows by position, not by stored slot', () => {
      const { container } = render(
        <StepTracker
          steps={[
            step({ step: 5, step_name: 'frontend_generator', status: 'done' }),
            step({ step: 5, step_name: 'frontend_debugger', status: 'done' }),
            step({ step: 6, step_name: 'debugger', status: 'running' }),
          ]}
        />
      );
      const numbers = Array.from(container.querySelectorAll('.srow__n')).map(n => n.textContent);
      expect(numbers).toEqual(['01', '02', '03', '04', '05', '06', '07', '08', '09', '10']);
    });

    it('marks a row a finished build left running as not finished, without a spinner', () => {
      const { container } = render(
        <StepTracker
          buildDone
          steps={[
            step({ step: 8, step_name: 'tester', status: 'failed' }),
            step({ step: 8, step_name: 'remediation', status: 'running' }),
          ]}
        />
      );
      expect(container.querySelectorAll('.spin-icon')).toHaveLength(0);
      expect(screen.getByText('did not finish')).toBeInTheDocument();
    });
  });

  describe('the terminal failure row', () => {
    /**
     * The runner emits its pipeline-level failure on slot -1, outside the 1..N
     * range the list draws. It used to be dropped entirely, so a crashed
     * pipeline showed nine pending rows and no explanation anywhere on screen.
     */
    it('renders the slot -1 failure as an extra row', () => {
      render(
        <StepTracker
          steps={[]}
         
          terminalStep={step({
            step: -1,
            step_name: 'error',
            status: 'failed',
            data: { error: 'GroqRateLimitError: all keys exhausted' },
          })}
        />
      );
      expect(screen.getAllByRole('listitem')).toHaveLength(10);
      expect(screen.getByText('Pipeline stopped')).toBeInTheDocument();
    });

    it('shows the actual error text from the runner payload', () => {
      render(
        <StepTracker
          steps={[]}
         
          terminalStep={step({
            step: -1,
            step_name: 'error',
            status: 'failed',
            data: { error: 'GroqRateLimitError: all keys exhausted' },
          })}
        />
      );
      expect(screen.getByText(/GroqRateLimitError: all keys exhausted/)).toBeInTheDocument();
    });

    it('adds no extra row when the pipeline did not fail', () => {
      render(<StepTracker steps={[]} terminalStep={null} />);
      expect(screen.getAllByRole('listitem')).toHaveLength(9);
      expect(screen.queryByText('Pipeline stopped')).not.toBeInTheDocument();
    });
  });

  describe('step names', () => {
    it('prefers the name the server emitted over the fallback map', () => {
      render(
        <StepTracker
          steps={[step({ step: 9, step_name: 'session_context', status: 'running' })]}
         
        />
      );
      expect(screen.getByText('Session Context')).toBeInTheDocument();
    });

    it('names the last step Documenter, not the non-existent Packager', () => {
      render(<StepTracker steps={[]} />);
      expect(screen.getByText('Documenter')).toBeInTheDocument();
      expect(screen.queryByText('Packager')).not.toBeInTheDocument();
    });
  });

  describe('step detail', () => {
    /**
     * The old row rendered `data.message`, a field the pipeline has never
     * emitted — dead markup on every row. These are the shapes
     * `_build_step_data` actually produces.
     */
    it('renders reviewer scores', () => {
      render(
        <StepTracker
          steps={[step({ step: 7, step_name: 'reviewer', status: 'done', data: { avg_score: 8.4, files_reviewed: 6 } })]}
         
        />
      );
      expect(screen.getByText(/avg score 8\.4/)).toBeInTheDocument();
      expect(screen.getByText(/6 reviewed/)).toBeInTheDocument();
    });

    it('renders tester pass counts', () => {
      render(
        <StepTracker
          steps={[step({ step: 8, step_name: 'tester', status: 'done', data: { passed: 11, total: 14 } })]}
         
        />
      );
      expect(screen.getByText(/11\/14 passed/)).toBeInTheDocument();
    });

    it('puts a step error ahead of everything else in the payload', () => {
      render(
        <StepTracker
          steps={[step({ step: 6, step_name: 'debugger', status: 'failed', data: { error: 'timed out after 300s', elapsed_seconds: 300 } })]}
         
        />
      );
      expect(screen.getByText('timed out after 300s')).toBeInTheDocument();
    });

    it('says what remediation repaired and what it left open', () => {
      // The payload of live build 447c4292 (2026-12-13), whose row was blank.
      render(
        <StepTracker
          steps={[step({ step: 8, step_name: 'remediation', status: 'done', data: {
            passes: 2, llm_used: true, degraded: true,
            repaired_files: ['b/routes.py', 'b/main.py'],
            unresolved: ['a', 'b', 'c'],
          } })]}
        />
      );
      expect(screen.getByText('2 files repaired · 2 passes · 3 still open')).toBeInTheDocument();
    });

    it('puts a reason code into words, and shows an unknown one as sent', () => {
      render(
        <StepTracker
          steps={[
            step({ step: 9, step_name: 'documenter', status: 'done', data: { elapsed_seconds: 38 } }),
            step({ step: 9, step_name: 'session_context', status: 'done', data: { reason: 'remediation_incomplete' } }),
            step({ step: 8, step_name: 'remediation', status: 'done', data: { passes: 0, reason: 'some_new_code' } }),
          ]}
        />
      );
      expect(screen.getByText('issues still open, see the handoff')).toBeInTheDocument();
      expect(screen.queryByText(/remediation_incomplete/)).not.toBeInTheDocument();
      expect(screen.getByText('some_new_code')).toBeInTheDocument();
    });

    it('renders no detail line when the payload is empty', () => {
      const { container } = render(
        <StepTracker steps={[step({ step: 2, step_name: 'planner', status: 'done', data: {} })]} />
      );
      expect(container.querySelector('.srow__msg')).not.toBeInTheDocument();
    });

    it('ignores the message field the backend never sends', () => {
      const { container } = render(
        <StepTracker
          steps={[step({ step: 2, step_name: 'planner', status: 'done', data: { message: 'not a real field' } })]}
         
        />
      );
      expect(container.querySelector('.srow__msg')).not.toBeInTheDocument();
    });
  });

  describe('progress meter', () => {
    it('reports completion as a percentage of the real step count', () => {
      render(
        <StepTracker
          steps={[
            step({ step: 1, step_name: 'intent_analyzer', status: 'done' }),
            step({ step: 2, step_name: 'planner', status: 'done' }),
            step({ step: 3, step_name: 'architect', status: 'running' }),
          ]}
         
        />
      );
      const bar = screen.getByRole('progressbar', { name: 'Pipeline progress' });
      // 2 of 9 done — the running step is not complete.
      expect(bar).toHaveAttribute('aria-valuenow', '22');
    });

    it('sits at zero before anything reports', () => {
      render(<StepTracker steps={[]} />);
      expect(screen.getByRole('progressbar', { name: 'Pipeline progress' }))
        .toHaveAttribute('aria-valuenow', '0');
    });
  });

  it('spins only the active step, never a completed one', () => {
    const { container } = render(
      <StepTracker
        steps={[
          step({ step: 1, step_name: 'intent_analyzer', status: 'done' }),
          step({ step: 2, step_name: 'planner', status: 'running' }),
        ]}
       
      />
    );
    // Exactly one looping element on the screen, tied to real in-flight work.
    expect(container.querySelectorAll('.spin-icon')).toHaveLength(1);
    const runningRow = container.querySelector('.srow--running')!;
    expect(within(runningRow as HTMLElement).getByText('running')).toBeInTheDocument();
  });
});
