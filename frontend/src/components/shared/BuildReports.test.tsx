import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { BuildReports } from './BuildReports';
import { renderPage } from '../../test/harness';
import { api, ApiError } from '../../api/client';

/**
 * The panel costs nothing until opened, shows the report when there is one,
 * and says plainly when a build never wrote the document rather than showing
 * a 404 as an error.
 */
let getReport: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  getReport = vi.spyOn(api, 'getReport');
});

describe('BuildReports', () => {
  it('does not fetch anything while closed', () => {
    renderPage(<BuildReports buildId="b1" />);
    expect(getReport).not.toHaveBeenCalled();
  });

  it('opened by default, it shows the handoff first, rendered', async () => {
    getReport.mockResolvedValue({ name: 'SESSION_CONTEXT', content: '# What is left\n\n- wire the form', truncated: false });
    renderPage(<BuildReports buildId="b1" defaultOpen />);
    expect(await screen.findByRole('heading', { name: 'What is left' })).toBeInTheDocument();
    expect(screen.getByText('wire the form')).toBeInTheDocument();
    expect(getReport).toHaveBeenCalledWith('b1', 'SESSION_CONTEXT');
  });

  it('switches to the build report', async () => {
    getReport.mockImplementation(async (_id: string, name: string) =>
      ({ name, content: `body of ${name}`, truncated: false }));
    renderPage(<BuildReports buildId="b1" defaultOpen />);
    await screen.findByText('body of SESSION_CONTEXT');
    await userEvent.click(screen.getByRole('tab', { name: 'Build report' }));
    expect(await screen.findByText('body of BUILD_REPORT')).toBeInTheDocument();
  });

  it('says a missing document is missing, not an error', async () => {
    getReport.mockRejectedValue(new ApiError(404, 'Report not found'));
    renderPage(<BuildReports buildId="b1" defaultOpen />);
    expect(await screen.findByText('This build did not write this document.')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('a refine opens on the build report it has', async () => {
    getReport.mockImplementation(async (_id: string, name: string) =>
      ({ name, content: `body of ${name}`, truncated: false }));
    renderPage(<BuildReports buildId="b1" defaultOpen isRefine />);
    expect(await screen.findByText('body of BUILD_REPORT')).toBeInTheDocument();
    expect(getReport).not.toHaveBeenCalledWith('b1', 'SESSION_CONTEXT');
  });

  it("a refine's missing handoff points to the build report, and the link switches to it", async () => {
    getReport.mockImplementation(async (_id: string, name: string) => {
      if (name === 'SESSION_CONTEXT') throw new ApiError(404, 'Report not found');
      return { name, content: `body of ${name}`, truncated: false };
    });
    renderPage(<BuildReports buildId="b1" defaultOpen isRefine />);
    await screen.findByText('body of BUILD_REPORT');
    await userEvent.click(screen.getByRole('tab', { name: 'Handoff' }));
    expect(await screen.findByText(/do not write a handoff/)).toBeInTheDocument();
    expect(screen.queryByText('This build did not write this document.')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Build report' }));
    expect(await screen.findByText('body of BUILD_REPORT')).toBeInTheDocument();
  });

  it("a fresh build's missing document keeps the plain wording", async () => {
    getReport.mockRejectedValue(new ApiError(404, 'Report not found'));
    renderPage(<BuildReports buildId="b1" defaultOpen />);
    expect(await screen.findByText('This build did not write this document.')).toBeInTheDocument();
    expect(screen.queryByText(/do not write a handoff/)).toBeNull();
  });

  it('says when a report was cut short', async () => {
    getReport.mockResolvedValue({ name: 'SESSION_CONTEXT', content: 'x', truncated: true });
    renderPage(<BuildReports buildId="b1" defaultOpen />);
    await waitFor(() => expect(screen.getByText(/longer than this page shows/)).toBeInTheDocument());
  });
});
