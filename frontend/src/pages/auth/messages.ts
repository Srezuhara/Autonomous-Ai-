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
    default:
      if (code && /password/i.test(code)) return code;   // the policy message is user-facing
      return 'Something went wrong. Please try again in a moment.';
  }
}

/** Mirrors the server's policy (api_platform/security.py), so the obvious
 *  mistakes are caught before a round trip. The server still decides. */
export function passwordProblem(pw: string): string | null {
  if (pw.length < 8) return 'Use at least 8 characters.';
  if (new TextEncoder().encode(pw).length > 72) return 'Use at most 72 bytes (shorter, or fewer special characters).';
  return null;
}
