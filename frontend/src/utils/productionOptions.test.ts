import {describe, expect, it} from 'vitest';
import {defaultOmniOptions, resolveProductionOptions} from './productionOptions';

const saved = {
    provider: 'seedance_api', model: 'old', request_mode: 'multi_shot',
    multi_shot: true, sequence_level_multi_shot: true, draft: true, output_format: 'mov',
    resolution: '4k', duration_seconds: 30, return_last_frame: true, camera_fixed: true,
    watermark: true, add_bgm: true, bgm_path: 'music.wav',
};

describe('LTX-2.5 workbench options', () => {
    it.each(['', 'local_omni'])('handles the default and explicit selection %s', provider => {
        const {productionOptions, useOmni} = resolveProductionOptions(
            {...saved, provider}, 'local_omni', defaultOmniOptions,
        );
        expect(useOmni).toBe(true);
        expect(productionOptions).toEqual({
            provider, model: '', request_mode: 'first_frame', resolution: '480p',
            duration_seconds: null, native_audio: true, output_format: 'mp4',
            multi_shot: false, sequence_level_multi_shot: false, draft: false, camera_fixed: false,
            watermark: false, return_last_frame: false, add_bgm: true, bgm_path: 'music.wav',
        });
    });

    it('keeps overrides local to the active engine', () => {
        const overrides = {resolution: '720p', duration_seconds: 5, native_audio: false};
        expect(resolveProductionOptions({...saved, provider: 'local_omni'}, 'local_comfyui', overrides)
            .productionOptions).toMatchObject(overrides);
        expect(resolveProductionOptions(saved, 'local_omni', overrides))
            .toEqual({useOmni: false, productionOptions: saved});
    });
});

it('uses independent scene timing for tracked local shots and restores remote settings', () => {
    const local = resolveProductionOptions({...saved, provider: ''}, 'local_comfyui', defaultOmniOptions, true);
    expect(local.productionOptions).toMatchObject({
        multi_shot: false, sequence_level_multi_shot: false, duration_seconds: null,
        native_audio: false, resolution: '', model: '', draft: false, bgm_path: 'music.wav',
    });
    expect(resolveProductionOptions(saved, 'local_comfyui', defaultOmniOptions, true).productionOptions).toEqual(saved);
});

it('does not submit remote settings for a regular local storyboard', () => {
    for (const provider of ['', 'local_comfyui']) {
        expect(resolveProductionOptions({...saved, provider}, 'local_comfyui', defaultOmniOptions)
            .productionOptions).toMatchObject({model: '', native_audio: false, multi_shot: false,
                output_format: 'mp4', resolution: '', duration_seconds: null, draft: false, bgm_path: 'music.wav'});
    }
});
