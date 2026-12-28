import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { ProductionReadinessPanel } from '../../components/ProductionReadinessPanel';
import type { ProductionReadinessReport } from '../client';

describe('reviewer probe', () => {
    it.each([
        [{status: 'skipped'}, '未探测'],
        [{status: 'unavailable', retryable: true}, '暂未确认，稍后重试'],
        [{status: 'unavailable', health: 'unconfirmed'}, '健康状态待核对'],
        [{status: 'invalid_response', health: 'ok'}, '模型列表待核对'],
        [{status: 'model_missing'}, '未列出指定模型'],
        [{status: 'available', health: 'ok'}, '服务正常，视觉推理未验证'],
    ] as const)('separates reviewer health from policy switches (%j)', (probe, message) => {
        const report = {status: 'blocked', checks: {
            reviewer: {configured: true, image_review_required: true, video_review_required: true, probe},
        }} as ProductionReadinessReport;
        const html = renderToStaticMarkup(
            <ProductionReadinessPanel report={report} loading={false} onRefresh={() => {}}/>);
        expect(html).toContain('已开启');
        expect(html).toContain(message);
    });
});
