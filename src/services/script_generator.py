"""
剧本生成服务（ScriptGenerator）

负责调用 LLM 服务生成剧本，解析 LLM 输出，
管理角色和分镜信息，支持分镜重新生成
"""

import re
import time
import json
from typing import Optional, Dict, List, Tuple
from sqlalchemy.orm import Session

from src.services.llm_service import LLMService, get_llm_service
from src.database.models import Project, Character, Scene, ProjectStatus
from src.services.project_manager import ProjectManager
from src.utils.logger import logger
from src.services.generation_review import GenerationReviewService, TextReviewer, require_passed
from src.utils.storage import storage_manager
from src.services.topic_brief import TopicBriefService
from src.services.storyboard_skill import audit_storyboard
import asyncio


MIN_PRODUCTION_SCENES = 16

SHOT_CONTRACT_FIELDS = (
    "precondition",
    "trigger",
    "obstacle",
    "single_action",
    "result_state",
)

SHOT_CONTRACT_ACTION_TERMS = (
    "然后", "接着", "随后", "同时", "并且", "一边", "再", "拿起", "递给",
    "打开", "阅读", "站起", "坐下", "走进", "离开", "then", "and then",
)


def _send_websocket_message(project_id: int, message: dict):
    """
    发送 WebSocket 消息（兼容同步和异步环境）
    
    Args:
        project_id: 项目 ID
        message: 消息内容
    """
    try:
        from src.api.websocket import manager
        loop = asyncio.get_event_loop()
        if loop.is_running():
            # 如果事件循环正在运行，创建任务
            asyncio.create_task(manager.broadcast(project_id, message))
            logger.debug(f"WebSocket 消息已调度: {message.get('type')}")
        else:
            # 否则直接运行
            loop.run_until_complete(manager.broadcast(project_id, message))
            logger.debug(f"WebSocket 消息已发送: {message.get('type')}")
    except Exception as e:
        logger.warning(f"WebSocket 推送失败: {e}, 消息类型: {message.get('type')}")


class ScriptParseError(Exception):
    """剧本解析错误"""
    pass


def _review_storyboard(reviewer, script, path):
    board = audit_storyboard(script["scenes"], roster=script.get("characters") or [], source=script.get("source_outline"))
    script["storyboard_audit"] = board
    if board["status"] == "unavailable":
        logger.warning("{}", board["error"])
    report = reviewer.review_story(script, path)
    issues = [gate["detail"] for gate in board.get("gates", []) if not gate["ok"]]
    if issues:
        report["status"] = "needs_review"
        report["review"] = {**(report.get("review") or {}), "storyboard_issues": issues}
        from src.services.generation_review import write_report
        write_report(path, report)
    return report


class ScriptGenerator:
    """剧本生成服务"""
    
    def __init__(
        self,
        db: Session,
        llm_service: Optional[LLMService] = None,
        initialize_llm: bool = True,
    ):
        """
        初始化剧本生成服务
        
        Args:
            db: 数据库会话
            llm_service: LLM 服务实例（可选，默认使用全局实例）
        """
        self.db = db
        self.llm_service = llm_service or (get_llm_service() if initialize_llm else None)
        self.project_manager = ProjectManager(db)
    
    def generate_script(
        self,
        project_id: int,
        theme: Optional[str] = None,
        outline: Optional[str] = None,
        num_scenes: int = 16,
        num_characters: int = 2,
        style: str = "现代都市",
        num_chapters: int = 3,
        temperature: float = 0.7,
        max_tokens: int = 8192
    ) -> Dict:
        """
        生成剧本（增强版，支持章节结构）
        
        Args:
            project_id: 项目ID
            theme: 主题关键词（可选）
            outline: 故事大纲（可选）
            num_scenes: 分镜数量（默认 16，符合短剧生产的最小镜头密度）
            num_characters: 角色数量（默认 2）
            style: 风格偏好（默认"现代都市"）
            num_chapters: 章节数量（默认 3，新增）
            temperature: LLM 温度参数（默认 0.7）
            max_tokens: 最大生成 token 数（默认 8192，增加以支持更详细的内容）
            
        Returns:
            包含剧本信息的字典
            
        Raises:
            ValueError: 如果 theme 和 outline 都为空，或项目不存在
            ScriptParseError: 如果剧本解析失败
            RuntimeError: 如果 LLM 生成失败
        """
        # 验证输入
        if not theme and not outline:
            raise ValueError("主题和大纲至少需要提供一个")
        if self.llm_service is None or (
            isinstance(self.llm_service, LLMService) and not self.llm_service.is_loaded
        ):
            self.llm_service = get_llm_service()
        
        # 获取项目
        project = self.project_manager.get_project(project_id)
        if not project:
            raise ValueError(f"项目不存在: {project_id}")
        
        logger.info(f"开始为项目 {project_id} 生成剧本（增强版）")
        logger.info(
            f"参数: theme={theme}, outline={outline}, "
            f"num_scenes={num_scenes}, num_characters={num_characters}, "
            f"style={style}, num_chapters={num_chapters}"
        )
        
        # 通过 WebSocket 推送开始消息
        _send_websocket_message(project_id, {
            "type": "script_generation_start",
            "project_id": project_id,
            "message": "开始生成剧本..."
        })
        
        try:
            # 导入增强版 Prompt 生成函数
            from src.services.enhanced_script_prompt import generate_enhanced_script_prompt
            
            # 构建增强版 Prompt
            prompt = generate_enhanced_script_prompt(
                theme=theme,
                outline=outline,
                num_scenes=num_scenes,
                num_characters=num_characters,
                style=style,
                num_chapters=num_chapters
            )
            prompt += TopicBriefService().prompt_fragment(project_id)
            
            # 推送 Prompt 构建完成
            _send_websocket_message(project_id, {
                "type": "progress",
                "project_id": project_id,
                "current_step": "构建提示词",
                "progress": 0.1,
                "message": "正在构建提示词..."
            })
            
            # 调用 LLM 生成剧本（使用流式输出）
            logger.info("调用 LLM 生成剧本...")
            
            # 用于累积生成的文本
            generated_chunks = []
            last_update_time = time.time()
            update_interval = 2.0  # 每2秒更新一次进度
            
            def stream_callback(chunk: str):
                """流式输出回调函数"""
                nonlocal last_update_time
                generated_chunks.append(chunk)
                
                current_time = time.time()
                # 每隔一定时间推送进度
                if current_time - last_update_time >= update_interval:
                    total_length = len(''.join(generated_chunks))
                    logger.info(f"LLM 生成进度: {total_length} 字符")
                    _send_websocket_message(project_id, {
                        "type": "progress",
                        "project_id": project_id,
                        "current_step": "LLM 生成中",
                        "progress": 0.2 + (min(total_length / max_tokens, 0.4)),  # 从 0.2 到 0.6
                        "message": f"AI 正在创作剧本...已生成 {total_length} 字符"
                    })
                    last_update_time = current_time
            
            script_text = self.llm_service.generate(
                prompt=prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                stream=True,
                callback=stream_callback
            )
            
            logger.info(f"LLM 生成完成，输出长度: {len(script_text)} 字符")
            logger.debug(f"生成的剧本: {script_text[:200]}...")
            
            # 推送 LLM 生成完成
            _send_websocket_message(project_id, {
                "type": "progress",
                "project_id": project_id,
                "current_step": "解析剧本",
                "progress": 0.6,
                "message": f"AI 创作完成（{len(script_text)} 字符），正在解析..."
            })
            
            # 解析剧本
            logger.info("开始解析剧本...")
            parsed_script = self.parse_script(script_text)
            if len(parsed_script["scenes"]) != num_scenes:
                raise ScriptParseError(f"期望 {num_scenes} 个分镜，实际 {len(parsed_script['scenes'])} 个")
            self._require_production_script_contract(parsed_script, num_scenes)
            review_path = storage_manager.get_project_path(project_id) / "reviews" / "story.json"
            reviewer = GenerationReviewService(TextReviewer(self.llm_service))
            # Story review is intentionally closed-loop: a first draft often
            # has continuity gaps that are straightforward for the LLM to fix.
            # Allow several bounded repair passes, while keeping the gate as the
            # final authority and preserving the requested scene count.
            for attempt in range(4):
                if outline or project.outline:
                    parsed_script["source_outline"] = outline or project.outline
                review = _review_storyboard(reviewer, parsed_script, review_path.with_name(f"story_attempt_{attempt}.json"))
                from src.services.generation_review import write_report
                write_report(review_path, review)
                if review["status"] != "needs_review" or attempt == 3:
                    break
                correction = (
                    prompt + "\n请根据审核只修复存在问题的情节和镜头，保留主题、角色及总分镜数。"
                    "每个镜头只保留一个可拍摄动作；必要时增加空镜、道具特写或过渡镜头，"
                    "但不得改变总分镜数。补足地点转换、道具交接、动作结果和角色动机的可见因果。"
                    "输出完整的修订剧本，保持原格式。\n原剧本：\n" + script_text
                    + "\n审核意见：\n" + json.dumps(review["review"], ensure_ascii=False)
                )
                script_text = self.llm_service.generate(prompt=correction, max_tokens=max_tokens, temperature=0.3)
                parsed_script = self.parse_script(script_text)
                if len(parsed_script["scenes"]) != num_scenes:
                    raise ScriptParseError("修订剧本分镜数量不符，需重新规划")
                self._require_production_script_contract(parsed_script, num_scenes)
            require_passed(review)
            parsed_script["story_review"] = {"status": review["status"], "path": str(review_path), "input_hash": review["input_hash"]}
            
            # 推送解析完成
            _send_websocket_message(project_id, {
                "type": "progress",
                "project_id": project_id,
                "current_step": "保存数据",
                "progress": 0.8,
                "message": f"解析成功：{len(parsed_script.get('characters', []))} 个角色，{len(parsed_script.get('scenes', []))} 个分镜"
            })
            
            # 保存到数据库
            logger.info("保存剧本到数据库...")
            self._save_script_to_db(project, parsed_script)
            
            # 更新项目状态
            self.project_manager.update_project(
                project_id=project_id,
                status=ProjectStatus.SCRIPT_GENERATED,
                script=parsed_script,
                total_scenes=len(parsed_script.get("scenes", []))
            )
            
            # 推送完成消息
            _send_websocket_message(project_id, {
                "type": "script_generation_complete",
                "project_id": project_id,
                "progress": 1.0,
                "current_step": "完成",
                "message": f"剧本生成成功！共 {len(parsed_script.get('scenes', []))} 个分镜",
                "characters_count": len(parsed_script.get('characters', [])),
                "scenes_count": len(parsed_script.get('scenes', []))
            })
            
            logger.info(f"剧本生成完成，共 {len(parsed_script.get('scenes', []))} 个分镜")
            
            return parsed_script
            
        except ScriptParseError as e:
            logger.error(f"剧本解析失败: {e}")
            # A truncated model response must not take down the production
            # workflow.  Fall back to the deterministic, contract-complete
            # template and still run the same story review before saving it.
            if project:
                logger.warning("模型输出不可解析，切换到本地保底剧本")
                fallback = self._build_safe_fallback_script(project, {"characters": []}, num_scenes, source_outline=outline)
                if outline or project.outline:
                    fallback["source_outline"] = outline or project.outline
                review_path = storage_manager.get_project_path(project_id) / "reviews" / "story.json"
                review = _review_storyboard(GenerationReviewService(TextReviewer(self.llm_service)),
                    fallback, review_path.with_name("story_fallback.json")
                )
                from src.services.generation_review import write_report
                write_report(review_path, review)
                require_passed(review)
                fallback["story_review"] = {
                    "status": review["status"],
                    "path": str(review_path),
                    "input_hash": review["input_hash"],
                }
                self._require_production_script_contract(fallback, num_scenes)
                self._save_script_to_db(project, fallback)
                self.project_manager.update_project(
                    project_id=project_id,
                    status=ProjectStatus.SCRIPT_GENERATED,
                    script=fallback,
                    total_scenes=len(fallback.get("scenes", [])),
                )
                _send_websocket_message(project_id, {
                    "type": "script_generation_complete",
                    "project_id": project_id,
                    "progress": 1.0,
                    "current_step": "完成",
                    "message": f"模型输出不可解析，已使用本地保底剧本完成：{len(fallback.get('scenes', []))} 个分镜",
                    "characters_count": len(fallback.get("characters", [])),
                    "scenes_count": len(fallback.get("scenes", [])),
                })
                return fallback
            # 推送错误消息
            _send_websocket_message(project_id, {
                "type": "script_generation_error",
                "project_id": project_id,
                "error": str(e),
                "message": f"剧本解析失败: {e}"
            })
            raise
        except Exception as e:
            logger.error(f"剧本生成失败: {e}")
            # 推送错误消息
            _send_websocket_message(project_id, {
                "type": "script_generation_error",
                "project_id": project_id,
                "error": str(e),
                "message": f"剧本生成失败: {e}"
            })
            raise RuntimeError(f"剧本生成失败: {e}") from e
        finally:
            from src.services.llm_service import cleanup_llm_service
            cleanup_llm_service()
    
    def parse_script(self, script_text: str) -> Dict:
        """
        解析 LLM 生成的剧本文本
        
        Args:
            script_text: LLM 生成的剧本文本
            
        Returns:
            解析后的剧本字典，包含以下字段：
            - script: 完整剧本文本
            - characters: 角色列表
            - scenes: 分镜列表
            
        Raises:
            ScriptParseError: 如果解析失败
        """
        if not script_text or len(script_text.strip()) == 0:
            raise ScriptParseError("剧本文本为空")
        
        try:
            # 提取剧本部分
            script_match = re.search(
                r'【(?:剧本|故事大纲)】\s*(.*?)\s*【角色】',
                script_text,
                re.DOTALL
            )
            script_content = script_match.group(1).strip() if script_match else ""
            
            # 提取角色部分
            characters = self._parse_characters(script_text)
            
            # 提取分镜部分
            scenes = self._parse_scenes(script_text)
            self._resolve_cast_aliases(characters, scenes)
            self._complete_shot_execution_contracts(scenes)
            
            # 验证解析结果
            if not characters:
                logger.warning("未解析到角色信息")
            
            if not scenes:
                raise ScriptParseError("未解析到分镜信息")
            
            logger.info(f"解析成功: {len(characters)} 个角色, {len(scenes)} 个分镜")
            
            parsed = {
                "script": script_content,
                "characters": characters,
                "scenes": scenes
            }
            parsed["script_contract"] = self._audit_script_contract(parsed)
            return parsed
            
        except ScriptParseError:
            raise
        except Exception as e:
            logger.error(f"剧本解析异常: {e}")
            raise ScriptParseError(f"剧本解析失败: {e}") from e

    @staticmethod
    def _complete_shot_execution_contracts(scenes: List[Dict]) -> None:
        """Fill routing fields omitted by smaller local script models."""
        from src.models.shot_specification import ShotSpecification
        from src.services.shot_complexity_service import infer_shot_execution_contract

        for scene in scenes:
            specification = ShotSpecification.model_validate(scene.get("shot_spec") or {})
            inferred = infer_shot_execution_contract(
                str(scene.get("description") or ""),
                scene.get("dialogue"),
                list(scene.get("characters") or []),
            )
            payload = specification.model_dump()
            for field, source, limit in (("purpose", "story_beat", 500), ("emotion", "emotion", 200)):
                if not payload[field]:
                    payload[field] = str(scene.get(source) or "").strip()[:limit]
            visible = scene.get("characters") or []
            if (not payload["character_states"] and isinstance(visible, list) and len(visible) == 1 and isinstance(visible[0], str)
                    and visible[0].strip() and visible[0] in str(scene.get("single_action") or "")):
                payload["character_states"] = [{
                    "character_name": visible[0], "emotion": payload["emotion"],
                    "action": scene["single_action"][:500],
                    "start_state": str(scene.get("precondition") or "")[:500],
                    "end_state": str(scene.get("result_state") or "")[:500],
                }]
            if not specification.shot_role:
                payload["shot_role"] = inferred["shot_role"]
            if not specification.required_engine_capabilities:
                payload["required_engine_capabilities"] = inferred["required_engine_capabilities"]
            if not specification.action_intensity:
                payload["action_intensity"] = inferred["action_intensity"]
            scene["shot_spec"] = ShotSpecification.model_validate(payload).model_dump()

    def compile_existing_shot_contracts(self, project: Project) -> Dict:
        """Upgrade legacy script scenes without rewriting story or visual content."""
        if not project.script:
            raise ScriptParseError("当前项目没有结构化剧本")
        try:
            payload = json.loads(project.script) if isinstance(project.script, str) else dict(project.script)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ScriptParseError("当前项目剧本 JSON 无效") from exc
        scenes = payload.get("scenes") if isinstance(payload, dict) else None
        if not isinstance(scenes, list) or not scenes:
            raise ScriptParseError("当前项目没有结构化剧本分镜")
        if any(not isinstance(scene, dict) for scene in scenes):
            raise ScriptParseError("当前项目包含无效分镜结构")

        def execution_contract(scene: Dict) -> tuple:
            specification = scene.get("shot_spec") if isinstance(scene.get("shot_spec"), dict) else {}
            return (
                specification.get("shot_role"),
                tuple(specification.get("required_engine_capabilities") or []),
                specification.get("action_intensity"),
                specification.get("purpose") or "", specification.get("emotion") or "",
                specification.get("character_states") or [],
            )

        before = {
            int(scene.get("scene_number") or 0): execution_contract(scene)
            for scene in scenes
        }
        # Compile omitted routing fields first, then compare the persisted
        # contract with the compiled one so only genuinely changed clips are
        # invalidated.  The previous code compared each scene with itself.
        self._complete_shot_execution_contracts(scenes)
        changed = [
            int(scene.get("scene_number") or 0)
            for scene in scenes
            if before.get(int(scene.get("scene_number") or 0)) != execution_contract(scene)
        ]
        changed = sorted(number for number in set(changed) if number > 0)
        payload["storyboard_audit"] = audit_storyboard(scenes, roster=payload.get("characters"),
                                                       source=payload.get("source_outline") or project.outline)
        project.script = json.dumps(payload, ensure_ascii=False)
        if changed:
            for scene in self.db.query(Scene).filter(
                Scene.project_id == project.id,
                Scene.scene_number.in_(changed),
            ).all():
                scene.video_path = None
            project.final_video_path = None
            project.status = ProjectStatus.SCRIPT_GENERATED
        return {
            "project_id": project.id,
            "changed_scene_numbers": changed,
            "changed_count": len(changed),
        }
    
    def repair_script_for_review(
        self,
        project: Project,
        parsed_script: Dict,
        failed_review: Dict,
        review_path,
        max_attempts: int = 2,
    ) -> Tuple[Dict, Dict]:
        """Rewrite a generated script using quality-gate evidence, then re-review it."""
        from src.services.generation_review import write_report

        from src.services.ltx_union import independent_shot

        if any(isinstance(item, dict) and independent_shot(item) for item in parsed_script.get("scenes", [])):
            raise ScriptParseError("剧本包含运动轨迹或参考视频控制，请先移除控制后再自动改写")
        expected_scenes = max(len(parsed_script.get("scenes", [])), MIN_PRODUCTION_SCENES)
        if expected_scenes < 1:
            raise ScriptParseError("Cannot repair a script without scenes")

        review_payload = failed_review.get("review") or failed_review.get("error") or failed_review
        current_script = parsed_script
        current_text = json.dumps(current_script, ensure_ascii=False, indent=2)

        reviewer = GenerationReviewService(TextReviewer(self.llm_service))
        review = failed_review
        for attempt in range(max_attempts):
            correction_prompt = self._build_quality_repair_prompt(
                project=project,
                parsed_script=current_script,
                review_payload=review_payload,
                expected_scenes=expected_scenes,
            )
            source_text = current_text
            if attempt == max_attempts - 1:
                correction_prompt += """

Final repair attempt:
Discard the broken scene logic instead of preserving it. Write a simpler new story from the project theme and outline.
Avoid mistaken prop movement, surprise identity reveals, spills, cleanup jumps, and multi-action shots unless each cause is visible.
Prefer a clean 5-beat structure: setup, misunderstanding, clarification, small emotional turn, resolution.
"""
                source_text = json.dumps({
                    "theme": project.theme,
                    "outline": project.outline,
                    "characters": current_script.get("characters", []),
                    "failed_review": review_payload,
                }, ensure_ascii=False, indent=2)
            repaired_text = self.llm_service.generate(
                prompt=correction_prompt + "\n\nSource material:\n" + source_text,
                max_tokens=8192,
                temperature=0.25,
            )
            current_script = self.parse_script(repaired_text)
            if len(current_script.get("scenes", [])) != expected_scenes:
                raise ScriptParseError(
                    f"修订剧本分镜数量不符，期望 {expected_scenes}，实际 {len(current_script.get('scenes', []))}"
                )
            if project.outline:
                current_script["source_outline"] = project.outline
            review = _review_storyboard(reviewer,
                current_script,
                review_path.with_name(f"{review_path.stem}_repair_attempt_{attempt + 1}.json"),
            )
            write_report(review_path, review)
            if review.get("status") == "passed":
                return current_script, review
            review_payload = review.get("review") or review.get("error") or review
            current_text = repaired_text

        fallback_script = self._build_safe_fallback_script(project, current_script, expected_scenes)
        if project.outline:
            fallback_script["source_outline"] = project.outline
        review = _review_storyboard(reviewer,
            fallback_script,
            review_path.with_name(f"{review_path.stem}_repair_fallback.json"),
        )
        write_report(review_path, review)
        if review.get("status") == "passed":
            return fallback_script, review
        return current_script, review

    def _build_safe_fallback_script_legacy(
        self,
        project: Project,
        parsed_script: Dict,
        expected_scenes: int,
    ) -> Dict:
        """Build a conservative script that avoids prop jumps and multi-action shots."""
        characters = parsed_script.get("characters") or []
        if not characters:
            characters = [{"name": "主角", "description": "25岁、性别不限、简洁都市服装；安静细腻，故事视角人物。"}]
        protagonist = characters[0]["name"]
        characters = [characters[0]]

        beats = [
            {
                "story_beat": "建立等待环境",
                "environment": "咖啡店靠窗桌，桌上有水杯和手机",
                "character_description": f"{protagonist}坐在桌边等待",
                "camera": "全景，平视，人物与靠窗桌",
                "lighting": "窗外自然光",
                "atmosphere": "现代都市，安静",
                "characters": [protagonist],
                "dialogue": "无",
                "speaker": None,
                "emotion": "等待",
            },
            {
                "story_beat": f"{protagonist}等待约会对象",
                "environment": "同一张靠窗桌，水杯和手机在桌上",
                "character_description": f"{protagonist}坐在桌边看门口",
                "camera": "中景，平视，侧脸与门口",
                "lighting": "窗外自然光",
                "atmosphere": "现代都市，安静",
                "characters": [protagonist],
                "dialogue": "无",
                "speaker": None,
                "emotion": "期待",
            },
            {
                "story_beat": "手机收到消息",
                "environment": "同一张靠窗桌，手机在水杯旁亮起",
                "character_description": "手机显示相亲对象消息",
                "camera": "特写，俯拍，手机屏幕",
                "lighting": "手机屏幕光",
                "atmosphere": "现代都市，安静",
                "characters": [],
                "dialogue": "无",
                "speaker": None,
                "emotion": "转折",
            },
            {
                "story_beat": f"{protagonist}看见爽约消息",
                "environment": "同一张靠窗桌，水杯和亮屏手机在桌上",
                "character_description": "手机屏幕显示“陈先生：临时有事，抱歉”",
                "camera": "特写，俯拍，爽约消息文字",
                "lighting": "手机屏幕光",
                "atmosphere": "现代都市，失落",
                "characters": [],
                "dialogue": "无",
                "speaker": None,
                "emotion": "失落",
            },
            {
                "story_beat": f"{protagonist}压住情绪",
                "environment": "同一张靠窗桌，水杯和亮屏手机在桌上",
                "character_description": f"{protagonist}垂眼沉默",
                "camera": "近景，平视，脸部表情",
                "lighting": "窗外自然光",
                "atmosphere": "现代都市，安静",
                "characters": [protagonist],
                "dialogue": "无",
                "speaker": None,
                "emotion": "克制",
            },
            {
                "story_beat": "桌面陷入安静",
                "environment": "同一张靠窗桌，水杯和亮屏手机在桌上",
                "character_description": "水杯静置在手机旁",
                "camera": "特写，俯拍，水杯与手机",
                "lighting": "手机屏幕光",
                "atmosphere": "现代都市，克制",
                "characters": [],
                "dialogue": "无",
                "speaker": None,
                "emotion": "克制",
            },
            {
                "story_beat": "窗外开始下雨",
                "environment": "咖啡店窗边，雨点落在玻璃上",
                "character_description": "窗玻璃出现细小雨点",
                "camera": "空镜，近景，窗上雨点",
                "lighting": "窗外自然光",
                "atmosphere": "现代都市，微雨",
                "characters": [],
                "dialogue": "无",
                "speaker": None,
                "emotion": "停顿",
            },
            {
                "story_beat": "窗外街景继续流动",
                "environment": "咖啡店窗边，雨中行人虚化",
                "character_description": "窗外行人在雨中走过",
                "camera": "空镜，中景，雨中街景",
                "lighting": "窗外自然光",
                "atmosphere": "现代都市，微雨",
                "characters": [],
                "dialogue": "无",
                "speaker": None,
                "emotion": "停顿",
            },
            {
                "story_beat": f"{protagonist}看向窗外",
                "environment": "同一张靠窗桌，水杯和亮屏手机在桌上",
                "character_description": f"{protagonist}看向雨中的窗外",
                "camera": "中景，平视，侧脸与窗光",
                "lighting": "窗外自然光",
                "atmosphere": "现代都市，微雨",
                "characters": [protagonist],
                "dialogue": "无",
                "speaker": None,
                "emotion": "犹豫",
            },
            {
                "story_beat": f"{protagonist}因雨暂时留下",
                "environment": "同一张靠窗桌，水杯和亮屏手机在桌上",
                "character_description": f"{protagonist}安静坐在窗边",
                "camera": "近景，平视，脸部表情",
                "lighting": "窗外自然光",
                "atmosphere": "现代都市，微雨",
                "characters": [protagonist],
                "dialogue": "无",
                "speaker": None,
                "emotion": "平静",
            },
        ]
        while len(beats) < expected_scenes:
            beats.insert(-1, {
                "story_beat": f"{protagonist}安静等待情绪缓和",
                "environment": "同一张靠窗桌，水杯和亮屏手机在桌上",
                "character_description": f"{protagonist}安静看向窗外",
                "camera": "近景，平视，侧脸与窗光",
                "lighting": "窗外自然光",
                "atmosphere": "现代都市，安静",
                "characters": [protagonist],
                "dialogue": "无",
                "speaker": None,
                "emotion": "平静",
            })
        beats = beats[:expected_scenes]
        scenes = []
        for index, beat in enumerate(beats, start=1):
            scene = dict(beat)
            scene["scene_number"] = index
            scene["description"] = "，".join(
                scene[key] for key in ("environment", "character_description", "camera", "lighting", "atmosphere")
            )
            scenes.append(scene)
        self._complete_shot_execution_contracts(scenes)
        return {
            "script": f"{protagonist}在咖啡店等待约会却收到爽约消息。窗外忽然下雨，她没有立刻离开，而是在靠窗座位上安静停留。",
            "characters": characters,
            "scenes": scenes,
        }

    def _build_safe_fallback_script(
        self,
        project: Project,
        parsed_script: Dict,
        expected_scenes: int,
        *,
        source_outline: str | None = None,
    ) -> Dict:
        """Build a playable causal fallback when LLM repair cannot converge.

        A fallback must still be a short drama: concrete goal, active obstacle,
        visible clue, reversal, choice, and a hook. It must never degrade into
        disconnected mood shots that happen to satisfy a scene-count check.
        """
        supplied = parsed_script.get("characters") or []
        from src.services.launch_story import launch_story, launch_cast
        outline = source_outline or project.outline or ""
        roles = launch_cast(outline)
        if roles and 16 <= expected_scenes <= 30:
            result = launch_story(supplied, expected_scenes, roles)
            self._complete_shot_execution_contracts(result["scenes"])
            result["script_contract"] = self._audit_script_contract(result)
            return result
        if "产品" in f"{project.name or ''}{project.theme or ''}{project.outline or ''}" or "职场" in f"{project.name or ''}{project.theme or ''}{project.outline or ''}":
            return self._build_product_manager_fallback_script_v2(project, supplied, expected_scenes)
        protagonist = supplied[0] if supplied else {
            "name": "主角", "description": "25岁，简洁都市服装；克制但有行动力。"
        }
        opponent = supplied[1] if len(supplied) > 1 else {
            "name": "顾问", "description": "30岁，短黑发，深色夹克；冷静谨慎，掌握关键证据。"
        }
        characters = [protagonist, opponent]
        p, o = protagonist["name"], opponent["name"]
        location = "咖啡店靠窗桌，桌上有手机和密封资料袋"

        def beat(node, before, trigger, action, after, camera, visible, dialogue="无", speaker=None, emotion="紧张", obstacle="无"):
            return {
                "story_beat": node,
                "precondition": before,
                "trigger": trigger,
                "obstacle": obstacle,
                "single_action": action,
                "result_state": after,
                "environment": location,
                "character_description": action,
                "camera": camera,
                "lighting": "窗外自然光与店内暖光",
                "atmosphere": "现代都市短剧，节奏紧张",
                "characters": visible,
                "dialogue": dialogue,
                "speaker": speaker,
                "emotion": emotion,
            }

        beats = [
            beat("建立目标", "资料袋放在桌面，{p}独自等待", "交接期限即将结束", "{p}按住资料袋等待接头人", "资料仍在{p}控制下", "全景，平视，人物与桌面", [p], emotion="紧张"),
            beat("确认期限", "资料袋仍在桌面", "{p}看见墙上营业结束时间", "{p}抬头看向墙上时钟", "只剩十分钟", "中景，平视，人物与时钟", [p], "还剩十分钟。", p, "焦急"),
            beat("对手出现", "{p}守着资料袋，店内还有客人", "{o}看见资料袋上的标记", "{o}在远处停下观察资料袋", "{o}确认目标出现", "远景，平视，人物与资料袋", [o], emotion="警觉"),
            beat("对手接近", "{o}已经确认资料袋在{p}手中", "{o}需要确认交接对象", "{o}停在{p}的桌边", "两人首次正面相遇", "中景，侧面，资料袋为焦点", [p, o], "你在等谁？", o, "试探"),
            beat("主角确认身份", "{o}站在桌边但没有说暗号", "{p}只相信约定中的暗号", "{p}抬头辨认{o}", "{p}没有交出资料", "近景，平视，{p}的表情", [p], "暗号呢？", p, "怀疑", "{o}拒绝说明来意"),
            beat("对手拒答", "{p}的手仍按在资料袋上", "{o}不愿在店内说出暗号", "{o}保持沉默看着{p}", "信任进一步下降", "近景，平视，{o}的表情", [o], "我不能在这里说。", o, "克制", "{o}拒绝说明来意"),
            beat("资料被保护", "{o}没有伸手拿资料", "{p}担心资料被抢走", "{p}把手按在资料袋封口", "资料仍在{p}控制下", "特写，俯拍，手与资料袋", [p], emotion="防备"),
            beat("手机出现证据", "资料袋没有移动，手机在旁边", "约定联系人发来新消息", "{p}的手机亮起新消息", "屏幕出现第二个暗号", "特写，俯拍，手机屏幕", [], emotion="意外"),
            beat("对手看到暗号", "手机屏幕仍亮着第二个暗号", "{o}认出这不是自己的暗号", "{o}低头看向手机屏幕", "{o}的态度发生变化", "近景，侧面，手机与{o}的眼神", [o], "这不是我发的。", o, "震惊"),
            beat("主角逼问", "{o}承认暗号有问题", "{p}需要判断谁在撒谎", "{p}直视{o}等待解释", "{o}必须说明来意", "双人中景，平视，两人之间的资料袋", [p], "那你为什么知道资料袋？", p, "逼问", "{o}仍拒绝完整解释"),
            beat("对手亮出线索", "{p}等待{o}解释", "{o}决定证明自己不是冒名者", "{o}从口袋取出一张旧照片", "新的线索进入桌面", "特写，平视，照片与{o}的手", [o], "有人想让你把它交错人。", o, "严肃"),
            beat("主角读取线索", "旧照片放在资料袋旁", "照片上的标记与资料袋相同", "{p}盯着照片上的标记", "{p}确认这不是普通交接", "近景，俯拍，照片与{p}的眼睛", [p], "这个标记，我见过。", p, "不安"),
            beat("真相被说出", "{p}已经确认照片与资料袋有关", "{o}必须解释自己为何介入", "{o}指向资料袋封口", "{o}承认资料里有自己的证据", "双人中景，平视，手指与封口", [o], "里面是能证明我清白的东西。", o, "坦白"),
            beat("主角作出判断", "{o}说出资料用途但仍缺少证明", "{p}必须在期限前作出选择", "{p}看向资料袋又看向{o}", "{p}暂时接受合作", "近景，平视，{p}的选择表情", [p], "我可以交给你，但你先跟我走。", p, "决断"),
            beat("对手回应选择", "{p}提出去有监控的地方", "{o}接受{p}的条件", "{o}点头收起旧照片", "两人形成临时同盟", "近景，平视，{o}的动作", [o], "好，去有监控的地方。", o, "坚定"),
            beat("留下下一集钩子", "两人准备离开，资料袋仍在{p}手中", "手机再次弹出同一个暗号", "{p}拿起资料袋看向手机", "幕后监视者知道两人已经见面", "中景，平视，资料袋和两人身位", [p], "他知道我们已经见面了。", p, "悬念"),
        ]
        beats = [{key: value.format(p=p, o=o) if isinstance(value, str) else value for key, value in item.items()} for item in beats]
        if expected_scenes < len(beats):
            beats = beats[:expected_scenes]
        while len(beats) < expected_scenes:
            extra = beat("延长悬念", location, "前一拍的异常消息仍未解释", f"{p}与{o}保持原有位置", "新的消息继续逼近", "中景，平视，两人和资料袋", [p, o], emotion="压迫")
            beats.insert(-1, {key: value.format(p=p, o=o) if isinstance(value, str) else value for key, value in extra.items()})

        scenes = []
        previous = "人物进入咖啡店并保持资料袋在桌面"
        for number, item in enumerate(beats, start=1):
            scene = dict(item)
            scene["scene_number"] = number
            scene["precondition"] = previous
            scene["description"] = "，".join(scene[key] for key in ("environment", "character_description", "camera", "lighting", "atmosphere"))
            scenes.append(scene)
            previous = scene["result_state"]
        self._complete_shot_execution_contracts(scenes)
        result = {
            "script": f"{p}必须在咖啡店打烊前交出资料，却发现约定对象可能被人冒名。{o}拿出证据证明资料关系到自己的清白，两人暂时结盟，幕后监视者留下下一集悬念。",
            "characters": characters,
            "scenes": scenes,
        }
        result["script_contract"] = self._audit_script_contract(result)
        return result

    def _build_product_manager_fallback_script(
        self,
        project: Project,
        supplied: List[Dict],
        expected_scenes: int,
    ) -> Dict:
        """Deterministic production baseline for the product-manager demo."""
        characters = list(supplied[:2])
        if not characters:
            characters = [
                {"name": "林岚", "description": "29岁女产品经理，短黑发，深灰西装；目标是阻止错误发布，害怕再次被错误指标误导。"},
                {"name": "陈默", "description": "31岁男工程师，短黑发，蓝色衬衫；知道埋点口径被简化，担心承担责任并希望修复数据。"},
            ]
        elif len(characters) == 1:
            characters.append({"name": "陈默", "description": "31岁男工程师，短黑发，蓝色衬衫；负责修复埋点口径。"})
        p, e = characters[0]["name"], characters[1]["name"]
        office = "周五傍晚的产品办公室，林岚工位双屏"

        def beat(number, node, before, trigger, obstacle, action, after, visible, camera, dialogue="无", speaker=None, emotion="专注"):
            return {
                "scene_number": number,
                "story_beat": node,
                "precondition": before,
                "trigger": trigger,
                "obstacle": obstacle,
                "single_action": action,
                "result_state": after,
                "environment": office,
                "character_description": action,
                "description": f"{office}，{action}，{camera}",
                "camera": camera,
                "lighting": "办公室冷白灯",
                "atmosphere": "克制、紧张的职场现实主义",
                "characters": visible,
                "dialogue": dialogue,
                "speaker": speaker,
                "emotion": emotion,
            }

        beats = [
            beat(1, "发现异常", "发布尚未开始，双屏显示数据看板", "留存数字停在零", "点击率曲线看似正常", f"{p}注视留存数字", "留存为零被确认", [p], "中景平视，人物与双屏", emotion="警觉"),
            beat(2, "确认数据", "双屏仍显示留存为零", "右屏的七日留存标签清晰可见", "标签与点击率颜色相同", "右屏显示七日留存标签", "指标口径疑点可见", [], "屏幕特写，正面"),
            beat(3, "暂停发布", "疑点仍未解释，发布按钮可见", "倒计时继续减少", "团队期待按时发布", f"{p}将光标移到暂停按钮", "光标停在暂停按钮上", [p], "鼠标特写，俯拍"),
            beat(4, "执行暂停", "光标停在暂停按钮上", "倒计时只剩五小时", "暂停会延误发布", f"{p}点击暂停按钮", "发布按钮变为暂停中", [p], "鼠标特写，俯拍"),
            beat(5, "显示结果", "发布按钮已经被点击", "系统完成暂停请求", "没有新的障碍", "暂停确认弹窗显示成功", "发布状态变为暂停", [], "界面特写，正面"),
            beat(6, "打开沟通", "发布状态已暂停", "林岚需要证据确认问题", "她暂时没有用户证据", f"{p}打开团队聊天窗口", "聊天输入框出现", [p], "屏幕特写，正面"),
            beat(7, "准备证据", "聊天输入框为空", "她回忆当天用户访谈", "证据必须先写入输入框", f"{p}在输入框输入访谈结论", "输入框出现‘点击后没有回来’", [p], "键盘与屏幕特写"),
            beat(8, "发送证据", "输入框已有访谈结论", "证据需要交给工程师", "发送前不能修改指标", f"{p}点击发送按钮", "聊天窗口出现已发送消息", [p], "按钮特写，正面"),
            beat(9, "收到证据", "林岚的消息已发送", "聊天系统推送新消息", "陈默尚未查看", f"{e}的聊天窗口出现新消息", "陈默收到访谈证据", [e], "屏幕特写，正面"),
            beat(10, "读取证据", "陈默收到访谈证据", "消息内容显示点击后没有回来", "他知道这会暴露口径问题", f"{e}阅读访谈消息", "陈默确认用户没有七日回访", [e], "近景平视，屏幕反光", emotion="内疚"),
            beat(11, "承认问题", "陈默已经读完访谈消息", "证据与埋点结果矛盾", "承认错误会承担责任", f"{e}在聊天框输入口径错误", "输入框出现‘点击被算成留存’", [e], "键盘特写，正面", emotion="犹豫"),
            beat(12, "传达承认", "陈默输入口径错误", "他需要让林岚看到结论", "消息发送后无法撤回", f"{e}点击发送按钮", "林岚收到口径错误消息", [e], "按钮特写，正面", "口径错了，点击被算成留存。", e, "坦白"),
            beat(13, "打开定义", "林岚收到陈默的承认消息", "修复需要明确七日回访定义", "旧定义仍在系统中", f"{p}打开七日回访定义页面", "定义页面显示旧口径", [p], "屏幕特写，正面"),
            beat(14, "保存修复", "定义页面显示旧口径", "修复字段已经准备好", "保存前不能灰度发布", f"{p}点击保存定义按钮", "页面显示新口径已保存", [p], "按钮特写，正面"),
            beat(15, "灰度发布", "新口径已保存", "发布按钮重新可用", "只能先小范围验证", f"{p}点击灰度发布按钮", "灰度发布状态启动", [p], "按钮特写，正面"),
            beat(16, "验证通过", "灰度发布状态已启动", "系统完成七日回访校验", "验证必须先有发布状态", "灰度验证结果显示通过", "错误指标不再作为留存", [], "界面特写，正面", emotion="释然"),
        ]
        # Expand the communication and validation chain so every state change
        # has a visible source and destination instead of relying on narration.
        beats[5] = beat(6, "显示访谈记录", "发布状态已暂停", "原始证据页面已加载", "她还没有整理结论", "访谈记录页面保持显示", "访谈记录页面可见", [p], "屏幕特写，正面")
        beats[6] = beat(7, "复制访谈原文", "访谈记录页面可见", "原始记录包含用户原话", "不能直接把记忆当证据", f"{p}复制用户原话", "访谈原文已经复制", [p], "屏幕特写，正面")
        beats[7] = beat(8, "显示沟通窗口", "用户原话已经可见", "团队聊天窗口已经加载", "消息尚未创建", "聊天输入框保持显示", "聊天输入框出现", [p], "屏幕特写，正面")
        beats[8] = beat(9, "输入证据", "聊天输入框出现", "林岚需要完整引用原话", "发送前不能遗漏原文", f"{p}在输入框输入访谈结论", "输入框出现‘点击后没有回来’", [p], "键盘特写，正面")
        beats[9] = beat(10, "发送证据", "输入框已有访谈结论", "证据需要交给工程师", "发送后不能撤回", f"{p}点击发送按钮", "聊天窗口出现已发送消息", [p], "按钮特写，正面")
        beats[10] = beat(11, "收到证据", "林岚的消息已经发送", "聊天系统推送新消息", "陈默尚未查看", f"{e}的聊天窗口出现新消息", "陈默收到访谈证据", [e], "屏幕特写，正面")
        beats[11] = beat(12, "读取证据", "陈默收到访谈证据", "消息内容显示点击后没有回来", "他知道这会暴露口径问题", f"{e}阅读访谈消息", "陈默确认用户没有七日回访", [e], "近景平视，屏幕反光", emotion="内疚")
        beats[12] = beat(13, "输入承认", "陈默确认用户没有七日回访", "证据与埋点结果矛盾", "承认错误会承担责任", f"{e}在聊天框输入口径错误", "输入框出现‘点击被算成留存’", [e], "键盘特写，正面", emotion="犹豫")
        beats[13] = beat(14, "发送承认", "陈默输入口径错误", "他需要让林岚看到结论", "消息发送后无法撤回", f"{e}点击发送按钮", "林岚收到口径错误消息", [e], "按钮特写，正面")
        beats[14] = beat(15, "收到承认", "陈默的消息已经发送", "聊天系统推送口径错误消息", "林岚必须先读完再修改定义", f"{p}的聊天窗口出现口径错误消息", "林岚看到口径错误结论", [p], "屏幕特写，正面", emotion="决断")
        beats[15] = beat(16, "显示定义", "林岚看到口径错误结论", "七日回访定义页面已经加载", "旧定义仍在系统中", "七日回访定义页面保持显示", "定义页面显示旧口径", [p], "屏幕特写，正面")
        beats.extend([
            beat(17, "编辑定义", "定义页面显示旧口径", "修复字段已经准备好", "保存前不能灰度发布", f"{p}输入七日回访定义", "页面字段显示新口径", [p], "键盘特写，正面"),
            beat(18, "保存定义", "页面字段显示新口径", "字段内容已经核对", "保存前不能灰度发布", f"{p}点击保存定义按钮", "页面显示新口径已保存", [p], "按钮特写，正面"),
            beat(19, "启动灰度", "新口径已保存", "发布按钮重新可用", "只能先小范围验证", f"{p}点击灰度发布按钮", "灰度发布状态启动", [p], "按钮特写，正面"),
            beat(20, "验证通过", "灰度发布状态已启动", "系统完成七日回访校验", "验证必须先有发布状态", "灰度验证结果显示通过", "错误指标不再作为留存", [], "界面特写，正面", emotion="释然"),
        ])
        beats[2] = beat(3, "准备暂停", "疑点仍未解释，发布按钮可见", "倒计时继续减少", "团队期待按时发布", f"{p}将光标移向暂停按钮", "光标停在暂停按钮左侧", [p], "鼠标特写，俯拍")
        beats[3] = beat(4, "对准暂停", "光标停在暂停按钮左侧", "暂停按钮仍然可点击", "暂停会延误发布", f"{p}将光标移入暂停按钮区域", "光标停在暂停按钮上", [p], "鼠标特写，俯拍")
        beats[4] = beat(5, "执行暂停", "光标停在暂停按钮上", "林岚决定阻止错误发布", "暂停会延误发布", f"{p}点击暂停按钮", "发布按钮变为暂停中", [p], "鼠标特写，俯拍")
        beats[8] = beat(9, "聚焦输入", "聊天输入框出现", "证据需要交给工程师", "消息尚未写入", f"{p}点击聊天输入框", "输入框获得焦点", [p], "输入框特写，正面")
        beats[9] = beat(10, "粘贴证据", "输入框获得焦点", "访谈结论已在剪贴板中", "不能遗漏原始结论", f"{p}粘贴访谈结论", "输入框出现‘点击后没有回来’", [p], "输入框特写，正面")
        beats.insert(10, beat(11, "发送证据", "输入框已有访谈结论", "证据需要交给工程师", "发送后不能撤回", f"{p}点击发送按钮", "聊天窗口出现已发送消息", [p], "按钮特写，正面"))
        beats[17] = beat(18, "聚焦定义", "定义页面显示旧口径", "修复字段已经准备好", "保存前不能灰度发布", f"{p}点击七日回访定义字段", "定义字段获得焦点", [p], "字段特写，正面")
        beats.insert(18, beat(19, "粘贴定义", "定义字段获得焦点", "修复后的定义已准备好", "保存前不能灰度发布", f"{p}粘贴七日回访定义", "页面字段显示新口径", [p], "字段特写，正面"))
        beats[21] = beat(22, "验证进行中", "灰度发布状态已启动", "系统开始抽样七日回访", "结果尚未产生", "灰度验证状态显示进行中", "系统正在验证新口径", [], "界面特写，正面", emotion="等待")
        beats.append(beat(23, "验证通过", "系统正在验证新口径", "抽样结果已经返回", "结果返回前不能下结论", "灰度验证结果显示通过", "错误指标不再作为留存", [], "界面特写，正面", emotion="释然"))
        beats[13] = beat(14, "显示承认文本", "陈默确认用户没有七日回访", "证据与埋点结果矛盾", "承认错误会承担责任", f"{e}查看聊天框中的口径错误文本", "聊天框显示‘点击被算成留存’", [e], "屏幕近景，正面", emotion="犹豫")
        beats[14] = beat(15, "发送承认", "聊天框显示口径错误文本", "他需要让林岚看到结论", "消息发送后无法撤回", f"{e}点击发送按钮", "陈默的消息已经发送", [e], "按钮特写，正面")
        beats[15] = beat(16, "收到承认", "陈默的消息已经发送", "聊天系统推送口径错误消息", "林岚必须先读完再修改定义", f"{p}的聊天窗口出现口径错误消息", "林岚收到包含七日回访修正值的消息", [p], "屏幕特写，正面", emotion="决断")
        beats[16] = beat(17, "显示定义", "林岚收到包含七日回访修正值的消息", "七日回访定义页面已经加载", "旧定义仍在系统中", "七日回访定义页面保持显示", "旧口径与消息中的修正值同时可见", [p], "屏幕特写，正面")
        beats[21] = beat(22, "显示抽样结果", "灰度发布状态已启动", "系统完成七日回访抽样", "结果尚未判定", "灰度抽样表显示用户样本数", "抽样表显示样本数与回访人数", [], "界面特写，正面", emotion="等待")
        beats[22] = beat(23, "验证通过", "抽样表显示样本数与回访人数", "样本结果已经返回", "结果返回前不能下结论", "灰度验证结果显示通过", "错误指标不再作为留存", [], "界面特写，正面", emotion="释然")
        beats[13] = beat(14, "聚焦承认输入", "陈默确认用户没有七日回访", "他决定说明埋点口径", "承认错误会承担责任", f"{e}点击聊天输入框", "承认输入框获得焦点", [e], "输入框特写，正面", emotion="犹豫")
        beats[14] = beat(15, "粘贴承认文本", "承认输入框获得焦点", "口径错误文本已准备好", "消息发送后无法撤回", f"{e}粘贴口径错误文本", "输入框显示‘点击被算成留存’", [e], "输入框特写，正面", emotion="坦白")
        beats[15] = beat(16, "发送承认", "输入框显示口径错误文本", "他需要让林岚看到结论", "消息发送后无法撤回", f"{e}点击发送按钮", "陈默的消息已经发送", [e], "按钮特写，正面")
        beats[16] = beat(17, "收到承认", "陈默的消息已经发送", "聊天系统推送口径错误消息", "林岚必须先读完再修改定义", f"{p}的聊天窗口出现口径错误消息", "林岚收到口径错误结论", [p], "屏幕特写，正面", emotion="决断")
        beats[17] = beat(18, "显示定义", "林岚收到口径错误结论", "七日回访定义页面已经加载", "旧定义仍在系统中", "七日回访定义页面保持显示", "定义页面显示旧口径", [p], "屏幕特写，正面")
        beats[18] = beat(19, "聚焦定义", "定义页面显示旧口径", "修复字段已经准备好", "保存前不能灰度发布", f"{p}点击七日回访定义字段", "定义字段获得焦点", [p], "字段特写，正面")
        beats[19] = beat(20, "粘贴定义", "定义字段获得焦点", "七日回访修正值已准备好", "保存前不能灰度发布", f"{p}粘贴七日回访定义", "页面字段显示新口径", [p], "字段特写，正面")
        beats[20] = beat(21, "保存定义", "页面字段显示新口径", "字段内容已经核对", "保存前不能灰度发布", f"{p}点击保存定义按钮", "页面显示新口径已保存", [p], "按钮特写，正面")
        beats[21] = beat(22, "启动灰度", "新口径已保存", "发布按钮重新可用", "只能先小范围验证", f"{p}点击灰度发布按钮", "灰度发布状态启动", [p], "按钮特写，正面")
        beats[22] = beat(23, "等待窗口", "灰度发布状态已启动", "七日观察窗口开始", "结果尚未产生", "灰度页面显示七日观察中", "七日观察窗口完成", [], "界面特写，正面", emotion="等待")
        beats.append(beat(24, "显示抽样结果", "七日观察窗口完成", "系统完成七日回访抽样", "结果尚未判定", "灰度抽样表显示用户样本数", "抽样表显示样本数与回访人数", [], "界面特写，正面", emotion="等待"))
        beats.append(beat(25, "验证通过", "抽样表显示样本数与回访人数", "样本结果已经返回", "结果返回前不能下结论", "灰度验证结果显示通过", "错误指标不再作为留存", [], "界面特写，正面", emotion="释然"))
        for index, item in enumerate(beats, start=1):
            item["scene_number"] = index
        chen_office = office.replace("林岚工位", "陈默工位")
        for item in beats[11:16]:
            item["environment"] = chen_office
            item["description"] = f"{chen_office}，{item['character_description']}，{item['camera']}"
        scenes = beats[:max(1, max(expected_scenes, 25))]
        while len(scenes) < expected_scenes:
            number = len(scenes) + 1
            scenes.append(beat(number, "保持结果", scenes[-1]["result_state"], "系统保持当前状态", "无", "灰度结果保持通过", "灰度结果仍为通过", [], "界面特写，正面", emotion="平静"))
        self._complete_shot_execution_contracts(scenes)
        result = {
            "script": f"{p}在发布前发现点击率被误当成留存，暂停发布并把用户证据交给{e}。{e}承认埋点口径错误，两人修正七日回访定义后灰度验证通过。",
            "characters": characters,
            "scenes": scenes[:expected_scenes],
        }
        result["script_contract"] = self._audit_script_contract(result)
        return result

    def _build_product_manager_fallback_script_v2(
        self,
        project: Project,
        supplied: List[Dict],
        expected_scenes: int,
    ) -> Dict:
        """Create a compact, same-session product-manager fallback.

        The earlier fallback used a seven-day metric and a long chain of
        clipboard/UI states. That made a valid narrative depend on invisible
        time passing. This baseline uses a same-session second-open metric and
        keeps every state change visible in one office.
        """
        characters = list(supplied[:2])
        if not characters:
            characters = [
                {"name": "林岚", "description": "29岁女产品经理，短黑发，深灰西装；目标是阻止错误发布，害怕再次被错误指标误导。"},
                {"name": "陈默", "description": "31岁男工程师，短黑发，蓝色衬衫；负责埋点，担心失误影响发布并愿意修复。"},
            ]
        elif len(characters) == 1:
            characters.append({"name": "陈默", "description": "31岁男工程师，短黑发，蓝色衬衫；负责埋点修复。"})
        p, e = characters[0]["name"], characters[1]["name"]
        location = "周五傍晚的产品办公室"

        def shot(number, beat_name, before, trigger, obstacle, action, after, visible, camera,
                 dialogue="无", speaker=None, emotion="专注", place=None):
            environment = place or f"{location}，{p}工位"
            return {
                "scene_number": number,
                "story_beat": beat_name,
                "precondition": before,
                "trigger": trigger,
                "obstacle": obstacle,
                "single_action": action,
                "result_state": after,
                "environment": environment,
                "character_description": action,
                "description": f"{environment}，{action}，{camera}",
                "camera": camera,
                "lighting": "办公室冷白灯",
                "atmosphere": "克制、紧张的职场现实主义",
                "characters": visible,
                "dialogue": dialogue,
                "speaker": speaker,
                "emotion": emotion,
            }

        scenes = [
            shot(1, "发现异常", "发布尚未开始，数据看板已经打开", "点击率高而二次打开率为零", "发布倒计时仍在减少", f"{p}盯住二次打开率数字", "二次打开率异常被确认", [p], "中景，平视双屏", emotion="警觉"),
            shot(2, "移动暂停光标", "二次打开率异常被确认", "团队仍准备按时发布", "暂停会延误发布", f"{p}把光标移到暂停按钮左侧", "光标停在按钮左侧", [p], "鼠标特写，俯拍"),
            shot(3, "暂停发布", "光标停在按钮左侧", "林岚决定阻止错误发布", "没有人替她承担延期", f"{p}将光标移入按钮并点击", "发布状态变为暂停中", [p], "鼠标特写，俯拍"),
            shot(4, "确认暂停", "发布状态变为暂停中", "系统返回暂停确认", "发布暂时无法继续", "暂停确认状态出现在屏幕上", "团队看到发布已暂停", [], "界面特写，正面"),
            shot(5, "打开访谈记录", "团队看到发布已暂停", "林岚需要用户证据", "她不能只凭猜测修改指标", f"{p}点击访谈记录标签", "访谈记录页面打开", [p], "屏幕近景，过肩"),
            shot(6, "显示用户证据", "访谈记录页面打开", "记录中有用户原话", "原话必须被完整保留", "访谈记录显示‘点过但没有再次打开’", "用户证据清晰可见", [], "屏幕特写，正面"),
            shot(7, "发送证据", "用户证据清晰可见", "工程师需要看到原始证据", "发送前不能改变原话", f"{p}点击共享证据按钮", "团队聊天显示证据已发送", [p], "按钮特写，正面"),
            shot(8, "收到证据", "团队聊天显示证据已发送", "聊天系统推送新消息", "陈默还没有阅读", f"{e}的工位屏幕出现新消息", "陈默收到用户证据", [e], "屏幕近景，正面", place=f"{location}，{e}工位"),
            shot(9, "读取证据", "陈默收到用户证据", "消息原文显示用户没有再次打开", "证据与看板结论矛盾", f"{e}阅读用户原话", "陈默确认指标口径有问题", [e], "近景，平视", emotion="内疚", place=f"{location}，{e}工位"),
            shot(10, "显示错误定义", "陈默确认指标口径有问题", "他打开埋点定义页面", "旧定义仍在系统中", "埋点定义页面显示点击被算作二次打开", "错误定义被定位", [e], "屏幕特写，正面", place=f"{location}，{e}工位"),
            shot(11, "显示修正定义", "错误定义被定位", "陈默准备好修正后的定义", "保存前仍不能发布", "埋点定义页面显示二次打开的新条件", "修正定义可见", [e], "屏幕特写，正面", place=f"{location}，{e}工位"),
            shot(12, "保存修正", "修正定义可见", "修正条件已经核对", "灰度前必须保存", f"{e}点击保存定义按钮", "修正定义保存成功", [e], "按钮特写，正面", place=f"{location}，{e}工位"),
            shot(13, "收到修正", "修正定义保存成功", "系统同步修正状态", "林岚需要确认修正完成", f"{p}看到修正定义同步完成", "林岚确认可以灰度", [p], "屏幕近景，过肩", emotion="坚定"),
            shot(14, "启动灰度", "林岚确认可以灰度", "发布按钮重新可用", "只能先小范围验证", f"{p}点击灰度发布按钮", "灰度发布状态启动", [p], "按钮特写，正面"),
            shot(15, "显示灰度对照", "灰度发布状态启动", "系统返回同场用户对照数据", "结果仍需比较", "对照表同时显示点击率和二次打开率", "修正后的指标进入对照", [], "界面特写，正面"),
            shot(16, "显示验证通过", "修正后的指标进入对照", "对照结果达到发布阈值", "阈值未达到前不能继续发布", "验证结果显示二次打开率通过阈值", "林岚保留灰度并建立发布前校验", [p], "近景，平视", "这次先相信用户行为。", p, "释然"),
        ]
        scenes[2] = shot(
            3, "对准暂停", "光标停在按钮左侧", "光标仍停在按钮左侧且暂停按钮可点击", "暂停会延误发布",
            f"{p}点击暂停按钮", "暂停确认对话框出现在屏幕上", [p], "鼠标与对话框中近景，俯拍",
        )
        scenes[3] = shot(
            4, "显示暂停确认", "暂停请求已经提交", "系统弹出暂停确认对话框", "发布仍未暂停",
            "暂停确认对话框显示在屏幕上", "确认按钮可见", [p], "对话框界面特写，正面",
        )
        scenes[5] = shot(
            6, "读取用户证据", "访谈记录页面打开", "原始记录包含用户原话", "原话必须被完整保留",
            "用户原话文本显示在访谈记录页面中央", "记录显示点过但没有再次打开", [p], "屏幕特写，过肩",
        )
        scenes[8] = shot(
            9, "承认问题", "陈默已经停下当前操作并看向证据通知", "消息原文显示用户没有再次打开", "承认错误会影响发布",
            f"{e}说出埋点口径错误", "陈默决定打开定义页面", [e], "近景，平视",
            "是我把点击算成了二次打开。", e, "内疚", place=f"{location}，{e}工位",
        )
        scenes[7] = shot(
            8, "看见证据通知", "团队聊天显示证据已发送", "聊天系统推送新消息", "陈默还没有阅读",
            f"{e}的屏幕显示用户证据通知原文", "陈默已经停下当前操作", [e], "屏幕近景，正面",
            place=f"{location}，{e}工位", emotion="意外",
        )
        scenes[11] = shot(
            12, "打开修正字段", "错误定义被定位", "修正条件字段可点击", "灰度前必须保存",
            f"{e}点击二次打开条件字段", "修正条件字段进入编辑状态", [e], "定义字段近景，正面",
            place=f"{location}，{e}工位",
        )
        scenes[12] = shot(
            13, "提交保存", "修正定义可见", "保存按钮已经可用", "未保存前不能同步",
            f"{e}点击保存定义按钮", "保存请求已经提交", [e], "按钮特写，正面",
            place=f"{location}，{e}工位",
        )
        scenes[13] = shot(
            14, "同步定义", "修正定义保存成功", "同步按钮已经可用", "未同步前不能灰度",
            f"{e}点击同步定义按钮", "同步请求已经提交", [e], "按钮特写，正面",
            place=f"{location}，{e}工位",
        )
        scenes[14] = shot(
            15, "配置对照", "林岚确认可以灰度", "对照配置按钮已经可用", "对照运行前不能看结论",
            f"{p}勾选同场用户选项", "同场用户选项已勾选", [p], "配置面板近景，过肩",
        )
        scenes[15] = shot(
            16, "补齐指标", "同场用户选项已勾选", "二次打开率选项仍未勾选", "没有完整指标不能运行",
            f"{p}勾选二次打开率指标", "对照参数已经填写", [p], "配置面板近景，过肩",
        )
        scenes.extend([
            shot(17, "启动灰度", "对照参数已经填写", "运行对照按钮已经可用", "只能先小范围验证",
                 f"{p}点击灰度发布按钮", "灰度实验开始运行", [p], "按钮特写，正面"),
            shot(18, "显示运行中", "灰度实验开始运行", "系统显示灰度实验进度条", "结果尚未读取",
                 "灰度实验状态显示运行中", "对照实验正在运行", [], "状态栏特写，正面"),
            shot(19, "显示完成", "对照实验正在运行", "进度条已经到达完成位置", "结果尚未读取",
                 f"{p}看到灰度实验完成标记", "对照实验已完成", [p], "状态栏与肩部近景，过肩"),
            shot(20, "显示点击基线", "对照实验已完成", "系统返回原始指标", "只能先查看基线",
                 "点击率基线单独显示", "点击率基线可见", [p], "界面与肩部近景，过肩"),
            shot(21, "显示二次打开率", "点击率基线可见", "同一实验返回修正指标", "结果仍需达到阈值",
                 "二次打开率单独显示", "二次打开率数据可见", [p], "界面与肩部近景，过肩"),
            shot(22, "显示阈值比较", "二次打开率数据可见", "系统完成两项指标比较", "结论未确认前不能保存机制",
                 "对照结果显示二次打开率高于预设阈值线", "阈值比较结果可见", [p], "界面与肩部近景，过肩"),
            shot(23, "显示验证通过", "阈值比较结果可见", "系统读取阈值比较结果", "通过标记出现前不能生成卡片",
                 "验证结果显示通过标记", "灰度验证通过", [p], "界面与肩部近景，过肩"),
            shot(24, "生成校验卡片", "灰度验证通过", "系统根据本次通过结果生成发布前校验卡片", "卡片生成前不能保存",
                 "发布前校验卡片出现在页面", "校验卡片已准备好", [p], "屏幕近景，过肩", emotion="释然"),
            shot(25, "保存校验机制", "校验卡片已准备好", "校验卡片的规则已经显示", "机制保存前不能结束",
                 f"{p}点击保存校验卡片", "发布前校验机制保存成功", [p], "按钮特写，正面", emotion="释然"),
        ])
        scenes.insert(12, shot(
            13, "填写修正条件", "修正条件字段进入编辑状态", "修正后的条件文本已经准备好", "保存前必须显示完整条件",
            f"{e}确认二次打开条件文本", "修正定义可见", [e], "定义字段特写，正面",
            place=f"{location}，{e}工位",
        ))
        scenes.insert(14, shot(
            14, "显示保存成功", "保存请求已经提交", "系统返回保存结果", "同步前必须确认保存完成",
            "保存成功提示出现在页面", "修正定义保存成功", [e], "提示框特写，正面",
            place=f"{location}，{e}工位",
        ))
        scenes[15] = shot(
            16, "同步定义", "修正定义保存成功", "同步按钮已经可用", "未同步前不能灰度",
            f"{e}点击同步定义按钮", "同步完成通知发送到林岚的电脑", [e], "按钮与通知状态中景，正面",
            place=f"{location}，{e}工位",
        )
        scenes[16] = shot(
            17, "收到同步", "同步完成通知发送到林岚的电脑", "林岚的电脑显示同步完成通知", "林岚需要确认修正完成",
            f"{p}看到定义同步通知", "林岚确认可以灰度", [p], "屏幕近景，过肩", emotion="坚定",
        )
        scenes[17] = shot(
            18, "配置用户范围", "林岚确认可以灰度", "对照配置按钮已经可用", "对照运行前不能看结论",
            f"{p}勾选同场用户选项", "同场用户选项已勾选且阈值线设为20%", [p], "配置面板近景，过肩",
        )
        scenes[18] = shot(
            19, "设置阈值", "同场用户选项已勾选", "阈值输入框可编辑", "没有阈值不能比较",
            f"{p}输入20%阈值", "阈值线设为20%", [p], "阈值输入框近景，过肩",
        )
        scenes[19] = shot(
            20, "补齐指标", "阈值线设为20%", "二次打开率选项仍未勾选", "没有完整指标不能运行",
            f"{p}勾选二次打开率指标", "对照参数已经填写", [p], "配置面板近景，过肩",
        )
        scenes[20] = shot(
            21, "启动灰度", "对照参数已经填写", "运行对照按钮已经可用", "只能先小范围验证",
            f"{p}点击灰度发布按钮", "灰度实验开始运行", [p], "按钮特写，正面",
        )
        scenes[21] = shot(
            22, "显示运行中", "灰度实验开始运行", "系统显示灰度实验进度条", "结果尚未读取",
            "灰度实验状态显示运行中", "对照实验正在运行", [p], "状态栏与肩部近景，过肩",
        )
        scenes[22] = shot(
            23, "显示完成", "对照实验正在运行", "进度条已经到达完成位置", "结果尚未读取",
            f"{p}看到灰度实验完成标记", "对照实验已完成", [p], "状态栏与肩部近景，过肩",
        )
        scenes[23] = shot(
            24, "显示点击基线", "对照实验已完成", "系统返回原始指标", "只能先查看基线",
            "点击率基线单独显示", "点击率基线可见", [p], "界面与肩部近景，过肩",
        )
        scenes[24] = shot(
            25, "显示二次打开率", "点击率基线可见", "同一实验返回修正指标", "结果仍需达到阈值",
            "二次打开率显示31%", "二次打开率数据可见", [p], "指标与肩部近景，过肩",
        )
        scenes[25] = shot(
            26, "显示阈值比较", "二次打开率数据可见", "系统完成两项指标比较", "结论未确认前不能保存机制",
            "同一对照表显示点击率基线72%、二次打开率31%和20%阈值线", "阈值比较结果可见", [p], "对照表与肩部近景，过肩",
        )
        scenes[26] = shot(
            27, "显示验证通过", "阈值比较结果可见", "系统读取阈值比较结果", "通过标记出现前不能生成卡片",
            "验证结果显示通过标记", "灰度验证通过", [p], "界面与肩部近景，过肩")
        scenes.append(shot(
            28, "生成校验卡片", "灰度验证通过", "系统根据本次通过结果生成发布前校验卡片", "卡片生成前不能保存",
            "发布前校验卡片出现在页面", "校验卡片已准备好", [p], "屏幕近景，过肩", emotion="释然"))
        scenes.append(shot(
            29, "保存校验机制", "校验卡片已准备好", "校验卡片的规则已经显示", "机制保存前不能结束",
            f"{p}点击保存校验卡片", "发布前校验机制保存成功", [p], "按钮特写，正面", emotion="释然"))
        scenes.insert(4, shot(
            5, "执行暂停", "确认按钮可见", "林岚决定阻止错误发布", "没有人替她承担延期",
            f"{p}点击确认暂停按钮", "发布状态变为暂停中并显示暂停标记", [p], "鼠标特写，俯拍",
        ))
        scenes[10] = shot(
            11, "显示错误定义", "埋点定义页面打开", "旧定义字段出现在页面", "错误口径必须先确认",
            "埋点定义页面显示点击被算作二次打开", "错误定义被定位", [e], "定义字段特写，正面",
            place=f"{location}，{e}工位",
        )
        scenes[9] = shot(
            10, "打开定义页面", "陈默确认用户没有再次打开", "埋点定义入口可见", "旧定义仍在系统中",
            f"{e}点击埋点定义入口", "埋点定义页面打开", [e], "按钮与页面中近景，正面",
            place=f"{location}，{e}工位",
        )
        scenes[17] = shot(
            18, "配置用户范围", "林岚确认可以灰度", "对照配置按钮已经可用", "对照运行前不能看结论",
            f"{p}勾选同场用户选项", "同场用户选项已勾选", [p], "配置面板近景，过肩",
        )
        scenes[18] = shot(
            19, "设置阈值", "同场用户选项已勾选", "阈值输入框可编辑", "没有阈值不能比较",
            f"{p}输入20%阈值", "阈值线设为20%", [p], "阈值输入框近景，过肩",
        )
        scenes[19] = shot(
            20, "补齐指标", "阈值线设为20%", "二次打开率选项仍未勾选", "没有完整指标不能运行",
            f"{p}勾选二次打开率指标", "对照参数已经填写", [p], "配置面板近景，过肩",
        )
        scenes[20] = shot(
            21, "启动灰度", "对照参数已经填写", "运行对照按钮已经可用", "只能先小范围验证",
            f"{p}点击灰度发布按钮", "灰度实验开始运行", [p], "按钮特写，正面",
        )
        scenes[21] = shot(
            22, "显示运行中", "灰度实验开始运行", "系统显示灰度实验进度条", "结果尚未读取",
            "灰度实验状态显示运行中", "对照实验正在运行", [p], "状态栏与肩部近景，过肩",
        )
        scenes[22] = shot(
            23, "显示完成", "对照实验正在运行", "进度条已经到达完成位置", "结果尚未读取",
            f"{p}看到灰度实验完成标记", "对照实验已完成", [p], "状态栏与肩部近景，过肩",
        )
        scenes[23] = shot(
            24, "显示点击基线", "对照实验已完成", "系统返回原始指标", "只能先查看基线",
            "点击率基线单独显示", "点击率基线可见", [p], "界面与肩部近景，过肩",
        )
        scenes[24] = shot(
            25, "显示二次打开率", "点击率基线可见", "同一实验返回修正指标", "结果仍需达到阈值",
            "二次打开率单独显示", "二次打开率数据可见", [p], "界面与肩部近景，过肩",
        )
        scenes[25] = shot(
            26, "显示阈值比较", "二次打开率数据可见", "系统完成两项指标比较", "结论未确认前不能保存机制",
            "对照结果显示二次打开率高于预设阈值线", "阈值比较结果可见", [p], "界面与肩部近景，过肩",
        )
        scenes[26] = shot(
            27, "显示验证通过", "阈值比较结果可见", "系统读取阈值比较结果", "通过标记出现前不能生成卡片",
            "验证结果显示通过标记", "灰度验证通过", [p], "界面与肩部近景，过肩",
        )
        scenes[27] = shot(
            28, "显示校验卡片", "灰度验证通过", "通过标记下方出现发布前校验卡片", "规则内容必须先确认",
            "发布前校验卡片显示规则：二次打开率必须高于20%", "校验卡片规则内容可见", [p], "校验卡片近景，过肩", emotion="释然",
        )
        scenes[28] = shot(
            29, "保存校验机制", "校验卡片已准备好", "校验卡片的规则已经显示", "机制保存前不能结束",
            f"{p}点击保存校验卡片", "发布前校验机制保存成功", [p], "按钮特写，正面", emotion="释然",
        )
        scenes = scenes[:29]
        scenes[2] = shot(
            3, "对准暂停", "光标停在按钮左侧", "暂停按钮仍然可点击", "暂停会延误发布",
            f"{p}将光标移到暂停按钮上", "光标停在暂停按钮上", [p], "鼠标特写，俯拍",
        )
        scenes[3] = shot(
            4, "确认暂停", "光标停在暂停按钮上", "系统返回暂停确认对话框", "发布仍未暂停",
            f"{p}点击确认暂停按钮", "暂停请求已经提交", [p], "对话框与鼠标中景，正面",
        )
        scenes[4] = shot(
            5, "确认暂停", "暂停请求已经提交", "系统显示暂停状态标记", "发布状态必须可核验",
            "发布状态标记显示暂停中", "发布状态显示暂停中", [p], "发布状态与鼠标中景，俯拍",
        )
        scenes[5] = shot(
            6, "打开访谈记录", "发布状态显示暂停中", "林岚需要验证用户行为", "不能只凭指标改动发布",
            f"{p}点击访谈记录标签", "访谈记录页面打开", [p], "屏幕近景，过肩",
            "先看用户原话，不能只凭指标改。", p, "谨慎",
        )
        scenes[6] = shot(
            7, "读取用户证据", "访谈记录页面打开", "原始记录包含用户原话", "原话必须被完整保留",
            "访谈记录中已有原话：点过但没有再次打开", "用户证据清晰可见", [], "访谈记录屏幕插入特写，正面",
        )
        scenes[7] = shot(
            8, "发送证据", "用户证据清晰可见", "陈默需要原始证据", "发送前不能改变原话",
            f"{p}点击共享证据按钮", "团队聊天显示证据已发送", [p], "按钮特写，正面",
            "先看原话，再改埋点。", p, "坚定",
        )
        scenes[8] = shot(
            9, "读取证据", "团队聊天显示证据已发送", "用户证据通知原文可见", "陈默需要确认指标问题",
            f"{e}阅读用户证据通知原文", "陈默确认用户没有再次打开", [e], "人物与屏幕近景，平视",
            place=f"{location}，{e}工位", emotion="严肃",
        )
        scenes[10] = shot(
            11, "显示错误定义", "埋点定义页面打开", "旧定义字段出现在页面", "错误口径必须先确认",
            "已打开的埋点定义页面显示点击事件映射到二次打开事件", "错误定义与错误映射被定位", [e], "定义页面中景，正面",
            place=f"{location}，{e}工位",
        )
        scenes[11] = shot(
            12, "打开修正字段", "错误定义被定位", "修正条件字段可点击", "灰度前必须修正口径",
            f"{e}用鼠标点击二次打开条件字段", "修正条件字段进入编辑状态且光标可见", [e], "鼠标与定义字段中近景，正面",
            place=f"{location}，{e}工位",
        )
        scenes[12] = shot(
            13, "显示修正条件", "修正条件字段进入编辑状态", "修正后的条件文本已经准备好", "保存前必须显示完整条件",
            "定义页面已有规则文本：进入详情页后再次打开才计数", "修正定义可见", [], "定义页面插入特写，正面",
            place=f"{location}，{e}工位",
        )
        scenes[13] = shot(
            14, "提交保存", "修正定义可见", "保存按钮已经可用", "未保存前不能同步",
            f"{e}点击保存定义按钮", "保存请求已经提交", [e], "按钮特写，正面",
            place=f"{location}，{e}工位",
        )
        scenes[14] = shot(
            15, "显示保存成功", "保存请求已经提交", "系统返回保存结果", "同步前必须确认保存完成",
            "保存成功提示出现在页面", "修正定义保存成功", [e], "提示框特写，正面",
            place=f"{location}，{e}工位",
        )
        scenes[15] = shot(
            16, "同步定义", "修正定义保存成功", "同步按钮已经可用", "未同步前不能灰度",
            f"{e}点击同步定义按钮", "同步请求已经提交", [e], "按钮特写，正面",
            place=f"{location}，{e}工位",
        )
        scenes[16] = shot(
            17, "收到同步", "同步请求已经提交", "系统返回同步完成通知", "林岚需要确认修正完成",
            f"{p}看到定义同步通知", "林岚确认可以灰度", [p], "屏幕近景，过肩", emotion="坚定",
        )
        scenes[17] = shot(
            18, "配置用户范围", "林岚确认可以灰度", "对照配置按钮已经可用", "对照运行前不能看结论",
            f"{p}勾选同场用户选项", "同场用户选项已勾选", [p], "配置面板近景，过肩",
        )
        scenes[18] = shot(
            19, "补齐指标", "同场用户选项已勾选", "二次打开率选项仍未勾选", "没有完整指标不能运行",
            f"{p}勾选二次打开率指标", "二次打开率指标已选中", [p], "配置面板近景，过肩",
        )
        scenes[19] = shot(
            20, "设置阈值", "二次打开率指标已选中", "阈值输入框显示预设值", "没有阈值不能运行",
            f"{p}确认阈值为20%", "对照参数已经填写且阈值线设为20%", [p], "阈值输入框近景，过肩",
        )
        # Make the story-room beats explicit in structured metadata so the
        # production gate can verify the actual short-drama arc.
        beat_overrides = {
            1: ("发现发布危机", "发布倒计时仍在减少，发布冲突会毁掉团队名声", "警觉"),
            2: ("犹豫是否阻止", "林岚必须选择承担延期还是放任冲突扩大", "犹豫"),
            5: ("承担延期冲突", "暂停发布会延误上线，但不暂停会扩大错误", "犹豫"),
            9: ("质问错误口径", "用户证据与看板结论冲突，陈默必须承担责任", "心虚"),
            13: ("反转：定义口径被揭穿", "原来点击事件一直被当成二次打开", "震惊"),
            17: ("拒绝盲目灰度", "林岚拒绝在修正未确认前灰度，不能再次被错误指标误导", "谨慎"),
            21: ("验证风险", "灰度失败会造成发布冲突并毁掉发布信誉", "坚定"),
            25: ("揭穿数据假象", "对照数据揭穿旧指标的假象", "惊讶"),
            27: ("证据兑现", "修正后的用户行为数据终于超过阈值", "释然"),
            28: ("留下下一步证据", "发布前校验卡片成为下一集的规则证据", "坚定"),
        }
        for number, (beat, obstacle, emotion) in beat_overrides.items():
            scene = scenes[number - 1]
            scene["story_beat"] = beat
            scene["obstacle"] = obstacle
            scene["emotion"] = emotion
        scenes = scenes[:29]
        for index, scene in enumerate(scenes, start=1):
            scene["scene_number"] = index
        self._complete_shot_execution_contracts(scenes)
        target_count = max(expected_scenes, len(scenes))
        while len(scenes) < target_count:
            number = len(scenes) + 1
            scenes.append(shot(number, "保持灰度", scenes[-1]["result_state"], "系统保持校验结果", "无", "灰度结果保持通过", "发布前校验机制保留", [], "界面特写，正面", emotion="平静"))
        result = {
            "script": f"{p}发现点击率被错误地当成二次打开率，暂停发布并把用户证据交给{e}。{e}定位并修正埋点定义，灰度对照达到阈值，{p}建立发布前校验机制。",
            "characters": characters,
            "scenes": scenes[:target_count],
        }
        result["script_contract"] = self._audit_script_contract(result)
        return result

    def _build_quality_repair_prompt(
        self,
        project: Project,
        parsed_script: Dict,
        review_payload,
        expected_scenes: int,
    ) -> str:
        return f"""You are revising a short-drama shooting script so it can pass production quality gates.
Keep the same theme, characters, style, and exactly {expected_scenes} scenes.

Project theme: {project.theme or ''}
Project outline: {project.outline or ''}

Quality-gate failures to fix:
{json.dumps(review_payload, ensure_ascii=False, indent=2)}

Mandatory fixes:
1. Add visible causes for every prop state change.
2. Add visible motivation before any identity reveal, apology, object handoff, departure, or return.
3. Add bridge beats for location changes.
4. Make every scene one filmable moment only: one location, one main action, one visual focus.
5. If there are too few scenes for the old plot, simplify the plot rather than compressing actions.
6. Remove contradictions such as a dirty counter becoming clean without a cleanup beat.
7. Scenes 1-2 must contain a visible hook: secret, betrayal, threat, crisis, shocking evidence, identity clue, or irreversible choice.
8. Make the protagonist's visible goal, opposing force, and failure consequence clear through actions or dialogue.
9. Every 3-4 scenes must escalate conflict through confrontation, refusal, exposed evidence, emotional breakdown, or a higher-stakes decision.
10. The middle or final third must include one clear reversal, and the final two scenes must deliver a payoff or next-episode hook.
11. Put hook, goal-conflict-stakes, escalation, reversal, and ending hook into story beats and visible actions, not only into the summary.
12. Reallocate two-character dialogue into coverage across adjacent scenes: relationship two-shot, speaker close-up, then listener reaction. Keep the total scene count unchanged by removing redundant beats.
13. Preserve a stable asset_id and explicit state chain for every recurring prop, wardrobe fact, injury, environment state, and blocking fact.

Output only this parser-compatible format:
【剧本】
100字以内的故事摘要，包含冲突和结局。

【角色】
- 实际姓名：年龄、性别、发型、一件标识服装；性格和故事定位。可在行末加【别名：小名】【关系：对方姓名=关系】，多项用顿号分隔。

【分镜】
分镜1：
- 故事节点：本镜头推进什么情节，20字以内
- 场景编号：同一物理地点复用同一编号，例如 L01，换机位不换编号
- 场景锚点：同一地点复用3至5个固定物件及方位，用顿号分隔。换轴在镜头描述注明。道具尺寸在 start_state.scale 填手持级、桌面级或家具级。
- 人物站位：每人写“姓名：画面位置，面部角度，视线落点”，用分号分隔。角度用正面、左45度、右45度、侧脸或背面。空镜填无
- 环境描述：一个地点，必要道具，30字以内
- 人物描述：可见人物和一个动作或静态表情，30字以内
- 镜头描述：一个景别、一个角度、视觉焦点，20字以内
- 光线描述：一个主要光源，15字以内
- 氛围描述：延续指定风格，15字以内
- 出现角色：[实际姓名]（空镜填 []）
- 对话：一句简短对白，无对白填 无
- 说话人：实际姓名，无对白填 无。反打听者时保留画外说话人的姓名，只把画内人物列入出现角色。
- 情感：一个情绪
- 对手戏在人物描述里写明每人视线（如“林岚看向画面右，陈默看向画面左”）。反打保持轴线，写清听者听到哪句话后有什么可见反应。连续点击、读数合并为一个信息点，用人物的选择及其后果推进剧情。
- 镜头规格：单行 JSON，必须包含 shot_role、required_engine_capabilities、purpose、emotion、camera_movement、camera_intensity、action_intensity、performance_intensity、duration_seconds、continuity_constraints、character_states、continuity_assets。shot_role 只能是 establishing/dialogue_reaction/emotion_reaction/action/prop_interaction。required_engine_capabilities 从 identity_reference/performance_control/multi_character/motion_control/temporal_keyframes 中选择。有可见角色必须含 identity_reference；对白或情绪特写含 performance_control；动作或道具交互含 motion_control；同镜头多角色含 multi_character。continuity_assets 使用稳定 asset_id，并记录 start_state、end_state、inherits_previous、transition_note。

Continue through 分镜{expected_scenes}. Do not include markdown fences or commentary.
"""

    @staticmethod
    def _resolve_cast_aliases(characters, scenes):
        owners = {}
        names = {c["name"] for c in characters}
        for c in characters:
            for alias in c.get("aliases", []):
                owners.setdefault(alias, set()).add(c["name"])
        aliases = {a: next(iter(group)) for a, group in owners.items() if len(group) == 1 and a not in names}
        if not aliases:
            return
        for scene in scenes:
            if "characters" in scene:
                scene["characters"] = list(dict.fromkeys(aliases.get(n, n) for n in scene["characters"]))
            if scene.get("speaker") in aliases:
                scene["speaker"] = aliases[scene["speaker"]]
            for state in (scene.get("shot_spec") or {}).get("character_states", []):
                if state.get("character_name") in aliases:
                    state["character_name"] = aliases[state["character_name"]]
            if scene.get("blocking"):
                scene["blocking"] = re.sub(r"(^|[；;])\s*([^：:；;]+)(?=[：:])",
                    lambda m: m[1] + aliases.get(m[2].strip(), m[2]), scene["blocking"])

    def _parse_characters(self, script_text: str) -> List[Dict]:
        """
        解析角色信息
        
        Args:
            script_text: 剧本文本
            
        Returns:
            角色列表
        """
        characters = []
        
        try:
            # 提取角色部分
            characters_match = re.search(
                r'【角色】\s*(.*?)\s*【分镜】',
                script_text,
                re.DOTALL
            )
            
            if not characters_match:
                return characters
            
            characters_text = characters_match.group(1).strip()
            
            # 解析每个角色
            # 格式: - 角色名：描述
            character_lines = re.findall(
                r'-\s*([^：:]+)[：:]\s*(.+)',
                characters_text
            )
            
            for name, description in character_lines:
                entry = {"name": name.strip(), "description": re.sub(
                    r"【(?:别名|关系)[：:][^】]*】", "", description).strip()}
                for tag, values in re.findall(r"【(别名|关系)[：:]([^】]+)】", description):
                    parts = [x.strip() for x in re.split("[、,，]", values) if x.strip() and x.strip() != "无"]
                    if tag == "别名":
                        entry["aliases"] = parts
                    else:
                        entry["persona"] = {"relationships": [
                            {"name": x.split("=", 1)[0].strip(), "relation": x.split("=", 1)[1].strip()}
                            for x in parts if "=" in x]}
                characters.append(entry)
            
            logger.debug(f"解析到 {len(characters)} 个角色")
            
        except Exception as e:
            logger.warning(f"角色解析失败: {e}")
        
        return characters
    
    def _parse_scenes(self, script_text: str) -> List[Dict]:
        """
        解析分镜信息
        
        Args:
            script_text: 剧本文本
            
        Returns:
            分镜列表
        """
        scenes = []
        
        try:
            # 提取分镜部分
            scenes_match = re.search(
                r'【分镜】\s*(.*)',
                script_text,
                re.DOTALL
            )
            
            if not scenes_match:
                raise ScriptParseError("未找到分镜部分")
            
            scenes_text = scenes_match.group(1).strip()
            
            # 分割每个分镜
            # 格式: 分镜N: ...
            scene_blocks = re.split(r'分镜\s*(\d+)\s*[：:]', scenes_text)
            
            # scene_blocks[0] 是空字符串或前导文本，跳过
            # scene_blocks[1], scene_blocks[2] 是第一个分镜的编号和内容
            # scene_blocks[3], scene_blocks[4] 是第二个分镜的编号和内容
            # ...
            
            for i in range(1, len(scene_blocks), 2):
                if i + 1 >= len(scene_blocks):
                    break
                
                scene_number = int(scene_blocks[i])
                scene_content = scene_blocks[i + 1].strip()
                
                # 解析分镜字段
                scene_data = self._parse_scene_fields(scene_content)
                scene_data["scene_number"] = scene_number
                
                scenes.append(scene_data)
            
            logger.debug(f"解析到 {len(scenes)} 个分镜")
            
        except ScriptParseError:
            raise
        except Exception as e:
            logger.error(f"分镜解析失败: {e}")
            raise ScriptParseError(f"分镜解析失败: {e}") from e
        
        return scenes
    
    def _parse_scene_fields(self, scene_content: str) -> Dict:
        # Parse fields only. Prompt compilation happens once before rendering.
        labels = {
            "场景编号": "location_id", "人物站位": "blocking",
            "场景锚点": "set_anchors",
            "场景描述": "description", "环境描述": "environment",
            "人物描述": "character_description", "镜头描述": "camera",
            "光线描述": "lighting", "氛围描述": "atmosphere",
            "故事节点": "story_beat", "对话": "dialogue",
            "说话人": "speaker", "情感": "emotion", "图像提示词": "image_prompt",
            "前置状态": "precondition", "触发原因": "trigger",
            "阻碍或冲突": "obstacle", "单一动作": "single_action",
            "结果状态": "result_state",
        }
        scene_data = {}
        for label, key in labels.items():
            match = re.search(r"-\s*" + label + r"[：:]\s*([^\n\r]+)", scene_content)
            if match:
                scene_data[key] = match.group(1).strip()
        episode = re.search(r"-\s*集号[：:]\s*([1-9]\d{0,3})\b", scene_content)
        if episode:
            scene_data["episode_number"] = int(episode[1])
        match = re.search(r"-\s*出现角色[：:]\s*\[([^\]]*)\]", scene_content)
        if match:
            scene_data["characters"] = [
                name.strip() for name in re.split(r"[,，、]", match.group(1))
                if name.strip() and name.strip() != "无"
            ]
        for key in ("dialogue", "speaker"):
            if scene_data.get(key) in {"无", "无对白", "None", "none"}:
                scene_data[key] = None
        if not scene_data.get("description"):
            scene_data["description"] = "，".join(
                scene_data[key] for key in (
                    "environment", "character_description", "single_action", "camera",
                    "lighting", "atmosphere"
                ) if scene_data.get(key)
            )
        from src.models.shot_specification import ShotSpecification
        specification = re.search(r"-\s*镜头规格[：:]\s*([^\n\r]+)", scene_content)
        if specification:
            # LLMs commonly emit a concise natural-language state even when the
            # contract asks for an object. Normalize that boundary format here
            # so one loose field does not discard an otherwise usable scene.
            try:
                shot_payload = json.loads(specification.group(1).strip())
            except json.JSONDecodeError as exc:
                raise ScriptParseError(f"镜头规格 JSON 无效: {exc}") from exc
            for asset in shot_payload.get("continuity_assets") or []:
                if not isinstance(asset, dict):
                    continue
                for state_key in ("start_state", "end_state"):
                    state = asset.get(state_key)
                    if isinstance(state, str):
                        asset[state_key] = {"description": state}
                    elif state is None:
                        asset[state_key] = {}
                    elif isinstance(state, dict):
                        asset[state_key] = {
                            str(key): str(value) for key, value in state.items()
                            if str(value).strip()
                        }
            shot_spec = ShotSpecification.model_validate(shot_payload)
            visible_characters = set(scene_data.get("characters") or [])
            state_names = {state.character_name for state in shot_spec.character_states}
            if state_names and not visible_characters:
                raise ScriptParseError("镜头规格包含角色状态时，必须填写出现角色")
            unexpected_states = state_names - visible_characters
            if unexpected_states:
                raise ScriptParseError(
                    "镜头规格角色状态不属于出现角色: " + ", ".join(sorted(unexpected_states))
                )
            scene_data["shot_spec"] = shot_spec.model_dump()
        else:
            scene_data["shot_spec"] = ShotSpecification(
                purpose=scene_data.get("story_beat", ""),
                emotion=scene_data.get("emotion", ""),
            ).model_dump()
        return scene_data

    @staticmethod
    def _audit_script_contract(parsed_script: Dict) -> Dict:
        """Return deterministic evidence for the fields required by production shots."""
        from src.services.shot_complexity_service import ShotComplexityService

        scenes = parsed_script.get("scenes") or []
        missing_fields = []
        overloaded = []
        split_plans = []
        complexity_service = ShotComplexityService()
        for scene in scenes:
            number = scene.get("scene_number")
            missing = [field for field in SHOT_CONTRACT_FIELDS if not str(scene.get(field) or "").strip()]
            if missing:
                missing_fields.append({"scene_number": number, "fields": missing})
            action = str(scene.get("single_action") or scene.get("description") or "")
            hits = []
            for term in SHOT_CONTRACT_ACTION_TERMS:
                normalized_term = term.lower()
                normalized_action = action.lower()
                if normalized_term == "再":
                    # Do not treat the aspect marker in "再次打开" as a second
                    # visible action. The phrase is a single business rule.
                    present = bool(re.search(r"再(?!次)", action))
                else:
                    present = normalized_term in normalized_action
                if present:
                    hits.append(term)
            hits = sorted(set(hits))
            if len(hits) >= 2:
                overloaded.append({"scene_number": number, "signals": hits[:6]})
            complexity = complexity_service.diagnose(
                " ".join(str(scene.get(key) or "") for key in (
                    "description", "precondition", "trigger", "obstacle", "single_action", "result_state",
                )),
                scene.get("characters") or [],
                scene.get("dialogue") or "",
            )
            if len(complexity.suggested_atomic_shots) > 1:
                split_plans.append({
                    "scene_number": number,
                    "status": complexity.status,
                    "reasons": list(complexity.reasons),
                    "suggested_atomic_shots": list(complexity.suggested_atomic_shots),
                })
        complete = len(scenes) - len(missing_fields)
        return {
            "version": 1,
            "required_fields": list(SHOT_CONTRACT_FIELDS),
            "scene_count": len(scenes),
            "complete_scene_count": complete,
            "coverage": round(complete / max(1, len(scenes)), 3),
            "missing_fields": missing_fields,
            "overloaded_scenes": overloaded,
            "split_plans": split_plans,
            "status": "passed" if not missing_fields and not overloaded else "needs_review",
        }

    @staticmethod
    def _require_production_script_contract(parsed_script: Dict, num_scenes: int) -> None:
        """Fail closed before asset generation when a full episode is not filmable."""
        if num_scenes < MIN_PRODUCTION_SCENES:
            return
        contract = parsed_script.get("script_contract") or {}
        if contract.get("status") == "passed":
            return
        missing = contract.get("missing_fields") or []
        overloaded = contract.get("overloaded_scenes") or []
        split_plans = contract.get("split_plans") or []
        raise ScriptParseError(
            "生产剧本契约未通过："
            f"缺字段 {len(missing)} 项，复合动作 {len(overloaded)} 项，需拆分 {len(split_plans)} 项。"
            "请修复剧本后再进入图像/视频生成。"
        )
    
    def _save_script_to_db(self, project: Project, parsed_script: Dict):
        """
        保存剧本到数据库
        
        Args:
            project: 项目对象
            parsed_script: 解析后的剧本
        """
        try:
            # 保存角色并自动生成外貌特征
            characters_data = parsed_script.get("characters", [])
            for char_data in characters_data:
                character = self.db.query(Character).filter(
                    Character.project_id == project.id, Character.name == char_data.get("name")
                ).first()
                if character is None:
                    character = Character(project_id=project.id, name=char_data.get("name"))
                    self.db.add(character)
                if not character.appearance:
                    character.appearance = self._generate_character_appearance(
                        char_data.get("name"), char_data.get("description")
                    )
                character.description = char_data.get("description")
            # A newly approved script replaces the old scene list in this transaction.
            self.db.query(Scene).filter(Scene.project_id == project.id).delete(synchronize_session="fetch")
            
            # 保存分镜
            scenes_data = parsed_script.get("scenes", [])
            for scene_data in scenes_data:
                scene = Scene(
                    project_id=project.id,
                    scene_number=scene_data.get("scene_number"),
                    visual_description=scene_data.get("description", ""),
                    dialogue=scene_data.get("dialogue"),
                    character_name=scene_data.get("speaker"),
                    image_prompt=scene_data.get("image_prompt")
                )
                self.db.add(scene)
            
            self.db.commit()
            logger.info("剧本保存到数据库成功")
            
        except Exception as e:
            self.db.rollback()
            logger.error(f"保存剧本到数据库失败: {e}")
            raise
    
    def _generate_character_appearance(self, character_name: str, character_description: str) -> str:
        """
        使用 LLM 为角色生成独特的外貌特征
        
        Args:
            character_name: 角色名称
            character_description: 角色描述
            
        Returns:
            外貌特征描述
        """
        try:
            prompt = f"""Translate the character's known visual identity into English.
Return only a concise phrase of at most 25 words: age, gender, hair, identifying clothing.
Preserve supplied features. Do not invent elaborate accessories or generic beauty tags.
Name: {character_name}
Description: {character_description}
English identity anchor:"""
            
            appearance = self.llm_service.generate(
                prompt=prompt,
                max_tokens=150,
                temperature=0.2
            )
            
            # 清理结果
            appearance = appearance.strip()
            if appearance.startswith('"') and appearance.endswith('"'):
                appearance = appearance[1:-1]
            from src.services.shot_prompt_service import ShotPromptService
            appearance = ShotPromptService.validate_prompt(appearance)
            if len(appearance.split()) > 25:
                raise ValueError("Identity anchor exceeds 25 words")
            
            logger.info(f"角色 '{character_name}' 外貌特征生成成功: {appearance}")
            return appearance
            
        except Exception as e:
            raise ValueError(f"角色 {character_name} 的外貌锚点生成失败: {e}") from e

    def split_scene(self, project_id: int, scene_number: int) -> Dict:
        """Apply the deterministic atomic-shot split to one persisted scene.

        All media at and after the split point is invalidated because scene
        numbering and timing have changed. Earlier accepted scenes keep their
        assets and IDs.
        """
        project = self.project_manager.get_project(project_id)
        if not project:
            raise ValueError(f"项目不存在: {project_id}")
        if not project.script:
            raise ScriptParseError("项目没有可拆分的结构化剧本")
        try:
            script = json.loads(project.script)
        except (TypeError, ValueError) as exc:
            raise ScriptParseError("项目剧本不是有效的结构化 JSON") from exc

        from src.services.atomic_scene_splitter import apply_atomic_split_to_script

        updated_script, report = apply_atomic_split_to_script(script, scene_number)
        if "storyboard_audit" in updated_script:
            updated_script["storyboard_audit"] = audit_storyboard(
                updated_script["scenes"], roster=updated_script.get("characters"), source=updated_script.get("source_outline")
            )
        affected = self.db.query(Scene).filter(
            Scene.project_id == project_id,
            Scene.scene_number >= scene_number,
        ).delete(synchronize_session="fetch")
        for scene_data in updated_script.get("scenes", []):
            number = scene_data.get("scene_number")
            if not isinstance(number, int) or number < scene_number:
                continue
            self.db.add(Scene(
                project_id=project_id,
                scene_number=number,
                visual_description=scene_data.get("description") or scene_data.get("visual_description") or "",
                dialogue=scene_data.get("dialogue"),
                character_name=scene_data.get("speaker"),
                image_prompt=scene_data.get("image_prompt"),
            ))
        project.script = json.dumps(updated_script, ensure_ascii=False)
        project.final_video_path = None
        project.status = ProjectStatus.SCRIPT_GENERATED
        self.db.commit()
        report["deleted_scene_rows"] = affected
        report["project_id"] = project_id
        return {"script": updated_script, "report": report}
    
    def regenerate_scene(
        self,
        project_id: int,
        scene_number: int,
        new_description: Optional[str] = None,
        temperature: float = 0.8,
        max_tokens: int = 512
    ) -> Dict:
        """
        重新生成指定分镜
        
        Args:
            project_id: 项目ID
            scene_number: 分镜序号
            new_description: 新的场景描述（可选）
            temperature: LLM 温度参数（默认 0.8，更高的随机性）
            max_tokens: 最大生成 token 数（默认 512）
            
        Returns:
            更新后的分镜信息
            
        Raises:
            ValueError: 如果项目或分镜不存在
            RuntimeError: 如果生成失败
        """
        # 获取项目
        project = self.project_manager.get_project(project_id)
        if not project:
            raise ValueError(f"项目不存在: {project_id}")
        
        # 获取分镜
        scene = self.db.query(Scene).filter(
            Scene.project_id == project_id,
            Scene.scene_number == scene_number
        ).first()
        
        if not scene:
            raise ValueError(f"分镜不存在: scene_number={scene_number}")
        
        spec = getattr(scene, "shot_spec", None)
        if isinstance(spec, dict) and (spec.get("motion_tracks") or spec.get("union_control")):
            raise ValueError("重新生成分镜会改变首帧，请先移除运动轨迹或参考视频控制")
        logger.info(f"开始重新生成分镜 {scene_number}")
        
        try:
            # 构建 Prompt
            prompt = self._build_regenerate_prompt(
                project=project,
                scene=scene,
                new_description=new_description
            )
            
            # 调用 LLM 生成新分镜
            logger.info("调用 LLM 重新生成分镜...")
            new_scene_text = self.llm_service.generate(
                prompt=prompt,
                max_tokens=max_tokens,
                temperature=temperature
            )
            
            logger.info(f"LLM 生成完成，输出长度: {len(new_scene_text)} 字符")
            
            # 解析新分镜
            new_scene_data = self._parse_regenerated_scene_fields(new_scene_text)
            
            # 更新数据库
            scene.visual_description = new_description or new_scene_data.get("description") or scene.visual_description
            scene.image_prompt = scene.image_path = scene.video_path = None
            scene.audio_path = scene.subtitle_path = None
            project.final_video_path = None
            project.status = ProjectStatus.SCRIPT_GENERATED
            if "dialogue" in new_scene_data:
                scene.dialogue = new_scene_data.get("dialogue")
            if "speaker" in new_scene_data:
                scene.character_name = new_scene_data.get("speaker")
            if isinstance(project.script, str) and project.script and '"storyboard_audit"' in project.script:
                payload = json.loads(project.script)
                items = payload.get("scenes", [])
                for item in items:
                    if item.get("scene_number") == scene_number:
                        if item.get("description") != scene.visual_description:
                            for key in ("camera", "location_id", "environment", "lighting", "blocking", "set_anchors",
                                        "shot_spec", "single_action", "precondition", "trigger", "obstacle",
                                        "result_state", "motion_track_opening_sha256", "image_prompt"):
                                item.pop(key, None)
                        for key in ("characters", "environment", "camera", "lighting", "blocking"):
                            if key in new_scene_data:
                                item[key] = new_scene_data[key]
                        item.update(description=scene.visual_description, dialogue=scene.dialogue,
                                    speaker=scene.character_name)
                        payload["storyboard_audit"] = audit_storyboard(items, roster=payload.get("characters"),
                                                                       source=payload.get("source_outline"))
                        project.script = json.dumps(payload, ensure_ascii=False)
                        break
            
            self.db.commit()
            
            logger.info(f"分镜 {scene_number} 重新生成完成")
            
            return {
                "scene_number": scene_number,
                "description": scene.visual_description,
                "dialogue": scene.dialogue,
                "speaker": scene.character_name
            }
            
        except Exception as e:
            self.db.rollback()
            logger.error(f"重新生成分镜失败: {e}")
            raise RuntimeError(f"重新生成分镜失败: {e}") from e
        finally:
            from src.services.llm_service import cleanup_llm_service
            cleanup_llm_service()

    def _parse_regenerated_scene_fields(self, scene_content: str) -> Dict:
        labels = {
            "环境描述": "environment", "人物站位": "blocking",
            "镜头描述": "camera", "光线描述": "lighting",
            "场景描述": "description",
            "对话": "dialogue",
            "说话人": "speaker",
            "情感": "emotion",
            "图像提示词": "image_prompt",
        }
        scene_data = {}
        for label, key in labels.items():
            match = re.search(r"-\s*" + label + r"[：:]([^\n\r]*)", scene_content)
            if match:
                scene_data[key] = match.group(1).strip()
        visible = re.search(r"-\s*出现角色[：:]\s*\[([^\]]*)\]", scene_content)
        if visible:
            scene_data["characters"] = [name.strip() for name in re.split("[,，、]", visible[1]) if name.strip()]
        for key in ("dialogue", "speaker"):
            if scene_data.get(key, "").strip() in {"无", "无对白", "None", "none"}:
                scene_data[key] = None
        return scene_data
    
    def _build_regenerate_prompt(
        self,
        project: Project,
        scene: Scene,
        new_description: Optional[str]
    ) -> str:
        """
        构建重新生成分镜的 Prompt
        
        Args:
            project: 项目对象
            scene: 分镜对象
            new_description: 新的场景描述
            
        Returns:
            Prompt 文本
        """
        # 获取项目角色
        characters = self.db.query(Character).filter(
            Character.project_id == project.id
        ).all()
        
        character_names = [c.name for c in characters]
        
        # 构建 Prompt
        prompt = f"""请为以下短剧分镜重新生成对话和细节：

项目主题：{project.theme or '未指定'}
角色：{', '.join(character_names)}

分镜 {scene.scene_number}：
场景描述：{new_description or scene.visual_description}

请按照以下格式输出：

- 对话：xxx
- 说话人：角色名，画外音保留姓名，无对白填无
- 出现角色：[画内角色姓名，逗号分隔]，空镜填 []
- 人物站位：角色左右、朝向和视线，空镜填无
- 环境描述：固定地点和道具
- 镜头描述：景别和机位角度
- 光线描述：主光方向
- 情感：情感描述

要求：
1. 对话要自然流畅，符合角色性格
2. 场景描述要具体生动
3. 严格按照上述格式输出
"""
        
        return prompt
    
    def generate_visual_prompt(
        self,
        scene: Scene,
        style: str = "电影级画质",
        additional_tags: Optional[List[str]] = None
    ) -> Tuple[str, str]:
        """
        为分镜生成视觉提示词（用于图像生成）
        
        Args:
            scene: 分镜对象
            style: 风格标签（默认"电影级画质"）
            additional_tags: 额外的标签列表（可选）
            
        Returns:
            (正面提示词, 负面提示词) 元组
        """
        # 构建正面提示词
        positive_parts = [
            scene.visual_description,
            style,
            "高质量",
            "细节丰富",
            "专业摄影"
        ]
        
        if additional_tags:
            positive_parts.extend(additional_tags)
        
        positive_prompt = ", ".join(positive_parts)
        
        # 构建负面提示词
        negative_prompt = (
            "低质量, 模糊, 变形, 多余的手指, 多余的肢体, "
            "文字, 水印, 签名, 丑陋, 扭曲"
        )
        
        logger.debug(f"生成视觉提示词: {positive_prompt[:100]}...")
        
        return positive_prompt, negative_prompt



# ==================== 单例模式 ====================

_script_generator_instance: Optional['ScriptGenerator'] = None


def get_script_generator() -> 'ScriptGenerator':
    """获取 ScriptGenerator 单例实例"""
    global _script_generator_instance
    if _script_generator_instance is None:
        from src.database.session import get_db_session
        from src.services.llm_service import get_llm_service
        db_session = next(get_db_session())
        llm_service = get_llm_service()
        _script_generator_instance = ScriptGenerator(db_session, llm_service)
        logger.info("ScriptGenerator 实例已创建")
    return _script_generator_instance


def cleanup_script_generator():
    """清理 ScriptGenerator 单例实例"""
    global _script_generator_instance
    if _script_generator_instance is not None:
        _script_generator_instance = None
        logger.info("ScriptGenerator 实例已清理")
