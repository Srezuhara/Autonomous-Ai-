import { describe, it, expect } from 'vitest';
import { render } from '@testing-library/react';
import { renderMarkdown } from './markdown';

/**
 * Reports are model-written from a user's prompt: untrusted text. The renderer
 * must never turn any of it into markup or a link, and must still read as a
 * document (headings, lists, code) rather than a wall of text.
 */
const html = (src: string) => render(<div>{renderMarkdown(src)}</div>).container;

describe('renderMarkdown', () => {
  it('renders headings, lists, code and paragraphs as elements', () => {
    const c = html('# Title\n\nSome **bold** and `code`.\n\n- one\n- two\n\n```\nx = 1\n```\n');
    expect(c.querySelector('h3')?.textContent).toBe('Title');
    expect(c.querySelector('strong')?.textContent).toBe('bold');
    expect(c.querySelectorAll('li')).toHaveLength(2);
    expect(c.querySelector('pre code')?.textContent).toBe('x = 1');
  });

  it('shows HTML in a report as text and never creates it', () => {
    const c = html('<script>alert(1)</script>\n\n<img src=x onerror=alert(1)>');
    expect(c.querySelector('script')).toBeNull();
    expect(c.querySelector('img')).toBeNull();
    expect(c.textContent).toContain('<script>alert(1)</script>');
  });

  it('renders a link as its text, with no href at all', () => {
    const c = html('See [the docs](javascript:alert(1)) and [site](https://evil.example).');
    expect(c.querySelector('a')).toBeNull();
    expect(c.textContent).toBe('See the docs and site.');
  });

  it('keeps an unclosed code fence as code instead of dropping it', () => {
    const c = html('```\nno closing fence');
    expect(c.querySelector('pre')?.textContent).toBe('no closing fence');
  });

  it('keeps a table as its literal text', () => {
    const c = html('| a | b |\n|---|---|\n| 1 | 2 |');
    expect(c.querySelector('pre')?.textContent).toContain('| 1 | 2 |');
  });
});
