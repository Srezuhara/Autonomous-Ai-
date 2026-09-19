import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { DOWNLOADABLE_STATUSES, TERMINAL_STATUSES, isDownloadable, isTerminal } from './client';

/**
 * The frontend's status lists are copies of `api_platform/runner.py`'s, and the
 * copies drifted: `unusable` was downloadable and terminal on the server and
 * unknown here, so an unusable build was polled forever, offered no download,
 * and announced "Build complete". This reads the server's tuples from source so
 * the next drift fails a test instead of shipping.
 */
// Vitest runs from the frontend root; under jsdom neither __dirname nor
// import.meta.url points at this file on disk.
const RUNNER = readFileSync(resolve(process.cwd(), '../api_platform/runner.py'), 'utf-8');

function pythonTuple(name: string): string[] {
  const m = RUNNER.match(new RegExp(`^${name}\\s*=\\s*\\(([^)]*)\\)`, 'm'));
  if (!m) throw new Error(`${name} not found in runner.py`);
  return [...m[1].matchAll(/"([^"]+)"/g)].map(x => x[1]);
}

describe('build status lists mirror the backend', () => {
  it('DOWNLOADABLE_STATUSES matches runner.py', () => {
    expect([...DOWNLOADABLE_STATUSES].sort()).toEqual(pythonTuple('DOWNLOADABLE_STATUSES').sort());
  });

  it('TERMINAL_STATUSES matches runner.py', () => {
    expect([...TERMINAL_STATUSES].sort()).toEqual(pythonTuple('TERMINAL_STATUSES').sort());
  });

  it('an unusable build is downloadable and terminal', () => {
    expect(isDownloadable('unusable')).toBe(true);
    expect(isTerminal('unusable')).toBe(true);
  });
});
