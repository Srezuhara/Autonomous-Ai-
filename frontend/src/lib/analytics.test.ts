import { describe, it, expect } from 'vitest';
import type { BeforeSendEvent } from '@vercel/analytics/react';
import { stripQuery } from './analytics';

const view = (url: string) => ({ type: 'pageview', url }) as BeforeSendEvent;

describe('stripQuery (what Vercel Analytics may send)', () => {
  it('drops an email address in the query string', () => {
    const out = stripQuery(view('https://srezix.vercel.app/verify?email=a%40example.com&sent=1'));
    expect(out?.url).toBe('https://srezix.vercel.app/verify');
    expect(JSON.stringify(out)).not.toContain('example.com');
  });

  it('drops the fragment and keeps the path', () => {
    expect(stripQuery(view('https://srezix.vercel.app/projects/abc?x=1#top'))?.url)
      .toBe('https://srezix.vercel.app/projects/abc');
  });

  it('leaves a plain address alone', () => {
    expect(stripQuery(view('https://srezix.vercel.app/'))?.url).toBe('https://srezix.vercel.app/');
  });

  it('sends nothing for an address it cannot parse', () => {
    expect(stripQuery(view('not a url ?email=a@example.com'))).toBeNull();
  });
});
