"""
角色管理服务
处理角色面部一致性相关功能
"""

import hashlib
import json
from datetime import datetime, timezone
from typing import Optional, List
from pathlib import Path
from loguru import logger

from src.utils.atomic_json import json_update_lock, write_json_atomic


class CharacterManager:
    """
    角色管理器
    
    负责：
    1. 管理角色参考图像
    2. 生成角色 Embedding/LoRA
    3. 提供角色特征给图像生成流程
    """
    
    def __init__(self, base_dir: Optional[str] = None):
        from src.utils.storage import storage_manager
        self.base_dir = Path(base_dir) if base_dir else storage_manager.base_path / "characters"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"CharacterManager 初始化: {self.base_dir}")
    
    def save_character_reference(
        self,
        character_id: int,
        project_id: int,
        image_path: str,
        description: str = ""
    ) -> str:
        """
        保存角色参考图像
        
        Args:
            character_id: 角色ID
            project_id: 项目ID
            image_path: 参考图像路径
            description: 角色描述
        
        Returns:
            保存后的图像路径
        """
        # 创建角色目录
        char_dir = self.base_dir / str(project_id) / str(character_id)
        char_dir.mkdir(parents=True, exist_ok=True)
        
        # 复制参考图像；先写临时文件，避免中断留下半张参考图
        from shutil import copy2
        from uuid import uuid4
        with json_update_lock(char_dir / "asset_pack.json"):
            # Count-based names can overwrite a surviving file after a deletion.
            numbers = (item.stem.removeprefix("reference_") for item in char_dir.glob("reference_*.png"))
            ref_number = max((int(n) for n in numbers if n.isdecimal()), default=0) + 1
            dest_path = char_dir / f"reference_{ref_number}.png"
            temporary_path = char_dir / f".{dest_path.name}.{uuid4().hex}.part"
            try:
                copy2(image_path, temporary_path)
                temporary_path.replace(dest_path)
            finally:
                temporary_path.unlink(missing_ok=True)

        logger.info(f"角色参考图像已保存: {dest_path}")
        return str(dest_path)
    
    def get_character_references(self, character_id: int, project_id: int) -> List[str]:
        """
        获取角色的所有参考图像
        
        Args:
            character_id: 角色ID
            project_id: 项目ID
        
        Returns:
            参考图像路径列表
        """
        char_dir = self.base_dir / str(project_id) / str(character_id)
        if not char_dir.exists():
            return []
        
        references = sorted(char_dir.glob("reference_*.png"))
        return [str(ref) for ref in references if not ref.is_symlink() and ref.is_file()]

    def freeze_character_asset_pack(
        self,
        character_id: int,
        project_id: int,
        identity_spec: dict,
        distinctiveness: dict,
        notes: str = "",
        voice_profile: Optional[dict] = None,
        personality: str = "",
    ) -> dict:
        """
        Freeze the approved character bible and reference images for production.

        The manifest intentionally stores hashes. Production readiness can then
        detect stale packs after a reference image or identity bible changes.
        """
        path = self.base_dir / str(project_id) / str(character_id) / "asset_pack.json"
        with json_update_lock(path):
            references = self.get_character_references(character_id, project_id)
            if not identity_spec:
                raise ValueError("character identity bible is required before freezing")
            if not references:
                raise ValueError("at least one character reference image is required before freezing")
            if distinctiveness.get("status") != "passed":
                raise ValueError("character distinctiveness must pass before freezing")
            previous = self.get_character_asset_pack(character_id, project_id)
            voice = {}
            if (isinstance(previous, dict) and previous.get("status") == "frozen"
                    and previous.get("project_id") == project_id and previous.get("character_id") == character_id):
                voice = self._normalize_voice_profile(previous.get("voice_profile"))
            if voice_profile is not None:
                voice.update(voice_profile)
            manifest = {
                "version": 1,
                "status": "frozen",
                "project_id": project_id,
                "character_id": character_id,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "identity_spec_hash": self._json_hash(identity_spec),
                "identity_anchor": identity_spec.get("identity_anchor", ""),
                "reference_paths": references,
                "reference_hashes": {path: self._file_hash(Path(path)) for path in references},
                "distinctiveness": distinctiveness,
                "voice_profile": self._normalize_voice_profile(voice),
                "personality": str(personality or "").strip(),
                "notes": notes,
            }
            write_json_atomic(path, manifest)
        return manifest

    @staticmethod
    def _normalize_voice_profile(profile: Optional[dict]) -> dict:
        """Keep only stable, provider-neutral voice identity fields in the pack."""
        if not isinstance(profile, dict):
            return {}
        return {
            key: str(profile[key]).strip()
            for key in ("voice_id", "style", "language")
            if str(profile.get(key) or "").strip()
        }

    def get_character_asset_pack(self, character_id: int, project_id: int) -> Optional[dict]:
        path = self.base_dir / str(project_id) / str(character_id) / "asset_pack.json"
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) and value else {"status": "invalid", "path": str(path)}
        except (OSError, ValueError):
            return {"status": "invalid", "path": str(path)}

    def validate_character_asset_pack(
        self,
        character_id: int,
        project_id: int,
        identity_spec: dict,
        personality: Optional[str] = None,
    ) -> dict:
        manifest = self.get_character_asset_pack(character_id, project_id)
        references = self.get_character_references(character_id, project_id)
        if not manifest:
            return {"status": "missing", "missing": ["asset_pack"]}
        if manifest.get("status") != "frozen":
            return {"status": "invalid", "missing": ["frozen_status"], "manifest": manifest}
        missing = []
        stale = []
        if (manifest.get("project_id", project_id) != project_id
                or manifest.get("character_id", character_id) != character_id):
            stale.append("owner")
        distinctiveness = manifest.get("distinctiveness") if isinstance(manifest.get("distinctiveness"), dict) else {}
        if distinctiveness.get("status") != "passed":
            stale.append("distinctiveness")
        if manifest.get("identity_spec_hash") != self._json_hash(identity_spec):
            stale.append("identity_spec")
        if "personality" in manifest and manifest.get("personality", "") != str(personality or "").strip():
            stale.append("personality")
        manifest_paths = manifest.get("reference_paths") if isinstance(manifest.get("reference_paths"), list) else []
        paths = {path for path in manifest_paths if isinstance(path, str) and path}
        owned = set(references)
        if not owned or len(paths) != len(manifest_paths) or paths != owned:
            stale.append("reference_set")
        hashes = manifest.get("reference_hashes") if isinstance(manifest.get("reference_hashes"), dict) else {}
        if set(hashes) != paths:
            stale.append("reference_hashes")
        # Only hash discovered files belonging to this actor, never arbitrary manifest paths.
        missing.extend(sorted(paths - owned))
        for path in sorted(paths & owned):
            try:
                if hashes.get(path) != self._file_hash(Path(path)):
                    stale.append(path)
            except OSError:
                missing.append(path)
        status = "valid" if not missing and not stale else "stale"
        return {
            "status": status,
            "missing": missing,
            "stale": sorted(set(stale)),
            "manifest": manifest,
        }
    
    def get_character_embedding_path(self, character_id: int, project_id: int) -> Optional[str]:
        """
        获取角色 Embedding 文件路径
        
        Args:
            character_id: 角色ID
            project_id: 项目ID
        
        Returns:
            Embedding 文件路径，如果不存在则返回 None
        """
        embedding_path = self.base_dir / str(project_id) / str(character_id) / "embedding.pt"
        if embedding_path.exists():
            return str(embedding_path)
        return None

    def _json_hash(self, payload: dict) -> str:
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()

    def _file_hash(self, path: Path) -> str:
        from src.services.generation_review import file_hash

        return file_hash(path)


# 全局角色管理器实例
_character_manager = None


def get_character_manager() -> CharacterManager:
    """获取全局角色管理器实例"""
    global _character_manager
    if _character_manager is None:
        _character_manager = CharacterManager()
    return _character_manager
