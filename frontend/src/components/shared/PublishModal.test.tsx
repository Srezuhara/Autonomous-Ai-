import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { PublishModal } from './PublishModal';
import { renderPage } from '../../test/harness';
import { api, ApiError } from '../../api/client';
import type { Publication } from '../../api/client';

let publish: ReturnType<typeof vi.spyOn>;
let unpublish: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  publish = vi.spyOn(api, 'publishBuild');
  unpublish = vi.spyOn(api, 'unpublishBuild');
});

const pub = (over: Partial<Publication> = {}): Publication => ({
  lineage_id: 'L1', published: false, published_build_id: null,
  this_build_is_published: false, published_at: null, title: '', description: '',
  ...over,
});

function open(publication = pub(), onChanged = vi.fn()) {
  renderPage(<PublishModal isOpen onClose={vi.fn()} buildId="B1"
    publication={publication} onChanged={onChanged} defaultTitle="TaskFlow" />);
  return onChanged;
}

describe('PublishModal', () => {
  it('cannot publish until the owner acknowledges the prompt goes public', async () => {
    open();
    const btn = screen.getByRole('button', { name: /^Publish$/ }) as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
    await userEvent.click(screen.getByRole('checkbox'));
    expect(btn.disabled).toBe(false);
  });

  it('sends the title, description and acknowledgement', async () => {
    publish.mockResolvedValue(pub({ published: true, this_build_is_published: true }) as never);
    const onChanged = open();
    expect(screen.getByDisplayValue('TaskFlow')).toBeTruthy();
    await userEvent.click(screen.getByRole('checkbox'));
    await userEvent.click(screen.getByRole('button', { name: /^Publish$/ }));
    await waitFor(() => expect(publish).toHaveBeenCalledWith('B1', {
      title: 'TaskFlow', description: '', acknowledge_prompt_public: true }));
    expect(onChanged).toHaveBeenCalled();
  });

  it('lists secret-scan findings as file:line, with only the masked preview', async () => {
    publish.mockRejectedValue(new ApiError(422, 'secrets_found', undefined, {
      code: 'secrets_found', message: 'This project contains what look like secrets.',
      findings: [{ where: 'backend/config.py', line: 3, kind: 'groq_key', preview: 'gsk_…****' }],
    }) as never);
    open();
    await userEvent.click(screen.getByRole('checkbox'));
    await userEvent.click(screen.getByRole('button', { name: /^Publish$/ }));
    await screen.findByText('backend/config.py:3');
    expect(screen.getByText(/Groq API key/)).toBeTruthy();
    expect(screen.getByText('gsk_…****')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toMatch(/look like secrets/);
  });

  it('offers Unpublish only when published', async () => {
    unpublish.mockResolvedValue(pub() as never);
    open(pub({ published: true, this_build_is_published: true, title: 'T' }));
    await userEvent.click(screen.getByRole('button', { name: /Unpublish/ }));
    await waitFor(() => expect(unpublish).toHaveBeenCalledWith('B1'));
  });

  it('has no Unpublish when not published', () => {
    open();
    expect(screen.queryByRole('button', { name: /Unpublish/ })).toBeNull();
  });
});
