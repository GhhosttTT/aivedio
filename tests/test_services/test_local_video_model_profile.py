from src.services.local_video_model_profile import inspect_local_video_workflow


def test_svd_profile_does_not_claim_prompt_conditioned_motion():
    profile = inspect_local_video_workflow({
        "1": {"class_type": "SVD_img2vid_Conditioning", "inputs": {}},
        "2": {"class_type": "SaveVideo", "inputs": {}},
    })

    assert profile["model_family"] == "svd_xt"
    assert profile["quality_tier"] == "draft_motion"
    assert profile["prompt_conditioned_motion"] is False
    assert profile["action_conditioning"] is False
    assert profile["warnings"]


def test_wan_profile_exposes_action_conditioning():
    profile = inspect_local_video_workflow({
        "1": {"class_type": "WanImageToVideo", "inputs": {}},
        "2": {"class_type": "CreateVideo", "inputs": {}},
    })

    assert profile["model_family"] == "wan2.1"
    assert profile["quality_tier"] == "prompt_conditioned_candidate"
    assert profile["prompt_conditioned_motion"] is True
    assert profile["action_conditioning"] is True


def test_wan_first_last_profile_exposes_end_frame_conditioning():
    profile = inspect_local_video_workflow({
        "1": {"class_type": "WanFirstLastFrameToVideo", "inputs": {}},
        "2": {"class_type": "SaveVideo", "inputs": {}},
    })

    assert profile["model_family"] == "wan2.1"
    assert profile["prompt_conditioned_motion"] is True
    assert profile["action_conditioning"] is True
    assert profile["end_frame_conditioning"] is True
    assert profile["reference_conditioning_scope"] == "none"
    assert profile["arbitrary_reference_images"] is False


def test_wan_clip_vision_is_explicitly_scoped_to_endpoint_frames():
    profile = inspect_local_video_workflow({
        "1": {"class_type": "WanFirstLastFrameToVideo", "inputs": {}},
        "2": {"class_type": "CLIPVisionEncode", "inputs": {}},
    })

    assert profile["reference_conditioning_scope"] == "start_end_frames"
    assert profile["multi_reference_conditioning"] is True
    assert profile["arbitrary_reference_images"] is False
