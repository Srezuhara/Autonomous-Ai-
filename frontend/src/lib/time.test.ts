import { describe, it, expect } from 'vitest';
import { parseServerTime } from './time';

describe('parseServerTime', () => {
  const UTC = Date.UTC(2026, 11, 13, 10, 27, 2, 123);

  it('reads the naive string the server stores as UTC, not local time', () => {
    expect(parseServerTime('2026-12-13T10:27:02.123456').getTime()).toBe(UTC);
  });

  it('leaves a string that already says Z alone', () => {
    expect(parseServerTime('2026-12-13T10:27:02.123Z').getTime()).toBe(UTC);
  });

  it('honours an explicit offset', () => {
    expect(parseServerTime('2026-12-13T15:57:02.123+05:30').getTime()).toBe(UTC);
  });

  it('accepts a space between date and time, and no fraction', () => {
    expect(parseServerTime('2026-12-13 10:27:02').getTime()).toBe(UTC - 123);
  });

  it('reads a bare date as that day in UTC', () => {
    expect(parseServerTime('2026-12-13').getTime()).toBe(Date.UTC(2026, 11, 13));
  });
});
