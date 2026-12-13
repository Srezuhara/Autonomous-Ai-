import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Routes, Route } from 'react-router-dom';
import ExploreDetail from './ExploreDetail';
import { renderPage, TEST_USER } from '../test/harness';
import { galleryEntry as entry } from '../test/gallery';
import { api, ApiError } from '../api/client';
import type { AuthState } from '../auth/useAuth';

const navigate = vi.fn();
vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return { ...actual, useNavigate: () => navigate };
});

let getEntry: ReturnType<typeof vi.spyOn>;
let remix: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  navigate.mockReset();
  getEntry = vi.spyOn(api, 'getGalleryEntry');
  remix = vi.spyOn(api, 'remixEntry');
});

const page = (auth?: Partial<AuthState>) => renderPage(
  <Routes><Route path="/explore/:id" element={<ExploreDetail />} /></Routes>,
  { route: '/explore/L1', auth });

describe('ExploreDetail', () => {
  it('Remix sends a signed-out visitor to sign in, and back here after', async () => {
    getEntry.mockResolvedValue(entry() as never);
    page({ status: 'anonymous', user: null });
    await userEvent.click(await screen.findByRole('button', { name: /Remix/ }));
    expect(navigate).toHaveBeenCalledWith('/login?next=%2Fexplore%2FL1');
    expect(remix).not.toHaveBeenCalled();
  });

  it('Remix sends a user with no working key to key setup', async () => {
    getEntry.mockResolvedValue(entry() as never);
    page({ status: 'authenticated',
           user: { ...TEST_USER, groq_key: { required: true, ready: false } } as never });
    await userEvent.click(await screen.findByRole('button', { name: /Remix/ }));
    expect(navigate).toHaveBeenCalledWith('/setup-key?next=%2Fexplore%2FL1');
    expect(remix).not.toHaveBeenCalled();
  });

  it('Remix copies it and opens the copy with the refine box focused', async () => {
    getEntry.mockResolvedValue(entry() as never);
    remix.mockResolvedValue({ build_id: 'NEW', status: 'queued', status_url: '' } as never);
    page();
    await userEvent.click(await screen.findByRole('button', { name: /Remix/ }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith('/projects/NEW#refine-request'));
    expect(remix).toHaveBeenCalledWith('L1');
  });

  it('a key revoked since the page loaded goes to key setup', async () => {
    getEntry.mockResolvedValue(entry() as never);
    remix.mockRejectedValue(new ApiError(403, 'groq_key_invalid') as never);
    page();
    await userEvent.click(await screen.findByRole('button', { name: /Remix/ }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith('/setup-key?next=%2Fexplore%2FL1'));
  });

  it('shows the prompt, the author and the badges', async () => {
    getEntry.mockResolvedValue(entry() as never);
    page();
    await screen.findByText('build a bookmark manager');
    expect(screen.getByText('by Ada')).toBeTruthy();
    expect(screen.getByText('Starts and answers')).toBeTruthy();
  });

  it('a private or unknown project reads as not found', async () => {
    getEntry.mockRejectedValue(new ApiError(404, 'Not Found') as never);
    page({ status: 'anonymous', user: null });
    await screen.findByText(/not published, or never existed/);
  });
});
