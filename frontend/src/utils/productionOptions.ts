// Keep engine-specific choices separate so changing engines restores the previous settings.
export const defaultOmniOptions = {
    resolution: '480p',
    duration_seconds: null as number | null,
    native_audio: true,
};

export function resolveProductionOptions<T extends {provider: string}>(
    options: T,
    defaultProvider: string,
    omni: typeof defaultOmniOptions,
    useControlledShots = false,
) {
    const useOmni = (options.provider || defaultProvider) === 'local_omni';
    return {
        useOmni,
        productionOptions: useOmni ? {
            ...options,
            ...omni,
            request_mode: 'first_frame',
            model: '',
            output_format: 'mp4',
            multi_shot: false,
            sequence_level_multi_shot: false,
            draft: false,
            camera_fixed: false,
            watermark: false,
            return_last_frame: false,
        } : useControlledShots && (options.provider || defaultProvider) === 'local_comfyui' ? {
            ...options,
            request_mode: 'reference',
            multi_shot: false,
            sequence_level_multi_shot: false,
            model: '',
            resolution: '',
            duration_seconds: null,
            native_audio: false,
            draft: false,
            output_format: 'mp4',
            return_last_frame: false,
            camera_fixed: false,
            watermark: false,
        } : options,
    };
}
