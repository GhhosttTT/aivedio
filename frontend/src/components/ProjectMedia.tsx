import { useEffect, useState } from 'react';
import { projectApi, errorText } from '../api/client';

export function useMediaUrl(projectId: number, path?: string | null, expectedSha256?: string) {
    const [url, setUrl] = useState('');
    const [error, setError] = useState('');
    useEffect(() => {
        let active = true;
        setUrl(''); setError('');
        if (path) projectApi.mediaUrl(projectId, path, false, expectedSha256).then(value => { if (active) setUrl(value); }).catch(e => { if (active) setError(errorText(e)); });
        return () => { active = false; };
    }, [projectId, path, expectedSha256]);
    return { url, error };
}

export function ProjectImage({projectId, path, alt}: {projectId: number; path: string; alt: string}) {
    const {url, error} = useMediaUrl(projectId, path);
    return url ? <a href={url} target="_blank" rel="noreferrer"><img src={url} alt={alt} loading="lazy" /></a> : <span role={error ? 'alert' : 'status'}>{error || '图像加载中'}</span>;
}

export function ProjectVideo({projectId, path, label}: {projectId: number; path: string; label: string}) {
    const {url, error} = useMediaUrl(projectId, path);
    if (error) return <span role="alert">{label}加载失败：{error}</span>;
    if (!url) return <span role="status">{label}加载中</span>;
    return <video className="wb-video" controls preload="metadata" src={url} aria-label={label}/>;
}

export function ProjectAudio({projectId, path, label}: {projectId: number; path: string; label: string}) {
    const {url, error} = useMediaUrl(projectId, path);
    const [failedUrl, setFailedUrl] = useState('');
    if (error) return <span role="alert">{label}加载失败：{error}</span>;
    if (!url) return <span role="status">{label}加载中</span>;
    if (failedUrl === url) return <span role="alert">{label}无法播放，请刷新页面后重试。</span>;
    return <audio controls preload="none" src={url} aria-label={label} onError={() => setFailedUrl(url)}/>;
}
