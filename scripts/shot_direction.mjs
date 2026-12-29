import { chunkVolumes, gateReport as outlineGates } from '../third_party/shuohao/novel-outline.mjs';
import { mergeCandidates, buildGraph } from '../third_party/shuohao/novel-characters.mjs';
import { resolveRefs, staleCodes, VIEWS } from '../third_party/shuohao/character-refs/core.mjs';
import { PROP_SCALES, gateReport as artGates } from '../third_party/shuohao/novel-art.mjs';
import { gateReport as scriptGates } from '../third_party/shuohao/novel-script.mjs';
import { placePoint, sceneProblems } from '../third_party/shuohao/novel-staging.mjs';
import { CAMERA_MOVES, SHOT_SIZES, recipeDrift, seedancePrompt, gateReport, exportPack } from '../third_party/shuohao/novel-storyboard.mjs';

// Normalized screen coordinates, not measured room geometry.
const lanes = {left: .22, center: .5, right: .78};
const recipes = {
    establishing: {sizes:['wide','extreme-wide','medium']},
    dialogue_reaction: {sizes:['medium','close']},
    emotion_reaction: {sizes:['medium','close','extreme-close']},
    prop_interaction: {sizes:['close','extreme-close','medium']},
};
const words = text => [...new Set(String(text || '').split(/[、，,；;]/).map(s => s.trim()).filter(s => s && s !== '无'))];
const lane = s => /画面?左|左侧|左边/.test(s) ? 'left' : /画面?右|右侧|右边/.test(s) ? 'right'
    : /居中|中央|画中/.test(s) ? 'center' : null;

function stageShot(b, s, positions, errors) {
    const clauses = b.blocking.split(/[;；\n]/).map(t => t.trim().split(/[：:]/));
    const items = new Map(), places = [];
    const reset = /越轴|换轴|重新建立/.test(s.camera || '') || (s.shot_spec?.continuity_assets || [])
        .some(a => a.kind === 'blocking' && (a.inherits_previous === false || a.transition_note));
    if (reset) positions.clear();
    for (const p of b.people) {
        const detail = clauses.find(([name]) => name === p.name)?.[1] || '';
        const [slot] = detail.split(/[，,]/);
        const before = positions.get(p.id);
        const side = lane(slot) || before?.side;
        if (!side) continue;
        const row = /后景|背景/.test(slot) ? 'rear' : /前景/.test(slot) ? 'front' : before?.row || 'middle';
        const eye = detail.match(/(?:视线|看向)(?:朝|向)?(?:画面?)?(左|右)/)?.[1];
        const gaze = eye ? (eye === '左' ? 'right to left' : 'left to right') : before?.gaze;
        if (before && before.side !== side && !/走到|移到|换位|跨过/.test(detail + (s.single_action || '')))
            errors.push(`分镜${b.number}：${p.name}从${before.side}变为${side}，请注明走位或换轴`);
        const depth = {rear:.28, middle:.5, front:.72}[row];
        const item = {name:row, plan:[0,depth-.1,1,depth]};
        items.set(row, item);
        const point = placePoint(item, 'south', lanes[side]);
        p.position = {side, row, gaze, ...point};
        positions.set(p.id, p.position);
        places.push({id:p.id, name:p.name, item:row, present:true, side:'south', along:lanes[side],
            posture:/坐/.test(detail) ? 'sit' : 'stand', facing:eye === '左' ? 'west' : eye === '右' ? 'east' : 'south'});
    }
    const issues = sceneProblems({cast:b.people, places, extras:0}, {items:[...items.values()]});
    for (const issue of issues) if (issue.gate === 'no-overlap') errors.push(`分镜${b.number}：${issue.text}`);
    b.axis_reset = reset;
}

export function direct({scenes, roster, source, outline, art, script, segments, bindings}) {
    const {volumes, ...split} = chunkVolumes(source || '');
    const cast = roster.map(c => typeof c === 'string' ? {name:c} : c).filter(c => c?.name);
    const owners = new Map();
    for (const actor of cast) {
        for (const name of [actor.name, ...(actor.aliases || [])]) {
            if (!owners.has(name)) owners.set(name, new Set());
            owners.get(name).add(actor.name);
        }
    }
    const ambiguous = [...owners].filter(([,names]) => names.size > 1);
    const graph = buildGraph(cast.map(actor => ({
        ...actor, aliases:(actor.aliases || []).filter(alias => owners.get(alias).size === 1),
    })));
    const aliases = [...mergeCandidates(cast), ...ambiguous.map(([name, names]) => ({
        alias:name, candidates:[...names], reason:'多人共用别名，必须用本名',
    }))];
    const errors = [], advice = [], positions = new Map();
    const sets = new Map(art.scenes.map(set => [set.id,set]));
    const props = new Map(art.props.map(prop => [prop.id, prop]));
    const ep = structuredClone(script.episodes[0]);
    ep.targetSeconds = bindings.reduce((sum,b) => sum + b.seconds, 0);
    ep.hook = scenes[0].story_beat;
    ep.cliff = scenes.at(-1).story_beat;
    if (ep.hook) ep.hookBeat = [1,1];
    let last, repeat = 0;
    const h3 = [], planned = [];
    for (const [i,b] of bindings.entries()) {
        const s = scenes[i], spec = s.shot_spec || {}, set = sets.get(b.location_id);
        if (bindings[i-1]?.location_id !== b.location_id) positions.clear();
        stageShot(b,s,positions,errors);
        // Imported manifests are metadata only. Never open paths supplied by a script.
        for (const p of b.people) {
            const actor = cast.find(c => c.name === p.name);
            const asset = actor?.character_refs;
            if (!asset) continue;
            const outfit = actor.outfit_id || 'default';
            try {
                const stale = staleCodes(asset, outfit, p.view);
                const {refs, notes} = resolveRefs(asset, outfit, VIEWS[p.view]);
                p.reference_versions = refs.map(({view,v,sha256}) => ({view,v,sha256}));
                if (stale.length || notes.length) errors.push(`分镜${b.number}：${p.name}参考图版本已过期`);
            } catch {
                errors.push(`分镜${b.number}：${p.name}参考图锚点缺失或已过期`);
            }
        }
        const anchors = words(s.set_anchors);
        if (!set.anchors.length && anchors.length) set.anchors = anchors;
        if (b.lighting) set.lighting.push({prompt:b.lighting});
        b.anchors = set.anchors;
        b.scales = [];
        for (const asset of spec.continuity_assets || []) {
            if (asset.kind !== 'prop') continue;
            const prop = props.get(asset.asset_id);
            const scale = asset.start_state?.scale || asset.end_state?.scale;
            if (Object.hasOwn(PROP_SCALES, scale)) {
                if (prop.scale && prop.scale !== scale && !asset.transition_note && asset.inherits_previous !== false)
                    errors.push(`分镜${b.number}：${prop.id}尺度从${prop.scale}变为${scale}`);
                prop.scale = scale;
                prop.image = {prompt:PROP_SCALES[scale], sheet:PROP_SCALES[scale]};
            }
            if (prop.scale) b.scales.push(prop.id + ': ' + PROP_SCALES[prop.scale]);
        }
        const camera = s.camera || '';
        const size = Object.entries(SHOT_SIZES).sort((a,b) => b[1].zh.length-a[1].zh.length)
            .find(([,v]) => camera.includes(v.zh) || camera.toLowerCase().includes(v.phrase))?.[0];
        const motion = spec.camera_movement || camera;
        const move = Object.keys(CAMERA_MOVES).find(k => motion.includes(k) || motion.includes(CAMERA_MOVES[k]));
        const cut = {...segments[i].cuts[0], size, camera:move, shot:s.description, lighting:b.lighting,
            cameraPosition:camera, composition:b.blocking};
        const drift = recipeDrift(cut, s.recipe || recipes[spec.shot_role]);
        const notes = [];
        if (size && drift.sizes.length) notes.push('景别偏离镜头用途，建议 '+drift.sizes.join('/'));
        if (move && drift.cameras.length) notes.push('运镜偏离模板，建议 '+drift.cameras.join('/'));
        const signature = JSON.stringify([b.location_id,size,move,camera,b.people.map(p=>p.id).sort()]);
        repeat = last === signature ? repeat+1 : 1;
        last = signature;
        if (camera && repeat >= 3) notes.push('连续三镜构图相同，可改为反打或细节特写');
        if (spec.action_intensity === 'high' && (spec.camera_intensity === 'high' || b.people.length > 1)
            || (s.single_action || '').split(/然后|接着|随后|再将/).length >= 3)
            notes.push('复杂动作建议拆镜或固定机位，每镜保留一个动作');
        if (notes.length) advice.push({number:b.number, notes});
        const sc = ep.scenes[i];
        if (sc.flow[1]) sc.flow[1].speaker = b.people.find(p => p.name === b.speaker)?.id || 'VO';
        const beats = sc.flow.map(f => f.line ? {kind:'line',speaker:f.speaker,text:f.line} : {kind:'action'});
        const segment = {...segments[i], blocking:b.blocking, cuts:[cut], h3Prompt:s.h3_prompt};
        planned.push(segment);
        b.direction = seedancePrompt(segment, {scene:{beats}, constraints:spec.continuity_constraints || []}).prompt;
        if (s.h3_prompt) h3.push(segment);
    }
    const select = (list, ids) => list.filter(g => ids.includes(g.id));
    const checks = {
        outline:select(outlineGates(outline), ['lead-cap','support-cap','functional-cap','scene-cap','prop-cap','beat-gap','crowd-plan']),
        art:select(artGates(art), ['anchors','lighting','prop-scale']),
        script:select(scriptGates({episodes:[ep]}, {outline,art}), ['duration','line-length','speaker','has-action','action-prose','hook-cliff','refs-characters','refs-scenes']),
        h3:h3.length ? select(gateReport({aspectRatio:'9:16',episodes:[{ep:1,segments:h3}]},{script}), ['h3-structure','h3-dialogue','h3-lang']) : [],
    };
    const numbered = scenes.filter(s => Number.isSafeInteger(s.episode_number) && s.episode_number > 0);
    checks.outline = checks.outline.filter(g => g.id !== 'beat-gap');
    if (numbered.length === scenes.length && new Set(numbered.map(s => s.episode_number)).size > 1) {
        const series = {...outline, params:{episodes:Math.max(...numbered.map(s => s.episode_number))},
            beats:numbered.filter(s => s.story_beat && s.story_beat !== '无')
                .map(s => ({episode:s.episode_number, type:s.shot_spec?.shot_role}))};
        checks.outline.push(...select(outlineGates(series), ['beat-gap']));
    }
    // A planning pack never claims that a still or a character sheet has rendered.
    const pack = exportPack({episodes:[{ep:1, segments:planned}]}, {episodes:[ep]}, {protocol:'seedance'});
    const delivery = {manifest:pack.manifest, missing:pack.missingTotal};
    return {errors, advice, checks, graph, aliases,
        delivery,
        source:{...split, volumes:volumes.map((v,i)=>({number:i+1, length:v.length, opening:v.slice(0,60)}))}};
}
