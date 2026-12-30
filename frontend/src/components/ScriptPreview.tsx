import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useAuthStore } from '../store/authStore';
import { watchPreview, type Preview } from '../api/scenePreview';
import { Edit2, Play, RefreshCw, Save, X } from 'lucide-react';
import { errorText, projectApi } from '../api/client';
import type { Project, Scene } from '../types';
import type { ShotSpecification } from '../types/shotSpecification';
import { ProjectAudio, ProjectImage, ProjectVideo } from './ProjectMedia';
import { ShotSpecificationEditor, ShotSpecificationSummary } from './ShotSpecificationEditor';
import { prepareShotSpecification } from '../utils/shotSpecification';

export function ScriptPreview({project, onReload, locked = false}: {project: Project; onReload: () => void; locked?: boolean}) {
    const [editing, setEditing] = useState<Scene | null>(null);
    const previousSpec = useRef<ShotSpecification | null>(null);
    const [busy, setBusy] = useState<number | null>(null);
    const [error, setError] = useState('');
    const [previews, setPreviews] = useState<Record<number, Preview>>({});
    useEffect(() => {
        const hash = window.location.hash.slice(1);
        if (/^scene-\d+$/.test(hash)) document.getElementById(hash)?.scrollIntoView({block:'center'});
    }, [project.id, project.scenes?.length]);
    const session = useRef(new AbortController());
    const userId = useAuthStore(state => state.user?.id);
    const previewKey = useCallback((scene: Scene) => `preview:${userId}:${project.id}:${scene.id}`, [userId, project.id]);
    const observe = useCallback((scene: Scene, token: string, signal: AbortSignal) =>
        watchPreview(Number(project.id), scene.scene_number, token, signal, result => {
            if (result.status === 'failed') {
                try { sessionStorage.removeItem(previewKey(scene)); } catch { /* Storage may be disabled. */ }
            }
            setPreviews(current => ({...current, [scene.id]: result}));
        }), [project.id, previewKey]);
    useEffect(() => {
        const controller = new AbortController();
        session.current = controller;
        setPreviews({});
        for (const scene of project.scenes || []) {
            let token: string | null;
            try { token = sessionStorage.getItem(previewKey(scene)); } catch { break; }
            if (token && scene.image_path) {
                setPreviews(current => ({...current, [scene.id]: {status: 'checking'}}));
                void observe(scene, token, controller.signal);
            }
        }
        return () => controller.abort();
    }, [observe, previewKey, project.updated_at, project.scenes]);
    const [reports, setReports] = useState<Record<string, any>>({});
    const [reviewLoading, setReviewLoading] = useState(false);
    useEffect(() => {
        let active = true;
        setReviewLoading(true);
        projectApi.reviews(Number(project.id))
            .then(value => { if (active) setReports(value.reports || {}); })
            .catch(() => { if (active) setReports({}); })
            .finally(() => { if (active) setReviewLoading(false); });
        return () => { active = false; };
    }, [project.id, project.updated_at]);

    const sceneReview = (sceneNumber: number) => {
        const matches = Object.entries(reports).filter(([key, report]) => (
            new RegExp(`(^|_)scene_${sceneNumber}(_|$)`).test(key) || report?.scene_number === sceneNumber
        ));
        const failed = matches.find(([, report]) => ['needs_review', 'error', 'stale'].includes(report?.status));
        const passed = matches.find(([, report]) => report?.status === 'passed');
        return failed?.[1] || passed?.[1] || null;
    };
    const reviewStatus = (sceneNumber: number) => sceneReview(sceneNumber)?.status || (reviewLoading ? 'loading' : '未审核');
    const timelineScenes = project.scenes || [];
    const shotDuration = (scene: Scene) => {
        const specified = Number(scene.shot_spec?.duration_seconds);
        return Math.max(0.5, Number.isFinite(specified) && specified > 0 ? specified : Number(scene.duration) || 3.6);
    };
    const timelineDuration = timelineScenes.reduce((total, scene) => total + shotDuration(scene), 0);
    const scrollToScene = (sceneNumber: number) => {
        document.getElementById(`scene-${sceneNumber}`)?.scrollIntoView({behavior: 'smooth', block: 'center'});
    };
    const visibleCharacters = (scene: Scene): string[] => {
        if (Array.isArray(scene.characters)) return scene.characters;
        if (typeof scene.characters === 'string' && scene.characters.trim()) return [scene.characters.trim()];
        try {
            const script = project.script ? JSON.parse(project.script) : {};
            const item = (script.scenes || []).find((candidate: any) => candidate.scene_number === scene.scene_number);
            return Array.isArray(item?.characters) ? item.characters : (scene.character_name ? [scene.character_name] : []);
        } catch { return scene.character_name ? [scene.character_name] : []; }
    };
    const uploadMotion = async (scene: Scene, file: File) => {
        setError('');
        if (file.size > 256 * 1024 * 1024) {
            setError('参考视频不能超过 256 MB');
            return;
        }
        setBusy(scene.scene_number);
        try {
            const result = await projectApi.uploadMotionReference(Number(project.id), file);
            setEditing(current => current?.id === scene.id ? {
                ...current, shot_spec: {...current.shot_spec, motion_reference_video: result.motion_reference_video},
            } : current);
        } catch (e) { setError(errorText(e)); }
        finally { setBusy(null); }
    };
    const save = async (scene: Scene, regenerate = false) => {
        setBusy(scene.scene_number); setError('');
        try {
            if (regenerate) await projectApi.regenerateScene(Number(project.id), scene.scene_number);
            else await projectApi.updateScene(Number(project.id), scene.scene_number, {
                visual_description: scene.visual_description, dialogue: scene.dialogue, character_name: scene.character_name,
                characters: visibleCharacters(scene),
                previous_motion_tracks: previousSpec.current?.motion_tracks || [],
                previous_union_control: previousSpec.current?.union_control || null,
                previous_motion_reference_video: previousSpec.current?.motion_reference_video || '',
                ...(scene.shot_spec !== undefined ? {
                    shot_spec: prepareShotSpecification(scene.shot_spec, visibleCharacters(scene)),
                } : {}),
            });
            setEditing(null); onReload();
        } catch(e) { setError(errorText(e)); }
        finally { setBusy(null); }
    };
    const preview = async (scene: Scene) => {
        const {signal} = session.current;
        setPreviews(current => ({...current, [scene.id]: {status: 'queued'}}));
        try {
            const {preview_token} = await projectApi.startScenePreview(Number(project.id), scene.scene_number);
            try { sessionStorage.setItem(previewKey(scene), preview_token); } catch { /* Keep observing the live job. */ }
            if (!signal.aborted) await observe(scene, preview_token, signal);
        } catch (e) {
            if (!signal.aborted) setPreviews(current => ({...current, [scene.id]: {status: 'failed', error: errorText(e)}}));
        }
    };
    return <section style={{marginTop: 24}} aria-label="分镜列表">
        {error && <p className="wb-alert" role="alert">{error}</p>}
        {!project.scenes?.length && <p className="wb-muted">暂无分镜</p>}
        {timelineScenes.length > 0 && <section className="wb-shot-timeline" aria-label="分镜时间轴">
            <div className="wb-row wb-between">
                <div>
                    <h3>导演时间轴</h3>
                    <p className="wb-muted">{timelineScenes.length} 个镜头 · 预计 {timelineDuration.toFixed(1)} 秒 · 点击镜头定位到分镜</p>
                </div>
                <span className="wb-badge">{timelineScenes.filter(scene => scene.video_path).length}/{timelineScenes.length} 已有视频</span>
            </div>
            <div className="wb-shot-timeline-track" role="list">
                {timelineScenes.map(scene => {
                    const duration = shotDuration(scene);
                    const status = reviewStatus(scene.scene_number);
                    return <button
                        type="button"
                        role="listitem"
                        className={`wb-shot-timeline-item ${status}`}
                        key={scene.id}
                        style={{flexGrow: duration, flexBasis: `${Math.max(56, duration * 18)}px`}}
                        title={`定位到分镜 ${scene.scene_number}`}
                        onClick={() => scrollToScene(scene.scene_number)}
                    >
                        <strong>{String(scene.scene_number).padStart(2, '0')}</strong>
                        <span>{duration.toFixed(1)}s</span>
                        <small>{scene.video_path ? '视频' : scene.image_path ? '关键帧' : '待生成'} · {status}</small>
                    </button>;
                })}
            </div>
        </section>}
        {project.scenes?.map(scene => <article id={`scene-${scene.scene_number}`} key={scene.id} className="wb-item wb-scene">
            <span className="wb-number">{String(scene.scene_number).padStart(2, '0')}</span>
            <div>{editing?.id === scene.id ? <>
                <label>画面描述<textarea value={editing.visual_description} onChange={e => setEditing({...editing, visual_description: e.target.value})}/></label>
                <label>对白<textarea value={editing.dialogue || ''} onChange={e => setEditing({...editing, dialogue: e.target.value})}/></label>
                <label>说话角色<select value={editing.character_name || ''} onChange={e => setEditing({...editing, character_name: e.target.value || null})}><option value="">无</option>{project.characters?.map(c => <option key={c.id}>{c.name}</option>)}</select></label>
                <fieldset><legend>画面可见角色</legend>{project.characters?.map(c => { const selected = visibleCharacters(editing).includes(c.name); return <label key={c.id} className="wb-check"><input type="checkbox" checked={selected} onChange={e => { const current = visibleCharacters(editing); const next = e.target.checked ? [...current, c.name] : current.filter(name => name !== c.name); setEditing({...editing, characters: next}); }}/>{c.name}</label>; })}</fieldset>
                <ShotSpecificationEditor onUpload={file => uploadMotion(editing, file)} projectId={Number(project.id)} imagePath={editing.image_path} value={editing.shot_spec} characterNames={visibleCharacters(editing)} disabled={locked || busy !== null} onChange={value => setEditing({...editing, shot_spec: value})}/>
            </> : <><h3>分镜 {scene.scene_number}</h3><p>{scene.visual_description}</p><p className="wb-muted">{scene.character_name || '无说话角色'}{scene.dialogue ? `：${scene.dialogue}` : ' · 无对白'}</p></>}
            {editing?.id !== scene.id && <ShotSpecificationSummary value={scene.shot_spec}/>}
            <div className="wb-row" style={{marginTop: 14}}>
                {editing?.id === scene.id ? <><button className="wb-icon" aria-label="保存分镜" title="保存分镜" disabled={locked || busy !== null || !editing.visual_description.trim()} onClick={() => save(editing)}><Save size={17}/></button><button className="wb-icon" aria-label="取消编辑" title="取消编辑" disabled={busy !== null} onClick={() => setEditing(null)}><X size={17}/></button></> : <button className="wb-icon" aria-label={`编辑分镜 ${scene.scene_number}`} title="编辑分镜" disabled={locked || busy !== null} onClick={() => {
                    previousSpec.current = scene.shot_spec || null;
                    setEditing({...scene});
                }}><Edit2 size={17}/></button>}
                <button className="wb-icon" aria-label={`重新生成分镜 ${scene.scene_number}`} title="重新生成分镜" disabled={locked || busy !== null} onClick={() => save(scene, true)}><RefreshCw size={17} className={busy === scene.scene_number ? 'animate-spin' : ''}/></button>
                <button className="wb-icon" aria-label={`生成分镜 ${scene.scene_number} 本地预览`} title="生成本地预览" disabled={locked || !scene.image_path || ['queued', 'running', 'checking', 'reconnecting', 'completed'].includes(previews[scene.id]?.status)} onClick={() => preview(scene)}><Play size={17}/></button>
            </div></div>
            <div>
                {scene.image_path ? <ProjectImage projectId={Number(project.id)} path={scene.image_path} alt={`分镜 ${scene.scene_number} 关键帧`}/> : <span className="wb-muted">尚无关键帧</span>}
                {scene.video_path && <ProjectVideo projectId={Number(project.id)} path={scene.video_path} label={`分镜 ${scene.scene_number} 视频`}/>}
                {scene.audio_path && <div className="wb-muted">
                    <span>独立对白试听（不代表成片混音）</span>
                    <ProjectAudio key={`${project.id}:${scene.audio_path}`} projectId={Number(project.id)} path={scene.audio_path} label={`分镜 ${scene.scene_number} 对白音频`}/>
                </div>}
                {previews[scene.id] && <div className="wb-muted" role="status">
                    {['failed', 'completed'].includes(previews[scene.id].status) &&
                        <Link to={`/projects/${project.id}/previews`}>查看试拍记录或重新试拍</Link>}
                    {previews[scene.id].status === 'checking' && '正在恢复预览'}
                    {previews[scene.id].status === 'reconnecting' && '正在重新连接，不用重复提交'}
                    {previews[scene.id].status === 'queued' && '本地预览排队中'}
                    {previews[scene.id].status === 'running' && '本地预览生成中'}
                    {previews[scene.id].status === 'failed' && `预览失败：${previews[scene.id].error || '未知错误'}`}
                    {previews[scene.id].status === 'completed' && <><span>本地预览，未经成片审核</span>{previews[scene.id].video_path && <ProjectVideo projectId={Number(project.id)} path={previews[scene.id].video_path!} label={`分镜 ${scene.scene_number} 本地预览`}/>}</>}
                </div>}
                <div className="wb-kv" style={{marginTop: 10}}><span>质检状态</span><strong className={`wb-score ${reviewStatus(scene.scene_number)}`}>{reviewStatus(scene.scene_number)}</strong></div>
                {sceneReview(scene.scene_number)?.technical_score !== undefined && <div className="wb-muted">技术分：{sceneReview(scene.scene_number).technical_score}</div>}
            </div>
        </article>)}
    </section>;
}
