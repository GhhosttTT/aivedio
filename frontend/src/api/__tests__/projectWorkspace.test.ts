import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
    getProject: vi.fn(),
    latestTask: vi.fn(),
    topicBrief: vi.fn(),
    marketSignals: vi.fn(),
    reviews: vi.fn(),
}));

vi.mock('../client', () => ({projectApi: mocks}));

import { loadProjectWorkspace } from '../projectWorkspace';

describe('loadProjectWorkspace', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        mocks.getProject.mockResolvedValue({id: 5, name: '项目 5'});
        mocks.latestTask.mockResolvedValue({status: 'completed', result: {output_path: 'final.mp4'}});
        mocks.topicBrief.mockResolvedValue({brief: {audience: '职场'}});
        mocks.marketSignals.mockResolvedValue({status: 'passed', score: 5, score_max: 5});
        mocks.reviews.mockResolvedValue({summary: {status: 'ready'}, reports: {}});
    });

    it('keeps core project and completed task when an optional panel fails', async () => {
        mocks.reviews.mockRejectedValue(new Error('review service unavailable'));

        const result = await loadProjectWorkspace(5);

        expect(result.project.id).toBe(5);
        expect(result.task?.result?.output_path).toBe('final.mp4');
        expect(result.topicBrief?.brief.audience).toBe('职场');
        expect(result.reviews).toBeUndefined();
    });

    it('still fails when the project or task core request fails', async () => {
        mocks.getProject.mockRejectedValue(new Error('project not found'));

        await expect(loadProjectWorkspace(5)).rejects.toThrow('project not found');
        expect(mocks.topicBrief).not.toHaveBeenCalled();
    });
});
