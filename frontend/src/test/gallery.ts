import type { GalleryEntry } from '../api/client';

/** A public gallery entry shaped like the API's allowlist, overridable per test. */
export const galleryEntry = (over: Partial<GalleryEntry> = {}): GalleryEntry => ({
  id: 'L1', title: 'Bookmark manager', description: 'Tags and search',
  author: 'Ada', prompt: 'build a bookmark manager', shape: 'web_api+static_frontend',
  published_at: '2026-09-19T10:00:00', version_count: 2, remix_count: 3,
  record: 'ok', badges: [{ check: 'runtime_smoke', status: 'verified', executes: true }],
  ...over,
});
