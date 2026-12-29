import {describe, expect, it} from 'vitest';
import {canBatch, compatibleCatalog, frameRequest, restoreTrial, stateLabel, type SceneStatus} from '../trialInventory';

const missing: SceneStatus = {
    number: 1, keyframe: true, state: 'missing', revision: 'a'.repeat(64), versions: 0, older: 0, action: '打开信封',
};

describe('trial inventory', () => {
    it('resumes the current job without replaying the saved list', () => {
        const raw = JSON.stringify({numbers: [1, 2, 3], token: 'existing'});
        expect(restoreTrial(raw, [missing])).toEqual({number: 1, token: 'existing'});
        expect(restoreTrial(raw, [{...missing, number: 2}])).toBeUndefined();
        expect(restoreTrial('{', [missing])).toBeUndefined();
    });

    it('does not offer bulk generation against older APIs even with partial coverage', () => {
        expect(compatibleCatalog({signature_version: 2})).toBe(false);
        expect(compatibleCatalog({signature_version: 1, guarded_submissions: true})).toBe(false);
        expect(compatibleCatalog({signature_version: 2, guarded_submissions: true})).toBe(true);
    });

    it('leaves only genuinely absent scenes in the batch', () => {
        const rows: SceneStatus[] = Array.from({length: 8}, (_, i) => ({
            ...missing, number: i + 1, state: 'ready', versions: 1,
        }));
        const states = ['outdated', 'trimmable', 'rejected', 'incompatible', 'unverified', 'unverified', 'missing', 'missing_frame'] as const;
        states.forEach((state, i) => rows.push({...missing, number: i + 9, state, keyframe: state !== 'missing_frame'}));
        expect(rows.filter(canBatch).map(r => r.number)).toEqual([15]);
        expect(rows.map(stateLabel).slice(8, 13)).toEqual(['旧版待核对','可手动裁剪','质检未通过','服务版本不符','记录待核对']);
        expect(canBatch({...missing, revision: null})).toBe(false);
        expect(canBatch({...missing, older: 1})).toBe(false);
    });
});

describe('trial frame changes', () => {
    it('requires the displayed revision for manual replacement and an absent image for batch', () => {
        const row = {...missing, trial: true, frame_revision: 'f'.repeat(64)};
        expect(() => frameRequest(row, row.frame_revision, 'desk', true)).toThrow();
        expect(() => frameRequest(row, 'old', 'desk', false)).toThrow();
        expect(() => frameRequest(missing, undefined, 'desk', false)).toThrow();
        expect(frameRequest(row, row.frame_revision, 'desk', false)).toEqual({
            frame_revision: row.frame_revision, only_missing: false, prompt: 'desk',
        });
        expect(frameRequest({...row, keyframe: false}, row.frame_revision, 'desk', true).only_missing).toBe(true);
    });
});
