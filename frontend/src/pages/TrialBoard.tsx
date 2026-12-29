import { useCallback, useEffect, useRef, useState } from 'react';
import { TrialContactSheet } from './TrialContactSheet';
import { Link } from 'react-router-dom';
import { useMediaUrl } from '../components/ProjectMedia';
import { apiClient, projectApi, errorText } from '../api/client';
import { watchPreview } from '../api/scenePreview';
import { useAuthStore } from '../store/authStore';

import { canBatch, compatibleCatalog, frameRequest, restoreTrial, signatureVersion, stateLabel, type SceneStatus } from '../api/trialInventory';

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
    const [openedRevision, setOpenedRevision] = useState<string | null>();
    const selected = inventory.find(item=>item.number===frameNumber);
    const changed = selected?.frame_revision !== openedRevision;
    const stopFrames = useRef(false);
    const [batch, setBatch] = useState(false);
    const unframed = inventory.filter(s=>s.trial && s.frame_revision && !s.keyframe && (s.prompt?.trim().length || 0)>=3);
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
                let row = item;
                if (onlyMissing) {
                    const latest = await apiClient.get<unknown,{inventory: SceneStatus[]; signature_version: number; guarded_submissions: boolean}>('/projects/'+id+'/local-previews');
                    if (!compatibleCatalog(latest)) throw new Error('试拍服务版本已变化，请刷新后核对');
                    const fresh = latest.inventory.find(s=>s.number===number);
                    if (!fresh?.trial || fresh.keyframe || !fresh.prompt || stopFrames.current) continue;
                    row = fresh;
                    if (row.action!==item.action || row.prompt!==item.prompt) throw new Error('分镜已修改，请刷新后继续');
                }
                const body = frameRequest(row, onlyMissing ? item.frame_revision : openedRevision,
                    onlyMissing ? row.prompt! : prompt, onlyMissing);
                setMessage('正在生成第 '+number+' 镜首帧 · 已完成 '+completed+'/'+items.length);
                await apiClient.post('/projects/'+id+'/local-previews/frames/'+number, body, {timeout:360000});
                completed++;
                if (!onlyMissing) setFrameNumber(undefined);
                refresh();
            }
            setMessage((stopFrames.current ? '已暂停，' : '')+'已生成 '+completed+' 张试拍首帧，请核对人物与动作');
        } catch(e) { refresh(); setMessage(errorText(e)); }
        finally { setBusy(false); setBatch(false); }
    }
    const controller = useRef<AbortController | null>(null);
    const missing = inventory.filter(s=>!s.versions);
    const ready = missing.filter(canBatch);
    const noFrame = missing.filter(s=>!s.keyframe).length;
    const review = missing.length - noFrame - ready.length;
    const currentInventory = useRef(inventory);
    useEffect(()=>{ currentInventory.current = inventory; }, [inventory]);
    const [sheet, setSheet] = useState(false);
    const [excluded, setExcluded] = useState<number[]>([]);
    const stopShots = useRef(false);
    const batchAllowed = useRef(online);
    useEffect(()=>{ batchAllowed.current = online; }, [online]);
    const [filming, setFilming] = useState(false);
    const queue = ready.filter(s=>!excluded.includes(s.number));
    const userId = useAuthStore(state=>state.user?.id);
    const key = 'trialQueue:'+userId+':'+id;
    const refreshRef = useRef(refresh);
    useEffect(() => { refreshRef.current = refresh; }, [refresh]);
    const submit = useCallback(async (items: SceneStatus[], onlyMissing: boolean, savedToken?: string) => {
        if (controller.current) return;
        const current = new AbortController();
        controller.current = current;
        stopShots.current = false;
        setFilming(true);
        setBusy(true);
        const failed: number[] = [];
        const restored = !!savedToken;
        try {
            while (items.length && !current.signal.aborted) {
                let path: string | undefined;
                const {number, revision} = items[0];
                setMessage('第 '+number+' 镜正在排队');
                if (!savedToken && onlyMissing && !batchAllowed.current) {
                    throw new Error('当前服务状态待确认，请刷新后继续');
                }
                if (!savedToken && (!revision || (onlyMissing && !canBatch(items[0])))) {
                    throw new Error('分镜状态已变化，请刷新后重新选择');
                }
                const token = savedToken || (await projectApi.startScenePreview(id, number, {
                    signature_version: signatureVersion, revision: revision!, only_missing: onlyMissing,
                })).preview_token;
                savedToken = undefined;
                if (current.signal.aborted) return;
                try { sessionStorage.setItem(key, JSON.stringify({numbers: [number], token})); }
                catch { /* Keep watching a submitted job even if browser storage is disabled. */ }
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
                try { sessionStorage.removeItem(key); } catch { /* Read-only storage. */ }
                refreshRef.current(path);
                if (failure) {
                    failed.push(number);
                    if (!rejected || failed.length >= 2) throw new Error('试拍异常镜号：'+failed.join('、')+' · '+failure);
                }
                items = items.slice(1);
                if (stopShots.current && items.length) {
                    setMessage('已暂停，剩余 '+items.length+' 镜未提交');
                    return;
                }
            }
            if (!current.signal.aborted) setMessage(failed.length ? '待补拍镜号：'+failed.join('、') :
                restored ? '已恢复当前镜头，后续补拍请重新选择' : '试拍完成，可按剧本剪辑');
        } catch(e) {
            if (!current.signal.aborted) {
                refreshRef.current();
                setMessage('已暂停，' + errorText(e));
            }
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
            const saved = restoreTrial(sessionStorage.getItem(key), currentInventory.current);
            const scene = currentInventory.current.find(item=>item.number === saved?.number);
            if (saved && scene) void submit([scene], false, saved.token);
        } catch { setMessage('无法读取本机试拍进度，请刷新核对'); }
        return ()=>{controller.current?.abort();controller.current=null;};
    },[key, submit]);
    if (!inventory.length) return null;
    return <div className="trial-board">
        <details>
            <summary>剧本分镜 · {inventory.length-missing.length} 镜可剪辑 · {ready.length} 镜待试拍 · {review} 镜待核对 · {noFrame} 镜缺关键帧</summary>
            <div className="trial-scenes">
                {inventory.map(s=><div key={s.number}>
                    <span>第 {s.number} 镜</span>
                    <span>{s.action || '尚无画面描述'}</span>
                    <button className="wb-button" disabled={busy} onClick={()=>{
                        setFrameNumber(s.number===frameNumber ? undefined : s.number);
                        setPrompt(s.prompt || '');
                        setOpenedRevision(s.frame_revision);
                    }}>{s.trial && !s.keyframe ? '生成首帧' : '查看首帧'}</button>
                    <span>{stateLabel(s)}</span>
                    {s.keyframe ? <button className="wb-button" disabled={busy || !online || !s.revision || s.state === 'incompatible'}
                        onClick={()=>void submit([s], false)}>{!canBatch(s)?'重新试拍':'试拍'}</button> :
                        <Link to={`/projects/${id}#scene-${s.number}`}>查看分镜</Link>}
                </div>)}
            </div>
            {selected && <section className="trial-frame">
                {selected.frame && <FrameImage id={id} key={selected.frame_revision || selected.revision || selected.frame} path={selected.frame}/>}
                <div>
                    <strong>第 {selected.number} 镜</strong>
                    <p>{selected.action}</p>
                    {selected.trial && <>
                        {!selected.frame_revision ? <p role="alert">无法核对首帧版本，请更新试拍服务后刷新。</p> :
                            changed && <p role="alert">首帧或分镜已更新，请重新打开核对。</p>}
                        <textarea aria-label="首帧画面描述" rows={3} maxLength={1200}
                            placeholder="本地 SDXL 建议用英文描述人物外貌、动作前的姿势、场景和景别"
                            value={prompt} disabled={busy} onChange={e=>setPrompt(e.target.value)}/>
                        <button className="wb-button" disabled={busy || !online || changed || !selected.frame_revision || prompt.trim().length<3}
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
            onClick={()=>void submit(queue, true)}>补拍 {queue.length} 镜</button>}
        {message && <span role="status">{message}</span>}
        {sheet && <TrialContactSheet id={id} inventory={inventory} busy={busy}
            excluded={excluded} toggle={number=>setExcluded(items=>items.includes(number)
                ? items.filter(item=>item!==number) : [...items,number])}/>}
    </div>;
}
