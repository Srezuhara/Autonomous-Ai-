/**
 * Read a timestamp the server sent.
 *
 * The platform stores UTC as a NAIVE ISO string, "2026-12-13T10:27:02.123456",
 * with no zone (`api_platform/database.py` `utcnow`: changing the stored format
 * would make new rows sort differently from the rows already on disk). The
 * browser reads a date-time with no zone as LOCAL time, so in India every step
 * time on the progress page showed 10:27 for a step that ran at 15:57.
 *
 * This reads a zoneless string as UTC and leaves one that names its zone alone.
 * It also trims the fraction to milliseconds: Python writes microseconds, and
 * not every engine parses more than three digits.
 */
const HAS_ZONE = /(?:Z|[+-]\d{2}:?\d{2})$/i;
const DATE_ONLY = /^\d{4}-\d{2}-\d{2}$/;

export function parseServerTime(value: string): Date {
  let s = value.trim();
  // A bare date is already read as UTC midnight by the spec.
  if (DATE_ONLY.test(s)) return new Date(s);
  s = s.replace(' ', 'T').replace(/(\.\d{3})\d+/, '$1');
  return new Date(HAS_ZONE.test(s) ? s : `${s}Z`);
}
