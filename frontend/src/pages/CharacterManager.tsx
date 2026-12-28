import { useCallback, useEffect, useState } from 'react';
import { BadgeCheck, Image, Languages, Mic2, Plus, ScanFace, Trash2, Upload, X } from 'lucide-react';
import { characterApi, Character, CharacterIdentityImageScore, CharacterIdentityPlan, CharacterReference, CharacterTurnaroundGeneration, CharacterVoiceProfile } from '../api/characterApi';
import { errorText } from '../api/client';
import { ProjectImage } from '../components/ProjectMedia';

export default function CharacterManager({projectId, locked = false}: {projectId: number; locked?: boolean}) {
    const [characters, setCharacters] = useState<Character[]>([]);
    const [references, setReferences] = useState<Record<number, CharacterReference[]>>({});
    const [plans, setPlans] = useState<Record<number, CharacterIdentityPlan>>({});
    const [identityScores, setIdentityScores] = useState<Record<string, CharacterIdentityImageScore>>({});
    const [albums, setAlbums] = useState<Record<number, CharacterTurnaroundGeneration>>({});
    const [packStates, setPackStates] = useState<Record<number, Awaited<ReturnType<typeof characterApi.getAssetPack>>>>({});
    const [voiceProfiles, setVoiceProfiles] = useState<Record<number, CharacterVoiceProfile>>({});
    const [error, setError] = useState('');
    const [busy, setBusy] = useState(false);
    const [creating, setCreating] = useState(false);
    const [editing, setEditing] = useState<number | null>(null);
    const [form, setForm] = useState({name: '', description: '', personality: '', appearance: ''});
    const load = useCallback(async () => {
        try {
            const data = await characterApi.listCharacters(projectId);
            setCharacters(data);
            const entries = await Promise.all(data.map(async c => {
                const [refs, pack] = await Promise.all([
                    characterApi.listReferences(projectId, c.id),
                    characterApi.getAssetPack(projectId, c.id),
                ]);
                const voice = pack.asset_pack?.voice_profile;
                if (voice && typeof voice === 'object') {
                    setVoiceProfiles(current => ({...current, [c.id]: voice}));
                }
                return { id: c.id, refs, pack };
            }));
            setReferences(Object.fromEntries(entries.map(({id, refs}) => [id, refs])));
            setPackStates(Object.fromEntries(entries.map(({id, pack}) => [id, pack])));
        } catch(e) { setError(errorText(e)); }
    }, [projectId]);
    useEffect(() => { load(); }, [load]);
    const operate = async (fn: () => Promise<unknown>) => {
        setBusy(true); setError('');
        try { await fn(); setCreating(false); await load(); }
        catch(e) { setError(errorText(e)); }
        finally { setBusy(false); }
    };
    return <section aria-label="角色参考">
        <div className="wb-row wb-between"><h2>角色与参考图</h2><button className="wb-button" disabled={locked || busy} onClick={() => { setEditing(null); setForm({name: '', description: '', personality: '', appearance: ''}); setCreating(true); }}><Plus size={16}/>创建角色</button></div>
        {error && <p role="alert" className="wb-alert">{error}</p>}
        {!characters.length && <p className="wb-muted">暂无角色</p>}
        {characters.map(c => <article className="wb-item" key={c.id}>
            <div className="wb-row wb-between"><h3>{c.name}</h3><div className="wb-row">
                <button className="wb-button" disabled={locked || busy} onClick={() => { setEditing(c.id); setForm({name: c.name, description: c.description || '', personality: c.personality || '', appearance: c.appearance || ''}); setCreating(true); }}><BadgeCheck size={16}/>编辑角色资料</button>
                <button className="wb-button" disabled={locked || busy} onClick={() => operate(async () => {
                    const plan = await characterApi.planIdentity(projectId, c.id);
                    setPlans(current => ({...current, [c.id]: plan}));
                })}><BadgeCheck size={16}/>生成身份方案</button>
                <button className="wb-button" disabled={locked || busy} onClick={() => operate(() => characterApi.generateReference(projectId, c.id, 3))}><Image size={16}/>自动定妆</button>
                <button className="wb-button" disabled={locked || busy} onClick={() => operate(async () => {
                    const album = await characterApi.generateTurnaroundAlbum(projectId, c.id, 2, true);
                    setAlbums(current => ({...current, [c.id]: album}));
                })}><Image size={16}/>生成并冻结立体画册</button>
                <button className="wb-button" disabled={locked || busy} onClick={() => operate(async () => {
                    const profile = voiceProfiles[c.id] || {};
                    const result = await characterApi.freezeAssetPack(projectId, c.id, {
                        notes: 'approved from character workbench',
                        voice_id: profile.voice_id?.trim(),
                        voice_style: profile.style?.trim(),
                        voice_language: profile.language?.trim(),
                    });
                    const frozen = result.asset_pack?.voice_profile;
                    if (frozen) setVoiceProfiles(current => ({...current, [c.id]: frozen}));
                })}><BadgeCheck size={16}/>冻结主参考与声音</button>
                <button className="wb-icon" aria-label={`删除角色 ${c.name}`} title="删除角色" disabled={locked || busy} onClick={() => { if (window.confirm(`删除角色“${c.name}”？`)) operate(() => characterApi.deleteCharacter(projectId, c.id)); }}><Trash2 size={16}/></button>
            </div></div>
            <p>{c.description}</p><p className="wb-muted">{c.appearance}</p>
            <div className="wb-row">
                <span className="wb-badge">主参考：{packStates[c.id]?.status === 'frozen' ? '已有冻结记录' : '未冻结'}</span>
                <span className="wb-badge">立体画册：{packStates[c.id]?.turnaround ? `${packStates[c.id].turnaround?.verified_views?.length ?? 0}/8 已验证${packStates[c.id].turnaround?.status === 'valid' ? ' · 可用' : ' · 待复核'}` : '待验证'}</span>
            </div>
            <div className="wb-panel">
                <div className="wb-row"><Mic2 size={16}/><strong>角色声音身份</strong><span className="wb-muted">冻结后用于跨场景保持同一声线</span></div>
                <div className="wb-grid compact">
                    <label>声音 ID<input maxLength={200} disabled={locked || busy} value={voiceProfiles[c.id]?.voice_id || ''} onChange={e => setVoiceProfiles(current => ({...current, [c.id]: {...current[c.id], voice_id: e.target.value}}))} placeholder="如 voice_female_01" /></label>
                    <label>声音风格<input maxLength={200} disabled={locked || busy} value={voiceProfiles[c.id]?.style || ''} onChange={e => setVoiceProfiles(current => ({...current, [c.id]: {...current[c.id], style: e.target.value}}))} placeholder="如 冷静、低沉、克制" /></label>
                    <label>语言/地区<input maxLength={40} disabled={locked || busy} value={voiceProfiles[c.id]?.language || ''} onChange={e => setVoiceProfiles(current => ({...current, [c.id]: {...current[c.id], language: e.target.value}}))} placeholder="如 zh-CN" /></label>
                </div>
            </div>
            {plans[c.id] && <div className="wb-panel">
                <div className="wb-row"><Languages size={16}/><strong>身份锚点</strong><span className="wb-badge">{plans[c.id].distinctiveness.status}</span></div>
                <p>{plans[c.id].identity_spec.identity_anchor}</p>
                <div className="wb-grid compact">
                    {Object.entries(plans[c.id].identity_spec).filter(([key]) => ['face_shape','eyes','eyebrows','nose','mouth','jawline','hair','skin_tone','distinctive_mark','wardrobe'].includes(key)).map(([key, value]) =>
                        <div className="wb-kv" key={key}><span>{key}</span><strong>{String(value)}</strong></div>
                    )}
                </div>
                <details>
                    <summary>多语言生成提示词</summary>
                    {Object.entries(plans[c.id].prompt_pack.languages || {}).slice(0, 10).map(([lang, prompt]: any) =>
                        <div className="wb-code" key={lang}><strong>{lang}</strong><br/>{prompt.scene_prefix}</div>
                    )}
                </details>
            </div>}
            {(albums[c.id] || Object.keys(packStates[c.id]?.turnaround?.views || {}).length > 0) && <div className="wb-panel">
                <div className="wb-row wb-between"><strong>生产级立体画册</strong><span className="wb-badge">{packStates[c.id]?.turnaround?.status === 'valid' ? '已验证' : '待复核'}</span></div>
                <div className="wb-thumbnails">
                    {Object.entries(packStates[c.id]?.turnaround?.views || albums[c.id]?.selected_views || {}).map(([view, path]) => <div key={view}>
                        <ProjectImage projectId={projectId} path={path} alt={`${c.name} ${view}`}/>
                        <small className="wb-muted">{view} · {packStates[c.id]?.turnaround?.verified_views?.includes(view) ? "已验证" : "待复核"}</small>
                    </div>)}
                </div>
            </div>}
            <div className="wb-thumbnails">{references[c.id]?.map(ref => <div key={ref.image_path}>
                <ProjectImage projectId={projectId} path={ref.image_path} alt={`${c.name} 参考图 ${ref.id}`}/>
                <button className="wb-button" disabled={locked || busy} onClick={() => operate(async () => {
                    const score = await characterApi.scoreReferenceIdentity(projectId, c.id, ref.image_path);
                    setIdentityScores(current => ({...current, [ref.image_path]: score}));
                })}><ScanFace size={16}/>五官评分</button>
                {identityScores[ref.image_path] && <p className="wb-muted">五官一致性 {identityScores[ref.image_path].average}/5 · {identityScores[ref.image_path].status}</p>}
            </div>)}</div>
            <label style={{maxWidth: 330}}><span className="wb-row"><Upload size={16}/>上传 {c.name} 参考图</span><input type="file" accept="image/png,image/jpeg,image/webp" disabled={locked || busy} onChange={e => {
                const file = e.target.files?.[0]; e.target.value = '';
                if (!file) return;
                if (file.size > 10 * 1024 * 1024) { setError('参考图不能超过 10 MB'); return; }
                operate(() => characterApi.uploadReference(projectId, c.id, file));
            }}/></label>
        </article>)}
        {creating && <div className="wb-overlay"><form role="dialog" aria-modal="true" aria-label={editing ? '编辑角色' : '创建角色'} className="wb-modal" onSubmit={e => {e.preventDefault(); operate(() => editing ? characterApi.updateCharacter(projectId, editing, form) : characterApi.createCharacter(projectId, form));}}>
            <div className="wb-row wb-between"><h2>{editing ? '编辑角色资料' : '创建角色'}</h2><button type="button" className="wb-icon" title="关闭" aria-label="关闭" onClick={() => setCreating(false)}><X size={17}/></button></div>
            <label>角色名称<input required maxLength={100} value={form.name} onChange={e => setForm({...form, name: e.target.value})}/></label>
            <label>角色描述<textarea value={form.description} maxLength={500} onChange={e => setForm({...form, description: e.target.value})}/></label>
            <label>性格与表演方向<textarea value={form.personality} maxLength={200} onChange={e => setForm({...form, personality: e.target.value})} placeholder="如：外冷内热、克制但在真相曝光时爆发" /></label>
            <label>外貌设定<textarea value={form.appearance} maxLength={500} onChange={e => setForm({...form, appearance: e.target.value})}/></label>
            <button className="wb-button primary" disabled={busy || !form.name.trim()} type="submit">创建</button>
        </form></div>}
    </section>;
}
