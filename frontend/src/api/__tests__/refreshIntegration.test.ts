import { beforeEach, describe, expect, it, vi } from 'vitest';

function installBrowserStubs() {
    const storage = new Map<string, string>();
    vi.stubGlobal('localStorage', {
        getItem: (key: string) => storage.get(key) ?? null,
        setItem: (key: string, value: string) => { storage.set(key, String(value)); },
        removeItem: (key: string) => { storage.delete(key); },
        clear: () => { storage.clear(); },
    });
    vi.stubGlobal('window', {
        location: {
            protocol: 'http:',
            hostname: 'localhost',
            href: 'http://localhost/projects',
            pathname: '/projects',
        },
    });
}

async function loadClient() {
    vi.resetModules();
    installBrowserStubs();
    const client = await import('../client');
    const store = await import('../../store/authStore');
    return { ...client, useAuthStore: store.useAuthStore };
}

function unauthorized(config: any) {
    const error: any = new Error('Unauthorized');
    error.config = config;
    error.isAxiosError = true;
    error.response = { status: 401, data: { detail: 'expired' }, headers: {}, config };
    return error;
}

describe('project reads', () => {
    it('coalesces concurrent playback and download links and releases settled reads', async () => {
        const { apiClient, projectApi } = await loadClient();
        const get = vi.spyOn(apiClient, 'get').mockResolvedValue({url: '/media/clip'});
        const urls = await Promise.all([projectApi.mediaUrl(6, 'clip'), projectApi.mediaUrl(6, 'clip', true)]);
        expect(get).toHaveBeenCalledTimes(1);
        expect(urls[0]).not.toContain('download');
        expect(urls[1]).toContain('download=true');
        await projectApi.mediaUrl(6, 'clip');
        expect(get).toHaveBeenCalledTimes(2);
    });

    it('pins media links to the requested take even when the path is shared', async () => {
        const { apiClient, projectApi } = await loadClient();
        const get = vi.spyOn(apiClient, 'get').mockResolvedValue({url: '/media/clip'});
        const first = 'a'.repeat(64);
        const second = 'b'.repeat(64);
        await Promise.all([projectApi.mediaUrl(6, 'clip', false, first),
            projectApi.mediaUrl(6, 'clip', true, first), projectApi.mediaUrl(6, 'clip', false, second)]);
        expect(get).toHaveBeenCalledTimes(2);
        expect(get).toHaveBeenCalledWith('/projects/6/media-url', {params: {path: 'clip', expected_sha256: first}});
        expect(get).toHaveBeenCalledWith('/projects/6/media-url', {params: {path: 'clip', expected_sha256: second}});
    });

    it('retries a short rate limit once for a read and never repeats a submission', async () => {
        const {apiClient} = await loadClient();
        const fail = vi.fn(async (config: any) => {
            throw Object.assign(new Error('busy'), {config, response: {status: 429, data: {retry_after: 0.01}}});
        });
        apiClient.defaults.adapter = fail;
        await expect(apiClient.get('/projects/6')).rejects.toThrow('busy');
        expect(fail).toHaveBeenCalledTimes(2);
        await expect(apiClient.post('/projects/6/produce')).rejects.toThrow('busy');
        expect(fail).toHaveBeenCalledTimes(3);
    });
});

describe('refresh interceptor', () => {
    beforeEach(() => {
        vi.unstubAllGlobals();
    });

    it('refreshes once for concurrent 401s and retries with the new token', async () => {
        const { apiClient, authApi, useAuthStore } = await loadClient();
        useAuthStore.getState().updateTokens('old-access', 'old-refresh');
        const refresh = vi.spyOn(authApi, 'refreshToken').mockResolvedValue({
            access_token: 'new-access',
            refresh_token: 'new-refresh',
        });
        apiClient.defaults.adapter = async (config: any) => {
            if (!String(config.headers?.Authorization || '').includes('new-access')) {
                throw unauthorized(config);
            }
            return { data: { ok: true }, status: 200, statusText: 'OK', headers: {}, config };
        };

        const [first, second] = await Promise.all([
            apiClient.get('/projects'),
            apiClient.get('/projects'),
        ]);

        expect(first).toEqual({ ok: true });
        expect(second).toEqual({ ok: true });
        expect(refresh).toHaveBeenCalledTimes(1);
        expect(useAuthStore.getState().token).toBe('new-access');
    });

    it('logs out once when refresh fails', async () => {
        const { apiClient, authApi, useAuthStore } = await loadClient();
        useAuthStore.getState().updateTokens('old-access', 'old-refresh');
        vi.spyOn(authApi, 'refreshToken').mockRejectedValue(new Error('refresh failed'));
        apiClient.defaults.adapter = async (config: any) => {
            throw unauthorized(config);
        };

        const results = await Promise.allSettled([
            apiClient.get('/projects'),
            apiClient.get('/projects'),
        ]);

        expect(results.every((result) => result.status === 'rejected')).toBe(true);
        expect(useAuthStore.getState().isAuthenticated).toBe(false);
        expect((window.location as any).href).toBe('/login');
    });
});


describe('readiness request lifecycle', () => {
    it('does not retry an aborted old engine check, and sends the new engine options', async () => {
        const {apiClient, projectApi} = await loadClient();
        const controller = new AbortController();
        const fail = vi.fn(async (config: any) => {
            throw Object.assign(new Error('busy'), {config, response: {status:429, data:{retry_after:0.01}}});
        });
        apiClient.defaults.adapter = fail;
        const request = projectApi.productionReadiness(6, true, 'local_comfyui', 'old-model',
            undefined, undefined, undefined, undefined, controller.signal);
        setTimeout(() => controller.abort(), 0);
        await expect(request).rejects.toThrow();
        expect(fail).toHaveBeenCalledTimes(1);
        const success = vi.fn(async (config: any) => ({data:{status:'blocked'}, status:200,
            statusText:'OK', headers:{}, config}));
        apiClient.defaults.adapter = success;
        const result = await projectApi.productionReadiness(6, true, 'local_comfyui', 'new-model');
        expect(result.status).toBe('blocked');
        expect(success).toHaveBeenCalledTimes(1);
        expect(success.mock.calls[0][0].params.model_override).toBe('new-model');
    });
});
