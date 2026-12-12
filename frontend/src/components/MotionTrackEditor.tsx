import { useId, useState } from 'react';
import type { PointerEvent } from 'react';
import { CornerDownRight, Pause, Trash2, Undo2 } from 'lucide-react';
import type { MotionPoint, MotionTrack } from '../types/shotSpecification';
import { clampUnit, insertPoint, pointAt } from '../utils/motionTracks';
import { useMediaUrl } from './ProjectMedia';

const palette = ['#55f0c4', '#ffb65c', '#99b6ff', '#fa9fe6', '#ebef6a', '#51dcff', '#ff9286', '#b697ff'];
const percent = (v: number) => (v * 100).toFixed(1) + '%';
const position = (event: PointerEvent<SVGSVGElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    return {
        x: clampUnit((event.clientX - rect.left) / rect.width),
        y: clampUnit((event.clientY - rect.top) / rect.height),
    };
};

type Drag = {pointer: number; index: number; knot: number; draft: MotionTrack[]; adding: boolean};

export function MotionTrackEditor({projectId, path, tracks, disabled, onChange}: {
    projectId: number;
    path?: string | null;
    tracks: MotionTrack[];
    disabled: boolean;
    onChange: (tracks: MotionTrack[]) => void;
}) {
    const {url, error} = useMediaUrl(projectId, path);
    const [broken, setBroken] = useState('');
    const [selection, setSelection] = useState([0, 0]);
    const [drag, setDrag] = useState<Drag | null>(null);
    const [history, setHistory] = useState<MotionTrack[][]>([]);
    const [time, setTime] = useState(0);
    const marker = useId().replace(/:/g, '');
    const shown = drag?.draft ?? tracks;
    const index = Math.min(selection[0], shown.length - 1);
    const points = shown[index]?.points ?? [];
    const knot = Math.min(selection[1], points.length - 1);
    const selected = points[knot];
    const internal = knot > 0 && knot < points.length - 1;
    const after = Math.min(knot, points.length - 2);
    const commit = (next: MotionTrack[]) => {
        if (disabled || next === tracks) return;
        setHistory(old => [...old.slice(-19), tracks]);
        onChange(next);
    };
    const changePoints = (next: MotionPoint[], active: number) => {
        if (next === points) return;
        commit(tracks.map((track, i) => i === index ? {points: next} : track));
        setSelection([index, active]);
        setTime(next[active].t);
    };
    const patch = (delta: Partial<MotionPoint>) => {
        changePoints(points.map((p, j) => j === knot ? {...p, ...delta} : p), knot);
    };
    const start = (event: PointerEvent<SVGSVGElement>) => {
        if (disabled || drag || !event.isPrimary || event.button !== 0) return;
        const target = (event.target as SVGElement).dataset;
        const adding = target.track === undefined;
        if (adding && tracks.length >= 8) return;
        event.currentTarget.setPointerCapture(event.pointerId);
        const pos = position(event);
        const i = adding ? tracks.length : Number(target.track);
        const j = adding ? 1 : Number(target.knot);
        const draft = adding ? [...tracks, {points: [{...pos, t: 0}, {...pos, t: 1}]}] : tracks;
        setSelection([i, j]);
        setTime(draft[i].points[j].t);
        setDrag({pointer: event.pointerId, index: i, knot: j, draft, adding});
    };
    const move = (event: PointerEvent<SVGSVGElement>, finish: boolean) => {
        if (!drag || drag.pointer !== event.pointerId || disabled) return;
        const pos = position(event);
        const next = drag.draft.map((track, i) => i !== drag.index ? track : {
            points: track.points.map((p, j) => j === drag.knot ? {...p, ...pos} : p),
        });
        if (!finish) return setDrag({...drag, draft: next});
        setDrag(null);
        const from = drag.adding ? next[drag.index].points[0] : tracks[drag.index].points[drag.knot];
        if (Math.hypot(pos.x - from.x, pos.y - from.y) > 0.002) commit(next);
    };

    return <details className="wb-motion" open={tracks.length > 0 || undefined}>
        <summary>运动轨迹 <span>{tracks.length} / 8</span></summary>
        <p className="wb-muted">在首帧上从起点拖到终点。拖动圆点调整路径，移动时间轴预览位置。适用于 LTX-2.5 单人或空镜。</p>
        <div className="wb-row wb-between">
            <div className="wb-row">{shown.map((track, i) => <button type="button" className="wb-button" key={i}
                aria-pressed={i === index} style={{color: palette[i]}} onClick={() => {
                    setSelection([i, 0]); setTime(0);
                }}>轨迹 {i + 1} · {track.points.length} 点</button>)}</div>
            <button type="button" className="wb-button" disabled={!history.length || !!drag} onClick={() => {
                onChange(history[history.length - 1]); setHistory(history.slice(0, -1)); setSelection([0, 0]); setTime(0);
            }}><Undo2 size={15}/>撤销</button>
        </div>
        {url && broken !== url ? <div className="wb-motion-canvas">
            <img src={url} alt="运动轨迹首帧" draggable={false} onError={() => setBroken(url)}/>
            <svg aria-label="在首帧上拖动绘制轨迹" onPointerDown={start}
                onPointerMove={e => move(e, false)} onPointerUp={e => move(e, true)}
                onLostPointerCapture={() => setDrag(null)} onPointerCancel={() => setDrag(null)}>
                {shown.map(({points: pathPoints}, i) => {
                    const head = pointAt(pathPoints, time);
                    const color = palette[i];
                    const arrow = marker + '-' + i;
                    return <g key={i} opacity={i === index ? 1 : 0.68}>
                        <defs><marker id={arrow} markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto">
                            <path d="M0 0 L7 3.5 L0 7Z" fill={color}/>
                        </marker></defs>
                        {pathPoints.slice(1).map((p, j) => <line key={j} x1={percent(pathPoints[j].x)} y1={percent(pathPoints[j].y)}
                            x2={percent(p.x)} y2={percent(p.y)} stroke={color} strokeWidth="2.5" markerEnd={`url(#${arrow})`}/>)}
                        {pathPoints.map((p, j) => <circle key={j} cx={percent(p.x)} cy={percent(p.y)}
                            r={i === index && j === knot ? 8 : 6} fill={j === 0 ? color : '#10181e'} stroke={color}
                            strokeWidth="2.5" data-track={i} data-knot={j} style={{cursor: 'grab'}}/>)}
                        <circle cx={percent(head.x)} cy={percent(head.y)} r="11" pointerEvents="none"
                            fill="none" stroke="#fff" strokeWidth="2" strokeDasharray="3 2"/>
                    </g>;
                })}
            </svg>
        </div> : <p className="wb-muted">{error || (broken && broken === url ? '首帧加载失败' : path ? '正在加载首帧…' : '生成首帧后即可在图上绘制。')}</p>}
        {selected && <>
            <label>预览时间 · {percent(time)}<input type="range" min="0" max="1" step="0.001" value={time}
                onChange={e => setTime(Number(e.target.value))}/></label>
            <div className="wb-row">
                <label>控制点<select value={knot} onChange={e => {
                    const j = Number(e.target.value); setSelection([index, j]); setTime(points[j].t);
                }}>{points.map((p, j) => <option key={j} value={j}>{j + 1} · {percent(p.t)}</option>)}</select></label>
                {(['x', 'y', 't'] as const).map(key => {
                    const min = key === 't' && internal ? points[knot - 1].t : 0;
                    const max = key === 't' && internal ? points[knot + 1].t : 1;
                    return <label key={key}>{({x: '水平', y: '垂直', t: '到达时间'})[key]} · {percent(selected[key])}
                        <input type="range" min={min} max={max} step="any" value={selected[key]}
                            disabled={key === 't' && !internal} onChange={e => {
                                const value = Number(e.target.value);
                                if (key === 't' && (value <= min || value >= max)) return;
                                patch({[key]: value});
                            }}/>
                    </label>;
                })}
            </div>
            <div className="wb-row">
                <button type="button" className="wb-button" disabled={points.length >= 32}
                    onClick={() => changePoints(insertPoint(points, after, false), after + 1)}><CornerDownRight size={15}/>插入拐点</button>
                <button type="button" className="wb-button" disabled={points.length >= 32}
                    onClick={() => changePoints(insertPoint(points, after, true), after + 1)}><Pause size={15}/>插入停留</button>
                <button type="button" className="wb-button" disabled={!internal}
                    onClick={() => changePoints(points.filter((_, j) => j !== knot), knot - 1)}>删除控制点</button>
                <button type="button" className="wb-button danger" onClick={() => {
                    commit(tracks.filter((_, i) => i !== index)); setSelection([0, 0]); setTime(0);
                }}><Trash2 size={15}/>删除轨迹</button>
            </div>
        </>}
    </details>;
}
