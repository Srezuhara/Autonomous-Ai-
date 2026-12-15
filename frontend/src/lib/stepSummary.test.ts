import { describe, it, expect } from 'vitest';
import { summariseStep } from './stepSummary';

describe('summariseStep (the basic log a normal user sees)', () => {
  it('turns each recorded step into one plain sentence', () => {
    expect(summariseStep('intent_analyzer', 'done', { app_type: 'cli_tool', complexity: 'medium', intent: {} }))
      .toBe('Read your idea as a command-line app (medium).');
    expect(summariseStep('intent_analyzer', 'done', { app_type: 'api' }))
      .toBe('Read your idea as an API app.');
    expect(summariseStep('planner', 'done', { steps_count: 6 })).toBe('Planned 6 steps.');
    expect(summariseStep('architect', 'done', { files_count: 10, root_folder: 'todo_cli_e26ef741' }))
      .toBe('Designed 10 files.');
    expect(summariseStep('backend_developer', 'done', { files_generated: 1 })).toBe('Wrote 1 file.');
    expect(summariseStep('frontend_generator', 'done', { files_generated: 0 })).toBe('No files needed.');
    expect(summariseStep('frontend_debugger', 'skipped', { ts_files_checked: 0, reason: 'x' }))
      .toBe('Skipped: nothing to check.');
    expect(summariseStep('debugger', 'done', { passed: 9, total: 10 })).toBe('9 of 10 files ran without errors.');
    expect(summariseStep('reviewer', 'done', { files_reviewed: 7, avg_score: 6.857 }))
      .toBe('Reviewed 7 files, average score 6.9/10.');
    expect(summariseStep('tester', 'done', { passed: 11, total: 13, skipped: 2 }))
      .toBe('11 of 13 tests passed (2 skipped).');
    expect(summariseStep('remediation', 'done', { passes: 0, repaired_files: ['a', 'b', 'c'], unresolved: ['x', 'y'] }))
      .toBe('Repaired 3 files; 2 issues left open.');
    expect(summariseStep('documenter', 'done', { readme_path: 'todo_cli_e26ef741/README.md' }))
      .toBe('Wrote the README.');
    expect(summariseStep('session_context', 'done', { path: 'todo_cli_e26ef741/SESSION_CONTEXT.md' }))
      .toBe('Wrote the handoff note.');
  });

  it('never carries a path with the build id', () => {
    const all = [
      summariseStep('architect', 'done', { files_count: 3, root_folder: 'todo_cli_e26ef741' }),
      summariseStep('documenter', 'done', { readme_path: 'todo_cli_e26ef741/README.md' }),
      summariseStep('debugger', 'failed', {
        error_type: 'ImportError',
        error: 'cannot import name x from todo_cli_e26ef741/todo_cli/main.py\nmore',
        traceback: 'Traceback (most recent call last):\n  File "todo_cli_e26ef741/x.py"',
      }),
    ].join(' ');
    expect(all).not.toContain('e26ef741');
  });

  it('shows a failed step as one line, without the traceback', () => {
    const s = summariseStep('debugger', 'failed', {
      error_type: 'RuntimeError', error: 'Groq failed\nsecond line', traceback: 'Traceback ...',
    });
    expect(s).toBe('RuntimeError: Groq failed');
  });

  it('says nothing for an unknown step, a running step, or missing fields', () => {
    expect(summariseStep('clone_parent', 'done', { anything: 1 })).toBeNull();
    expect(summariseStep('tester', 'running', {})).toBeNull();
    expect(summariseStep('planner', 'done', {})).toBeNull();
    expect(summariseStep('debugger', 'failed', { error_type: 'X' })).toBeNull();
  });
});
