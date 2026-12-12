import type { EngineCapability, ShotSpecification } from '../types/shotSpecification';

const engineCapabilities = new Set<EngineCapability>([
    'identity_reference', 'performance_control', 'multi_character', 'motion_control', 'temporal_keyframes',
]);

export function prepareShotSpecification(value: ShotSpecification | null | undefined, visible: string[]): ShotSpecification | null {
    if (!value) return null;
    if (value.duration_seconds != null && (!Number.isFinite(value.duration_seconds) || value.duration_seconds <= 0 || value.duration_seconds > 120)) {
        throw new Error('目标时长应大于 0 且不超过 120 秒');
    }
    if (value.performance_intensity != null && (!Number.isInteger(value.performance_intensity) || value.performance_intensity < 1 || value.performance_intensity > 5)) {
        throw new Error('表演强度应为 1–5 的整数');
    }
    const motionReference = (value.motion_reference_video || '').trim();
    const performanceAudio = (value.performance_reference_audio || '').trim();
    const requiredCapabilities = [...new Set(value.required_engine_capabilities || [])];
    if (requiredCapabilities.some(capability => !engineCapabilities.has(capability))) {
        throw new Error('镜头包含未知的本地模型能力要求');
    }
    if (motionReference.length > 1000 || performanceAudio.length > 1000) {
        throw new Error('驱动素材路径不能超过 1000 字符');
    }
    const tracks = value.motion_tracks || [];
    if (value.union_control) {
        if (!['pose', 'depth', 'canny'].includes(value.union_control)) throw new Error('未知的参考视频控制模式');
        if (!motionReference) throw new Error('请先上传动作参考视频');
        if (tracks.length || performanceAudio || requiredCapabilities.includes('temporal_keyframes')) {
            throw new Error('参考视频控制不能同时使用运动轨迹、表演音频或时序关键帧');
        }
        if (visible.length > 1 || requiredCapabilities.includes('multi_character')
            || requiredCapabilities.includes('performance_control') || value.shot_role === 'dialogue_reaction'
            || value.shot_role === 'emotion_reaction') {
            throw new Error('参考视频控制仅支持单人动作或空镜，请检查角色和表演要求');
        }
    }
    if (tracks.length > 8) throw new Error('每个镜头最多支持 8 条运动轨迹');
    if (tracks.length && (motionReference || performanceAudio || requiredCapabilities.includes('temporal_keyframes'))) {
        throw new Error('使用运动轨迹时，请先移除驱动素材和时序关键帧');
    }
    if (tracks.length && (visible.length > 1 || requiredCapabilities.includes('multi_character')
        || requiredCapabilities.includes('performance_control') || value.shot_role === 'dialogue_reaction'
        || value.shot_role === 'emotion_reaction')) {
        throw new Error('运动轨迹仅支持单人或空镜，请检查多角色和表演控制要求');
    }
    tracks.forEach(({points}, i) => {
        const name = `轨迹 ${i + 1}`;
        if (points.length < 2 || points.length > 32) throw new Error(`${name} 需要 2–32 个点`);
        if (points.some(({t, x, y}) => [t, x, y].some(n => !Number.isFinite(n) || n < 0 || n > 1))) {
            throw new Error(`${name} 的时间或坐标超出画面范围`);
        }
        if (points[0].t !== 0 || points[points.length - 1].t !== 1 || points.some((p, j) => j > 0 && p.t <= points[j - 1].t)) {
            throw new Error(`${name} 的时间必须从 0% 递增到 100%`);
        }
        if (points.every(p => p.x === points[0].x && p.y === points[0].y)) {
            throw new Error(`${name} 没有移动，请拖动终点`);
        }
    });
    const constraints = (value.continuity_constraints || []).map(text => text.trim()).filter(Boolean);
    if (constraints.length > 30 || constraints.some(text => text.length > 1000)) {
        throw new Error('连续性约束最多 30 条，每条不超过 1000 字');
    }
    const assets = (value.continuity_assets || []).map(asset => ({
        ...asset,
        asset_id: asset.asset_id.trim(),
        start_state: Object.fromEntries(Object.entries(asset.start_state || {}).filter(([key, item]) => key.trim() && item.trim())),
        end_state: Object.fromEntries(Object.entries(asset.end_state || {}).filter(([key, item]) => key.trim() && item.trim())),
        transition_note: asset.transition_note?.trim() || '',
    }));
    if (assets.some(asset => !asset.asset_id) || new Set(assets.map(asset => asset.asset_id)).size !== assets.length) {
        throw new Error('每个跨镜头资产都需要唯一的资产 ID');
    }
    if (assets.some(asset => Object.keys(asset.start_state || {}).length > 12 || Object.keys(asset.end_state || {}).length > 12)) {
        throw new Error('每个资产的起始和结束状态最多各 12 项');
    }
    return {...value, continuity_constraints: constraints,
        ...(value.motion_reference_video !== undefined ? {motion_reference_video: motionReference} : {}),
        ...(value.performance_reference_audio !== undefined ? {performance_reference_audio: performanceAudio} : {}),
        ...(value.required_engine_capabilities !== undefined ? {required_engine_capabilities: requiredCapabilities} : {}),
        character_states: value.character_states?.filter(state => visible.includes(state.character_name)) || [],
        ...(value.continuity_assets !== undefined ? {continuity_assets: assets} : {}),
    };
}
