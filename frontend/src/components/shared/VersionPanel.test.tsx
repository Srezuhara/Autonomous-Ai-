import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { VersionPanel } from './VersionPanel';
import { renderPage } from '../../test/harness';
import { api } from '../../api/client';
import type { ProjectVersion, VersionTimeline } from '../../api/client';

const navigate = vi.fn();

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return { ...actual, useNavigate: () => navigate };
});

let getVersions: ReturnType<typeof vi.spyOn>;
let refineProject: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  navigate.mockReset();
  getVersions = vi.spyOn(api, 'getVersions');
  refineProject = vi.spyOn(api, 'refineProject');
});

const version = (over: Partial<ProjectVersion> = {}): ProjectVersion => ({
  build_id: 'v1',
  version: 1,
  parent_build_id: null,
  change_request: null,
  status: 'done',
  created_at: '2026-09-18T10:00:00',
  is_current: true,
  regressed: false,
  ...over,
});

const timeline = (versions: ProjectVersion[]): VersionTimeline => ({
  project_id: 'lineage-1',
  current_build_id: versions.find(v => v.is_current)?.build_id ?? null,
  root_build_id: versions[0]?.build_id ?? null,
  version_count: versions.length,
  versions,
});

describe('VersionPanel', () => {
  describe('the timeline', () => {
    it('lists every version, newest first', async () => {
      getVersions.mockResolvedValue(timeline([
        version(),
        version({ build_id: 'v2', version: 2, is_current: false,
                  change_request: 'add tag filtering' }),
      ]) as never);
      const { container } = renderPage(<VersionPanel buildId="v1" />);

      await screen.findByText('Version 2');
      const numbers = [...container.querySelectorAll('.version-timeline__number')]
        .map(n => n.textContent);
      expect(numbers).toEqual(['Version 2', 'Version 1']);
    });

    it('links each version to its real project page', async () => {
      /* This linked to `/project/<id>` (singular) — a route that does not
         exist — so every "Open this version" landed on the 404 page. */
      getVersions.mockResolvedValue(timeline([
        version(),
        version({ build_id: 'v2', version: 2, is_current: false,
                  change_request: 'add tag filtering' }),
      ]) as never);
      renderPage(<VersionPanel buildId="v1" />);
      const links = await screen.findAllByRole('link', { name: 'Open this version' });
      expect(links.map(a => a.getAttribute('href')))
        .toEqual(['/projects/v2', '/projects/v1']);
    });

    it('shows each version’s change request', async () => {
      getVersions.mockResolvedValue(timeline([
        version(),
        version({ build_id: 'v2', version: 2, is_current: false,
                  change_request: 'add tag filtering' }),
      ]) as never);
      renderPage(<VersionPanel buildId="v1" />);
      expect(await screen.findByText(/add tag filtering/)).toBeInTheDocument();
    });

    it('calls the first version the original build, not an empty request', async () => {
      getVersions.mockResolvedValue(timeline([version()]) as never);
      renderPage(<VersionPanel buildId="v1" />);
      expect(await screen.findByText('The original build')).toBeInTheDocument();
    });

    /*
      "Current" comes from the server's `is_current`, never from the highest
      version number. The regression gate decides which version a visitor is
      shown, so a NEWER version that regressed is not current — and a panel
      that derived the badge from the number would contradict the gate on
      exactly the builds where it matters most.
    */
    it('badges the version the server says is current, not the newest', async () => {
      getVersions.mockResolvedValue(timeline([
        version({ build_id: 'v1', version: 1, is_current: true }),
        version({ build_id: 'v2', version: 2, is_current: false,
                  regressed: true, change_request: 'broke it' }),
      ]) as never);
      const { container } = renderPage(<VersionPanel buildId="v1" />);

      await screen.findByText('Version 2');
      const items = [...container.querySelectorAll('.version-timeline__item')];
      expect(items[0].className).not.toContain('is-current');   // v2, newest
      expect(items[1].className).toContain('is-current');       // v1
      expect(screen.getByText('Current')).toBeInTheDocument();
    });

    it('shows a regressed version rather than hiding it, and says why', async () => {
      getVersions.mockResolvedValue(timeline([
        version(),
        version({ build_id: 'v2', version: 2, is_current: false,
                  regressed: true, change_request: 'broke it' }),
      ]) as never);
      renderPage(<VersionPanel buildId="v1" />);

      expect(await screen.findByText('Regressed')).toBeInTheDocument();
      expect(screen.getByText(/previous one is still current/)).toBeInTheDocument();
    });

    it('explains a history it could not load instead of rendering nothing', async () => {
      getVersions.mockRejectedValue(new Error('500'));
      renderPage(<VersionPanel buildId="v1" />);
      expect(await screen.findByText(/could not be loaded/)).toBeInTheDocument();
    });
  });

  describe('the refine box', () => {
    it('will not submit an empty request', async () => {
      getVersions.mockResolvedValue(timeline([version()]) as never);
      renderPage(<VersionPanel buildId="v1" />);
      await screen.findByText('Version 1');
      expect(screen.getByRole('button', { name: /Refine/ })).toBeDisabled();
    });

    it('sends the request and follows the new build', async () => {
      getVersions.mockResolvedValue(timeline([version()]) as never);
      refineProject.mockResolvedValue({
        build_id: 'v2', parent_build_id: 'v1', status: 'queued',
        change_request: 'add tag filtering', status_url: '/jobs/v2/status',
      } as never);
      renderPage(<VersionPanel buildId="v1" />);
      await screen.findByText('Version 1');

      await userEvent.type(screen.getByLabelText(/What should be different/),
                           'add tag filtering');
      await userEvent.click(screen.getByRole('button', { name: /Refine/ }));

      await waitFor(() =>
        expect(refineProject).toHaveBeenCalledWith('v1', 'add tag filtering'));
      await waitFor(() => expect(navigate).toHaveBeenCalledWith('/build/v2'));
    });

    /*
      A failed refine has to change something on screen. An unguarded `await`
      throws an unhandled rejection, nothing happens, and the user is left
      looking at a box they just submitted with no idea whether it worked —
      the defect `ProjectDetail.handleDelete` records in its own comment.
    */
    it('shows an error when the refine cannot be started', async () => {
      getVersions.mockResolvedValue(timeline([version()]) as never);
      refineProject.mockRejectedValue(new Error('That version is still building.'));
      renderPage(<VersionPanel buildId="v1" />);
      await screen.findByText('Version 1');

      await userEvent.type(screen.getByLabelText(/What should be different/), 'go');
      await userEvent.click(screen.getByRole('button', { name: /Refine/ }));

      expect(await screen.findByRole('alert')).toHaveTextContent(/still building/);
      expect(navigate).not.toHaveBeenCalled();
    });

    it('re-enables the button after a failure, so it can be retried', async () => {
      getVersions.mockResolvedValue(timeline([version()]) as never);
      refineProject.mockRejectedValue(new Error('nope'));
      renderPage(<VersionPanel buildId="v1" />);
      await screen.findByText('Version 1');

      await userEvent.type(screen.getByLabelText(/What should be different/), 'go');
      await userEvent.click(screen.getByRole('button', { name: /Refine/ }));

      await screen.findByRole('alert');
      expect(screen.getByRole('button', { name: /Refine/ })).toBeEnabled();
    });

    it('tells the user the current version cannot be damaged', async () => {
      getVersions.mockResolvedValue(timeline([version()]) as never);
      renderPage(<VersionPanel buildId="v1" />);
      expect(await screen.findByText(/copied, never edited/)).toBeInTheDocument();
    });
  });
});
