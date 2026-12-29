import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ArrowLeft, FileText, Users, Activity, ShieldCheck, Play, RefreshCw, Film, Download, SlidersHorizontal, Target } from 'lucide-react';
import { projectApi, errorText, ProductionTask } from '../api/client';
import type { Project } from '../types';
import { ScriptPreview } from '../components/ScriptPreview';
import { ProductionProgress } from '../components/ProductionProgress';
import { ReviewPanel } from '../components/ReviewPanel';
import { VideoEngineStatus } from '../components/VideoEngineStatus';
import { ProductionReadinessPanel } from '../components/ProductionReadinessPanel';
import CharacterManager from './CharacterManager';
import type { GenerationReviewResponse, ProductionReadinessReport } from '../api/client';
import { useWebSocket } from '../hooks/useWebSocket';
import { applyTaskProgress } from '../api/taskProgress';
import { defaultOmniOptions, resolveProductionOptions } from '../utils/productionOptions';
import { createSingleFlight } from '../api/singleFlight';
import { loadProjectWorkspace } from '../api/projectWorkspace';

export function ProjectDetail() {
    const {id} = useParams();
    const [project, setProject] = useState<Project | null>(null);
    const [task, setTask] = useState<ProductionTask | null>(null);
    const [tab, setTab] = useState('script');
    const [busy, setBusy] = useState('');
    const [error, setError] = useState('');
    const [loading, setLoading] = useState(true);
    const [readiness, setReadiness] = useState<ProductionReadinessReport | null>(null);
    const [readinessError, setReadinessError] = useState('');
    const [readinessLoading, setReadinessLoading] = useState(false);
    const [reviewSummary, setReviewSummary] = useState<GenerationReviewResponse | null>(null);
    const [deliveryUrl, setDeliveryUrl] = useState('');
    const [deliveryFiles, setDeliveryFiles] = useState<string[]>([]);
    const [topicBrief, setTopicBrief] = useState({audience: '', platform: '', genre: '', hook_type: '', region: '', policy_notes: ''});
    const [marketEvidence, setMarketEvidence] = useState({comparables: '', differentiation: '', success_metric: '', notes: ''});
    const [marketScore, setMarketScore] = useState<{status: string; score: number; score_max: number; recommendations?: string[]}>({status: 'missing', score: 0, score_max: 5});
    const [assetNotes, setAssetNotes] = useState('');
    const [stylePrompt, setStylePrompt] = useState('');
    const [styleNegativePrompt, setStyleNegativePrompt] = useState('');
    const [platformExports, setPlatformExports] = useState<Record<string, {url: string; width: number; height: number; fps: number; technicalStatus?: string}>>({});
    const [options, setOptions] = useState({num_scenes: 16, num_characters: 2, style: '现代都市'});
    const [savedOptions, setProductionOptions] = useState({provider: '', request_mode: 'reference', multi_shot: true, sequence_level_multi_shot: false, native_audio: true, draft: false, model: '', resolution: '1080p', output_format: 'mp4', return_last_frame: true, camera_fixed: false, watermark: false, duration_seconds: null as number | null, add_bgm: false, bgm_path: null as string | null, bgm_volume: 0.3});
    const [omniOptions, setOmniOptions] = useState(defaultOmniOptions);
    const [defaultProvider, setDefaultProvider] = useState('');
    const useControlledShots = (savedOptions.provider || defaultProvider) === 'local_comfyui'
        && !!project?.scenes?.some(scene => scene.shot_spec?.motion_tracks?.length || scene.shot_spec?.union_control);
    const {productionOptions, useOmni} = resolveProductionOptions(savedOptions, defaultProvider, omniOptions, useControlledShots);
    const readinessVersion = useRef(0);
    const readinessAbort = useRef<AbortController>();
    const [readinessRevision, setReadinessRevision] = useState(0);
    const styleProject = useRef<string>();
    const musicInput = useRef<HTMLInputElement>(null);
    const [bgmName, setBgmName] = useState('');
    const {isConnected: progressSocketConnected, latestMessage} = useWebSocket(id || '');
    // LLM streaming emits progress every ~2s; a full reload fetches six
    // endpoints, so coalesce those refreshes instead of firing each time.
    const lastProgressReloadRef = useRef(0);
    const readinessRequestMode = productionOptions.multi_shot
        && ['reference', 'reference_to_video'].includes(productionOptions.request_mode)
        ? 'multi_shot'
        : productionOptions.request_mode;
    const invalidateReadiness = useCallback(() => {
        readinessVersion.current += 1;
        readinessAbort.current?.abort();
    }, []);
    const refreshReadiness = useCallback(async () => {
        if (!id) return;
        readinessAbort.current?.abort();
        const controller = new AbortController();
        readinessAbort.current = controller;
        const version = ++readinessVersion.current;
        setReadinessError('');
        setReadinessLoading(true);
        try {
            const ready = await projectApi.productionReadiness(Number(id), true, productionOptions.provider || undefined, productionOptions.model || undefined, readinessRequestMode || undefined, productionOptions.resolution || undefined, productionOptions.output_format || undefined, productionOptions.duration_seconds, controller.signal);
            if (version !== readinessVersion.current) return;
            if (!productionOptions.provider) {
                setDefaultProvider(ready.checks?.video_engine?.provider?.provider || '');
            }
            setReadiness(ready);
            const visualStyleManifest = (ready.checks as any)?.visual_style?.manifest;
            if (styleProject.current !== id) {
                // Engine changes must not discard unsaved style notes.
                setStylePrompt(String(visualStyleManifest?.style_prompt || ''));
                setStyleNegativePrompt(String(visualStyleManifest?.negative_prompt || ''));
                setAssetNotes(String(visualStyleManifest?.notes || ''));
                styleProject.current = id;
            }
        } catch(e) {
            if (version === readinessVersion.current) {
                setReadiness(null);
                setReadinessError(errorText(e));
            }
        } finally {
            if (version === readinessVersion.current) setReadinessLoading(false);
        }
    }, [id, productionOptions.provider, productionOptions.model, readinessRequestMode, productionOptions.resolution, productionOptions.output_format, productionOptions.duration_seconds]);
    const loadWorkspace = useMemo(() => createSingleFlight(() => loadProjectWorkspace(Number(id))), [id]);
    const reloadWorkspace = useCallback(async (checkReadiness: boolean) => {
        if (checkReadiness) {
            invalidateReadiness();
            setReadiness(null);
            setReadinessLoading(false);
        }
        try {
            const workspace = await loadWorkspace();
            setProject(workspace.project);
            if (checkReadiness) setReadinessRevision(value => value + 1);
            setTask(workspace.task);
            if (workspace.reviews) setReviewSummary(workspace.reviews);
            if (workspace.topicBrief) setTopicBrief(current => ({...current, ...(workspace.topicBrief?.brief || {})}));
            if (workspace.marketSignals) {
                setMarketScore(workspace.marketSignals);
                setMarketEvidence(current => ({
                    ...current,
                    comparables: (workspace.marketSignals?.evidence?.comparables || []).map((item: any) => [item.title, item.platform, item.genre, item.signal].filter(Boolean).join(' | ')).join('\n'),
                    differentiation: workspace.marketSignals?.evidence?.differentiation || '',
                    success_metric: workspace.marketSignals?.evidence?.success_metric || '',
                    notes: workspace.marketSignals?.evidence?.notes || '',
                }));
            }
            setError('');
        } catch(e) { setError(errorText(e)); }
        finally { setLoading(false); }
    }, [loadWorkspace, invalidateReadiness]);
    const reload = useCallback(() => reloadWorkspace(true), [reloadWorkspace]);
    const reloadProgress = useCallback(() => reloadWorkspace(false), [reloadWorkspace]);
    useEffect(() => { void reload(); }, [reload]);
    useEffect(() => {
        if (!latestMessage) return;
        if (latestMessage.type === 'status_update' || latestMessage.type === 'progress_update') {
            setTask(current => applyTaskProgress(current, latestMessage));
            if (['completed', 'failed', 'cancelled'].includes(latestMessage.status || '')) void reload();
            return;
        }
        if (![
            'progress', 'completion', 'error',
            'script_generation_start', 'script_generation_complete', 'script_generation_error',
        ].includes(latestMessage.type)) return;
        if (latestMessage.type === 'progress') {
            const now = Date.now();
            if (now - lastProgressReloadRef.current < 15000) return;
            lastProgressReloadRef.current = now;
            void reloadProgress();
            return;
        }
        void reload();
    }, [latestMessage, reload, reloadProgress]);
    useEffect(() => {
        if (project?.status !== 'in_production') return;
        let disposed = false;
        let pending = false;
        let lastFull = Date.now();
        const timer = window.setInterval(async () => {
            if (document.hidden || pending) return;
            pending = true;
            try {
                const current = await projectApi.latestTask(Number(id));
                if (disposed) return;
                if (current) setTask(current);
                const terminal = current && ['completed', 'failed', 'cancelled'].includes(current.status);
                if (Date.now() - lastFull >= 30000 || terminal) {
                    lastFull = Date.now();
                    await (terminal ? reload() : reloadProgress());
                }
            } catch {
                // Keep the last known progress. The next tick retries the lightweight read.
            } finally {
                pending = false;
            }
        }, progressSocketConnected ? 10000 : 3000);
        return () => { disposed = true; window.clearInterval(timer); };
    }, [id, project?.status, progressSocketConnected, reload, reloadProgress]);
    const run = async (operation: string) => {
        if (!project || busy) return;
        setBusy(operation); setError('');
        try {
            if (operation === '剧本生成与情节复审') {
                // 确保空字符串转为undefined
                const theme = project.theme?.trim() || undefined;
                const outline = project.outline?.trim() || undefined;
                await projectApi.generateScript(Number(id), {...options, theme, outline});
            } else if (operation === '按故事房建议重写剧本') {
                await projectApi.repairScript(Number(id));
                setTab('script');
            } else if (operation === '审批当前故事房版本') {
                await projectApi.approveStoryRoom(Number(id), '工作台确认当前故事房版本');
            } else if (operation === '提升 Draft 正式片') {
                await projectApi.promoteDrafts(Number(id));
                setTab('production');
            } else if (operation === '导出交付包') {
                const exported = await projectApi.deliveryPackage(Number(id));
                const verification = await projectApi.verifyDeliveryPackage(Number(id));
                if (verification.status !== 'passed') throw new Error('交付包校验未通过');
                setDeliveryUrl(await projectApi.mediaUrl(Number(id), exported.package_path, true));
                setDeliveryFiles((exported.files || []).map(file => file.path));
            } else if (operation === '保存选题定位') {
                await projectApi.updateTopicBrief(Number(id), topicBrief);
            } else if (operation === '保存市场证据') {
                const comparables = marketEvidence.comparables.split('\n').map(line => {
                    const [title, platform, genre, signal] = line.split('|').map(item => item.trim());
                    return {title, platform, genre, signal};
                }).filter(item => item.title);
                await projectApi.updateMarketSignals(Number(id), {comparables, differentiation: marketEvidence.differentiation, success_metric: marketEvidence.success_metric, notes: marketEvidence.notes});
            } else if (operation === '冻结空间计划') {
                await projectApi.freezeSpatialPlan(Number(id), assetNotes);
            } else if (operation === '冻结连续性资产') {
                await projectApi.freezeContinuityAssets(Number(id), assetNotes);
            } else if (operation === '冻结视觉风格') {
                await projectApi.freezeVisualStyle(Number(id), {
                    style_prompt: stylePrompt,
                    negative_prompt: styleNegativePrompt,
                    notes: assetNotes,
                });
            } else if (operation.startsWith('导出平台:')) {
                const preset = operation.split(':')[1];
                const exported = await projectApi.platformExport(Number(id), preset);
                const url = await projectApi.mediaUrl(Number(id), exported.output_path, true);
                setPlatformExports(current => ({...current, [preset]: {
                    url,
                    width: exported.width,
                    height: exported.height,
                    fps: exported.fps,
                    technicalStatus: exported.technical_metrics?.status,
                }}));
            } else {
                await projectApi.startProduction(Number(id), {
                    ...productionOptions,
                    resolution: productionOptions.resolution || undefined,
                });
                setTab('production');
            }
            await reload();
        } catch(e) { setError(errorText(e)); }
        finally { setBusy(''); }
    };
    const executeReadinessAction = async (action: string) => {
        if (locked) return;
        const automaticRepairActions = new Set([
            'lower_motion_and_regenerate_video',
            'regenerate_video_with_performance_direction',
            'refine_video_commercial_aesthetic',
            'refine_final_composition_finish',
        ]);
        if (automaticRepairActions.has(action)) {
            setBusy('提交自动视频返修'); setError('');
            try {
                const result = await projectApi.runAutoRepairQueue(Number(id), {max_actions: 5, action});
                await reload();
                if (result.status === 'no_auto_actions') {
                    setError(action === 'refine_final_composition_finish'
                        ? '当前项目没有可执行的最终成片返修；请先完成最终合成审核。'
                        : '当前项目没有匹配该动作的可执行分镜返修；请先完成项目级视频审核或选择具体分镜。');
                } else if (result.status === 'manual_review_required') {
                    setError('该动作已达到自动返修预算上限，请先完成人工审核后再继续。');
                } else {
                    setError(`已提交 ${result.submitted.length} 个自动视频返修动作，跳过 ${result.skipped.length} 个。`);
                }
            } catch(e) { setError(errorText(e)); }
            finally { setBusy(''); }
            return;
        }
        if (action === 'refreeze_spatial_plan') {
            await run('冻结空间计划');
            return;
        }
        if (action === 'freeze_continuity_assets') {
            await run('冻结连续性资产');
            return;
        }
        if (action === 'fix_workflow_profile') {
            setBusy('冻结 Workflow Profile'); setError('');
            try {
                await projectApi.freezeWorkflowProfile({provider: productionOptions.provider || undefined, notes: assetNotes});
                await reload();
            } catch(e) { setError(errorText(e)); }
                finally { setBusy(''); }
            return;
        }
        if (action === 'rewrite_short_drama_story_rhythm') {
            await run('按故事房建议重写剧本');
            return;
        }
        if (action === 'compile_shot_execution_contracts') {
            setBusy('编译镜头执行合同'); setError('');
            try {
                const result = await projectApi.compileShotContracts(Number(id));
                setError(result.changed_count
                    ? `已补齐 ${result.changed_count} 个分镜合同；受影响镜头的旧视频已失效。`
                    : '所有分镜合同已经完整。');
                await reload();
            } catch(e) { setError(errorText(e)); }
            finally { setBusy(''); }
        }
    };
    const decomposeScene = async (sceneNumber: number) => {
        if (locked) return;
        const confirmed = window.confirm(
            `将分镜 ${sceneNumber} 拆成多个原子镜头，并重排后续时间轴。受影响镜头的旧图片、音频和视频会失效。是否继续？`,
        );
        if (!confirmed) return;
        setBusy(`拆解分镜 ${sceneNumber}`); setError('');
        try {
            const result = await projectApi.decomposeScene(Number(id), sceneNumber, false);
            setError(`分镜 ${sceneNumber} 已拆成 ${result.atomic_shots.length} 个覆盖镜头。`);
            setTab('script');
            await reload();
        } catch(e) { setError(errorText(e)); }
        finally { setBusy(''); }
    };
    const uploadBgm = async (file: File) => {
        setBusy('上传 BGM'); setError('');
        try {
            const uploaded = await projectApi.uploadBgm(Number(id), file);
            setProductionOptions(current => ({...current, add_bgm: true, bgm_path: uploaded.bgm_path}));
            setBgmName(uploaded.filename);
        } catch(e) { setError(errorText(e)); }
        finally { setBusy(''); }
    };
    const workspaceProjectId = project?.id;
    useEffect(() => {
        // Engine/edit/terminal refreshes invalidate; progress-only objects do not.
        setReadiness(null);
        setReadinessLoading(false);
        if (workspaceProjectId === Number(id)) void refreshReadiness();
        return invalidateReadiness;
    }, [workspaceProjectId, readinessRevision, id, refreshReadiness, invalidateReadiness]);
    if (loading) return <main className="workbench" role="status">项目加载中</main>;
    if (!project) return <main className="workbench"><Link to="/projects">返回项目</Link><p role="alert" className="wb-alert">{error || '项目不存在'}</p><button className="wb-button" onClick={reload}>重试</button></main>;
    const productionBlocked = !readiness || readiness.status !== 'ready';
    const productionBlockedTitle = !readiness ? '生产就绪检查未完成' : readiness.status === 'needs_review' ? '先处理生产复查项' : '先处理生产就绪阻断项';
    const deliveryReady = reviewSummary?.summary?.status === 'ready'
        && readiness?.delivery_evidence?.status === 'ready';
    const deliveryTitle = !reviewSummary
        ? '最终审核状态尚未加载'
        : reviewSummary.summary?.status !== 'ready'
            ? '最终审核未 ready：请完成抽帧、基线对比和人工终审'
            : readiness?.delivery_evidence?.status !== 'ready'
                ? '生产启动证据缺失或无效：请通过生产门禁重新生成'
                : deliveryReady
            ? '导出已通过审核的交付包'
                : '交付证据尚未就绪';
    const locked = Boolean(busy) || project.status === 'in_production';
    const draftEvidenceMissing = project.draft_missing_scenes || [];
    const draftExpiredScenes = project.draft_expired_scenes || [];
    const draftPromotionBlocked = locked || !project.draft_ready || draftExpiredScenes.length > 0 || (project.status === 'completed' && Boolean(project.final_video_path));
    const draftPromotionTitle = project.status === 'in_production'
        ? '项目正在制作，请等待当前任务结束'
        : project.status === 'completed' && project.final_video_path
            ? '项目已完成，不能重复提升 Draft'
            : draftExpiredScenes.length
                ? `Draft 已过期（分镜：${draftExpiredScenes.join('、')}），请重新生成`
            : draftEvidenceMissing.length
                ? `缺少可提升的 Seedance Draft（分镜：${draftEvidenceMissing.join('、')}）`
            : '将已生成 Draft 提升为正式片';
    const providerPreflight = readiness?.checks?.video_engine?.provider;
    const activeEngine = productionOptions.provider || defaultProvider;
    const localEngine = activeEngine === 'local_comfyui';
    const localInfo = readiness?.checks.video_engine?.local_model;
    const defaultLabel = ({local_comfyui: '本地 ComfyUI', local_omni: '本地 LTX-2.5', seedance_api: 'Seedance / Ark', http_video_api: '兼容视频网关'} as Record<string,string>)[defaultProvider] || '系统设置';
    const selectedSeedance = productionOptions.provider === 'seedance_api'
        || (!productionOptions.provider && providerPreflight?.provider === 'seedance_api');
    const nativeArk = selectedSeedance && providerPreflight?.checks?.native_ark_format === true;
    const configuredModel = String(providerPreflight?.configuration?.model || '').toLowerCase();
    const selectedModel = String(productionOptions.model || configuredModel).toLowerCase();
    const seedance25 = ['2.5', '2-5', '2_5'].some(token => selectedModel.includes(token));
    const seedance10 = ['1.0', '1-0'].some(token => selectedModel.includes(token));
    const seedance20 = ['2.0', '2-0'].some(token => selectedModel.includes(token));
    const seedance20Limited = seedance20 && (selectedModel.includes('fast') || selectedModel.includes('mini'));
    const nativeSeedanceNon25 = nativeArk && !seedance25;
    const providerCapabilities = providerPreflight?.capabilities || {};
    const fallbackModelOptions = [
        {id: 'doubao-seedance-2-5-260628', label: 'Seedance 2.5'},
        {id: 'doubao-seedance-2-0-260128', label: 'Seedance 2.0'},
        {id: 'doubao-seedance-2-0-fast-260128', label: 'Seedance 2.0 Fast'},
        {id: 'doubao-seedance-2-0-mini-260128', label: 'Seedance 2.0 Mini'},
        {id: 'doubao-seedance-1-0-pro-250528', label: 'Seedance 1.0 Pro'},
        {id: 'doubao-seedance-1-0-pro-fast-251015', label: 'Seedance 1.0 Pro Fast'},
    ];
    const modelOptions = Array.isArray(providerCapabilities.available_models)
        ? providerCapabilities.available_models.filter((item): item is {id: string; label: string} => (
            Boolean(item)
            && typeof item === 'object'
            && typeof item.id === 'string'
            && typeof item.label === 'string'
        ))
        : fallbackModelOptions;
    const capabilityResolutions = Array.isArray(providerCapabilities.supported_resolutions)
        ? providerCapabilities.supported_resolutions.map(String)
        : [];
    const selectedSupportedResolutions = nativeArk && capabilityResolutions.length
        ? capabilityResolutions
        : seedance25
        ? ['480p', '720p', '1080p']
        : seedance20Limited
            ? ['480p', '720p']
            : seedance10
                ? ['480p', '720p', '1080p']
                : ['480p', '720p', '1080p', '4k'];
    const capabilityMinDuration = Number(providerCapabilities.duration_min_seconds);
    const capabilityMaxDuration = Number(providerCapabilities.duration_max_seconds);
    const minimumDuration = nativeArk && Number.isFinite(capabilityMinDuration)
        ? capabilityMinDuration
        : (seedance25 && ['edit', 'extend'].includes(productionOptions.request_mode) ? 4 : seedance20 ? 4 : (seedance25 || seedance10) ? 2 : 4);
    const maximumDuration = nativeArk && Number.isFinite(capabilityMaxDuration)
        ? capabilityMaxDuration
        : (seedance25 ? 30 : seedance10 ? 12 : 15);
    const supportsAutoMode = nativeArk && typeof providerCapabilities.supports_auto_mode === 'boolean'
        ? providerCapabilities.supports_auto_mode
        : seedance25;
    const supportsDraft = nativeArk && typeof providerCapabilities.supports_draft === 'boolean'
        ? providerCapabilities.supports_draft
        : seedance25;
    const supportsMov = nativeArk && typeof providerCapabilities.supports_mov === 'boolean'
        ? providerCapabilities.supports_mov
        : seedance25;
    const supportsEdit = nativeArk && typeof providerCapabilities.supports_edit === 'boolean'
        ? providerCapabilities.supports_edit
        : !seedance10;
    const supportsExtend = nativeArk && typeof providerCapabilities.supports_extend === 'boolean'
        ? providerCapabilities.supports_extend
        : !seedance10;
    const supportsFirstFrame = !nativeArk || seedance10 || seedance25;
    const supportsFirstLastFrame = !nativeArk || providerCapabilities.first_last_frame === true;
    const durationIsAutomatic = ['edit', 'extend'].includes(productionOptions.request_mode);
    const durationChoices = [2, 5, 10, 12, 15, 30];
    const durationIsSupported = (seconds: number) => (
        !nativeArk
        || durationIsAutomatic
        || (seconds >= minimumDuration && seconds <= maximumDuration)
    );
    const productionOptionIssue = nativeArk && selectedSeedance
        ? selectedModel && !selectedSupportedResolutions.includes(productionOptions.resolution)
            ? `${selectedModel} 不支持 ${productionOptions.resolution}，可用：${selectedSupportedResolutions.join('、')}`
            : productionOptions.request_mode === 'auto' && !supportsAutoMode
                ? `原生自动识别任务类型仅支持 Seedance 2.5，当前模型为 ${selectedModel}`
                : productionOptions.request_mode === 'first_frame' && !supportsFirstFrame
                    ? `原生显式首帧模式仅支持 Seedance 1.0 或 2.5，当前模型为 ${selectedModel}`
                    : productionOptions.request_mode === 'first_last_frame' && !supportsFirstLastFrame
                        ? `当前模型不支持原生首尾帧模式：${selectedModel}`
                    : ['first_frame', 'first_last_frame'].includes(productionOptions.request_mode) && seedance25 && !productionOptions.draft
                        ? 'Seedance 2.5 首帧/首尾帧模式必须先生成 Draft，再提升正式片'
            : seedance10 && ['edit', 'extend'].includes(productionOptions.request_mode)
                ? `原生 ${selectedModel} 不支持${productionOptions.request_mode === 'edit' ? '编辑' : '延长'}任务，请使用 Seedance 2.0 或 2.5`
                : productionOptions.duration_seconds !== null
                    && (productionOptions.duration_seconds < minimumDuration
                        || productionOptions.duration_seconds > maximumDuration)
                    ? `${selectedModel} 单镜头时长必须在 ${minimumDuration}–${maximumDuration} 秒之间`
                    : ''
        : '';
    const setModel = (model: string) => {
        const normalized = (model || configuredModel).toLowerCase();
        const nextIs25 = ['2.5', '2-5', '2_5'].some(token => normalized.includes(token));
        const nextIs10 = ['1.0', '1-0'].some(token => normalized.includes(token));
        const nextIs20 = ['2.0', '2-0'].some(token => normalized.includes(token));
        const nextIs20Limited = nextIs20 && (normalized.includes('fast') || normalized.includes('mini'));
        const nextSupportedResolutions = nextIs25
            ? ['480p', '720p', '1080p']
            : nextIs20Limited
                ? ['480p', '720p']
                : nextIs10
                    ? ['480p', '720p', '1080p']
                    : ['480p', '720p', '1080p', '4k'];
        const nextIsNon25 = nativeArk && !nextIs25;
        const nextSupportsAuto = nextIs25;
        const nextSupportsEdit = !nextIs10;
        const nextSupportsExtend = !nextIs10;
        const nextSupportsFirstFrame = nextIs10 || nextIs25;
        const nextSupportsFirstLastFrame = !nativeArk || nextIs25 || nextIs20 || (nextIs10 && !normalized.includes('fast'));
        const nextMode = nativeArk && (
            (productionOptions.request_mode === 'auto' && !nextSupportsAuto)
            || (productionOptions.request_mode === 'edit' && !nextSupportsEdit)
            || (productionOptions.request_mode === 'extend' && !nextSupportsExtend)
            || (productionOptions.request_mode === 'first_frame' && !nextSupportsFirstFrame)
            || (productionOptions.request_mode === 'first_last_frame' && !nextSupportsFirstLastFrame)
        ) ? 'reference' : productionOptions.request_mode;
        const nextMinimumDuration = nextIs25 && ['edit', 'extend'].includes(nextMode)
            ? 4
            : nextIs20
                ? 4
                : (nextIs25 || nextIs10)
                    ? 2
                    : 4;
        const nextMaximumDuration = nextIs25 ? 30 : nextIs10 ? 12 : 15;
        setProductionOptions(current => ({
            ...current,
            model,
            request_mode: nextMode,
            resolution: nativeArk && !nextSupportedResolutions.includes(current.resolution)
                ? nextSupportedResolutions[nextSupportedResolutions.length - 1]
                : current.resolution,
            output_format: nextIsNon25 && current.output_format === 'mov' ? 'mp4' : current.output_format,
            draft: nextIsNon25 ? false : current.draft,
            duration_seconds: current.duration_seconds !== null
                && (current.duration_seconds < nextMinimumDuration || current.duration_seconds > nextMaximumDuration)
                ? null
                : current.duration_seconds,
        }));
    };
    const setRequestMode = (request_mode: string) => setProductionOptions(current => ({
        ...current,
        request_mode,
        sequence_level_multi_shot: request_mode === 'multi_shot' && current.sequence_level_multi_shot,
        duration_seconds: ['edit', 'extend'].includes(request_mode) ? null : current.duration_seconds,
        multi_shot: request_mode === 'multi_shot' ? true : ['edit', 'extend', 'auto', 'first_frame', 'first_last_frame'].includes(request_mode) ? false : current.multi_shot,
        draft: ['first_frame', 'first_last_frame'].includes(request_mode) && seedance25 ? true : current.draft,
        resolution: (
            nativeArk
            && current.resolution === '4k'
        ) ? '1080p' : current.resolution,
        output_format: nativeSeedanceNon25 && current.output_format === 'mov' ? 'mp4' : current.output_format,
    }));
    const setProvider = (provider: string) => setProductionOptions(current => ({
        ...current,
        provider,
        resolution: provider === 'seedance_api' && nativeArk && current.resolution === '4k' ? '1080p' : current.resolution,
        output_format: provider === 'seedance_api' && nativeSeedanceNon25 && current.output_format === 'mov' ? 'mp4' : current.output_format,
    }));
    return <main className="workbench">
        <Link to="/projects" className="wb-row wb-muted"><ArrowLeft size={16}/>项目列表</Link>
        <header className="wb-row wb-between" style={{marginTop: 18}}>
            <div><h1>{project.name}</h1><p className="wb-muted">{project.theme || project.description || '短剧项目'} · {project.scenes?.length || 0} 个分镜</p></div>
            <div className="wb-row">
                <button className="wb-icon" title="刷新项目" aria-label="刷新项目" onClick={reload}><RefreshCw size={17}/></button>
                <Link className="wb-button" to={`/projects/${id}/previews`}><Film size={17}/>本地试拍</Link>
                {project.final_video_path && <Link className="wb-button" to={`/projects/${id}/video`}><Film size={17}/>查看成片</Link>}
                <button className="wb-button" onClick={()=>setTab('settings')}><SlidersHorizontal size={16}/>制作设置</button>
                <button className="wb-button primary" disabled={locked || !project.scenes?.length || productionBlocked || Boolean(productionOptionIssue)} title={productionOptionIssue || (productionBlocked ? productionBlockedTitle : '开始制作')} onClick={() => run('提交制作')}><Play size={17}/>开始制作</button>
            </div>
        </header>
        {error && <p role="alert" className="wb-alert">{error}</p>}
        {busy && <p role="status" className="wb-alert"><RefreshCw size={15} className="inline animate-spin"/> {busy}进行中</p>}
        <nav className="wb-tabs" role="tablist" aria-label="项目工作区">
            {([['brief','选题定位',Target], ['script','剧本分镜',FileText], ['characters','角色与风格',Users],
                ['settings','制作设置',SlidersHorizontal], ['production','制作进度',Activity],
                ['review','质量审核',ShieldCheck], ['delivery','成片交付',Download]] as const).map(([key,label,Icon]) =>
                <button key={key} role="tab" aria-selected={tab === key} onClick={()=>setTab(key)}>
                    <Icon size={16}/>{label}
                </button>)}
        </nav>
        {tab === 'brief' && <>
            <section className="wb-item" aria-label="选题定位">
                <div className="wb-row wb-between"><strong>选题定位锁</strong><span className="wb-muted">让剧本、镜头和审核共享同一商业目标</span></div>
                <div className="wb-fields">
                    <label>目标受众<input disabled={locked} value={topicBrief.audience} onChange={e => setTopicBrief({...topicBrief, audience: e.target.value})} placeholder="如：18–35 岁女性"/></label>
                    <label>发布平台<input disabled={locked} value={topicBrief.platform} onChange={e => setTopicBrief({...topicBrief, platform: e.target.value})} placeholder="如：抖音竖屏"/></label>
                    <label>类型<input disabled={locked} value={topicBrief.genre} onChange={e => setTopicBrief({...topicBrief, genre: e.target.value})} placeholder="如：都市悬疑"/></label>
                    <label>开场钩子<input disabled={locked} value={topicBrief.hook_type} onChange={e => setTopicBrief({...topicBrief, hook_type: e.target.value})} placeholder="如：秘密曝光"/></label>
                    <label>地区/语言<input disabled={locked} value={topicBrief.region} onChange={e => setTopicBrief({...topicBrief, region: e.target.value})} placeholder="如：中国大陆 / 中文"/></label>
                    <label>合规/品牌约束<input disabled={locked} value={topicBrief.policy_notes} onChange={e => setTopicBrief({...topicBrief, policy_notes: e.target.value})} placeholder="可选"/></label>
                </div>
                <button className="wb-button" disabled={locked || Object.entries(topicBrief).some(([key, value]) => key !== 'policy_notes' && !value.trim())} onClick={() => run('保存选题定位')}>保存选题定位</button>
            </section>
            <section className="wb-item" aria-label="市场证据包">
                <div className="wb-row wb-between"><strong>市场证据包</strong><span className={`wb-badge ${marketScore.status === 'passed' ? 'success' : ''}`}>评分 {marketScore.score}/{marketScore.score_max} · {marketScore.status}</span></div>
                <p className="wb-muted">记录可比作品和差异化依据，帮助脚本与视觉生成保持商业定位；这不是爆款预测。</p>
                <div className="wb-fields">
                    <label>可比作品（作品名 | 平台 | 类型 | 表现信号）<textarea disabled={locked} value={marketEvidence.comparables} onChange={e => setMarketEvidence({...marketEvidence, comparables: e.target.value})} placeholder={'如：对照剧 A | 抖音 | 都市复仇 | 完播率 38%\n对照剧 B | 抖音 | 悬疑 | 评论率 9%'} rows={3}/></label>
                    <label>差异化定位<textarea disabled={locked} value={marketEvidence.differentiation} onChange={e => setMarketEvidence({...marketEvidence, differentiation: e.target.value})} placeholder="首分钟证据钩子、角色视角或情绪差异" rows={3}/></label>
                    <label>成功指标<input disabled={locked} value={marketEvidence.success_metric} onChange={e => setMarketEvidence({...marketEvidence, success_metric: e.target.value})} placeholder="如：前五集完播率达到 35%"/></label>
                    <label>复盘备注<input disabled={locked} value={marketEvidence.notes} onChange={e => setMarketEvidence({...marketEvidence, notes: e.target.value})} placeholder="可选：来源、时间窗口、样本量"/></label>
                </div>
                {marketScore.recommendations?.length ? <div className="wb-muted">下一步：{marketScore.recommendations.slice(0, 2).join('；')}</div> : null}
                <button className="wb-button" disabled={locked || !marketEvidence.comparables.trim()} onClick={() => run('保存市场证据')}>保存市场证据</button>
            </section>
        </>}
        {tab === 'characters' && <>
            <CharacterManager projectId={Number(id)} locked={locked}/>
            <section className="wb-item" aria-label="连续性资产锁">
                <div className="wb-row wb-between">
                    <div>
                        <strong>连续性资产锁</strong>
                        <p className="wb-muted">冻结空间走位、连续性资产和视觉风格后，后续镜头会使用同一套控制约束。</p>
                    </div>
                    <span className="wb-badge">
                        空间：{readiness?.checks.spatial_continuity?.asset_pack?.status || '未冻结'} · 状态：{readiness?.checks.continuity_assets?.status || '未配置'} · 风格：{readiness?.checks.visual_style?.status || '未冻结'}
                    </span>
                </div>
                <label>审核备注<input disabled={locked} value={assetNotes} onChange={e => setAssetNotes(e.target.value)} placeholder="可选：记录机位、色调和连续性审核结论" /></label>
                <div className="wb-fields">
                    <label>统一风格正向约束<textarea disabled={locked} value={stylePrompt} onChange={e => setStylePrompt(e.target.value)} placeholder="如：写实短剧、自然肤质、统一 35mm 电影感、柔和侧光" rows={2}/></label>
                    <label>统一风格负向约束<textarea disabled={locked} value={styleNegativePrompt} onChange={e => setStyleNegativePrompt(e.target.value)} placeholder="如：卡通感、塑料皮肤、过度锐化、随机色调、文字水印" rows={2}/></label>
                </div>
                <div className="wb-row">
                    <button className="wb-button" disabled={locked || !project.scenes?.length} onClick={() => run('冻结空间计划')}>冻结空间计划</button>
                    <button className="wb-button" disabled={locked || !project.scenes?.length} onClick={() => run('冻结连续性资产')}>冻结连续性资产</button>
                    <button className="wb-button" disabled={locked || !project.scenes?.length} onClick={() => run('冻结视觉风格')}>冻结视觉风格</button>
                </div>
            </section>
        </>}
        {tab === 'settings' && <>
            <section className="wb-item video-config" aria-label="本次视频生成配置">
                <div className="wb-row wb-between"><h3>视频生成设置</h3><span className="wb-muted">仅对本次制作生效</span></div>
                <div className="vc-settings">
                    <label>视频引擎<select disabled={locked} value={productionOptions.provider} onChange={e => setProvider(e.target.value)}>
                        <option value="">{defaultLabel}（默认）</option><option value="seedance_api">Seedance / Ark</option><option value="http_video_api">兼容视频网关</option><option value="local_comfyui">本地 ComfyUI</option>
                        <option value="local_omni">vLLM-Omni / LTX-2.5</option>
                    </select></label>
                    {!activeEngine ? <span className="wb-muted">正在读取默认引擎…</span> : localEngine ? <>
                        <div>视频模型<strong>{localInfo?.label || (readinessLoading ? '读取中…' : '查看引擎检查结果')}</strong></div>
                        <div>生成方式<strong>{useControlledShots ? '按运动轨迹逐镜生成' : '按分镜关键帧逐镜生成'}</strong></div>
                        <div>生成分辨率<strong>{localInfo?.width && localInfo.height ? localInfo.width+' × '+localInfo.height : '跟随本机工作流'}</strong></div>
                        <div>单镜头时长<strong>跟随分镜和对白</strong></div>
                        <div>视频格式<strong>MP4{localInfo?.model_fps ? ' · '+localInfo.model_fps+' 帧/秒' : ''}</strong></div>
                    </> : useOmni ? <><label>输出分辨率<select disabled={locked} value={omniOptions.resolution} onChange={e => setOmniOptions({...omniOptions, resolution: e.target.value})}>
                            <option value="480p">480p</option><option value="720p">720p</option><option value="1080p">1080p</option>
                        </select></label>
                        <label>单镜头时长<select disabled={locked} value={omniOptions.duration_seconds ?? ''} onChange={e => setOmniOptions({...omniOptions, duration_seconds: e.target.value ? Number(e.target.value) : null})}>
                            <option value="">自动按分镜/对白</option>
                            {durationChoices.map(seconds => <option key={seconds} value={seconds}>{seconds} 秒</option>)}
                        </select></label>
                        </> : <>
                        {selectedSeedance && <label>视频模型<select disabled={locked} value={productionOptions.model} onChange={e => setModel(e.target.value)}>
                            <option value="">{configuredModel || '使用引擎默认模型'}</option>{modelOptions.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
                        </select></label>}
                        <label>任务模式<select disabled={locked} value={productionOptions.request_mode} onChange={e => setRequestMode(e.target.value)}><option value="reference">按参考图生成</option><option value="first_frame" disabled={nativeArk && !supportsFirstFrame}>指定首帧{nativeArk && !supportsFirstFrame ? '（当前模型不支持）' : ''}</option><option value="first_last_frame" disabled={nativeArk && !supportsFirstLastFrame}>指定首尾帧{nativeArk && !supportsFirstLastFrame ? '（当前模型不支持）' : ''}</option><option value="auto" disabled={nativeArk && !supportsAutoMode}>自动识别任务类型 / Ark 2.5</option><option value="reference_to_video">参考生视频 / 兼容网关</option><option value="multi_shot">多镜头 2.5</option><option value="edit" disabled={nativeArk && !supportsEdit}>视频编辑{nativeArk && !supportsEdit ? '（当前模型不支持）' : ''}</option><option value="extend" disabled={nativeArk && !supportsExtend}>视频延长{nativeArk && !supportsExtend ? '（当前模型不支持）' : ''}</option></select></label>
                        <label>输出分辨率<select disabled={locked} value={productionOptions.resolution} onChange={e => setProductionOptions({...productionOptions, resolution: e.target.value})}><option value="480p" disabled={nativeArk && !selectedSupportedResolutions.includes('480p')}>480p</option><option value="720p" disabled={nativeArk && !selectedSupportedResolutions.includes('720p')}>720p</option><option value="1080p" disabled={nativeArk && !selectedSupportedResolutions.includes('1080p')}>1080p{nativeArk && !selectedSupportedResolutions.includes('1080p') ? '（当前模型不支持）' : ''}</option><option value="4k" disabled={nativeArk && !selectedSupportedResolutions.includes('4k')}>4K{nativeArk && !selectedSupportedResolutions.includes('4k') ? '（当前模型不支持）' : ''}</option></select></label><label>单镜头时长<select disabled={locked || durationIsAutomatic} value={productionOptions.duration_seconds ?? ''} onChange={e => setProductionOptions({...productionOptions, duration_seconds: e.target.value ? Number(e.target.value) : null})}><option value="">{durationIsAutomatic ? '按输入视频自动保持（-1）' : '自动按分镜/对白'}</option>{durationChoices.map(seconds => <option key={seconds} value={seconds} disabled={!durationIsSupported(seconds)}>{seconds} 秒{!durationIsSupported(seconds) ? '（当前模型范围 ' + minimumDuration + '–' + maximumDuration + ' 秒）' : ''}</option>)}</select></label><label>输出格式<select disabled={locked} value={productionOptions.output_format} onChange={e => setProductionOptions({...productionOptions, output_format: e.target.value})}><option value="mp4">MP4</option><option value="mov" disabled={nativeArk && !supportsMov}>MOV{nativeArk && !supportsMov ? '（当前模型不支持）' : ''}</option></select></label>
                    </>}
                </div>
                {activeEngine && !localEngine && <div className="vc-block">
                    <h4>镜头与声音</h4>
                    <div className="vc-checks">{useOmni ? <label className="wb-check"><input type="checkbox" disabled={locked} checked={omniOptions.native_audio} onChange={e => setOmniOptions({...omniOptions, native_audio: e.target.checked})}/><span>保留模型原声<small>使用视频自带的声音</small></span></label> : <>
                        <label className="wb-check"><input type="checkbox" disabled={locked} checked={productionOptions.native_audio} onChange={e => setProductionOptions({...productionOptions, native_audio: e.target.checked})}/><span>生成原声<small>由视频模型生成声音</small></span></label>
                        <label className="wb-check"><input type="checkbox" disabled={locked} checked={productionOptions.camera_fixed} onChange={e => setProductionOptions({...productionOptions, camera_fixed: e.target.checked})}/><span>固定机位<small>保持拍摄角度不变</small></span></label>
                        <label className="wb-check"><input type="checkbox" disabled={locked} checked={productionOptions.return_last_frame} onChange={e => setProductionOptions({...productionOptions, return_last_frame: e.target.checked})}/><span>保留末帧<small>用于衔接下一镜</small></span></label>
                        <label className="wb-check"><input type="checkbox" disabled={locked} checked={productionOptions.watermark} onChange={e => setProductionOptions({...productionOptions, watermark: e.target.checked})}/><span>添加水印<small>在输出视频中显示水印</small></span></label>
                        {['reference','reference_to_video'].includes(productionOptions.request_mode) && <label className="wb-check"><input type="checkbox" disabled={locked} checked={productionOptions.multi_shot} onChange={e => setProductionOptions({...productionOptions, multi_shot: e.target.checked})}/><span>多镜头生成<small>关联前后分镜的内容</small></span></label>}
                        {productionOptions.request_mode === 'multi_shot' && <label className="wb-check"><input type="checkbox" disabled={locked || productionOptions.request_mode !== 'multi_shot'} checked={productionOptions.sequence_level_multi_shot} onChange={e => setProductionOptions({...productionOptions, sequence_level_multi_shot: e.target.checked})}/><span>连续生成 30 秒<small>按时间轴拆分回各个分镜</small></span></label>}
                        {selectedSeedance && (!nativeArk || supportsDraft) && <label className="wb-check"><input type="checkbox" disabled={locked || (nativeArk && !supportsDraft)} checked={productionOptions.draft} onChange={e => setProductionOptions({...productionOptions, draft: e.target.checked})}/><span>先生成样片<small>确认效果后再生成正式片</small></span></label>}
                    </>}</div>
                </div>}
                <div className="vc-block">
                    <div className="wb-row wb-between">
                        <div><h4>背景音乐</h4><span className="wb-muted">{bgmName || '未添加，可选上传音频文件'}</span></div>
                        <button className="wb-button" disabled={locked} onClick={() => musicInput.current?.click()}>{bgmName ? '更换音乐' : '上传音乐'}</button>
                        <input hidden ref={musicInput} type="file" accept="audio/mpeg,audio/wav,audio/mp4,audio/aac,audio/ogg" disabled={locked} onChange={e => { const file = e.target.files?.[0]; e.target.value = ''; if (file) void uploadBgm(file); }}/>
                    </div>
                    {productionOptions.bgm_path && <div className="wb-row vc-volume">
                        <label className="wb-check"><input type="checkbox" disabled={locked || !productionOptions.bgm_path} checked={productionOptions.add_bgm} onChange={e => setProductionOptions({...savedOptions, add_bgm: e.target.checked})}/><span>使用背景音乐<small>对白时自动降低音量</small></span></label>
                        {productionOptions.add_bgm && <label>音量<input type="range" min="0" max="1" step="0.05" disabled={locked} value={productionOptions.bgm_volume} onChange={e => setProductionOptions({...savedOptions, bgm_volume: Number(e.target.value)})}/>{Math.round(productionOptions.bgm_volume*100)}%</label>}
                    </div>}
                </div>
                {productionOptionIssue && <p role="alert" className="wb-alert">{productionOptionIssue}</p>}
                {selectedSeedance && (project.draft_ready || draftExpiredScenes.length > 0) && <button className="wb-button" disabled={draftPromotionBlocked} title={draftPromotionTitle} onClick={() => run('提升 Draft 正式片')}>用样片生成正式片</button>}
            </section>
            <VideoEngineStatus error={readinessError} report={readiness?.checks?.video_engine} loading={readinessLoading} onRefresh={refreshReadiness}/>
            <ProductionReadinessPanel report={readiness} loading={readinessLoading} onRefresh={refreshReadiness} onRepairAction={executeReadinessAction} onApproveStoryRoom={() => run('审批当前故事房版本')} onDecomposeScene={decomposeScene}/>
        </>}
        {tab === 'delivery' && <>
            {!project.final_video_path && <p className="wb-muted">尚未生成成片</p>}
            <div className="wb-row">
                    {project.final_video_path && <button className="wb-button" disabled={locked || !deliveryReady} title={deliveryTitle} onClick={() => run('导出交付包')}><Download size={17}/>导出交付包</button>}
                    {deliveryUrl && <a className="wb-button" href={deliveryUrl}><Download size={17}/>下载 ZIP</a>}
            </div>
            {project.final_video_path && <section className="wb-item" aria-label="平台版本导出">
                <div className="wb-row wb-between"><strong>平台版本导出</strong><span className="wb-muted">固定尺寸、帧率、H.264/AAC 与响度规范</span></div>
                <div className="wb-row">
                    {[['douyin', '抖音竖屏'], ['shorts', 'Shorts / Reels'], ['landscape', '横屏 16:9'], ['square', '方形 1:1']].map(([preset, label]) => {
                        const exported = platformExports[preset];
                        return <span key={preset} className="wb-row">
                            <button className="wb-button" disabled={locked || !deliveryReady} title={deliveryTitle} onClick={() => run(`导出平台:${preset}`)}>{label}</button>
                            {exported && <>
                                <span className="wb-muted" title="导出文件技术验收">{exported.width}×{exported.height} · {exported.fps}fps · {exported.technicalStatus === 'available' ? '已验收' : '需复核'}</span>
                                <a className="wb-button" href={exported.url}>下载</a>
                            </>}
                        </span>;
                    })}
                </div>
            </section>}
            {deliveryFiles.length > 0 && <section className="wb-item" aria-label="交付资产清单">
                <div className="wb-row wb-between"><strong>交付资产已验收</strong><span className="wb-muted">{deliveryFiles.length} 个已签名文件</span></div>
                <div className="wb-row wb-muted" style={{flexWrap: 'wrap', gap: 8}}>
                    <span>{deliveryFiles.some(file => file === 'cover/cover.jpg') ? '✓ 竖屏封面' : '— 未生成封面'}</span>
                    <span>{deliveryFiles.some(file => file.startsWith('exports/')) ? '✓ 平台版本' : '— 未生成平台版本'}</span>
                    <span>{deliveryFiles.includes('metadata/project.json') ? '✓ 项目与选题元数据' : '— 元数据缺失'}</span>
                    <span>{deliveryFiles.includes('metadata/delivery_manifest.json') ? '✓ SHA-256 manifest' : '— manifest 缺失'}</span>
                </div>
            </section>}
        </>}
        {tab === 'script' && <>
        {Boolean(readiness?.checks.story_room?.missing?.length) && (
            <section className="wb-item" aria-label="故事房修复">
                <div className="wb-row wb-between">
                    <div>
                        <strong>剧本待完善</strong>
                        <p className="wb-muted">{readiness?.checks.story_room?.missing.includes('dialogue_or_reaction_drive') ? '人物对白和反应偏少，建议补充角色发现异常后的反应和争论。' : readiness?.checks.story_room?.rewrite_actions?.[0] || '请查看剧本审核建议。'}</p>
                    </div>
                    <button className="wb-button" disabled={locked} onClick={() => run('按故事房建议重写剧本')}>按建议重写剧本</button>
                </div>
            </section>
        )}
            <details className="script-options" open={!project.scenes?.length}>
                <summary>剧本生成设置 · {options.num_scenes} 镜 · {options.num_characters} 人 · {options.style}</summary>
            <div className="wb-fields">
                <label>分镜数量<input type="number" min={5} max={20} disabled={locked} value={options.num_scenes} onChange={e => setOptions({...options, num_scenes: Number(e.target.value)})}/></label>
                <label>角色数量<input type="number" min={1} max={4} disabled={locked} value={options.num_characters} onChange={e => setOptions({...options, num_characters: Number(e.target.value)})}/></label>
                <label>画面风格<select value={options.style} disabled={locked} onChange={e => setOptions({...options, style: e.target.value})}><option>现代都市</option><option>二维动画</option><option>三维动画</option><option>古装写实</option></select></label>
            </div>
            <button className="wb-button" disabled={locked || options.num_scenes < 5 || options.num_scenes > 20 || options.num_characters < 1 || options.num_characters > 4} onClick={() => {
                if (!project.scenes?.length || window.confirm('重新生成会替换现有分镜，继续吗？')) run('剧本生成与情节复审');
            }}><FileText size={16}/>{project.scenes?.length ? '重新生成剧本' : '生成剧本'}</button>
            </details>
            <ScriptPreview project={project} onReload={reload} locked={locked}/>
        </>}
        {tab === 'production' && <ProductionProgress project={project} task={task} onReload={reload}/>}
        {tab === 'review' && <ReviewPanel projectId={Number(id)} updatedAt={project.updated_at}/>}
    </main>;
}
