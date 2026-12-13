/** What a server error code means, in words a person can act on. */
export function describeAuthError(code: string | undefined): string {
  switch (code) {
    case 'invalid_credentials':
      return 'That email and password do not match an account.';
    case 'account_disabled':
      return 'This account has been disabled. Contact support if you think that is a mistake.';
    case 'invalid_or_expired_code':
      return 'That code is wrong or has expired. Check the latest email, or send a new code.';
    case 'email_not_verified':
      return 'Verify your email address first — we have sent you a new code.';
    case 'captcha_failed':
      return 'The human check did not pass. Complete it again, or reload the page if it will not load.';
    case 'rate_limited':
      return 'Too many attempts from here. Wait a little and try again.';
    default:
      if (code && /password/i.test(code)) return code;   // the policy message is user-facing
      return 'Something went wrong. Please try again in a moment.';
  }
}

/** Phase 29: why a Groq key was not accepted, in words a person can act on. */
export function describeKeyError(code: string | undefined): string {
  switch (code) {
    case 'groq_key_malformed':
      return 'That does not look like a Groq API key. Groq keys start with “gsk_” — copy it whole from console.groq.com/keys.';
    case 'groq_key_invalid':
      return 'Groq rejected this key. Check that it was copied whole and has not been deleted.';
    case 'groq_key_models_missing':
      return 'This key works, but Groq does not give it the models the builder needs (gpt-oss-120b and gpt-oss-20b).';
    case 'groq_key_rate_limited':
      return 'Groq is rate-limiting this key right now. Wait a minute and try again.';
    case 'groq_key_attempts':
      return 'Too many attempts. Wait 15 minutes before trying another key.';
    case 'groq_unreachable':
      return 'Could not reach Groq to check the key. Try again in a minute.';
    case 'groq_key_required':
      return 'Add your Groq API key to start building.';
    case 'groq_key_duplicate':
      return 'That key is already saved.';
    case 'groq_key_limit':
      return 'You have saved the most keys allowed. Remove one first.';
    case 'groq_key_not_found':
      return 'That key is no longer saved. Reload the page.';
    default:
      return 'Something went wrong while checking the key. Please try again in a moment.';
  }
}

/** Mirrors the server's policy (api_platform/security.py), so the obvious
 *  mistakes are caught before a round trip. The server still decides. */
export function passwordProblem(pw: string): string | null {
  if (pw.length < 8) return 'Use at least 8 characters.';
  if (new TextEncoder().encode(pw).length > 72) return 'Use at most 72 bytes (shorter, or fewer special characters).';
  return null;
}

/** Where a Groq API key is created. */
export const GROQ_KEYS_URL = 'https://console.groq.com/keys';
