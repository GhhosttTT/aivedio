import { useCallback, useEffect, useRef, useState } from 'react';
import { Download, Play, RefreshCw, Upload } from 'lucide-react';
import { errorText, localizationApi, projectApi } from '../api/client';
import type { LocalizationJob, Project, SourceVideo } from '../types';
import { useMediaUrl } from '../components/ProjectMedia';
const languages = [['en','英语'],['es','西班牙语'],['pt','葡萄牙语'],['ar','阿拉伯语'],['id','印尼语'],['th','泰语'],['vi','越南语'],['ja','日语'],['ko','韩语']];
const stages: Record<string,string> = {uploaded:'源片已上传', preprocessing:'音画预处理', cleaning:'画面擦除', asr:'对白识别', translation:'本地化翻译', rendering:'字幕压制', moderation:'智能审核', completed:'处理结束'};
function Output({projectId, job, language}: {projectId: number; job: LocalizationJob; language: string}) {
    const video = useMediaUrl(projectId, job.rendered_video_dir ? `${job.rendered_video_dir}/${language}.mp4` : null);
    const subtitle = useMediaUrl(projectId, job.translated_subtitle_dir ? `${job.translated_subtitle_dir}/${language}.srt` : null);
    return <article className="wb-item"><h3>{languages.find(([code]) => code === language)?.[1] || language}</h3>
        {video.url && <video className="wb-video" style={{maxHeight: 300}} src={video.url} controls playsInline preload="none" aria-label={`${language} 成片`}/>}
        <div className="wb-row">{video.url && <a className="wb-button" href={video.url + '&download=true'}><Download size={16}/>视频</a>}{subtitle.url && <a className="wb-button" href={subtitle.url + '&download=true'}><Download size={16}/>字幕</a>}</div>
        {(video.error || subtitle.error) && <p className="wb-alert">{video.error || subtitle.error}</p>}
    </article>;
}
export function LocalizationDashboard() {
    const [projects, setProjects] = useState<Project[]>([]);
    const [projectId, setProjectId] = useState(0);
    const [sources, setSources] = useState<SourceVideo[]>([]);
    const [sourceId, setSourceId] = useState(0);
    const [jobs, setJobs] = useState<LocalizationJob[]>([]);
    const [job, setJob] = useState<LocalizationJob | null>(null);
    const [quality, setQuality] = useState<{report: any; human_review: {decision: string; note?: string}; review_history?: Array<{decision: string; note?: string; reviewed_by?: number; reviewed_at?: string}>} | null>(null);
    const [reviewNote, setReviewNote] = useState('');
    const [selected, setSelected] = useState(['en']);
    const [file, setFile] = useState<File | null>(null);
    const [busy, setBusy] = useState('');
    const [error, setError] = useState('');
    const report = useMediaUrl(projectId, job?.moderation_report_path);
    const jobId = job?.id;
    const jobStatus = job?.status;
    const selection = useRef(0);
    const selectedJobId = useRef<number | null>(null);
    const isCurrentJob = useCallback((id: number, generation: number) =>
        selectedJobId.current === id && selection.current === generation, []);
    const requestInFlight = useRef<number | null>(null);
    const selectJob = useCallback((next: LocalizationJob | null) => {
        selection.current++;
        selectedJobId.current = next?.id ?? null;
        setQuality(null);
        setReviewNote('');
        setJob(next);
    }, []);
    const refreshJob = useCallback(async (id: number) => {
        const generation = selection.current;
        if (!isCurrentJob(id, generation) || requestInFlight.current === generation) return;
        requestInFlight.current = generation;
        try {
            const data = await localizationApi.getJob(id);
            if (!isCurrentJob(id, generation)) return;
            setJob(data);
            setJobs(previous => previous.map(item => item.id === id ? data : item));
        } catch (e) {
            if (isCurrentJob(id, generation)) setError(errorText(e));
        } finally {
            if (requestInFlight.current === generation) requestInFlight.current = null;
        }
    }, [isCurrentJob]);
    useEffect(() => {
        let active = true;
        const selectionCounter = selection;
        const selectionGeneration = selectionCounter.current;
        projectApi.listProjects({page_size: 100}).then(data => {
            if (!active) return;
            setProjects(data.projects);
            setProjectId(Number(data.projects[0]?.id) || 0);
        }).catch(e => { if (active) setError(errorText(e)); });
        return () => { active = false; if (selectionCounter.current === selectionGeneration) selectionCounter.current++; };
    }, []);
    useEffect(() => {
        let active = true;
        setSources([]); setSourceId(0); setJobs([]); selectJob(null); setError(''); setFile(null);
        if (projectId) Promise.all([localizationApi.listSourceVideos(projectId), localizationApi.listProjectJobs(projectId)]).then(([videos, data]) => {
            if (!active) return;
            setSources(videos); setSourceId(videos[0]?.id || 0); setJobs(data); selectJob(data[0] || null);
        }).catch(e => {if (active) setError(errorText(e));});
        return () => {active = false;};
    }, [projectId, selectJob]);
    const moderationReportPath = job?.moderation_report_path;
    useEffect(() => {
        let active = true;
        setQuality(null); setReviewNote('');
        const generation = selection.current;
        if (jobId && moderationReportPath && isCurrentJob(jobId, generation)) {
            localizationApi.quality(jobId).then(data => {
                if (active && isCurrentJob(jobId, generation)) setQuality(data);
            }).catch(() => {
                if (active && isCurrentJob(jobId, generation)) setQuality(null);
            });
        }
        return () => { active = false; };
    }, [jobId, moderationReportPath, isCurrentJob]);
    useEffect(() => {
        if (!jobId || !['queued','running'].includes(jobStatus || '')) return;
        const timer = window.setInterval(() => {
            if (document.visibilityState !== 'hidden') void refreshJob(jobId);
        }, 3000);
        return () => window.clearInterval(timer);
    }, [jobId, jobStatus, refreshJob]);
    const run = async (upload: boolean) => {
        setBusy(upload ? '上传中' : '提交中'); setError('');
        try {
            if (upload && file) {
                const data = await localizationApi.uploadSourceVideo(projectId, file);
                setSources(prev => [data, ...prev]); setSourceId(data.id); setFile(null);
            } else {
                const data = await localizationApi.createJob({source_video_id: sourceId, target_languages: selected, auto_start: true});
                selectJob(data); setJobs(prev => [data, ...prev]);
            }
        } catch(e) {setError(errorText(e));} finally {setBusy('');}
    };
    const running = job && ['queued','running'].includes(job.status);
    const reviewQuality = async (decision: 'approved' | 'rejected') => {
        if (!job) return;
        const generation = selection.current;
        const id = job.id;
        if (!isCurrentJob(id, generation)) return;
        setBusy(decision === 'approved' ? '提交通过' : '提交退回');
        try {
            await localizationApi.qualityReview(id, {decision, note: reviewNote});
            if (!isCurrentJob(id, generation)) return;
            const refreshed = await localizationApi.quality(id);
            if (isCurrentJob(id, generation)) setQuality(refreshed);
        } catch(e) {
            if (isCurrentJob(id, generation)) setError(errorText(e));
        }
        finally { setBusy(''); }
    };
    return <main className="workbench"><h1>源片出海译制</h1>
        {error && <p role="alert" className="wb-alert">{error}</p>}
        <div className="wb-fields">
            <label>项目<select value={projectId} disabled={Boolean(busy)} onChange={e => { selectJob(null); setProjectId(Number(e.target.value)); }}><option value={0}>选择项目</option>{projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}</select></label>
            <label>中文源片<input type="file" accept="video/mp4,video/quicktime,video/x-matroska,video/webm" disabled={Boolean(busy) || !projectId} onChange={e => setFile(e.target.files?.[0] || null)}/></label>
            <div className="wb-row"><button className="wb-button" disabled={Boolean(busy) || !projectId || !file} onClick={() => run(true)}><Upload size={16}/>上传源片</button></div>
        </div>
        <label>已上传源片<select value={sourceId} disabled={Boolean(busy)} onChange={e => setSourceId(Number(e.target.value))}><option value={0}>选择源片</option>{sources.map(source => <option value={source.id} key={source.id}>{source.original_filename}</option>)}</select></label>
        <fieldset style={{margin: '24px 0'}}><legend>目标语种</legend><div className="wb-row" style={{marginTop: 12}}>{languages.map(([code, name]) => <label key={code} style={{flexDirection: 'row', alignItems: 'center'}}><input type="checkbox" checked={selected.includes(code)} disabled={Boolean(busy)} onChange={e => setSelected(prev => e.target.checked ? [...prev, code] : prev.filter(x => x !== code))}/>{name}</label>)}</div></fieldset>
        <button className="wb-button primary" disabled={Boolean(busy) || !sourceId || !selected.length || Boolean(running)} onClick={() => run(false)}><Play size={16}/>{busy || '开始译制'}</button>
        {busy && <p role="status" className="wb-muted">{busy}</p>}
        <section style={{marginTop: 32}}><div className="wb-row wb-between"><h2>译制任务</h2>{job && <button className="wb-icon" aria-label="刷新译制任务" title="刷新译制任务" onClick={() => void refreshJob(job.id)}><RefreshCw size={16}/></button>}</div>
            <label>任务记录<select value={job?.id || 0} disabled={Boolean(busy)} onChange={e => selectJob(jobs.find(x => x.id === Number(e.target.value)) || null)}><option value={0}>选择任务</option>{jobs.map(x => <option key={x.id} value={x.id}>#{x.id} · {x.target_languages.join(', ')} · {x.status}</option>)}</select></label>
            {job && <><p className="wb-item">{stages[job.current_stage] || job.current_stage} · {job.status} · {job.progress.toFixed(0)}%</p><progress aria-label="译制进度" value={job.progress} max={100}/>
                <div className="wb-row" style={{marginTop: 12}}>{Object.entries(stages).map(([key,label]) => <span className={`wb-score ${key === job.current_stage ? 'passed' : ''}`} key={key}>{label}</span>)}</div>
                {job.error_message && <p role="alert" className="wb-alert">{job.error_message}</p>}
                {report.url && <a className="wb-button" style={{marginTop: 16}} href={report.url} target="_blank" rel="noreferrer">查看审核报告</a>}
                {quality && <section className="wb-item" aria-label="译制质量复核">
                    <div className="wb-row wb-between"><strong>译制质量复核</strong><span className={`wb-score ${quality.report.status}`}>{quality.report.status} · 人审 {quality.human_review.decision}</span></div>
                    <p className="wb-muted">自动评分：{quality.report.score ?? '-'}；报告变化后旧的人审决定会自动失效。</p>
                    {quality.human_review.note && <p className="wb-muted">上次复核备注：{quality.human_review.note}</p>}
                    {quality.review_history?.length ? <details><summary>复核历史（{quality.review_history.length} 次）</summary>{quality.review_history.slice().reverse().map((item, index) => <p className="wb-muted" key={`${item.reviewed_at || index}-${index}`}>{item.decision} · 操作者 {item.reviewed_by ?? '-'} · {item.note || '无备注'}</p>)}</details> : null}
                    <label>复核备注<textarea value={reviewNote} maxLength={1000} disabled={Boolean(busy)} onChange={e => setReviewNote(e.target.value)} placeholder="记录翻译、时序、字幕可读性或人工判断依据" rows={3}/></label>
                    <div className="wb-row"><button className="wb-button" disabled={Boolean(busy)} onClick={() => reviewQuality('approved')}>人工通过</button><button className="wb-button" disabled={Boolean(busy)} onClick={() => reviewQuality('rejected')}>退回复核</button></div>
                </section>}
                {['completed','needs_review'].includes(job.status) && job.target_languages.map(language => <Output key={`${job.id}-${language}`} projectId={projectId} job={job} language={language}/>)}
            </>}
            {!job && <p className="wb-muted">暂无译制任务</p>}
        </section>
    </main>;
}
