import { useEffect, useRef, useState } from 'react';
import { apiClient, errorText } from '../api/client';
import { useMediaUrl } from '../components/ProjectMedia';

export type Take = {trim_warning?: string; trim_frames?: [number, number]; take: string; title: string; path: string; line?: string; number?: number; speaker?: string; voice?: string};
type Beat = {take: string; line: string; voice: string; start?: number; seconds?: number | null};
export type Cut = {title: string; shots: Beat[]};

function TakeVideo({id, path, shot}: {id: number; path: string; shot: Beat}) {
    const {url, error} = useMediaUrl(id, path);
    const ref = useRef<HTMLVideoElement>(null);
    const start = shot.start ?? 0;
    const end = shot.seconds ? start + shot.seconds : Infinity;
    useEffect(()=>{
        const player = ref.current;
        if (player && player.readyState) {
            player.pause();
            player.currentTime = start;
        }
    }, [start, end]);
    if (error) return <p role="alert">{error}</p>;
    return url ? <video ref={ref} src={url} aria-label="当前镜头" controls playsInline className="wb-video"
        onLoadedMetadata={e=>{e.currentTarget.currentTime = start;}}
        onPlay={e=>{
            const player = e.currentTarget;
            if (player.currentTime < start || player.currentTime >= end) player.currentTime = start;
        }}
        onTimeUpdate={e=>{
            if (!e.currentTarget.paused && e.currentTarget.currentTime >= end) e.currentTarget.pause();
        }}/> : null;
}

export default function PreviewEditor({id, takes, initial, close}: {
    id: number; takes: Take[]; initial?: Cut; close: (path?: string) => void;
}) {
    const blank = (t: Take) => ({take: t.take, line: t.line || '', voice: t.voice || 'natural'});
    const [title, setTitle] = useState(initial ? initial.title.slice(0,45) + ' · 新版' : '');
    const [shots, setShots] = useState<Beat[]>(() => {
        if (initial) return initial.shots;
        const selected = new Map<string,Take>();
        for (const t of takes) {
            if (!t.trim_warning && t.take.startsWith('scene/') && !selected.has(String(t.number ?? t.title))) selected.set(String(t.number ?? t.title),t);
        }
        const imported = takes.filter(t => !t.take.startsWith('scene/'));
        if (!imported.length && !selected.size && takes[0]?.trim_warning) return [blank(takes[0])];
        return (imported.length ? imported : Array.from(selected.values()).sort((a,b) =>
            (a.number || 0)-(b.number || 0) || a.title.localeCompare(b.title,'zh',{numeric:true}))).slice(0,30).map(blank);
    });
    const [current, select] = useState(0);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState('');
    const video = takes.find(t => t.take === shots[current]?.take);
    function update(i: number, values: Partial<Beat>) {
        setShots(shots.map((s,j) => j === i ? {...s,...values} : s));
        select(i);
    }
    function move(i: number, to: number) {
        const list = [...shots];
        list.splice(to,0,...list.splice(i,1));
        setShots(list);
        select(to);
    }
    async function submit() {
        setBusy(true);
        setError('');
        try {
            const result = await apiClient.post<unknown,{path:string}>(`/projects/${id}/local-previews/edit`,
                {title, shots},{timeout: 600000});
            close(result.path);
        } catch(e) {setError(errorText(e)); setBusy(false);}
    }
    return <div className="cut-layout">
        <aside className="local-preview-screen">{video && <TakeVideo key={video.path} id={id} path={video.path} shot={shots[current]}/>}</aside>
        <section>
            <fieldset disabled={busy}>
                <div className="wb-row wb-between"><h2>剪辑试拍 · {shots.length} 镜</h2>
                    <button className="wb-button" onClick={() => close()}>返回列表</button></div>
                <input value={title} maxLength={50} aria-label="片名" placeholder="输入片名" onChange={e=>setTitle(e.target.value)}/>
                <p className="wb-muted">点击镜号预览。导出竖屏副本，原声替换为画外配音，空白台词保持静音。</p>
                {video?.trim_warning && <p className="wb-alert" role="alert">{video.trim_warning}</p>}
                {video?.trim_frames && <button className="wb-button" onClick={()=>{
                    const [start,end] = video.trim_frames!;
                    update(current,{start:start/25, seconds:(end-start)/25});
                }}>采用建议区间 {video.trim_frames[0]/25} 至 {video.trim_frames[1]/25} 秒</button>}
                <div className="cut-list">
                    {shots.map((s,i)=><div className="cut-row" key={i} data-active={current===i}>
                        <button className="wb-button" aria-label={`预览第${i+1}镜`} onClick={()=>select(i)}>{String(i+1).padStart(2,'0')}</button>
                        <select aria-label={`第${i+1}镜素材`} value={s.take} onChange={e=>{
                            const next = takes.find(t=>t.take===e.target.value)!;
                            const prev = takes.find(t=>t.take===s.take);
                            update(i,{take:next.take,voice:s.voice===(prev?.voice||'natural') ? next.voice||'natural' : s.voice,start:0,seconds:null,line:s.line===(prev?.line||'') ? next.line||'' : s.line});
                        }}>
                            {!takes.some(t=>t.take===s.take) && <option value={s.take}>素材已失效</option>}
                            {takes.map((t,k)=><option key={t.take} value={t.take}>{t.title}{t.speaker ? ' · '+t.speaker : ''}{t.trim_warning ? ' · 需裁剪' : t.take.startsWith('scene/') ?
                                ' · '+(takes.slice(0,k).filter(a=>!a.trim_warning && a.title===t.title).length || '最新') : ''}</option>)}
                        </select>
                        <select aria-label={`第${i+1}镜声音`} value={s.voice} onChange={e=>update(i,{voice:e.target.value})}>
                            <option value="natural">自然声</option><option value="low">低声线</option><option value="silent">仅字幕</option>
                        </select>
                        <div className="cut-tools">
                            <button aria-label={`上移第${i+1}镜`} disabled={!i} onClick={()=>move(i,i-1)}>↑</button>
                            <button aria-label={`下移第${i+1}镜`} disabled={i===shots.length-1} onClick={()=>move(i,i+1)}>↓</button>
                            <button aria-label={`移除第${i+1}镜`} disabled={shots.length===1} onClick={()=>{
                                setShots(shots.filter((_,j)=>j!==i));select(Math.min(i,shots.length-2));
                            }}>移除</button>
                        </div>
                        <details className="cut-trim" open={takes.some(t=>t.take===s.take && t.trim_warning) || undefined}>
                            <summary>{s.start || s.seconds ? `${s.start || 0} 秒起 · ${s.seconds ? s.seconds + ' 秒' : '至结尾'}` : '裁剪'}</summary>
                            <label>起点（秒）<input aria-label={`第${i+1}镜起点`} type="number" min={0} step={0.04} max={30}
                                value={s.start ?? ''} placeholder="0" onChange={e=>update(i,{start:e.target.value===''?undefined:Number(e.target.value)})}/></label>
                            <label>保留（秒）<input aria-label={`第${i+1}镜时长`} type="number" min={0.4} step={0.04} max={30}
                                value={s.seconds ?? ''} placeholder="至结尾" onChange={e=>update(i,{seconds:e.target.value===''?null:Number(e.target.value)})}/></label>
                        </details>
                        <input aria-label={`第${i+1}镜台词`} placeholder="台词（可留空）" value={s.line} maxLength={48}
                            onFocus={()=>select(i)} onChange={e=>update(i,{line:e.target.value})}/>
                    </div>)}
                </div>
                {error && <p role="alert" className="wb-alert">{error}</p>}
                <div className="wb-row wb-between">
                    <button className="wb-button" disabled={!takes.length || shots.length>=30} onClick={()=>{
                        setShots([...shots,blank(takes[0])]);select(shots.length);
                    }}>添加镜头</button>
                    <button className="wb-button cut-save" disabled={!title.trim() || !shots.length} onClick={submit}>
                        {busy ? '正在合成…' : '合成并保存副本'}</button>
                </div>
            </fieldset>
        </section>
    </div>;
}
