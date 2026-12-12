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
import asyncio


MIN_PRODUCTION_SCENES = 16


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
        num_scenes: int = 10,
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
            num_scenes: 分镜数量（默认 10）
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
            review_path = storage_manager.get_project_path(project_id) / "reviews" / "story.json"
            reviewer = GenerationReviewService(TextReviewer(self.llm_service))
            for attempt in range(2):
                review = reviewer.review_story(parsed_script, review_path.with_name(f"story_attempt_{attempt}.json"))
                from src.services.generation_review import write_report
                write_report(review_path, review)
                if review["status"] != "needs_review" or attempt == 1:
                    break
                correction = (
                    prompt + "\n请根据审核只修复存在问题的情节和镜头，保留主题、角色及总分镜数。"
                    "输出完整的修订剧本，保持原格式。\n原剧本：\n" + script_text
                    + "\n审核意见：\n" + json.dumps(review["review"], ensure_ascii=False)
                )
                script_text = self.llm_service.generate(prompt=correction, max_tokens=max_tokens, temperature=0.3)
                parsed_script = self.parse_script(script_text)
                if len(parsed_script["scenes"]) != num_scenes:
                    raise ScriptParseError("修订剧本分镜数量不符，需重新规划")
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
            self._complete_shot_execution_contracts(scenes)
            
            # 验证解析结果
            if not characters:
                logger.warning("未解析到角色信息")
            
            if not scenes:
                raise ScriptParseError("未解析到分镜信息")
            
            logger.info(f"解析成功: {len(characters)} 个角色, {len(scenes)} 个分镜")
            
            return {
                "script": script_content,
                "characters": characters,
                "scenes": scenes
            }
            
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
            )

        before = {
            int(scene.get("scene_number") or 0): execution_contract(scene)
            for scene in scenes
        }
        self._complete_shot_execution_contracts(scenes)
        changed = [
            int(scene.get("scene_number") or 0)
            for scene in scenes
            if before.get(int(scene.get("scene_number") or 0)) != execution_contract(scene)
        ]
        changed = sorted(number for number in set(changed) if number > 0)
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
            review = reviewer.review_story(
                current_script,
                review_path.with_name(f"{review_path.stem}_repair_attempt_{attempt + 1}.json"),
            )
            write_report(review_path, review)
            if review.get("status") == "passed":
                return current_script, review
            review_payload = review.get("review") or review.get("error") or review
            current_text = repaired_text

        fallback_script = self._build_safe_fallback_script(project, current_script, expected_scenes)
        review = reviewer.review_story(
            fallback_script,
            review_path.with_name(f"{review_path.stem}_repair_fallback.json"),
        )
        write_report(review_path, review)
        if review.get("status") == "passed":
            return fallback_script, review
        return current_script, review

    def _build_safe_fallback_script(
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
- 实际姓名：年龄、性别、发型、一件标识服装；性格和故事定位。

【分镜】
分镜1：
- 故事节点：本镜头推进什么情节，20字以内
- 环境描述：一个地点，必要道具，30字以内
- 人物描述：可见人物和一个动作或静态表情，30字以内
- 镜头描述：一个景别、一个角度、视觉焦点，20字以内
- 光线描述：一个主要光源，15字以内
- 氛围描述：延续指定风格，15字以内
- 出现角色：[实际姓名]（空镜填 []）
- 对话：一句简短对白，无对白填 无
- 说话人：实际姓名，无对白填 无
- 情感：一个情绪
- 镜头规格：单行 JSON，必须包含 shot_role、required_engine_capabilities、purpose、emotion、camera_movement、camera_intensity、action_intensity、performance_intensity、duration_seconds、continuity_constraints、character_states、continuity_assets。shot_role 只能是 establishing/dialogue_reaction/emotion_reaction/action/prop_interaction。required_engine_capabilities 从 identity_reference/performance_control/multi_character/motion_control/temporal_keyframes 中选择。有可见角色必须含 identity_reference；对白或情绪特写含 performance_control；动作或道具交互含 motion_control；同镜头多角色含 multi_character。continuity_assets 使用稳定 asset_id，并记录 start_state、end_state、inherits_previous、transition_note。

Continue through 分镜{expected_scenes}. Do not include markdown fences or commentary.
"""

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
                characters.append({
                    "name": name.strip(),
                    "description": description.strip()
                })
            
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
            "场景描述": "description", "环境描述": "environment",
            "人物描述": "character_description", "镜头描述": "camera",
            "光线描述": "lighting", "氛围描述": "atmosphere",
            "故事节点": "story_beat", "对话": "dialogue",
            "说话人": "speaker", "情感": "emotion", "图像提示词": "image_prompt",
        }
        scene_data = {}
        for label, key in labels.items():
            match = re.search(r"-\s*" + label + r"[：:]\s*([^\n\r]+)", scene_content)
            if match:
                scene_data[key] = match.group(1).strip()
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
                    "environment", "character_description", "camera", "lighting", "atmosphere"
                ) if scene_data.get(key)
            )
        from src.models.shot_specification import ShotSpecification
        specification = re.search(r"-\s*镜头规格[：:]\s*([^\n\r]+)", scene_content)
        if specification:
            shot_spec = ShotSpecification.model_validate_json(
                specification.group(1).strip()
            )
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
            if new_scene_data.get("dialogue"):
                scene.dialogue = new_scene_data.get("dialogue")
            if new_scene_data.get("speaker"):
                scene.character_name = new_scene_data.get("speaker")
            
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
                scene_data[key] = match.group(1)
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
- 说话人：角色名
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
