/**
 * Phase 33 — what a refused request means, in words, with the wait.
 *
 * The server refuses expensive work in three ways, and a person should be able
 * to tell them apart without reading a status code:
 *
 *   429 `rate_limited`         too many builds this hour — this is a budget
 *   409 `build_in_progress`    one already running — nothing to wait for but it
 *   409 `disk_quota_exceeded`  their projects fill their share of the disk
 *   503 `queue_full`           the server is busy — not the caller's fault
 *
 * `null` for anything else, so a caller keeps its own message for its own
 * errors instead of showing a wrong one.
 */
import { ApiError } from './client';

/** "in a moment" / "in 12 minutes" / "in about an hour", from seconds. */
export function waitPhrase(seconds: number | undefined): string {
  if (!seconds || seconds <= 0) return 'in a moment';
  if (seconds < 90) return 'in a minute';
  const minutes = Math.ceil(seconds / 60);
  if (minutes < 60) return `in ${minutes} minutes`;
  const hours = Math.round(minutes / 60);
  return hours <= 1 ? 'in about an hour' : `in about ${hours} hours`;
}

export function describeLimitError(err: unknown): string | null {
  if (!(err instanceof ApiError)) return null;
  switch (err.code) {
    case 'rate_limited':
      return `You have started as many builds as this hour allows. Try again ${waitPhrase(err.retryAfter)}.`;
    case 'build_in_progress':
      return 'You already have a build running. Wait for it to finish, then start the next one.';
    case 'disk_quota_exceeded':
      // Waiting does not help, so this one names the action instead of a time.
      return 'Your projects have filled the space this account gets. Delete a project you no longer need, then try again.';
    case 'queue_full':
      return `The builder is full right now, so nothing was started. Try again ${waitPhrase(err.retryAfter)}.`;
    default:
      return null;
  }
}
