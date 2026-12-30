import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ArrowLeft, RefreshCw } from 'lucide-react';
import { apiClient, errorText } from '../api/client';
import { useMediaUrl } from '../components/ProjectMedia';
import { createSingleFlight } from '../api/singleFlight';
import './LocalPreviews.css';
import PreviewEditor, {type Cut, type Take} from './PreviewEditor';
import { TrialBoard } from './TrialBoard';
import { compatibleCatalog, type SceneStatus } from '../api/trialInventory';

interface PreviewCatalog {
    signature_version?: number;
    guarded_submissions?: boolean;
    device: {name: string; vram_gb: number; remaining?: number} | null;
    takes: Take[];
    scene_count: number;
    inventory: SceneStatus[];
    clips: {title: string; note: string; path: string; modified_at: number; video_sha256?: string; edit?: Cut; chapters?: {title: string; seconds: number}[]}[];
}

function TrialPlayer({projectId, clip, retry}: {
    projectId: number; clip: PreviewCatalog['clips'][number]; retry: () => void;
}) {
    const video = useRef<HTMLVideoElement>(null);
    const {url, error} = useMediaUrl(projectId, clip.path, clip.video_sha256);
    const [position, setPosition] = useState(0);
    const [failed, setFailed] = useState(false);
    if (error || failed) return <div role="alert">
        <p>{error || '视频无法播放'}</p>
        <button className="wb-button" onClick={retry}>重新加载视频</button>
    </div>;
    if (!url) return <p role="status">正在加载试拍</p>;
    return <div>
        <div className="local-preview-screen">
            <video playsInline ref={video} controls className="wb-video" aria-label={clip.title} src={url}
                onTimeUpdate={e => setPosition(e.currentTarget.currentTime)} onError={() => setFailed(true)}/>
        </div>
        <a className="cut-download" href={url + (url.includes('?') ? '&' : '?') + 'download=true'} download>下载 MP4</a>
        {!!clip.chapters?.length && <div className="local-chapters" aria-label="跳转分镜">
            {clip.chapters.map((chapter, i, chapters) => <button key={i} className="wb-button"
                aria-pressed={position >= chapter.seconds && position < (chapters[i+1]?.seconds ?? Infinity)}
                onClick={() => {
                    const player = video.current;
                    if (!player) return;
                    player.currentTime = chapter.seconds;
                    void player.play().catch(() => { /* Native controls remain available. */ });
                }}>{chapter.title}</button>)}
        </div>}
    </div>;
}

export function LocalPreviews() {
    const {id} = useParams();
    return <ProjectPreviews key={id} id={Number(id)}/>;
}

function ProjectPreviews({id}: {id: number}) {
    const [data, setData] = useState<PreviewCatalog>();
    const [editingBusy, setEditingBusy] = useState(false);
    const [active, setActive] = useState('');
    const [error, setError] = useState('');
    const [loading, setLoading] = useState(true);
    const [revision, refresh] = useState(0);
    const [playerRevision, setPlayerRevision] = useState(0);
    const [editing, setEditing] = useState<'' | 'script' | 'edit' | 'takes'>('');
    const loadCatalog = useMemo(() => createSingleFlight(() =>
        apiClient.get<unknown, PreviewCatalog>(`/projects/${id}/local-previews`)), [id]);

    useEffect(() => {
        let disposed = false;
        setLoading(true);
        setError('');
        loadCatalog()
            .then(value => {
                if (!disposed) {
                    setData(value);
                    setActive(old => value.clips.some(c => c.path === old) ? old : value.clips[0]?.path || '');
                }
            })
            .catch(e => { if (!disposed) setError(errorText(e)); })
            .finally(() => { if (!disposed) setLoading(false); });
        return () => { disposed = true; };
    }, [loadCatalog, revision]);

    useEffect(() => {
        if (loading || editing) return;
        const timer = window.setInterval(() => {
            if (!document.hidden) refresh(x => x + 1);
        }, error ? 15000 : data?.device?.remaining ? 6000 : 30000);
        return () => window.clearInterval(timer);
    }, [data, error, loading, editing]);

    const clip = data?.clips.find(c => c.path === active) || data?.clips[0];
    const canTrim = data?.takes?.some(t=>!!t.trim_warning);
    const coverage = data?.inventory?.filter(s=>s.versions>0).length || 0;
    const stale = !!data && !compatibleCatalog(data);
    const incompatible = data?.inventory?.filter(s=>s.state === 'incompatible').map(s=>s.number) || [];
    return <main className="workbench local-preview">
        <Link to={`/projects/${id}`} className="wb-row wb-muted"><ArrowLeft size={16}/>返回项目</Link>
        <header className="wb-row wb-between">
            <div><h1>本地试拍</h1>
                <p className="wb-muted">{data?.device
                    ? `ComfyUI 在线 · ${data.device.name.replace(/^cuda:\d+\s*/, '')} · ${data.device.vram_gb} GB`
                    : loading ? '正在读取本地设备' : '暂未连接本地引擎，已有试拍仍可播放'}</p>
            </div>
            {data?.device?.remaining !== undefined && <span className="local-queue" role="status">
                {data.device.remaining ? `本机队列 · ${data.device.remaining} 个任务未完成` : '本机队列空闲'}
            </span>}
            {!editing && data && !stale && <button className="wb-button" disabled={!coverage && !canTrim} onClick={()=>setEditing('script')}>
                {!coverage && canTrim ? '手动裁剪' : coverage < data.scene_count ? '剪辑片段' : '按剧本剪辑'}（{coverage}/{data.scene_count}）</button>}
            {!editing && data?.takes?.some(t=>!t.take.startsWith('scene/')) &&
                <button className="wb-button" onClick={()=>setEditing('takes')}>素材剪辑</button>}
            {!editing && clip?.edit && <button className="wb-button cut-save" onClick={()=>setEditing('edit')}>重新剪辑</button>}
            <button className="wb-button" disabled={loading || editingBusy} onClick={() => refresh(x => x + 1)}>
                <RefreshCw size={16} className={loading ? 'animate-spin' : ''}/>{editing ? '刷新素材，保留剪辑' : '刷新'}
            </button>
        </header>
        {error && <p className="wb-alert" role="alert">{error}</p>}
        {stale && <p className="wb-alert" role="alert">
            当前接口无法核对试拍版本，批量操作已暂停。请更新并重启后端和试拍工作进程后刷新，已有视频仍可播放。
        </p>}
        {!stale && incompatible.length > 0 && <p className="wb-alert" role="alert">
            第 {incompatible.join('、')} 镜的试拍服务版本不符。请核对工作进程版本，这些镜头已排除在批量补拍之外。
        </p>}
        <div hidden={!!editing}>{!stale && data?.inventory && <TrialBoard key={id} id={Number(id)}
            online={!!data.device && !error} inventory={data.inventory} refresh={path=>{
                if (path) setActive(path);
                refresh(x=>x+1);
            }}/>}</div>
        {editing && data ? <PreviewEditor id={Number(id)} onBusy={setEditingBusy} takes={data.takes.filter(t=>editing==='edit' ||
            t.take.startsWith('scene/') === (editing==='script'))} initial={editing==='edit'?clip?.edit:undefined} close={path=>{
            setEditing('');
            setEditingBusy(false);
            if (path) {setActive(path); refresh(x=>x+1);}
        }}/> : clip && data ? <div className="local-preview-grid">
            <TrialPlayer key={clip.path + (clip.video_sha256 || '') + playerRevision} projectId={Number(id)} clip={clip} retry={() => setPlayerRevision(x => x + 1)}/>
            <section>
                <h2>{clip.title}</h2>
                <p className="wb-muted">{clip.note}</p>
                <div className="local-preview-choices" aria-label="试拍记录">
                    {data.clips.map(c => <button key={c.path} className="wb-row wb-between"
                        aria-pressed={clip.path === c.path} onClick={() => setActive(c.path)}>
                        <span>{c.title}{c.note?.startsWith('试拍未通过') && ' · 已排除'}</span><time>{new Date(c.modified_at * 1000).toLocaleString('zh-CN', {
                            month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'
                        })}</time>
                    </button>)}
                </div>
            </section>
        </div> : !loading && !error && <p>暂无试拍记录，可从剧本分镜生成本地预览。</p>}
    </main>;
}

