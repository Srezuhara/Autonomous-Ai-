import type { ReactNode } from 'react';

/**
 * A deliberately small Markdown renderer for build reports (Phase 35).
 *
 * The reports are written by a language model from a user's prompt, so their
 * text is untrusted. This never produces HTML: it builds React elements, and
 * React escapes every string, so `<script>` in a report is shown as the text
 * `<script>`. Links render as their text, never as an `href` (a report has no
 * business sending the reader anywhere, and `javascript:` URLs are the classic
 * way a "sanitized" renderer is not).
 *
 * Supported: `#` headings, fenced code, `-`/`*`/`1.` lists, `>` quotes,
 * paragraphs, inline `code`, `**bold**`, `[text](url)` as text. Tables and
 * anything else stay as their literal text, which reads fine for these files.
 */
export function renderMarkdown(src: string): ReactNode[] {
  const lines = src.replace(/\r\n?/g, '\n').split('\n');
  const out: ReactNode[] = [];
  let i = 0;
  let key = 0;

  const isBlockStart = (l: string) =>
    /^#{1,6}\s/.test(l) || /^```/.test(l) || /^\s*([-*]|\d+\.)\s+/.test(l)
    || /^>\s?/.test(l) || /^\s*\|/.test(l);

  while (i < lines.length) {
    const line = lines[i];

    if (/^```/.test(line)) {
      const body: string[] = [];
      i++;
      while (i < lines.length && !/^```/.test(lines[i])) body.push(lines[i++]);
      i++; // the closing fence, or the end
      out.push(<pre key={key++} className="md-code"><code>{body.join('\n')}</code></pre>);
      continue;
    }

    const h = /^(#{1,6})\s+(.*)$/.exec(line);
    if (h) {
      // A report's `#` sits under the page's own headings, so shift down two.
      const level = Math.min(h[1].length + 2, 6);
      const Tag = `h${level}` as 'h3';
      out.push(<Tag key={key++} className="md-h">{inline(h[2])}</Tag>);
      i++;
      continue;
    }

    if (/^\s*([-*]|\d+\.)\s+/.test(line)) {
      const ordered = /^\s*\d+\./.test(line);
      const items: string[] = [];
      while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*([-*]|\d+\.)\s+/, ''));
        i++;
      }
      const List = ordered ? 'ol' : 'ul';
      out.push(
        <List key={key++} className="md-list">
          {items.map((t, n) => <li key={n}>{inline(t)}</li>)}
        </List>,
      );
      continue;
    }

    if (/^>\s?/.test(line)) {
      const body: string[] = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) body.push(lines[i++].replace(/^>\s?/, ''));
      out.push(<blockquote key={key++} className="md-quote">{inline(body.join(' '))}</blockquote>);
      continue;
    }

    if (/^\s*\|/.test(line)) {
      const body: string[] = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) body.push(lines[i++]);
      out.push(<pre key={key++} className="md-code"><code>{body.join('\n')}</code></pre>);
      continue;
    }

    if (!line.trim()) {
      i++;
      continue;
    }

    const para: string[] = [];
    while (i < lines.length && lines[i].trim() && !isBlockStart(lines[i])) para.push(lines[i++]);
    out.push(<p key={key++} className="md-p">{inline(para.join(' '))}</p>);
  }
  return out;
}

/** `code`, **bold** and [text](url) -> text. Everything else is literal. */
function inline(text: string): ReactNode[] {
  const parts: ReactNode[] = [];
  // A URL may carry one level of parentheses: `javascript:alert(1)`.
  const re = /`([^`]+)`|\*\*([^*]+)\*\*|\[([^\]]+)\]\((?:[^()]|\([^()]*\))*\)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  let k = 0;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) parts.push(text.slice(last, m.index));
    if (m[1] !== undefined) parts.push(<code key={k++}>{m[1]}</code>);
    else if (m[2] !== undefined) parts.push(<strong key={k++}>{m[2]}</strong>);
    else parts.push(m[3]);
    last = re.lastIndex;
  }
  if (last < text.length) parts.push(text.slice(last));
  return parts;
}
