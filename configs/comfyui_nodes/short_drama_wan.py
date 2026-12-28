"""Install under ComfyUI/custom_nodes and restart ComfyUI.

The ending is a single temporal slice from a repeated target image encoded by
Wan22ImageToVideoLatent. A still encoded at t=0 can cause a grey flash at t>0.
The causal VAE means conditioning the last latent cannot guarantee pixel equality.
"""


class ShortDramaWanEndLatent:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"opening": ("LATENT",)}, "optional": {"ending": ("LATENT",)}}

    RETURN_TYPES = ("LATENT",)
    FUNCTION = "condition"
    CATEGORY = "conditioning/video"

    def condition(self, opening, ending=None):
        if ending is None:
            return (opening,)
        samples, tail = opening["samples"], ending["samples"]
        mask = opening["noise_mask"]
        if (samples.ndim != 5 or samples.shape[1] != 48 or samples.shape[2] < 3
                or samples[:, :, -1:].shape != tail.shape
                or mask.shape != samples[:, :1].shape):
            raise ValueError("Expected matching Wan 2.2 latents with a single ending and at least 9 frames")
        result = dict(opening, samples=samples.clone(), noise_mask=mask.clone())
        result["samples"][:, :, -1:] = tail
        result["noise_mask"][:, :, -1:] = 0
        return (result,)


NODE_CLASS_MAPPINGS = {"ShortDramaWanEndLatent": ShortDramaWanEndLatent}
