/**
 * The three refusals a person can meet, and the wait each one names.
 *
 * What these guard is not the wording. It is that a refusal by a limit is
 * DISTINGUISHABLE — that "you already have one running" never comes out as
 * "try again in an hour", and that an error which is not a limit gets `null`
 * so its own page keeps its own message.
 */
import { describe, expect, it } from 'vitest';

import { ApiError } from './client';
import { describeLimitError, waitPhrase } from './limits';

describe('waitPhrase', () => {
  it('says "in a moment" when the server gave no wait', () => {
    expect(waitPhrase(undefined)).toBe('in a moment');
    expect(waitPhrase(0)).toBe('in a moment');
  });

  it('rounds a short wait up to a minute', () => {
    expect(waitPhrase(30)).toBe('in a minute');
  });

  it('gives whole minutes, rounded up, so the retry is never too early', () => {
    expect(waitPhrase(610)).toBe('in 11 minutes');
  });

  it('gives hours for an hourly window', () => {
    expect(waitPhrase(3600)).toBe('in about an hour');
    expect(waitPhrase(7200)).toBe('in about 2 hours');
  });
});

describe('describeLimitError', () => {
  it('turns the build budget into a sentence with the wait', () => {
    const message = describeLimitError(
      new ApiError(429, 'rate_limited', undefined, undefined, 3600));
    expect(message).toContain('in about an hour');
  });

  it('tells a user with one already running to wait for it, not for a clock', () => {
    const message = describeLimitError(new ApiError(409, 'build_in_progress'));
    expect(message).toBe(
      'You already have a build running. Wait for it to finish, then start the next one.');
    expect(message).not.toMatch(/hour|minute/);
  });

  it('tells an over-quota user to delete something, not to wait', () => {
    const message = describeLimitError(new ApiError(409, 'disk_quota_exceeded'));
    expect(message).toContain('Delete a project');
    expect(message).not.toMatch(/hour|minute|moment/);
  });

  it('says a full queue started nothing, so a retry is safe', () => {
    const message = describeLimitError(
      new ApiError(503, 'queue_full', undefined, undefined, 60));
    expect(message).toContain('nothing was started');
  });

  it('is null for anything that is not a limit', () => {
    expect(describeLimitError(new ApiError(403, 'groq_key_invalid'))).toBeNull();
    expect(describeLimitError(new Error('network'))).toBeNull();
    expect(describeLimitError(undefined)).toBeNull();
  });
});
