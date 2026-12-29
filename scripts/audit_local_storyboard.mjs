import { readFileSync } from 'node:fs';
import { gateReport, computeStats, cutStarts } from '../third_party/shuohao/novel-storyboard.mjs';

import { createHash } from 'node:crypto';
import { computeAssets } from '../third_party/shuohao/novel-outline.mjs';
import { seedFromOutline as castSeed } from '../third_party/shuohao/novel-characters.mjs';
import { seedFromOutline as artSeed } from '../third_party/shuohao/novel-art.mjs';
import { sceneSeconds } from '../third_party/shuohao/novel-script.mjs';
import { seedFromScript as stageSeed } from '../third_party/shuohao/novel-staging.mjs';
import { VIEWS } from '../third_party/shuohao/character-refs/core.mjs';

import { direct } from './shot_direction.mjs';
const { scenes, roster = [], source } = JSON.parse(readFileSync(0, 'utf8'));
const key = (kind, name) => kind + '-' + createHash('sha256').update(name.trim()).digest('hex').slice(0, 12);
const locationKey = value => typeof value === 'string' ? value.trim()
    : Number.isSafeInteger(value) ? String(value) : '';
const places = new Map(), propsById = new Map(), actors = new Map();
const unique = values => [...new Set(values.filter(Boolean))];
const names = roster.map(c => typeof c === 'string' ? c : c?.name).filter(Boolean);
const problems = [];
if (!Array.isArray(scenes) || !scenes.length) throw Error('Empty storyboard');
const scriptScenes = [], segments = [], estimated = [];
for (const [i, scene] of scenes.entries()) {
    const number = scene.scene_number;
    const id = 'E01-' + String(number).padStart(2, '0');
    const spec = scene.shot_spec ?? {};
    const rawLine = String(scene.dialogue ?? '').trim();
    const line = ['无', '无对白', 'none'].includes(rawLine.toLowerCase()) ? '' : rawLine;
    const visible = unique(Array.isArray(scene.characters) ? scene.characters : [scene.characters]);
    const characters = visible.map(name => key('C', name));
    for (const name of unique([...visible, line && scene.speaker])) {
        if (names.length && !names.includes(name)) problems.push(id + ' 未登记角色：' + name);
        const actorId = key('C', name);
        if (!actors.has(actorId)) actors.set(actorId, {id: actorId, name, shots: []});
        actors.get(actorId).shots.push(number);
    }
    const props = (spec.continuity_assets ?? []).filter(a => a.kind === 'prop').map(a => a.asset_id);
    const flow = [{action: scene.single_action || scene.description}];
    if (line) {
        flow.push({line, speaker: scene.speaker, delivery: scene.emotion});
    }
    const location = locationKey(scene.location_id)
        || locationKey(spec.continuity_assets?.find(a => a.kind === 'environment')?.asset_id);
    const sceneId = location || key('L', scene.environment?.trim() || id);
    if (!places.has(sceneId)) places.set(sceneId, {id: sceneId, name: scene.environment || sceneId, shots: []});
    places.get(sceneId).shots.push(number);
    for (const prop of props) propsById.set(prop, {id: prop, name: prop});
    const previous = scriptScenes.at(-1);
    const resetLight = spec.continuity_assets?.some(asset => asset.kind === 'environment'
        && (asset.inherits_previous === false || asset.transition_note?.trim()));
    const inherit = previous?.sceneId === sceneId && !resetLight && !scene.lighting?.trim();
    const lighting = inherit ? previous.lighting : scene.lighting;
    scriptScenes.push({sceneId, lighting, characters, props, flow,
        inheritedLight: Boolean(inherit && lighting)});
    if (spec.duration_seconds == null) estimated.push(number);
    segments.push({id, sceneIndex: i + 1, cuts: [{
        seconds: spec.duration_seconds ?? 5, beats: [1, flow.length], characters, props,
        frame: scene.image_prompt || scene.description || '',
    }]});
}
const script = {episodes: [{ep: 1, scenes: scriptScenes}]};
const outline = {
    episodes: [{ep: 1, sceneIds: [...places.keys()], characterIds: [...actors.keys()], propIds: [...propsById.keys()]}],
    characters: [...actors.values()].map(c => ({...c, tier: c.shots.length > scenes.length/2 ? 'lead' : c.shots.length > 1 ? 'support' : 'functional'})),
    scenes: [...places.values()].map(s => ({...s, primary: s.shots.length > 1})),
    props: [...propsById.values()],
    beats: scenes.map(s => ({episode: 1, type: s.shot_spec?.shot_role || 'unspecified'})),
};
const assets = computeAssets(outline);
const cast = castSeed(outline).characters;
const art = artSeed(outline);
const staging = stageSeed(script, {art, outline});
const starts = cutStarts(segments.map(segment => segment.cuts[0]));
const blockingIssues = [];
function actorAngle(scene, actor, count) {
    // Only a named clause may override an individual in a group shot.
    const clauses = (scene.blocking || '').split(/[;；\n]/).map(s => s.trim());
    const own = clauses.find(s => s.startsWith(actor + '：') || s.startsWith(actor + ':'));
    if (own) return own.slice(actor.length + 1).split(/视线|看向/)[0];
    return count === 1 ? scene.camera || scene.description || '' : '';
}
const bindings = staging.scenes.map((stage, i) => {
    const scene = scenes[i], spec = scene.shot_spec || {};
    const location = art.scenes.find(s => s.id === stage.sceneId);
    const named = (scene.blocking || '').split(/[;；\n]/).map(s => s.trim().split(/[：:]/));
    for (const [name, detail] of named) {
        if (detail && names.includes(name) && !stage.cast.some(c => c.name === name))
            blockingIssues.push(`分镜${scene.scene_number}：${name}有站位但未列入画内人物`);
    }
    const people = stage.cast.map(c => {
        const angle = actorAngle(scene, c.name, stage.cast.length);
        const view = /背面|背影|背对|back view/i.test(angle) ? 'back-full'
            : /45|three.quarter/i.test(angle) ? 'face-45'
            : /侧面|侧脸|侧身|profile/i.test(angle) ? 'side-full'
            : /全身|full body/i.test(angle) ? 'front-full' : 'face-front';
        const state = spec.character_states?.find(s => s.character_name === c.name);
        const albumView = view === 'face-45' ? (/右(?:侧|转|偏|向)?\s*45|right.*(?:45|three.quarter)|three.quarter right/i.test(angle) ? 'three_quarter_right' : 'three_quarter_left')
            : {'back-full':'back','side-full':'side','front-full':'full_body','face-front':'front'}[view];
        return {...c, view, album_view: albumView, anchors: VIEWS[view].refs, start: state?.start_state, end: state?.end_state};
    });
    return {number: scene.scene_number, start_seconds: starts[i], location_id: stage.sceneId, location: location.name,
        lighting: stage.lighting, lighting_inherited: scriptScenes[i].inheritedLight,
        people, speaker: scriptScenes[i].flow[1]?.speaker || null,
        timing: sceneSeconds(scriptScenes[i]), props: scriptScenes[i].props,
        blocking: scene.blocking || '', seconds: segments[i].cuts[0].seconds};
});
const production = {
    review:direct({scenes, roster, source, outline, art, script, segments, bindings}),
    cast: cast.map(c => ({id: c.id, name: c.name, importance: c.importance, shots: actors.get(c.id).shots})),
    locations: assets.scenes.map(s => ({id: s.id, name: s.name, shots: places.get(s.id).shots})),
    props: art.props.map(p => p.id), beats: assets.beatsByType, bindings,
};
const board = {aspectRatio: '9:16', episodes: [{ep: 1, segments}]};
// Coverage and refs are derived from the same input, so they are not independent evidence.
const applicable = new Set(['segment-id', 'segment-cap', 'cut-length', 'dialogue-fit', 'crowd']);
const all = gateReport(board, {script});
const gates = all.filter(g => applicable.has(g.id));
if (gates.length !== applicable.size) throw Error('Missing upstream gates');
const stats = computeStats(board, script);
if (names.length) gates.push({id: 'cast-binding', ok: !problems.length, detail: problems.join('；')});
if (blockingIssues.length) gates.push({id: 'blocking-cast', ok: false, detail: blockingIssues.join('；')});
const review = production.review;
if (review.errors.length) gates.push({id:'continuity-direction',ok:false,detail:review.errors.join('；')});
for (const g of review.checks.h3) if (!g.ok) gates.push(g);
process.stdout.write(JSON.stringify({
    production,
    skill: 'novel-storyboard', version: '2.2.0',
    status: gates.some(g => !g.ok) ? 'needs_review' : estimated.length ? 'estimated' : 'passed',
    gates, skipped: all.filter(g => !applicable.has(g.id)).map(g => g.id),
    estimated_scenes: estimated, seconds: stats.totals.seconds,
    dialogue: stats.dialogue, batches: stats.batches,
}));
