import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen } from '@testing-library/react';
import ProjectDetail from './ProjectDetail';
import { renderPage, project } from '../test/harness';
import { api, ApiError } from '../api/client';

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return {
    ...actual,
    useParams: () => ({ id: 'fb3e4b24-5491-4925-bdb2-4a096df4735f' }),
    useNavigate: () => vi.fn(),
  };
});

let getProject: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  getProject = vi.spyOn(api, 'getProject');
});

const detail = (over: Record<string, unknown> = {}) =>
  ({ ...project(), files: ['main.py', 'README.md'], file_count: 2, ...over }) as never;

describe('ProjectDetail', () => {
  describe('page states', () => {
    it('holds space while loading', () => {
      getProject.mockReturnValue(new Promise(() => {}) as never);
      const { container } = renderPage(<ProjectDetail />);
      expect(container.querySelectorAll('.pd-skeleton').length).toBeGreaterThan(0);
    });

    it('explains a missing build and offers a way back', async () => {
      getProject.mockRejectedValue(new ApiError(404, 'Not Found'));
      renderPage(<ProjectDetail />);
      expect(await screen.findByText('Build not found')).toBeInTheDocument();
      expect(screen.getByRole('link', { name: /Back to dashboard/ })).toBeInTheDocument();
    });

    it('a failure that is not a 404 does not claim the build is gone (critique F2)', async () => {
      getProject.mockRejectedValue(new ApiError(500, 'Internal Server Error'));
      renderPage(<ProjectDetail />);
      expect(await screen.findByText('The build could not be loaded')).toBeInTheDocument();
      expect(screen.queryByText('Build not found')).toBeNull();
      expect(screen.getByRole('button', { name: /Try again/ })).toBeInTheDocument();
    });

    it('uses the shared empty-state vocabulary', async () => {
      // `.empty-state` was pruned from globals while this state still used it,
      // so it rendered completely unstyled. See src/test/classes.test.ts.
      getProject.mockRejectedValue(new ApiError(404, 'Not Found'));
      const { container } = renderPage(<ProjectDetail />);
      await screen.findByText('Build not found');
      expect(container.querySelector('.empty')).toBeInTheDocument();
      expect(container.querySelector('.empty__title')).toBeInTheDocument();
    });

    it('renders the report once loaded', async () => {
      getProject.mockResolvedValue(detail());
      renderPage(<ProjectDetail />);
      expect(await screen.findByText('TaskFlow')).toBeInTheDocument();
    });
  });

  describe('scores', () => {
    it('renders all three, each in its native format', async () => {
      getProject.mockResolvedValue(detail({ review_score: 8.4, debug_score: '9/10', test_score: '3/5' }));
      renderPage(<ProjectDetail />);
      await screen.findByText('TaskFlow');
      expect(screen.getByText('8.4')).toBeInTheDocument();
      expect(screen.getByText('9/10')).toBeInTheDocument();
      expect(screen.getByText('3/5')).toBeInTheDocument();
    });

    it('exposes each score as a labelled progress bar', async () => {
      getProject.mockResolvedValue(detail());
      renderPage(<ProjectDetail />);
      await screen.findByText('TaskFlow');
      // "3/5" is 60% — the fraction is interpreted, not truncated to "3".
      expect(screen.getByRole('progressbar', { name: /test/i })).toHaveAttribute('aria-valuenow', '60');
    });

    it('shows an em dash for a score the build never produced', async () => {
      getProject.mockResolvedValue(detail({ test_score: undefined }));
      renderPage(<ProjectDetail />);
      await screen.findByText('TaskFlow');
      expect(screen.getAllByText('—').length).toBeGreaterThan(0);
    });

    it('a refine with no review score says why, instead of a bare dash', async () => {
      getProject.mockResolvedValue(detail({ review_score: undefined, parent_build_id: 'p1' }));
      renderPage(<ProjectDetail />);
      await screen.findByText('TaskFlow');
      expect(screen.getByText(/Not reviewed: changes to an existing build/)).toBeInTheDocument();
    });

    it('a fresh build with no review score shows no refine note', async () => {
      getProject.mockResolvedValue(detail({ review_score: undefined, parent_build_id: null }));
      renderPage(<ProjectDetail />);
      await screen.findByText('TaskFlow');
      expect(screen.queryByText(/Not reviewed/)).toBeNull();
    });

    it('a refine that HAS a review score shows the score, not the note', async () => {
      getProject.mockResolvedValue(detail({ review_score: 7.5, parent_build_id: 'p1' }));
      renderPage(<ProjectDetail />);
      await screen.findByText('TaskFlow');
      expect(screen.getByText('7.5')).toBeInTheDocument();
      expect(screen.queryByText(/Not reviewed/)).toBeNull();
    });
  });

  describe('degraded builds', () => {
    it('surfaces completion_reason for a done_with_context build', async () => {
      getProject.mockResolvedValue(detail({
        status: 'done_with_context',
        completion_reason: 'Daily quota exhausted after step 7',
      }));
      renderPage(<ProjectDetail />);
      expect(await screen.findByText(/Daily quota exhausted after step 7/)).toBeInTheDocument();
    });

    it('still offers the download — the code exists', async () => {
      getProject.mockResolvedValue(detail({ status: 'done_with_context' }));
      renderPage(<ProjectDetail />);
      await screen.findByText('TaskFlow');
      expect(screen.getByRole('button', { name: /Download/i })).toBeInTheDocument();
    });

    it('offers no download for a failed build', async () => {
      getProject.mockResolvedValue(detail({ status: 'failed' }));
      renderPage(<ProjectDetail />);
      await screen.findByText('TaskFlow');
      expect(screen.queryByRole('button', { name: /Download/i })).not.toBeInTheDocument();
    });
  });

  describe('rebuild', () => {
    it('opens the dialog from the toolbar', async () => {
      const { default: userEvent } = await import('@testing-library/user-event');
      getProject.mockResolvedValue(detail());
      const user = userEvent.setup();
      renderPage(<ProjectDetail />);
      await screen.findByText('TaskFlow');

      await user.click(screen.getByRole('button', { name: /Rebuild/i }));
      expect(await screen.findByRole('dialog')).toBeInTheDocument();
    });
  });

  /**
   * 2026-12-15: build ids and raw step records are the operator's. A normal
   * user sees app names, plain paths and one sentence per step; an admin sees
   * everything; and the handoff document stays complete for both.
   */
  describe('what a normal user sees (no build ids, basic logs)', () => {
    const ID8 = 'fb3e4b24';
    const withInternals = (over: Record<string, unknown> = {}) => detail({
      files: [`taskflow_${ID8}/backend/main.py`, `taskflow_${ID8}/README.md`],
      build_steps: [
        { step: 3, name: 'architect', status: 'done', timestamp: '2026-08-20T10:01:00Z',
          data: JSON.stringify({ files_count: 10, root_folder: `taskflow_${ID8}`, elapsed_seconds: 2.1 }) },
        { step: 6, name: 'debugger', status: 'failed', timestamp: '2026-08-20T10:03:00Z',
          data: JSON.stringify({ error_type: 'ImportError',
            error: `bad import in taskflow_${ID8}/backend/main.py`,
            traceback: `Traceback (most recent call last):\n  File "taskflow_${ID8}/x.py"` }) },
      ],
      ...over,
    });

    async function openEveryStep(admin = false) {
      const { default: userEvent } = await import('@testing-library/user-event');
      const user = userEvent.setup();
      const auth = admin
        ? { status: 'authenticated' as const,
            user: { id: 'u-admin', email: 'a@example.com', display_name: null,
                    role: 'admin', email_verified: true } }
        : undefined;
      const view = renderPage(<ProjectDetail />, { auth });
      await screen.findByText('TaskFlow');
      await user.click(screen.getByRole('button', { name: /Step logs/ }));
      for (const name of [/architect/, /debugger/]) {
        await user.click(await screen.findByRole('button', { name }));
      }
      return view;
    }

    it('shows no build id anywhere, and one plain sentence per step', async () => {
      getProject.mockResolvedValue(withInternals());
      const { container } = await openEveryStep();
      expect(await screen.findByText('Designed 10 files.')).toBeInTheDocument();
      expect(screen.getByText('ImportError: bad import in taskflow/backend/main.py')).toBeInTheDocument();
      expect(container.textContent).not.toContain(ID8);
      expect(container.textContent).not.toContain('Traceback');
      expect(container.querySelector('.logrow__pre')).toBeNull();
      // The file list still names every file, without the id.
      expect(container.textContent).toContain('taskflow/backend/');
    });

    it('an admin still sees the raw record and the id', async () => {
      getProject.mockResolvedValue(withInternals());
      const { container } = await openEveryStep(true);
      expect(container.querySelector('.logrow__pre')).not.toBeNull();
      expect(container.textContent).toContain('Traceback');
      expect(container.textContent).toContain(`taskflow_${ID8}`);
    });

    it('the handoff document is not filtered, but the banner is', async () => {
      vi.spyOn(api, 'getReport').mockResolvedValue({
        name: 'SESSION_CONTEXT', truncated: false,
        content: `# Handoff\n\nSee taskflow_${ID8}/backend/main.py`,
      } as never);
      getProject.mockResolvedValue(withInternals({
        status: 'done_with_context',
        completion_reason: `1 issue left in taskflow_${ID8}/backend/main.py.`,
      }));
      renderPage(<ProjectDetail />);
      expect(await screen.findByText(/1 issue left in taskflow\/backend\/main\.py\./)).toBeInTheDocument();
      // The Reports panel opens by default for this status, on the full text.
      expect(await screen.findByText(new RegExp(`taskflow_${ID8}/backend/main\\.py`))).toBeInTheDocument();
    });
  });
});
