export const signatureVersion = 4;

const stateLabels = {
    missing: '待试拍',
    missing_frame: '缺关键帧',
    ready: '可剪辑',
    outdated: '旧版待核对',
    rejected: '质检未通过',
    trimmable: '可手动裁剪',
    incompatible: '服务版本不符',
    unverified: '记录待核对',
};

export type SceneStatus = {
    number: number; keyframe: boolean; trial?: boolean; prompt?: string; frame?: string;
    versions: number; older: number; action: string; revision?: string | null; frame_revision?: string | null;
    state?: keyof typeof stateLabels;
};

export function stateLabel(scene: SceneStatus) {
    if (scene.versions) return scene.versions + ' 个可用版本';
    if (!scene.keyframe) return stateLabels.missing_frame;
    return scene.state && stateLabels[scene.state] || '记录待核对';
}

export function canBatch(scene: SceneStatus) {
    return scene.state === 'missing' && scene.keyframe && !!scene.revision &&
        scene.versions === 0 && scene.older === 0;
}

export function trialRequest(scene: SceneStatus, batch: boolean) {
    const missing = canBatch(scene);
    if (!scene.keyframe || !scene.revision || !scene.state || scene.state === 'incompatible' ||
        scene.state === 'missing_frame' || (!missing && (batch || scene.state === 'missing'))) {
        throw new Error('分镜状态已变化，请刷新后重新选择');
    }
    // A stale first-take click must never grant permission to reshoot.
    return {signature_version: signatureVersion, revision: scene.revision, only_missing: missing};
}

export function compatibleCatalog(data: {signature_version?: number; guarded_submissions?: boolean}) {
    return data.signature_version === signatureVersion && data.guarded_submissions === true;
}

// A restored tab can follow an existing task, never start the rest of an old batch.
export function restoreTrial(value: string | null, inventory: SceneStatus[]) {
    if (!value) return;
    try {
        const saved = JSON.parse(value);
        const number = saved?.numbers?.[0];
        if (Number.isInteger(number) && typeof saved?.token === 'string' && saved.token &&
            inventory.some(scene => scene.number === number)) {
            return {number: number as number, token: saved.token as string};
        }
    } catch { /* Invalid storage is ignored without submitting any jobs. */ }
}

// Bind a manual prompt to the still the user opened, even if polling refreshes the same path.
export function frameRequest(scene: SceneStatus, openedRevision: string | null | undefined, prompt: string, onlyMissing: boolean) {
    if (!scene.trial || !scene.frame_revision || scene.frame_revision !== openedRevision ||
        (onlyMissing && scene.keyframe)) {
        throw new Error('分镜或首帧已变化，请重新打开首帧核对');
    }
    return {prompt, frame_revision: scene.frame_revision, only_missing: onlyMissing};
}
