import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import Legal from './Legal';
import { DRAFT, LEGAL_DOCS } from './documents';

/**
 * The legal pages are drafts until the operator reviews them. Two things must
 * hold: a draft SAYS it is a draft, and a document cannot be marked final
 * while it still has a bracketed value nobody filled in ("[operator name]").
 */
const renderDoc = (doc: keyof typeof LEGAL_DOCS) =>
  render(<MemoryRouter><Legal doc={doc} /></MemoryRouter>);

describe('legal pages', () => {
  it.each(['terms', 'privacy', 'aup'] as const)('%s renders its title and every section', doc => {
    renderDoc(doc);
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent(LEGAL_DOCS[doc].title);
    expect(screen.getAllByRole('heading', { level: 2 })).toHaveLength(LEGAL_DOCS[doc].sections.length);
  });

  it('says it is a draft while it is one', () => {
    renderDoc('terms');
    if (DRAFT) expect(screen.getByRole('note')).toHaveTextContent('Draft, pending review');
    else expect(screen.queryByRole('note')).toBeNull();
  });

  it('cannot be marked final with a placeholder still in it', () => {
    const text = JSON.stringify(LEGAL_DOCS);
    const placeholders = text.match(/\[[a-z][^\]]*\]/g) ?? [];
    if (!DRAFT) expect(placeholders).toEqual([]);
    else expect(placeholders.length).toBeGreaterThan(0);
  });

  it('never tells the user the app keeps things in their browser storage', () => {
    // It does not (the access token is in memory by design); a privacy notice
    // that says otherwise is wrong about the product.
    expect(JSON.stringify(LEGAL_DOCS.privacy)).not.toMatch(/keeps small preferences/);
  });
});
