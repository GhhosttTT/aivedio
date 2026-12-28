import { AlertTriangle, CheckCircle2, RefreshCw } from 'lucide-react';
import type { VideoEnginePreflight } from '../api/client';

export function VideoEngineStatus({report, loading, error, onRefresh}: {
    error?: string;
    report?: VideoEnginePreflight;
    loading: boolean;
    onRefresh: () => void;
}) {
    const provider = report?.provider;
    const ready = report?.status === 'ready_for_production_video_test';
    const previewOnly = report?.local_model?.profile === 'wan_2_1_i2v_preview'
        && report.workflow?.status === 'ready_for_live_test';
    const title = loading ? '正在检查视频引擎' : error ? '视频引擎检查失败'
        : !report ? '等待视频引擎检查' : ready ? '视频引擎已通过预检'
        : previewOnly ? '当前引擎仅支持本地试拍' : '正式制作受限';
    return <section className={`wb-item ${ready ? '' : 'wb-alert'}`} aria-label="视频引擎状态">
        <div className="wb-row wb-between">
            <div className="wb-row">
                {ready ? <CheckCircle2 size={18} color="#82d6af"/> : <AlertTriangle size={18}/>}
                <strong>{title}</strong>
            </div>
            <button className="wb-icon" type="button" aria-label="刷新视频引擎状态" disabled={loading} onClick={onRefresh}>
                <RefreshCw size={16} className={loading ? 'animate-spin' : ''}/>
            </button>
        </div>
        {error && !loading && <p role="alert">{error} 请刷新引擎状态。</p>}
        {report && <p className="wb-muted">
            {report.local_model?.label && <strong>{report.local_model.label} · </strong>}
            {ready ? '可开始视频测试。整片制作还需通过下方的项目检查。'
                : previewOnly ? '当前工作流可生成单镜头预览，缺少对白口型和表演控制。'
                : report.workflow?.error || '请检查当前工作流和模型配置。'}
        </p>}
        {provider && provider.provider !== 'local_comfyui' && <p className="wb-muted">
            provider: {provider.provider || 'unknown'} · {provider.configuration?.api_format || 'legacy'} · {provider.configuration?.model || 'default'} · {provider.configuration?.resolution || '720p'} · 模式 {provider.configuration?.request_mode || 'reference'}
        </p>}
        {provider?.capabilities && <p className="wb-muted">
            多模态参考 {provider.capabilities.multimodal_references ? '✓' : '—'} ·
            连续镜头末帧 {provider.capabilities.continuity_last_frame ? '✓' : '—'} ·
            首尾帧 {provider.capabilities.first_last_frame ? '✓' : '—'} ·
            参考音频 {provider.capabilities.reference_audio_supported ? '✓' : '—'} ·
            编辑/延长 {provider.capabilities.edit_and_extend ? '✓' : '—'} ·
            原生音频 {provider.capabilities.native_audio ? '✓' : '—'} ·
            多镜头 {provider.capabilities.multi_shot ? '✓' : '—'}
        </p>}
        {provider?.capabilities?.output_artifact_validation !== undefined && <p className="wb-muted">
            {provider.provider === 'local_omni' ? 'LTX-2.5' : 'Ark'} 输出文件校验 {provider.capabilities.output_artifact_validation ? '✓ 已启用' : '— 未启用'}
        </p>}
        {!ready && !previewOnly && report?.action_items?.map((item) => <p key={item} className="wb-muted">{item}</p>)}
        {provider?.warnings?.map((item) => <p key={`provider-warning-${item}`} className="wb-muted">{item}</p>)}
        {provider?.action_items?.map((item) => <p key={`provider-action-${item}`} className="wb-muted">{item}</p>)}
    </section>;
}
