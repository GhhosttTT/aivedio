"""Director-level planning for short-drama video clips.

This layer turns an atomic scene into a concrete motion contract before it is
sent to the underlying video model. The goal is to keep business logic stable
while the actual video engine can change from SVD to ComfyUI/Wan/AnimateDiff or
an external provider.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from src.config import settings
from src.models.shot_specification import ShotSpecification
from src.services.motion_tracks import track_frame_count
from src.services.scene_context import dialogue_staging
from src.services.shot_complexity_service import NO_DIALOGUE_MARKERS
from src.services.storyboard_skill import binding_prompt, scene_binding
from src.services.screen_direction import SCREEN_NEGATIVE, detail_beat, gaze_lift, prop_beat, screen_direction
from src.utils.logger import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class VideoShotPlan:
    shot_role: str
    action_intensity: str
    target_duration_seconds: float
    fps: int
    num_frames: int
    motion_bucket_id: int
    noise_aug_strength: float
    director_prompt: str
    end_frame_prompt: str
    negative_prompt: str
    notes: list[str]
    spatial_plan: dict | None = None
    camera_movement: str = ""
    framing: str = ""
    performance_direction: str = ""
    edit_intent: str = ""
    continuity_priorities: list[str] | None = None
    shot_spec: dict | None = None
    visible_character_count: int = 0
    mid_frame_prompt: str = ""
    temporal_keyframes: list[dict] | None = None
    motion_reference_video: str = ""
    motion_reference_source: dict | None = None
    performance_reference_audio: str = ""
    required_engine_capabilities: list[str] | None = None
    dialogue_speaker: str = ""
    offscreen_dialogue: bool = False
    empty_insert: bool = False

    def as_dict(self) -> dict:
        return {
            "shot_role": self.shot_role,
            "action_intensity": self.action_intensity,
            "target_duration_seconds": self.target_duration_seconds,
            "fps": self.fps,
            "num_frames": self.num_frames,
            "motion_bucket_id": self.motion_bucket_id,
            "noise_aug_strength": self.noise_aug_strength,
            "director_prompt": self.director_prompt,
            "end_frame_prompt": self.end_frame_prompt,
            "negative_prompt": self.negative_prompt,
            "notes": list(self.notes),
            "spatial_plan": self.spatial_plan or {},
            "camera_movement": self.camera_movement,
            "framing": self.framing,
            "performance_direction": self.performance_direction,
            "edit_intent": self.edit_intent,
            "continuity_priorities": list(self.continuity_priorities or []),
            "shot_spec": self.shot_spec,
            "visible_character_count": self.visible_character_count,
            "dialogue_speaker": self.dialogue_speaker,
            "offscreen_dialogue": self.offscreen_dialogue,
            "empty_insert": self.empty_insert,
            "mid_frame_prompt": self.mid_frame_prompt,
            "temporal_keyframes": [dict(item) for item in (self.temporal_keyframes or [])],
            "motion_reference_video": self.motion_reference_video,
            "motion_reference_source": dict(self.motion_reference_source or {}),
            "performance_reference_audio": self.performance_reference_audio,
            "required_engine_capabilities": list(self.required_engine_capabilities or []),
        }


class VideoDirectorService:
    """Plans model-facing motion and continuity constraints per atomic scene."""

    ACTION_TERMS = (
        "走", "跑", "追", "打斗", "打架", "击打", "殴打", "撞", "摔", "推", "拉", "转身", "递", "拿起", "放下",
        "knock", "run", "walk", "push", "pull", "turn", "fight", "chase", "handoff", "hand over",
    )
    EMOTION_TERMS = (
        "哭", "笑", "愣", "惊", "怒", "尴尬", "羞", "沉默", "看着", "凝视", "抬眼", "垂眼",
        "smile", "cry", "stare", "hesitate", "shock", "angry", "embarrassed", "raise", "glance",
        "reaction", "react", "listening", "absorbing",
    )
    PROP_TERMS = (
        "杯", "咖啡", "手机", "信", "纸条", "门", "钥匙", "照片", "latte", "phone",
        "letter", "note", "door", "cup",
    )

    def __init__(self, *, provider: str | None = None, duration_override: float | None = None,
                 planning_only: bool = False):
        self.provider = provider
        self.duration_override = duration_override
        self.planning_only = planning_only

    def _timing(self, scene, dialogue, shot_role, specification) -> tuple[float, int, int]:
        provider = self.provider or os.getenv("GENERATION_PROVIDER") or settings.GENERATION_PROVIDER
        omni = not self.planning_only and provider.strip().lower() == "local_omni"
        tracked = bool(specification and (specification.motion_tracks or specification.union_control) and not self.planning_only)
        if tracked and provider.strip().lower() != "local_comfyui":
            raise ValueError("运动控制镜头需要 local_comfyui 和对应的 LTX-2.5 引擎")
        if self.planning_only:
            # Storyboard and spatial checks can run before a renderer is selected.
            fps, capacity = 24, 120.0
        elif omni:
            from src.services.local_omni_provider import LTX_FPS, LTX_MAX_SECONDS, ltx_frames

            fps, capacity = LTX_FPS, LTX_MAX_SECONDS
            if specification and (
                "temporal_keyframes" in specification.required_engine_capabilities
                or specification.motion_reference_video
                or specification.performance_reference_audio
            ):
                raise ValueError("local_omni only supports first-frame conditioning. "
                                 "Choose a workflow supporting the shot's required controls.")
            if specification and specification.required_engine_capabilities and not settings.GENERATION_REQUIRE_VIDEO_REVIEW:
                raise ValueError("Enable video review to verify character and performance requirements for local_omni")
        else:
            fps = max(8, int(settings.GENERATION_VIDEO_MODEL_FPS))
            capacity = min(float(settings.GENERATION_VIDEO_MAX_SECONDS), int(settings.GENERATION_VIDEO_MAX_FRAMES) / fps)
        if not math.isfinite(capacity) or capacity <= 0:
            raise ValueError("Video workflow duration capacity must be finite and positive")
        duration = min(self._target_duration(dialogue, shot_role), capacity)
        if specification and specification.duration_seconds is not None:
            duration = specification.duration_seconds
        fixed = (omni or tracked) and self.duration_override is not None
        if fixed:
            duration = float(self.duration_override)
        if not math.isfinite(duration) or duration > capacity or (omni and duration < 1):
            raise ValueError("Shot specification exceeds video workflow duration capacity")
        audio_duration = getattr(scene, "audio_duration", None)
        if dialogue.lower() not in NO_DIALOGUE_MARKERS and isinstance(audio_duration, (int, float)):
            if not math.isfinite(audio_duration) or audio_duration < 0:
                raise ValueError("Dialogue audio duration must be finite and nonnegative")
            if audio_duration > 0:
                margin = 0.3
                if omni or self.planning_only:
                    margin = max(margin, settings.GENERATION_RHYTHM_MAX_DIALOGUE_MARGIN_SECONDS) + 1 / fps
                required = audio_duration + margin
                limit = duration if fixed else capacity
                if required > limit and not self.planning_only:
                    raise ValueError(
                        f"Dialogue needs {required:.2f}s including reaction room but this shot supports {limit:.2f}s. "
                        "Please split the dialogue into atomic shots or configure a longer video workflow"
                    )
                duration = max(duration, required)
        if tracked:
            return duration, fps, track_frame_count(duration, fps, settings.GENERATION_VIDEO_MAX_FRAMES)
        if omni:
            return duration, fps, ltx_frames(duration, fps)
        return duration, fps, max(8, math.ceil(duration * fps))

    def plan_scene(self, scene, project_id: int | None = None, visible_characters: Iterable[dict] = (),
                   story_contract: dict | None = None) -> VideoShotPlan:
        visual = (scene.visual_description or "").strip()
        prompt = (scene.image_prompt or visual).strip()
        dialogue = (scene.dialogue or "").strip()
        visible = list(visible_characters or [])
        story = story_contract if isinstance(story_contract, dict) else {}
        binding = scene_binding(scene)
        speaker, offscreen, empty_insert = dialogue_staging(scene, story, visible, binding)
        listening = offscreen and not empty_insert
        raw_spec = getattr(scene, "shot_spec", None)
        specification = ShotSpecification.model_validate(raw_spec) if isinstance(raw_spec, dict) else None
        visual_style = self._visual_style_prompt(project_id)
        shot_aesthetic = {} if empty_insert else self._shot_aesthetic_profile(scene, visible_count=len(visible))
        if shot_aesthetic.get("prompt"):
            visual_style = self._append_sentence(visual_style, shot_aesthetic["prompt"])
        shot_role = (
            specification.shot_role
            if specification and specification.shot_role
            else self._shot_role(visual, prompt, dialogue)
        )
        if (
            shot_role == "establishing"
            and not (specification and specification.shot_role)
            and visible
            and not self._contains_any(visual or prompt, ("wide shot", "establishing shot", "全景", "空镜"))
        ):
            shot_role = "emotion_reaction"
        action_intensity = self._action_intensity(visual, prompt)
        if specification and specification.action_intensity:
            action_intensity = specification.action_intensity
        duration, fps, num_frames = self._timing(scene, dialogue, shot_role, specification)
        audio_duration = getattr(scene, "audio_duration", None)
        # Preserve the authored role and audio timing, but stage the visible beat.
        visual_role = shot_role
        if empty_insert:
            visual_role = "establishing"
        elif shot_role == "dialogue_reaction" and (listening or dialogue.lower() in NO_DIALOGUE_MARKERS):
            visual_role = "emotion_reaction"
        motion, noise = self._motion_params(visual_role, action_intensity)
        screen = screen_direction(visual, len(visible))
        spatial_plan = self._spatial_plan(visual if screen else prompt or visual, visual_role, visible, binding)
        camera_movement = self._camera_movement(visual_role, action_intensity)
        if screen:
            camera_movement = "locked camera, preserve the display and eyeline"
        if specification and specification.camera_movement:
            camera_movement = specification.camera_movement
        if specification and specification.camera_intensity:
            camera_movement += f" (camera intensity: {specification.camera_intensity})"
        framing = str(spatial_plan.get("shot_scale") or "medium shot")
        performance_direction = self._performance_direction(visual_role)
        if offscreen and specification and specification.performance_reference_audio:
            raise ValueError("画外音镜头不能用表演音频驱动画内角色，请改用普通配音或移除表演音频")
        if listening:
            performance_direction = self._append_sentence(performance_direction, "Silent reaction, lips closed")
        if specification:
            performance_direction = self._append_sentence(performance_direction, specification.direction_text())
        edit_intent = self._edit_intent(visual_role, action_intensity)
        continuity_priorities = self._continuity_priorities(visual_role, visible, spatial_plan)
        if specification:
            continuity_priorities.extend(specification.continuity_constraints)
            spatial_plan["continuity_prompt"] = self._append_sentence(
                spatial_plan.get("continuity_prompt"), "; ".join(specification.continuity_constraints),
            )
        director_prompt = self._director_prompt(
            visual or prompt,
            visual_role,
            action_intensity,
            visible,
            spatial_plan,
            visual_style,
            dialogue="" if offscreen else dialogue,
            camera_movement=camera_movement,
            framing=framing,
            performance_direction=performance_direction,
            edit_intent=edit_intent,
        )
        end_frame_prompt = self._end_frame_prompt(
            prompt or visual, visual_role, action_intensity, visible, spatial_plan, visual_style,
            camera_movement=camera_movement,
            edit_intent=edit_intent,
        )
        def story_value(key: str) -> str:
            value = story.get(key)
            return value.strip()[:500] if isinstance(value, str) else ""

        if bound := binding_prompt(scene):
            director_prompt = self._append_sentence(director_prompt, bound)
        if ending_bound := binding_prompt(scene, ending=True):
            end_frame_prompt = self._append_sentence(end_frame_prompt, ending_bound)
        action = story_value("single_action")
        start = story_value("precondition")
        ending = story_value("result_state")
        # Lead with observable facts so truncated text conditioning still covers the shot.
        beats = [f"{label}: {value}." for label, value in (
            ("Starting state", start), ("One action", action), ("End state", ending)
        ) if value]
        if beats:
            director_prompt = " ".join([*beats, director_prompt])
        for key, label in (("trigger", "Trigger"), ("obstacle", "Conflict")):
            value = story_value(key)
            if value:
                director_prompt = self._append_sentence(director_prompt, f"{label}: {value}")
        if ending:
            end_frame_prompt = self._append_sentence(end_frame_prompt, f"End state: {ending}")
        mid_frame_prompt = self._mid_frame_prompt(
            prompt or visual,
            visual_role,
            action_intensity,
            visible,
            spatial_plan,
            visual_style,
            performance_direction=performance_direction,
            camera_movement=camera_movement,
        )
        if screen:
            mid_frame_prompt = f"{screen}. {mid_frame_prompt}"
        coverage = ""
        if empty_insert:
            coverage = ("Offscreen dialogue. " if offscreen else "") + "Empty insert: no people or speaking faces enter the frame."
        elif listening:
            coverage = "Offscreen dialogue. Show only the silent listener(s), lips closed. No one enters frame."
        elif speaker and visible:
            coverage = f"Only {speaker} speaks. Keep any other visible mouths closed."
        if coverage:
            director_prompt = f"{coverage} {director_prompt}"
            mid_frame_prompt = f"{coverage} {mid_frame_prompt}"
            end_frame_prompt = f"{coverage} {end_frame_prompt}"
        temporal_keyframes = self._temporal_keyframe_plan(
            mid_frame_prompt,
            shot_role=visual_role,
            action_intensity=action_intensity,
            duration_seconds=duration,
            performance_intensity=(specification.performance_intensity if specification else None),
            specification=specification,
        )
        if specification:
            ending_states = [
                f"{state.character_name}: {state.end_state}"
                for state in specification.character_states if state.end_state
            ]
            ending_assets = [
                f"{asset.asset_id}: " + ", ".join(
                    f"{key}={value}" for key, value in asset.end_state.items()
                )
                for asset in specification.continuity_assets if asset.end_state
            ]
            end_frame_prompt = self._append_sentence(
                end_frame_prompt,
                "; ".join(ending_states + ending_assets + specification.continuity_constraints),
            )
        negative_prompt = self._negative_prompt(project_id, shot_aesthetic)
        if listening or empty_insert:
            negative_prompt = f"talking, moving lips, extra faces, people entering frame, {negative_prompt}"
        prop = (
            detail_beat(visual, len(visible), action)
            or prop_beat(action or visual, len(visible))
            or gaze_lift(action or visual, visual, len(visible))
        )
        if prop and not screen:
            director_prompt = f"{prop.motion} {director_prompt}"
            end_frame_prompt = f"{prop.ending}. {end_frame_prompt}"
            negative_prompt = f"{prop.negative}, {negative_prompt}"
        if screen:
            director_prompt = f"{screen}. Eyes settle on the display, head stays turned away from camera. " + director_prompt
            negative_prompt = f"{SCREEN_NEGATIVE}, {negative_prompt}"
            end_frame_prompt = f"{screen}. {end_frame_prompt}"
        notes = [
            "single continuous shot",
            "preserve the source keyframe identity and layout",
            "avoid introducing new people, props, or scene changes",
        ]
        if any(story_value(key) for key in ("precondition", "trigger", "obstacle", "single_action", "result_state")):
            notes.append("story cause-action-result contract supplied from current project script")
        if project_id is not None:
            notes.append(f"project_id={project_id}")
        if isinstance(audio_duration, (int, float)) and audio_duration > 0:
            notes.append(f"timed to measured dialogue audio: {audio_duration:.3f}s")
        plan = VideoShotPlan(
            shot_role=shot_role,
            action_intensity=action_intensity,
            target_duration_seconds=duration,
            fps=fps,
            num_frames=num_frames,
            motion_bucket_id=motion,
            noise_aug_strength=noise,
            director_prompt=director_prompt,
            end_frame_prompt=end_frame_prompt,
            negative_prompt=negative_prompt,
            notes=notes,
            spatial_plan=spatial_plan,
            camera_movement=camera_movement,
            framing=framing,
            performance_direction=performance_direction,
            edit_intent=edit_intent,
            continuity_priorities=continuity_priorities,
            shot_spec=specification.model_dump() if specification else None,
            visible_character_count=len(visible),
            dialogue_speaker=speaker,
            offscreen_dialogue=offscreen,
            empty_insert=empty_insert,
            mid_frame_prompt=mid_frame_prompt,
            temporal_keyframes=[] if specification and (specification.motion_tracks or specification.union_control) else temporal_keyframes,
            motion_reference_video=(specification.motion_reference_video if specification else ""),
            performance_reference_audio=(specification.performance_reference_audio if specification else ""),
            required_engine_capabilities=(
                list(specification.required_engine_capabilities) if specification else []
            ),
        )
        return plan

    def normalize_clip(
        self,
        input_path: str,
        output_path: str,
        target_duration: float | None = None,
        preserve_audio: bool = False,
        preserve_provider_quality: bool = False,
        trim_guide_padding: bool = False,
        audio_source: str | None = None,
    ) -> str:
        """Convert generated clips to production preview settings when possible."""
        if not settings.GENERATION_VIDEO_POSTPROCESS:
            return input_path
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            logger.warning("ffmpeg/ffprobe unavailable; skip video postprocess")
            return input_path
        source = Path(input_path)
        if not source.is_file() or source.stat().st_size <= 0:
            return input_path
        try:
            duration = self._probe_duration(source)
        except Exception as exc:
            logger.warning("Cannot probe generated clip {}; skip postprocess: {}", source, exc)
            return input_path
        if duration <= 0:
            return input_path
        source_pixel_format = None
        source_geometry = None
        if preserve_provider_quality:
            try:
                source_pixel_format = self._probe_pixel_format(source)
            except Exception as exc:
                logger.debug("Cannot probe generated clip pixel format {}; using compatible encoding: {}", source, exc)
            try:
                source_geometry = self._probe_geometry(source)
            except Exception as exc:
                logger.debug("Cannot probe generated clip geometry {}; using configured output geometry: {}", source, exc)
        high_bit_depth = bool(source_pixel_format and re.search(r"(?:p|yuv)\d{2}le$", source_pixel_format.lower()))
        high_chroma = bool(
            preserve_provider_quality
            and source_pixel_format
            and "yuv444" in source_pixel_format.lower()
        )
        destination = Path(output_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source_geometry and source_geometry[0] > 0 and source_geometry[1] > 0:
            width, height = source_geometry[:2]
        else:
            width = int(settings.GENERATION_WIDTH)
            height = int(settings.GENERATION_HEIGHT)
        if preserve_provider_quality and source_geometry:
            # A provider's resolution/aspect ratio/fps are part of its output
            # contract. Do not silently downscale a 1080p/4K Seedance clip to
            # the local ComfyUI canvas during the normalization pass.
            filters = ["setsar=1"]
        else:
            if str(getattr(settings, "GENERATION_VIDEO_FRAME_FIT_MODE", "cover")).strip().lower() == "contain":
                filters = [
                    f"scale={width}:{height}:force_original_aspect_ratio=decrease",
                    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
                    "setsar=1",
                    f"fps={int(settings.GENERATION_VIDEO_OUTPUT_FPS)}",
                ]
            else:
                # Cover-fill prevents the local SVD landscape fallback from
                # becoming a portrait video with black bars. The crop is
                # centered so the keyframe's central actor remains readable.
                filters = [
                    f"scale={width}:{height}:force_original_aspect_ratio=increase",
                    f"crop={width}:{height}:(iw-ow)/2:(ih-oh)/2",
                    "setsar=1",
                    f"fps={int(settings.GENERATION_VIDEO_OUTPUT_FPS)}",
                ]
        minimum = target_duration or settings.GENERATION_VIDEO_TARGET_SECONDS
        if trim_guide_padding:
            # Local models quantize output length to their latent-frame grid.
            # Trim at the delivery rate, after any fps conversion.
            output_fps = (
                source_geometry[2] if preserve_provider_quality and source_geometry
                else settings.GENERATION_VIDEO_OUTPUT_FPS
            )
            if not output_fps or output_fps <= 0:
                raise ValueError("Frame-accurate trimming requires a known output frame rate")
            filters.append(f"trim=end_frame={max(1, round(minimum * output_fps))}")
        if duration < minimum:
            shortage = minimum - duration
            if shortage > max(0.0, settings.GENERATION_VIDEO_MAX_FREEZE_SECONDS):
                raise ValueError(
                    f"Generated clip is {shortage:.3f}s too short; regenerate a longer clip instead of freezing the last frame"
                )
            filters.append(f"tpad=stop_mode=clone:stop_duration={shortage:.3f}")
        output_pixel_format = (
            "yuv420p10le" if high_bit_depth
            else "yuv444p" if high_chroma
            else "yuv420p"
        )
        filters.append(f"format={output_pixel_format}")
        command = [
            "ffmpeg", "-y", "-v", "error", "-i", str(source),
        ]
        if audio_source:
            if not Path(audio_source).is_file():
                raise ValueError("Dialogue audio file does not exist")
            command.extend(["-i", str(audio_source)])
        command.extend(["-vf", ",".join(filters), "-map", "0:v:0"])
        if audio_source:
            command.extend(["-map", "1:a:0", "-af", "apad", "-shortest", "-c:a", "aac", "-b:a", "192k"])
        elif preserve_audio:
            command.extend(["-map", "0:a?", "-c:a", "aac", "-b:a", "192k"])
        else:
            command.append("-an")
        video_codec = "libx265" if high_bit_depth else "libx264"
        pixel_format = output_pixel_format
        command.extend([
            "-c:v", video_codec, "-preset", "slow", "-crf", "18",
            "-pix_fmt", pixel_format, "-movflags", "+faststart",
        ])
        if high_bit_depth:
            command.extend(["-tag:v", "hvc1"])
        command.append(str(destination))
        try:
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=300)
            return str(destination)
        except Exception as exc:
            logger.warning("Video postprocess failed for {}; keep original: {}", source, exc)
            # ffmpeg may leave a truncated file when encoding fails. Never let
            # that artifact shadow the valid source on retry or recovery.
            try:
                destination.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logger.debug("Cannot remove failed normalized clip {}: {}", destination, cleanup_exc)
            return input_path

    @staticmethod
    def _contains_any(text: str, terms: Iterable[str]) -> bool:
        lower = text.lower()
        for term in terms:
            term = term.lower()
            if not re.fullmatch(r"[a-z]+(?:[ -][a-z]+)*", term):
                if term in lower:
                    return True
                continue
            forms = {term, term + "s", term + "es", term + "ed", term + "ing"}
            if term.endswith("e"):
                forms.update({term + "d", term[:-1] + "ing"})
            if term.endswith("y"):
                forms.update({term[:-1] + "ies", term[:-1] + "ied"})
            if term == "run":
                forms.update({"ran", "running"})
            if term == "fight":
                forms.add("fought")
            pattern = "|".join(re.escape(form) for form in forms)
            if re.search(r"(?<![a-z])(?:" + pattern + r")(?![a-z])", lower):
                return True
        return False

    def _shot_role(self, visual: str, prompt: str, dialogue: str) -> str:
        text = visual.strip() or prompt
        if self._contains_any(text, self.ACTION_TERMS):
            return "action"
        if self._contains_any(text, self.PROP_TERMS):
            return "prop_interaction"
        if self._contains_any(text, self.EMOTION_TERMS):
            return "emotion_reaction"
        if dialogue.strip().lower() not in NO_DIALOGUE_MARKERS:
            return "dialogue_reaction"
        return "establishing"

    def _action_intensity(self, visual: str, prompt: str) -> str:
        text = visual.strip() or prompt
        if self._contains_any(text, ("跑", "追", "打斗", "打架", "击打", "殴打", "撞", "摔", "fight", "chase", "run")):
            return "high"
        if self._contains_any(text, self.ACTION_TERMS):
            return "medium"
        return "low"

    def _target_duration(self, dialogue: str, shot_role: str) -> float:
        base = float(settings.GENERATION_VIDEO_TARGET_SECONDS)
        if dialogue.strip().lower() in NO_DIALOGUE_MARKERS:
            return max(2.8, min(float(settings.GENERATION_VIDEO_MAX_SECONDS), base))
        chinese_chars = len(re.findall(r"[\u4e00-\u9fff]", dialogue))
        latin_words = len(re.findall(r"[A-Za-z0-9']+", dialogue))
        speech_seconds = chinese_chars / 4.2 + latin_words / 2.4
        role_padding = 0.8 if shot_role in {"emotion_reaction", "dialogue_reaction"} else 0.5
        return round(max(base, min(float(settings.GENERATION_VIDEO_MAX_SECONDS), speech_seconds + role_padding)), 2)

    def _motion_params(self, shot_role: str, action_intensity: str) -> tuple[int, float]:
        if action_intensity == "high":
            return 150, 0.035
        if shot_role == "prop_interaction":
            return 118, 0.018
        if shot_role in {"emotion_reaction", "dialogue_reaction"}:
            return 92, 0.012
        if shot_role == "establishing":
            return 105, 0.015
        return 127, 0.02

    def _camera_movement(self, shot_role: str, action_intensity: str) -> str:
        """Choose one unambiguous camera move instead of a generic cinematic tag."""
        if action_intensity == "high":
            return "controlled tracking movement that follows the action"
        return {
            "prop_interaction": "restrained push-in toward the prop with stable hands",
            "emotion_reaction": "locked-off camera with a barely perceptible push-in",
            "dialogue_reaction": "gentle conversational push-in with stable face framing",
            "establishing": "slow lateral drift with a level horizon",
        }.get(shot_role, "subtle stabilized camera movement")

    def _performance_direction(self, shot_role: str) -> str:
        return {
            "action": "clear physical cause and effect; finish in a readable settled pose",
            "prop_interaction": "hands move deliberately and keep the prop visible through the handoff",
            "emotion_reaction": "micro-expression changes gradually; eyes lead the reaction before the head",
            "dialogue_reaction": "natural breathing, exact lip timing, restrained eye movement and listening posture",
            "establishing": "environment carries the beat with subtle background life and no invented people",
        }.get(shot_role, "natural restrained short-drama performance")

    def _edit_intent(self, shot_role: str, action_intensity: str) -> str:
        if shot_role == "emotion_reaction":
            return "hold the final reaction for a clean reaction cut"
        if shot_role == "prop_interaction":
            return "end on the prop result for a motivated match cut"
        if shot_role == "action" or action_intensity == "high":
            return "end at the action result with enough screen direction for a hard cut"
        if shot_role == "establishing":
            return "open the location cleanly and leave a stable cut-in point"
        return "end on a settled eyeline for a clean dialogue cut"

    def _continuity_priorities(self, shot_role: str, visible_characters: list[dict], spatial_plan: dict) -> list[str]:
        priorities = ["identity and wardrobe", "180-degree screen direction", "background geometry"]
        if visible_characters:
            priorities.append("character eyeline and relative positions")
        if spatial_plan.get("prop_focus"):
            priorities.append("prop position and hand visibility")
        if shot_role in {"dialogue_reaction", "emotion_reaction"}:
            priorities.append("facial performance and lip timing")
        return priorities

    def _spatial_plan(self, prompt: str, shot_role: str, visible_characters: list[dict], binding=None) -> dict:
        text = prompt.lower()
        names = [str(item.get("name") or f"character {index + 1}") for index, item in enumerate(visible_characters)]
        if any(term in text for term in ("close-up", "close up", "特写", "脸部", "face")):
            shot_scale = "close-up"
        elif len(names) >= 2 or any(term in text for term in ("two-shot", "two shot", "对峙", "面对面")):
            shot_scale = "medium two-shot"
        elif shot_role == "establishing" or any(term in text for term in ("wide", "全景", "街景", "room", "location")):
            shot_scale = "wide establishing shot"
        else:
            shot_scale = "medium shot"

        if any(term in text for term in ("俯拍", "overhead", "top-down")):
            camera_angle = "slight overhead angle"
        elif any(term in text for term in ("低角度", "low angle")):
            camera_angle = "low eye-line angle"
        elif any(term in text for term in ("侧脸", "profile", "side")):
            camera_angle = "stable side angle"
        else:
            camera_angle = "eye-level angle"

        screen = screen_direction(prompt, len(names))
        if screen:
            camera_angle = "over the shoulder, " + camera_angle
        slots = ["frame left", "frame right", "center", "background left", "background right"]
        positions = {}
        for index, name in enumerate(names):
            explicit_position = self._explicit_screen_position(prompt, name)
            if explicit_position:
                positions[name] = explicit_position
            elif len(names) == 1:
                positions[name] = "edge of frame" if screen else "center foreground"
            else:
                positions[name] = slots[index % len(slots)]
        eyelines = {
            name: direction
            for name in names
            if (direction := self._explicit_eyeline_direction(prompt, name, names))
        }
        if screen:
            eyelines.setdefault(names[0], "toward the monitor in front")
        coordinates = {}
        for person in (binding or {}).get("people", []):
            name = person["name"]
            pos = person.get("position")
            if name in positions and pos:
                positions[name] = "frame " + pos["side"]
                coordinates[name] = {"x": pos["x"], "y": pos["y"]}
                if pos.get("gaze"):
                    eyelines[name] = pos["gaze"]
        prop_focus = "computer display" if screen else self._prop_focus(prompt)
        axis = "keep a fixed 180-degree screen direction; do not flip left/right positions"
        continuity = (
            f"{shot_scale}, {camera_angle}; "
            + ", ".join(f"{name} at {position}" for name, position in positions.items())
            + ("; " + ", ".join(f"{name} looks {direction}" for name, direction in eyelines.items()) if eyelines else "")
            + (f"; prop focus: {prop_focus}" if prop_focus else "")
            + f"; {axis}."
        )
        control_references = {
            "pose_reference_prompt": (
                f"Pose control for {shot_scale}: "
                + ", ".join(f"{name} {position}" for name, position in positions.items())
                + ("; " + ", ".join(f"{name} eyeline {direction}" for name, direction in eyelines.items()) if eyelines else "")
                + "; one readable short-drama action beat; stable limbs and eye lines."
            ),
            "depth_reference_prompt": (
                f"Depth control: {shot_scale}, foreground subject separation, stable room geometry"
                + (f", prop {prop_focus} remains visible" if prop_focus else "")
                + "."
            ),
            "camera_reference_prompt": f"Camera control: {camera_angle}; {axis}",
        }
        return {
            "shot_scale": shot_scale,
            "camera_angle": camera_angle,
            "camera_axis": axis,
            "character_positions": positions,
            "screen_coordinates": coordinates,
            "character_eyelines": eyelines,
            "prop_focus": prop_focus,
            "continuity_prompt": continuity,
            "control_references": control_references,
        }

    @staticmethod
    def _explicit_screen_position(prompt: str, character_name: str) -> str:
        text = str(prompt or "").lower()
        name = re.escape(str(character_name or "").lower())
        candidates = (
            ("frame left", rf"{name}[^.;，。]{{0,80}}(?:at|on|stays|站在|位于)\s*(?:the\s*)?(?:frame|screen)?\s*left"),
            ("frame right", rf"{name}[^.;，。]{{0,80}}(?:at|on|stays|站在|位于)\s*(?:the\s*)?(?:frame|screen)?\s*right"),
            ("center foreground", rf"{name}[^.;，。]{{0,80}}(?:at|in|stays|站在|位于)\s*(?:the\s*)?(?:frame\s*)?center"),
        )
        for position, pattern in candidates:
            if re.search(pattern, text, re.I):
                return position
        if len(character_name or "") and len(text.split()) < 60:
            if "画面左" in text or "屏幕左" in text:
                return "frame left"
            if "画面右" in text or "屏幕右" in text:
                return "frame right"
        return ""

    @staticmethod
    def _explicit_eyeline_direction(prompt: str, character_name: str, cast=()) -> str:
        text = str(prompt or "").lower()
        name = re.escape(str(character_name or "").lower())
        if len(cast) > 1:
            # Never attach the next actor's gaze to an earlier name in the same sentence.
            names = "|".join(re.escape(n.lower()) for n in sorted(cast, key=len, reverse=True))
            segments = re.split(f"({names})", text)
            text = "。".join(segments[i] + segments[i+1] for i in range(1, len(segments), 2)
                            if segments[i] == character_name.lower())
        for direction in ("screen right", "screen left"):
            if re.search(
                rf"{name}[^.;，。]{{0,100}}(?:look(?:s|ing)?|eyeline|gaze|看向|望向)\s*(?:toward\s*)?{direction}",
                text,
                re.I,
            ):
                return direction
        if "看向画面右" in text or "视线向右" in text:
            return "screen right"
        if "看向画面左" in text or "视线向左" in text:
            return "screen left"
        return ""

    def _prop_focus(self, prompt: str) -> str:
        for term in self.PROP_TERMS:
            if self._contains_any(prompt, (term,)):
                return term
        return ""

    def _director_prompt(
        self,
        prompt: str,
        shot_role: str,
        action_intensity: str,
        visible_characters: list[dict],
        spatial_plan: dict,
        visual_style: str = "",
        dialogue: str = "",
        camera_movement: str = "",
        framing: str = "",
        performance_direction: str = "",
        edit_intent: str = "",
    ) -> str:
        identity = self._identity_prompt(visible_characters)
        role_guidance = {
            "action": "Make the action readable as one continuous movement with clear start, middle, and end.",
            "prop_interaction": "Keep hands and the important prop visible; do not change the prop type, color, or position abruptly.",
            "emotion_reaction": "Use subtle facial expression and head movement; preserve face structure and wardrobe.",
            "dialogue_reaction": "Use natural breathing, small eye movement, and restrained reaction timing.",
            "establishing": "Use gentle cinematic camera drift while keeping the location stable.",
        }.get(shot_role, "Use natural short-drama motion.")
        camera_guidance = {
            "action": "controlled tracking or pan that follows the action without a cut",
            "prop_interaction": "stable medium camera with a restrained push-in on the prop",
            "emotion_reaction": "locked or very slow push-in that preserves the eyeline",
            "dialogue_reaction": "gentle conversational push-in with stable face framing",
            "establishing": "slow cinematic drift with stable horizon and room geometry",
        }.get(shot_role, "subtle cinematic camera movement without a cut")
        camera_guidance = camera_movement or camera_guidance
        spoken_line = str(dialogue or "").strip()
        if spoken_line and spoken_line.lower() not in NO_DIALOGUE_MARKERS:
            dialogue_guidance = (
                f"Dialogue and lip sync: deliver the exact spoken line \"{spoken_line}\"; "
                "mouth movement starts and stops with the line, natural pauses and restrained facial acting, "
                "keep the speaking character's eyeline readable."
            )
        else:
            dialogue_guidance = "Dialogue and lip sync: no spoken dialogue; keep mouths relaxed and do not invent speech."
        spatial = f" Spatial continuity contract: {spatial_plan.get('continuity_prompt', '')}"
        camera_contract = (
            f" Structured camera contract: framing={framing or spatial_plan.get('shot_scale', 'medium shot')}; "
            f"movement={camera_movement or camera_guidance}; performance={performance_direction or role_guidance}; "
            f"editorial intent={edit_intent or 'clean cut point'}."
        )
        return (
            f"Subject and setting: {prompt}. Action and performance: {role_guidance} "
            f"Shot role: {shot_role}. Motion intensity: {action_intensity}. "
            f"Camera direction: {camera_guidance}. {camera_contract} "
            f"{dialogue_guidance} "
            f"Timing: one readable atomic beat with a clear beginning, development, and settled ending; "
            f"continuous real-time motion, no jump cut, no time-lapse."
            f"{identity}{spatial} Style and finish: {visual_style} "
            f"Continuity constraints: cinematic short-drama clip, stable identity, stable background, "
            f"stable wardrobe and props, no new people."
        )

    def _end_frame_prompt(
        self,
        prompt: str,
        shot_role: str,
        action_intensity: str,
        visible_characters: list[dict],
        spatial_plan: dict,
        visual_style: str = "",
        camera_movement: str = "",
        edit_intent: str = "",
    ) -> str:
        identity = self._identity_prompt(visible_characters, prefix=" Keep identity anchors unchanged")
        ending = {
            "action": "the action has just completed, body pose naturally settled, readable result of the movement",
            "prop_interaction": "the important prop remains visible after the hand interaction, hands separated clearly",
            "emotion_reaction": "the face holds the final emotional reaction, subtle eyes and head position changed",
            "dialogue_reaction": "the character finishes the reaction beat, natural breathing and attentive eye line",
            "establishing": "the same location after a gentle camera drift, stable layout and atmosphere",
        }.get(shot_role, "the same shot at the end of one short-drama beat")
        return (
            f"{prompt}. End frame: {ending}. Motion intensity was {action_intensity}."
            f"{identity} Camera movement settles after {camera_movement or 'subtle motion'}; "
            f"editorial intent: {edit_intent or 'clean cut point'}. "
            f"Preserve spatial contract: {spatial_plan.get('continuity_prompt', '')} "
            f"{visual_style} Same scene, same wardrobe, same props, no new people, cinematic short-drama keyframe."
        )

    def _mid_frame_prompt(
        self,
        prompt: str,
        shot_role: str,
        action_intensity: str,
        visible_characters: list[dict],
        spatial_plan: dict,
        visual_style: str = "",
        performance_direction: str = "",
        camera_movement: str = "",
    ) -> str:
        identity = self._identity_prompt(
            visible_characters, prefix=" Keep all identity anchors unchanged",
        )
        development = {
            "action": "the action is at its clearest readable peak with coherent body mechanics",
            "prop_interaction": "the hand and important prop make clear believable contact",
            "emotion_reaction": "the emotional reaction reaches its most readable expression without exaggeration",
            "dialogue_reaction": "the speaking or listening performance reaches the key emotional emphasis",
            "establishing": "the camera reaches the most informative view of the same location",
        }.get(shot_role, "the dramatic beat reaches its clearest visual development")
        return (
            f"{prompt}. Middle performance keyframe: {development}. "
            f"Motion intensity: {action_intensity}. Performance: {performance_direction}."
            f"{identity} Camera remains on the same path: {camera_movement or 'subtle cinematic motion'}. "
            f"Preserve spatial contract: {spatial_plan.get('continuity_prompt', '')} "
            f"{visual_style} Same scene, same wardrobe, same props, no new people, "
            f"cinematic short-drama development keyframe."
        )

    def _temporal_keyframe_plan(
        self,
        mid_frame_prompt: str,
        *,
        shot_role: str,
        action_intensity: str,
        duration_seconds: float,
        performance_intensity: int | None = None,
        specification: ShotSpecification | None = None,
    ) -> list[dict]:
        """Place visual anchors at meaningful performance beats within one shot."""
        maximum = max(1, int(settings.GENERATION_VIDEO_MAX_MID_KEYFRAMES))
        needs_two = bool(
            maximum >= 2
            and duration_seconds >= settings.GENERATION_VIDEO_MID_KEYFRAME_MIN_SECONDS
            and (
                action_intensity == "high"
                or shot_role == "prop_interaction"
                or duration_seconds >= 5.0
                or (isinstance(performance_intensity, int) and performance_intensity >= 4)
            )
        )
        if not needs_two:
            position = float(settings.GENERATION_VIDEO_MID_KEYFRAME_POSITION)
            anchor = {
                "position": position,
                "role": "performance_peak",
                "strength": 0.85,
                "prompt": mid_frame_prompt,
            }
            if specification:
                anchor["prompt"] = self._append_sentence(
                    anchor["prompt"], specification.temporal_state_directive(position),
                )
            return [anchor]

        phases = {
            "action": (
                (0.32, "action_commitment", "The body has clearly committed to the action; weight shift and limb direction are physically coherent before impact."),
                (0.68, "action_peak", "The action reaches its readable consequence; contact, balance and reaction remain physically coherent."),
            ),
            "prop_interaction": (
                (0.34, "prop_approach", "The hand approaches the established prop with separated fingers and an unambiguous reach direction."),
                (0.66, "prop_contact", "The established hand makes believable contact with the same prop; ownership and orientation are visually clear."),
            ),
            "emotion_reaction": (
                (0.36, "emotion_onset", "The emotional change has begun in the eyes and facial muscles while the head pose remains restrained."),
                (0.70, "emotion_peak", "The emotion reaches its clearest restrained expression with stable facial anatomy and eye line."),
            ),
            "dialogue_reaction": (
                (0.36, "dialogue_emphasis", "The line reaches its first meaningful emphasis with natural mouth shape, breath and attentive eye line."),
                (0.70, "dialogue_response", "The spoken or listening beat resolves into a readable reaction without exaggerated mouth or head motion."),
            ),
        }.get(shot_role, (
            (0.35, "visual_development", "The shot reaches a clearer informative view while preserving the same layout and subject positions."),
            (0.68, "visual_peak", "The visual beat reaches its strongest composition before settling toward the approved ending."),
        ))
        anchors = [
            {
                "position": position,
                "role": role,
                "strength": 0.82 if index == 0 else 0.88,
                "prompt": self._append_sentence(mid_frame_prompt, directive),
            }
            for index, (position, role, directive) in enumerate(phases[:maximum])
        ]
        if specification:
            for anchor in anchors:
                anchor["prompt"] = self._append_sentence(
                    anchor["prompt"],
                    specification.temporal_state_directive(anchor["position"]),
                )
        return anchors

    def _negative_prompt(self, project_id: int | None = None, shot_aesthetic: dict | None = None) -> str:
        base = settings.GENERATION_QUALITY_NEGATIVE_APPEND
        if project_id is not None:
            try:
                from src.services.visual_style_assets import VisualStyleAssetService
                style_negative = VisualStyleAssetService().generation_negative_for_project(project_id)
                if style_negative:
                    base = f"{base}, {style_negative}" if base else style_negative
            except Exception:
                pass
        video_terms = (
            "face morphing, identity drift, duplicated character, new stranger, flicker, warped body, "
            "melting hands, changing clothes, changing room, disappearing prop, unreadable action, "
            "random camera jump, slideshow, still image only"
        )
        if isinstance(shot_aesthetic, dict) and shot_aesthetic.get("negative_prompt"):
            video_terms = f"{video_terms}, {shot_aesthetic['negative_prompt']}"
        return f"{base}, {video_terms}" if base else video_terms

    def _visual_style_prompt(self, project_id: int | None) -> str:
        if project_id is None:
            return ""
        try:
            from src.services.visual_style_assets import VisualStyleAssetService
            return VisualStyleAssetService().generation_prompt_for_project(project_id)
        except Exception:
            return ""

    def _shot_aesthetic_profile(self, scene, visible_count: int | None = None) -> dict:
        try:
            from src.services.visual_style_assets import VisualStyleAssetService
            return VisualStyleAssetService().shot_aesthetic_profile(scene, visible_count=visible_count)
        except Exception:
            return {}

    @staticmethod
    def _append_sentence(base: str | None, addition: str | None) -> str:
        base = str(base or "").strip()
        addition = str(addition or "").strip()
        if not addition:
            return base
        if not base:
            return addition
        if addition.lower() in base.lower():
            return base
        return base.rstrip(" .") + ". " + addition

    def _identity_prompt(self, visible_characters: list[dict], prefix: str = " Visible character identity anchors") -> str:
        if not visible_characters:
            return ""
        anchors = "; ".join(
            f"{item.get('name', 'character')}: {item.get('appearance', '')}"
            + (
                f"; performance personality: {item.get('personality')}"
                if str(item.get('personality') or '').strip() else ''
            )
            for item in visible_characters
        )
        turnaround_items = []
        for item in visible_characters:
            reference = item.get("turnaround_reference")
            if not isinstance(reference, dict):
                continue
            view = reference.get("view")
            control_prompt = reference.get("control_prompt")
            if view and control_prompt:
                turnaround_items.append(
                    f"{item.get('name', 'character')} {view} reference locked: {control_prompt}"
                )
        specs = [
            item.get("identity_spec") for item in visible_characters
            if isinstance(item.get("identity_spec"), dict)
        ]
        contrast = ""
        if len(specs) >= 2:
            from src.services.character_identity_service import CharacterIdentityService
            contrast = CharacterIdentityService().identity_contrast_prompt(specs)
        turnaround = " Turnaround reference contract: " + "; ".join(turnaround_items) + "." if turnaround_items else ""
        return f"{prefix}: {anchors}." + turnaround + (f" {contrast}" if contrast else "")

    @staticmethod
    def _probe_duration(path: Path) -> float:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return float(result.stdout.strip())

    @staticmethod
    def _probe_pixel_format(path: Path) -> str:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=pix_fmt", "-of", "default=nw=1:nk=1", str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result.stdout.strip()

    @staticmethod
    def _probe_geometry(path: Path) -> tuple[int, int, float | None]:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,r_frame_rate",
                "-of", "csv=p=0:s=,", str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        values = [item.strip() for item in result.stdout.strip().split(",")]
        if len(values) < 2:
            raise ValueError("ffprobe returned incomplete video geometry")
        width = int(values[0])
        height = int(values[1])
        fps = None
        if len(values) >= 3 and values[2] and values[2] != "0/0":
            numerator, denominator = values[2].split("/", 1)
            if float(denominator):
                fps = float(numerator) / float(denominator)
        return width, height, fps


_video_director_instance: VideoDirectorService | None = None


def get_video_director_service() -> VideoDirectorService:
    global _video_director_instance
    if _video_director_instance is None:
        _video_director_instance = VideoDirectorService()
    return _video_director_instance
