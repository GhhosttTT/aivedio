import { projectApi } from './client';

export type ProjectWorkspaceData = {
    project: Awaited<ReturnType<typeof projectApi.getProject>>;
    task: Awaited<ReturnType<typeof projectApi.latestTask>>;
    topicBrief?: Awaited<ReturnType<typeof projectApi.topicBrief>>;
    marketSignals?: Awaited<ReturnType<typeof projectApi.marketSignals>>;
    reviews?: Awaited<ReturnType<typeof projectApi.reviews>>;
};

/**
 * Load the data required by the workbench without allowing an optional panel
 * to hide the project and production result when its endpoint is unavailable.
 */
export async function loadProjectWorkspace(id: number): Promise<ProjectWorkspaceData> {
    const [project, task] = await Promise.all([
        projectApi.getProject(id),
        projectApi.latestTask(id),
    ]);

    const [topicBrief, marketSignals, reviews] = await Promise.allSettled([
        projectApi.topicBrief(id),
        projectApi.marketSignals(id),
        projectApi.reviews(id),
    ]);

    return {
        project,
        task,
        ...(topicBrief.status === 'fulfilled' ? {topicBrief: topicBrief.value} : {}),
        ...(marketSignals.status === 'fulfilled' ? {marketSignals: marketSignals.value} : {}),
        ...(reviews.status === 'fulfilled' ? {reviews: reviews.value} : {}),
    };
}
