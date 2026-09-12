import { useQuery } from '@tanstack/react-query';
import { api } from '../api/client';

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
    });
}
