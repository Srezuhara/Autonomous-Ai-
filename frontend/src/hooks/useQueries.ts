import { useQuery } from '@tanstack/react-query';
import { api, isTerminal } from '../api/client';
import type { GalleryQuery } from '../api/client';

export function useBuilds(status?: string, { enabled = true }: { enabled?: boolean } = {}) {
    return useQuery({
        queryKey: ['projects', status],
        queryFn: () => api.listProjects(50, 0, status),
        refetchInterval: 10000, // Poll every 10s for updates
        enabled,
    });
}

/** The signed-in user's own stats (login required since Phase 28). */
export function useStats() {
    return useQuery({
        queryKey: ['stats'],
        queryFn: () => api.getStats(),
        refetchInterval: 30000,
    });
}

/** Platform-wide aggregates for the public landing page. No login. */
export function usePublicStats() {
    return useQuery({
        queryKey: ['stats', 'public'],
        queryFn: () => api.getPublicStats(),
        refetchInterval: 60000,
    });
}

export function useDailyStats(days = 14) {
    return useQuery({
        queryKey: ['stats', 'daily', days],
        queryFn: () => api.getDailyStats(days),
    });
}

export function useProjectDetail(id: string | undefined) {
    return useQuery({
        queryKey: ['project', id],
        queryFn: () => id ? api.getProject(id) : Promise.reject("No ID"),
        enabled: !!id,
        // Phase 32: a remix lands here while its re-verification is still
        // running, so a page opened on an unfinished build keeps asking until
        // the build has an answer. A finished build is never re-fetched.
        refetchInterval: query => {
            const status = query.state.data?.status;
            return status && !isTerminal(status) ? 3000 : false;
        },
    });
}

// ── The public gallery (Phase 32) ──────────────────────────────────────────────

/** Public: works signed out. Keyed on the whole query, so each filter caches. */
export function useGallery(q: GalleryQuery) {
    return useQuery({
        queryKey: ['gallery', q.shape ?? '', !!q.verified, q.sort ?? 'newest', q.page ?? 1],
        queryFn: () => api.listGallery(q),
    });
}

export function useGalleryEntry(id: string | undefined) {
    return useQuery({
        queryKey: ['gallery', 'entry', id],
        queryFn: () => id ? api.getGalleryEntry(id) : Promise.reject('No ID'),
        enabled: !!id,
        // A 404 is an answer (private or never existed), not a blip to retry.
        retry: false,
    });
}
