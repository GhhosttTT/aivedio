import { useEffect, useState } from 'react';
import { ProjectImage } from '../components/ProjectMedia';
import { projectApi, errorText } from '../api/client';
import { canBatch, stateLabel, type SceneStatus } from '../api/trialInventory';

type Line = {scene_number: number; character_name?: string | null; dialogue?: string | null};

export function TrialContactSheet({id, inventory, excluded, toggle, busy, revision}: {
    id: number;
    inventory: SceneStatus[];
    excluded: number[];
    toggle: (number:number)=>void;
    busy: boolean;
    revision: Record<number,number>;
}) {
    const [lines, setLines] = useState<Line[]>([]);
    const [error, setError] = useState('');
    useEffect(()=>{
        let live = true;
        projectApi.getProject(id).then(project=>{
            if (live) setLines(project.scenes || []);
        }).catch(err=>{if (live) setError(errorText(err));});
        return ()=>{live=false;};
    },[id]);
    return <section className="trial-sheet" aria-label="分镜总览">
        {error && <p role="alert">{error}</p>}
        {inventory.map(s=>{
            const line = lines.find(item=>item.scene_number===s.number);
            const skip = excluded.includes(s.number);
            return <article key={s.number} data-skip={skip}>
                <header><strong>第 {s.number} 镜</strong>
                    {canBatch(s) ?
                        <label><input type="checkbox" disabled={busy} checked={!skip}
                            aria-label={'第 '+s.number+' 镜加入补拍'} onChange={()=>toggle(s.number)}/>补拍</label>
                        : <span>{stateLabel(s)}</span>}
                </header>
                <div className="trial-photo">
                    {s.frame ? <ProjectImage key={s.frame+(revision[s.number]||0)} projectId={id} path={s.frame}
                        alt={'第 '+s.number+' 镜首帧'}/> : '缺关键帧'}
                </div>
                <p>{s.action}</p>
                {line?.dialogue && line.dialogue!=='无' &&
                    <blockquote>{line.character_name && <b>{line.character_name}&emsp;</b>}{line.dialogue}</blockquote>}
            </article>;
        })}
    </section>;
}
