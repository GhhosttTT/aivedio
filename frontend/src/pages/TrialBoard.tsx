import { useCallback, useEffect, useRef, useState } from 'react';
import { TrialContactSheet } from './TrialContactSheet';
import { Link } from 'react-router-dom';
import { useMediaUrl } from '../components/ProjectMedia';
import { apiClient, projectApi, errorText } from '../api/client';
import { watchPreview } from '../api/scenePreview';
import { useAuthStore } from '../store/authStore';

export type SceneStatus = {number: number; keyframe: boolean; trial?: boolean; prompt?: string; frame?: string; versions: number; older: number; action: string};

function FrameImage({id, path}: {id:number; path:string}) {
    const {url, error} = useMediaUrl(id, path);
    return url ? <img width={158} src={url} alt="分镜首帧"/> : <p>{error || '正在加载'}</p>;
}

export function TrialBoard({id, inventory, online, refresh}: {
    id: number; inventory: SceneStatus[]; online: boolean; refresh: (path?: string)=>void;
}) {
    const [busy, setBusy] = useState(false);
    const [message, setMessage] = useState('');
    const [frameNumber, setFrameNumber] = useState<number>();
    const [prompt, setPrompt] = useState('');
    const [revision, setRevision] = useState<Record<number, number>>({});
    const selected = inventory.find(item=>item.number===frameNumber);
    const stopFrames = useRef(false);
    const [batch, setBatch] = useState(false);
    const unframed = inventory.filter(s=>s.trial && !s.keyframe && (s.prompt?.trim().length || 0)>=3);
    useEffect(()=>()=>{stopFrames.current=true;},[id]);

    async function createFrames(items: SceneStatus[], onlyMissing = true) {
        if (busy || !items.length) return;
        stopFrames.current = false;
        setBusy(true);
        setBatch(onlyMissing);
        let completed = 0;
        try {
            for (const item of items) {
                if (stopFrames.current) break;
                const number = item.number;
                let description = prompt;
                if (onlyMissing) {
                    const latest = await apiClient.get<unknown,{inventory: SceneStatus[]}>('/projects/'+id+'/local-previews');
                    const row = latest.inventory.find(s=>s.number===number);
                    if (!row?.trial || row.keyframe || !row.prompt || stopFrames.current) continue;
                    if (row.action!==item.action || row.prompt!==item.prompt) throw new Error('分镜已修改，请刷新后继续');
                    description = row.prompt;
                }
                setMessage('正在生成第 '+number+' 镜首帧 · 已完成 '+completed+'/'+items.length);
                await apiClient.post('/projects/'+id+'/local-previews/frames/'+number, {prompt:description}, {timeout:360000});
                completed++;
                setRevision(x=>({...x,[number]:(x[number]||0)+1}));
                refresh();
            }
            setMessage((stopFrames.current ? '已暂停，' : '')+'已生成 '+completed+' 张试拍首帧，请核对人物与动作');
        } catch(e) { setMessage(errorText(e)); }
        finally { setBusy(false); setBatch(false); }
    }
    const controller = useRef<AbortController | null>(null);
    const missing = inventory.filter(s=>!s.versions);
    const ready = missing.filter(s=>s.keyframe);
    const [sheet, setSheet] = useState(false);
    const [excluded, setExcluded] = useState<number[]>([]);
    const stopShots = useRef(false);
    const [filming, setFilming] = useState(false);
    const queue = ready.filter(s=>!excluded.includes(s.number));
    const userId = useAuthStore(state=>state.user?.id);
    const key = 'trialQueue:'+userId+':'+id;
    const refreshRef = useRef(refresh);
    useEffect(() => { refreshRef.current = refresh; }, [refresh]);
    const submit = useCallback(async (numbers: number[], savedToken?: string) => {
        if (controller.current) return;
        const current = new AbortController();
        controller.current = current;
        stopShots.current = false;
        setFilming(true);
        setBusy(true);
        const failed: number[] = [];
        try {
            while (numbers.length && !current.signal.aborted) {
                let path: string | undefined;
                const number = numbers[0];
                setMessage('第 '+number+' 镜正在排队');
                const token = savedToken || (await projectApi.startScenePreview(id, number)).preview_token;
                savedToken = undefined;
                if (current.signal.aborted) return;
                sessionStorage.setItem(key, JSON.stringify({numbers, token}));
                let failure = '';
                let rejected = false;
                await watchPreview(id, number, token, current.signal, result=>{
                    if (result.status==='failed') {
                        failure = result.error || '生成失败';
                        rejected = result.take_rejected === true;
                    }
                    if (result.status==='completed') path = result.video_path;
                    if (!stopShots.current) setMessage('第 '+number+' 镜 · '+(result.status==='reconnecting'?'正在重新连接':
                        result.status==='queued'?'排队中':'试拍中'));
                });
                if (current.signal.aborted) return;
                sessionStorage.removeItem(key);
                if (failure) {
                    failed.push(number);
                    if (!rejected || failed.length >= 2) throw new Error('已暂停，试拍异常镜号：'+failed.join('、')+' · '+failure);
                }
                numbers = numbers.slice(1);
                refreshRef.current(path);
                if (stopShots.current && numbers.length) {
                    setMessage('已暂停，剩余 '+numbers.length+' 镜未提交');
                    return;
                }
            }
            if (!current.signal.aborted) setMessage(failed.length ? '待补拍镜号：'+failed.join('、') : '试拍完成，可按剧本剪辑');
        } catch(e) {
            if (!current.signal.aborted) setMessage(errorText(e));
        } finally {
            if (controller.current===current) {
                controller.current = null;
                setFilming(false);
                setBusy(false);
            }
        }
    }, [id, key]);
    useEffect(()=>{
        try {
            const saved = JSON.parse(sessionStorage.getItem(key)||'null');
            if (saved?.token && Array.isArray(saved.numbers) && saved.numbers.length) {
                void submit(saved.numbers,saved.token);
            }
        } catch {sessionStorage.removeItem(key);}
        return ()=>{controller.current?.abort();controller.current=null;};
    },[key, submit]);
    if (!inventory.length) return null;
    return <div className="trial-board">
        <details>
            <summary>剧本分镜 · {inventory.length-missing.length} 镜可剪辑 · {ready.length} 镜待试拍 · {missing.length-ready.length} 镜缺关键帧</summary>
            <div className="trial-scenes">
                {inventory.map(s=><div key={s.number}>
                    <span>第 {s.number} 镜</span>
                    <span>{s.action || '尚无画面描述'}</span>
                    <button className="wb-button" disabled={busy} onClick={()=>{
                        setFrameNumber(s.number===frameNumber ? undefined : s.number);
                        setPrompt(s.prompt || '');
                    }}>{s.trial && !s.keyframe ? '生成首帧' : '查看首帧'}</button>
                    <span>{s.versions ? s.versions+' 个可用版本' : !s.keyframe ? '缺关键帧' : s.older ? '旧版待重拍' : '待试拍'}</span>
                    {s.keyframe ? <button className="wb-button" disabled={busy || !online}
                        onClick={()=>void submit([s.number])}>{s.versions?'重新试拍':'试拍'}</button> :
                        <Link to={`/projects/${id}#scene-${s.number}`}>查看分镜</Link>}
                </div>)}
            </div>
            {selected && <section className="trial-frame">
                {selected.frame && <FrameImage id={id} key={selected.frame+(revision[selected.number]||0)} path={selected.frame}/>}
                <div>
                    <strong>第 {selected.number} 镜</strong>
                    <p>{selected.action}</p>
                    {selected.trial && <>
                        <textarea aria-label="首帧画面描述" rows={3} maxLength={1200}
                            placeholder="本地 SDXL 建议用英文描述人物外貌、动作前的姿势、场景和景别"
                            value={prompt} disabled={busy} onChange={e=>setPrompt(e.target.value)}/>
                        <button className="wb-button" disabled={busy || !online || prompt.trim().length<3}
                            onClick={()=>void createFrames([selected],false)}>
                            {selected.keyframe ? '替换试拍首帧并将原镜头标为旧版' : '生成试拍首帧'}
                        </button>
                    </>}
                </div>
            </section>}
        </details>
        <button className="wb-button" aria-expanded={sheet} onClick={()=>setSheet(!sheet)}>
            {sheet ? '收起总览' : '分镜总览'}</button>
        {batch ? <button className="wb-button" onClick={()=>{
            stopFrames.current=true; setMessage('当前首帧完成后暂停');
        }}>暂停补图</button> : unframed.length>0 && <button className="wb-button"
            disabled={!online || busy} onClick={()=>void createFrames(unframed)}>补齐 {unframed.length} 张首帧</button>}
        {filming && <button className="wb-button" onClick={()=>{stopShots.current=true;setMessage('当前镜头完成后暂停');}}>暂停后续试拍</button>}
        {!filming && ready.length>0 && <button disabled={!online || busy || !queue.length} className="wb-button cut-save"
            onClick={()=>void submit(queue.map(s=>s.number))}>补拍 {queue.length} 镜</button>}
        {message && <span role="status">{message}</span>}
        {sheet && <TrialContactSheet id={id} inventory={inventory} busy={busy} revision={revision}
            excluded={excluded} toggle={number=>setExcluded(items=>items.includes(number)
                ? items.filter(item=>item!==number) : [...items,number])}/>}
    </div>;
}
