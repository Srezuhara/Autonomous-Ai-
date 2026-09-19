import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import Explore, { shapeLabel } from './Explore';
import { renderPage } from '../test/harness';
import { galleryEntry as entry } from '../test/gallery';
import { api } from '../api/client';
import type { GalleryEntry, GalleryList } from '../api/client';

let listGallery: ReturnType<typeof vi.spyOn>;
beforeEach(() => { listGallery = vi.spyOn(api, 'listGallery'); });

const list = (entries: GalleryEntry[], total = entries.length): GalleryList =>
  ({ total, page: 1, page_size: 24, entries });

describe('Explore', () => {
  it('renders for a SIGNED-OUT visitor, with a sign-in link back here', async () => {
    listGallery.mockResolvedValue(list([entry()]) as never);
    renderPage(<Explore />, { route: '/explore', auth: { status: 'anonymous', user: null } });
    await screen.findByText('Bookmark manager');
    const signIn = screen.getByRole('link', { name: 'Sign in' });
    expect(signIn.getAttribute('href')).toBe('/login?next=%2Fexplore');
  });

  it('links each card to its detail page and shows the author', async () => {
    listGallery.mockResolvedValue(list([entry()]) as never);
    renderPage(<Explore />, { route: '/explore' });
    const card = await screen.findByRole('link', { name: /Bookmark manager/ });
    expect(card.getAttribute('href')).toBe('/explore/L1');
    expect(screen.getByText('by Ada')).toBeTruthy();
  });

  it('shows the server total, not the page length', async () => {
    listGallery.mockResolvedValue(list([entry()], 57) as never);
    renderPage(<Explore />, { route: '/explore' });
    await screen.findByText('57 projects');
    expect(screen.getByText('Page 1 of 3')).toBeTruthy();
  });

  it('a filter goes into the query and back to page 1', async () => {
    listGallery.mockResolvedValue(list([entry()], 57) as never);
    renderPage(<Explore />, { route: '/explore?page=2' });
    await screen.findByText('Bookmark manager');
    expect(listGallery).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 2, shape: '', verified: false, sort: 'newest' }));
    await userEvent.click(screen.getByRole('button', { name: 'CLI tools' }));
    await waitFor(() => expect(listGallery).toHaveBeenLastCalledWith(
      expect.objectContaining({ shape: 'cli', page: 1 })));
    await userEvent.click(screen.getByRole('button', { name: /Verified by running/ }));
    await waitFor(() => expect(listGallery).toHaveBeenLastCalledWith(
      expect.objectContaining({ verified: true })));
  });

  it('says when nothing matches the filters', async () => {
    listGallery.mockResolvedValue(list([]) as never);
    renderPage(<Explore />, { route: '/explore?shape=cli' });
    await screen.findByText('No published project matches these filters.');
  });

  it('names combined shapes in words', () => {
    expect(shapeLabel('web_api+static_frontend')).toBe('Web API + Web page');
    expect(shapeLabel('cli')).toBe('CLI');
  });
});
