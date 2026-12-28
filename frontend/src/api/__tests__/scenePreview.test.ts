import { afterEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({scenePreview: vi.fn(), startScenePreview: vi.fn()}));
vi.mock('../client', () => ({projectApi: api, errorText: () => 'expired'}));
import { watchPreview } from '../scenePreview';

describe('preview status recovery', () => {
    afterEach(() => { vi.useRealTimers(); vi.resetAllMocks(); });

    it('honors Retry-After and recovers a dropped connection without resubmitting', async () => {
        vi.useFakeTimers();
        api.scenePreview.mockRejectedValueOnce({response: {status: 429, headers: {'retry-after': '9'}}})
            .mockRejectedValueOnce({code: 'ERR_NETWORK'})
            .mockResolvedValueOnce({status: 'completed', video_path: 'preview.mp4'});
        const update = vi.fn();
        const done = watchPreview(6, 1, 'job', new AbortController().signal, update);
        await vi.advanceTimersByTimeAsync(9000);
        expect(api.scenePreview).toHaveBeenCalledTimes(1);
        await vi.runAllTimersAsync();
        await done;
        expect(api.scenePreview.mock.calls).toEqual(Array(3).fill([6, 1, 'job']));
        expect(api.startScenePreview).not.toHaveBeenCalled();
        expect(update.mock.calls.map(([r]) => r.status)).toEqual(['reconnecting', 'reconnecting', 'completed']);
    });

    it('stops immediately on an expired preview', async () => {
        api.scenePreview.mockRejectedValueOnce({response: {status: 404}});
        const update = vi.fn();
        await watchPreview(6, 1, 'job', new AbortController().signal, update);
        expect(update).toHaveBeenCalledWith({status: 'failed', error: 'expired'});
    });

    it('preserves a rejected take without resubmitting it', async () => {
        const failure = {status: 'failed', error: 'bad take', take_rejected: true};
        api.scenePreview.mockResolvedValueOnce(failure);
        const update = vi.fn();
        await watchPreview(6, 1, 'job', new AbortController().signal, update);
        expect(update).toHaveBeenCalledWith(failure);
        expect(api.scenePreview).toHaveBeenCalledTimes(1);
        expect(api.startScenePreview).not.toHaveBeenCalled();
    });

    it('ignores a late result when navigating away', async () => {
        const controller = new AbortController();
        const update = vi.fn();
        api.scenePreview.mockResolvedValueOnce({status: 'completed'});
        const done = watchPreview(6, 1, 'job', controller.signal, update);
        controller.abort();
        await done;
        expect(update).not.toHaveBeenCalled();
    });
});
