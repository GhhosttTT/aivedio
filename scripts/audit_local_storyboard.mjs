import { readFileSync } from 'node:fs';
import { gateReport, computeStats } from '../third_party/shuohao/novel-storyboard.mjs';

const { scenes } = JSON.parse(readFileSync(0, 'utf8'));
if (!Array.isArray(scenes) || !scenes.length) throw Error('Empty storyboard');
const scriptScenes = [], segments = [], estimated = [];
for (const [i, scene] of scenes.entries()) {
    const number = scene.scene_number;
    const id = 'E01-' + String(number).padStart(2, '0');
    const spec = scene.shot_spec ?? {};
    const line = String(scene.dialogue ?? '').trim();
    const characters = Array.isArray(scene.characters) ? scene.characters : [];
    const props = (spec.continuity_assets ?? []).filter(a => a.kind === 'prop').map(a => a.asset_id);
    const flow = [{action: scene.single_action || scene.description}];
    if (line && !['无', '无对白', 'none'].includes(line.toLowerCase())) {
        flow.push({line, speaker: scene.speaker, delivery: scene.emotion});
    }
    scriptScenes.push({sceneId: scene.environment || id, lighting: scene.lighting, characters, props, flow});
    if (spec.duration_seconds == null) estimated.push(number);
    segments.push({id, sceneIndex: i + 1, cuts: [{
        seconds: spec.duration_seconds ?? 5, beats: [1, flow.length], characters, props,
        frame: scene.image_prompt || scene.description || '',
    }]});
}
const script = {episodes: [{ep: 1, scenes: scriptScenes}]};
const board = {aspectRatio: '9:16', episodes: [{ep: 1, segments}]};
// Coverage and refs are derived from the same input, so they are not independent evidence.
const applicable = new Set(['segment-id', 'segment-cap', 'cut-length', 'dialogue-fit', 'crowd']);
const all = gateReport(board, {script});
const gates = all.filter(g => applicable.has(g.id));
if (gates.length !== applicable.size) throw Error('Missing upstream gates');
const stats = computeStats(board, script);
process.stdout.write(JSON.stringify({
    skill: 'novel-storyboard', version: '2.2.0',
    status: gates.some(g => !g.ok) ? 'needs_review' : estimated.length ? 'estimated' : 'passed',
    gates, skipped: all.filter(g => !applicable.has(g.id)).map(g => g.id),
    estimated_scenes: estimated, seconds: stats.totals.seconds,
    dialogue: stats.dialogue, batches: stats.batches,
}));
