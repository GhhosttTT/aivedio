import { errorText, projectApi } from './client';

export type Preview = Awaited<ReturnType<typeof projectApi.scenePreview>>;

export function retryDelay(error: any, failures: number): number | undefined {
    const status = error?.response?.status;
    if (status === 429) {
        const seconds = Number(error.response.data?.retry_after ?? error.response.headers?.['retry-after']);
        return Number.isFinite(seconds) && seconds > 0 ? seconds * 1000 + 250 : 10000;
    }
    if (status >= 500 || ['ERR_NETWORK', 'ECONNABORTED', 'ETIMEDOUT'].includes(error?.code)) {
        return Math.min(30000, 3000 * 2 ** Math.min(failures, 4));
    }
}

// Only retry reads. Retrying a submission may enqueue another GPU job.
export async function watchPreview(
    projectId: number, number: number, token: string, signal: AbortSignal,
    update: (result: Preview) => void,
) {
    let failures = 0;
    while (!signal.aborted) {
        let delay = 4000;
        try {
            const result = await projectApi.scenePreview(projectId, number, token);
            if (signal.aborted) return;
            failures = 0;
            update(result);
            if (result.status === 'completed' || result.status === 'failed') return;
        } catch (error) {
            if (signal.aborted) return;
            const retry = retryDelay(error, failures++);
            if (retry === undefined) {
                update({status: 'failed', error: errorText(error)});
                return;
            }
            update({status: 'reconnecting'});
            delay = retry;
        }
        await new Promise<void>(resolve => {
            const done = () => {
                clearTimeout(timer);
                signal.removeEventListener('abort', done);
                resolve();
            };
            const timer = setTimeout(done, delay);
            signal.addEventListener('abort', done, {once: true});
        });
    }
}
