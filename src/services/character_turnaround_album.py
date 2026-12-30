"""Character turnaround albums for multi-angle short-drama identity control."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from uuid import uuid4
from PIL import Image

from src.database.models import Character
from src.services.character_identity_service import load_identity_spec
from src.services.turnaround_quality import turnaround_expected_features
from src.utils.storage import storage_manager


REQUIRED_TURNAROUND_VIEWS = ("front", "side", "back")
PRODUCTION_TURNAROUND_VIEWS = (
    "front",
    "three_quarter_left",
    "three_quarter_right",
    "side",
    "back",
    "full_body",
    "expression_neutral",
    "expression_intense",
)


class CharacterTurnaroundAlbumService:
    """Freeze production character references before final video generation."""

    def freeze_album(
        self,
        character: Character,
        view_paths: dict[str, str],
        notes: str = "",
    ) -> dict:
        identity_spec = load_identity_spec(character.visual_description)
        if not identity_spec:
            raise ValueError("character identity bible is required before freezing turnaround album")
        required_views = PRODUCTION_TURNAROUND_VIEWS
        missing_views = [view for view in required_views if not view_paths.get(view)]
        if missing_views:
            raise ValueError("missing turnaround views: " + ", ".join(missing_views))
        normalized = {}
        evidence = {}
        identity_hash = self._json_hash(identity_spec)
        root = self._album_path(character.project_id, character.id).parent.resolve()
        for view in required_views:
            path = self._owned_image(root, view_paths[view])
            normalized[view] = str(path)
            evidence[view] = self._review_evidence(character, view, path, identity_hash)
        if len({item["pixel_sha256"] for item in evidence.values()}) != len(required_views):
            raise ValueError("turnaround views must be distinct reviewed image pixels")
        if len({item["reference_sha256"] for item in evidence.values()}) != 1:
            raise ValueError("turnaround views must share one current frozen identity reference")
        manifest = {
            "version": 3,
            "status": "frozen",
            "character_id": character.id,
            "project_id": character.project_id,
            "character_name": character.name,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "required_views": list(REQUIRED_TURNAROUND_VIEWS),
            "production_required_views": list(PRODUCTION_TURNAROUND_VIEWS),
            "coverage": {
                "identity_angles": ["front", "three_quarter_left", "three_quarter_right", "side", "back"],
                "body_scale": ["full_body"],
                "expression_refs": ["expression_neutral", "expression_intense"],
            },
            "identity_spec_hash": self._json_hash(identity_spec),
            "identity_anchor": identity_spec.get("identity_anchor", character.appearance or ""),
            "views": {
                view: {
                    "path": path,
                    "sha256": self._file_hash(Path(path)),
                    "control_prompt": self._view_control_prompt(view, identity_spec),
                    "expected_features": turnaround_expected_features(view, identity_spec),
                    "review_evidence": evidence[view],
                }
                for view, path in normalized.items()
            },
            "notes": notes,
        }
        path = self._album_path(character.project_id, character.id)
        previous = self.get_album(character.project_id, character.id) or {}
        manifest["appearance_hash"] = self._json_hash(character.appearance or "")
        manifest["revision"] = self._json_hash([
            identity_hash, manifest["appearance_hash"],
            [(v, item["sha256"], item["review_evidence"]["reference_sha256"])
             for v, item in manifest["views"].items()],
        ])
        history = previous.get("history") if isinstance(previous.get("history"), list) else []
        if previous.get("revision") and previous["revision"] != manifest["revision"]:
            history = [*history, {k: previous.get(k) for k in ("revision", "created_at", "identity_spec_hash")}]
        manifest["history"] = history[-20:]
        path.parent.mkdir(parents=True, exist_ok=True)
        staged = path.with_name(f".{path.name}.{uuid4().hex}.part")
        try:
            staged.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)
        return manifest

    def _owned_image(self, root: Path, value) -> Path:
        path = Path(value).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("turnaround image must belong to the current character")
        return path

    @staticmethod
    @lru_cache(maxsize=256)
    def _pixel_hash(path: Path, content_hash: str) -> str:
        """Decode once per file digest across readiness and review requests."""
        with Image.open(path) as image:
            rgb = image.convert("RGB")
            return hashlib.sha256(f"{rgb.width}x{rgb.height}:".encode() + rgb.tobytes()).hexdigest()

    def _current_master(self, character, identity_hash, reference_path, reference_hash):
        root = self._album_path(character.project_id, character.id).parent.resolve()
        try:
            manifest = json.loads((root / "asset_pack.json").read_text(encoding="utf-8"))
            path = self._owned_image(root, reference_path)
            hashes = manifest.get("reference_hashes") or {}
            if (manifest.get("status") != "frozen" or manifest.get("identity_spec_hash") != identity_hash
                    or manifest.get("project_id", character.project_id) != character.project_id
                    or manifest.get("character_id", character.id) != character.id
                    or (manifest.get("distinctiveness") or {}).get("status") != "passed"
                    or not any(Path(item).resolve() == path for item in manifest.get("reference_paths", []))
                    or self._file_hash(path) != reference_hash or not any(
                        Path(key).resolve() == path and value == reference_hash for key, value in hashes.items())):
                raise ValueError
        except (OSError, ValueError, TypeError, AttributeError):
            raise ValueError("turnaround review does not bind the current frozen identity reference") from None

    def _review_evidence(self, character, view, path: Path, identity_hash):
        root = self._album_path(character.project_id, character.id).parent.resolve()
        report_path = (path.parent / f"turnaround_{view}_quality.json").resolve()
        if not report_path.is_relative_to(root) or path.name != f"turnaround_{view}_selected.png":
            raise ValueError(f"{view}: no owned selected-view review evidence")
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
            gate = report.get("turnaround_gate") or {}
            if (report.get("status") != "passed" or report.get("require_vlm") is not True
                    or report.get("turnaround_view") != view or gate.get("status") != "passed"
                    or Path(report.get("final_path") or "").resolve() != path):
                raise ValueError
            best = report.get("best_index")
            if type(best) is not int or best < 1:
                raise ValueError
            matches = [item for item in report.get("candidates", []) if isinstance(item, dict)
                       and type(item.get("index")) is int and item["index"] == best]
            if len(matches) != 1:
                raise ValueError
            candidate = matches[0]; request = candidate.get("request") or {}
            candidate_path = self._owned_image(root, candidate.get("path"))
            selected_hash = self._file_hash(path)
            if (candidate.get("status") != "passed" or (candidate.get("turnaround_gate") or {}).get("status") != "passed"
                    or (candidate.get("metrics") or {}).get("sha256") != selected_hash
                    or self._file_hash(candidate_path) != selected_hash
                    or request.get("turnaround_view") != view or request.get("identity_spec_hash") != identity_hash
                    or not isinstance(request.get("reference_sha256"), str)):
                raise ValueError
            self._current_master(character, identity_hash, request.get("reference_image"), request["reference_sha256"])
            return {"report_path": str(report_path), "report_sha256": self._file_hash(report_path),
                    "reference_sha256": request["reference_sha256"], "pixel_sha256": self._pixel_hash(path, selected_hash)}
        except (OSError, ValueError, TypeError, AttributeError):
            raise ValueError(f"{view}: current identity/view/hash review evidence missing or not passed") from None

    def validate_album(self, character: Character) -> dict:
        identity_spec = load_identity_spec(character.visual_description)
        required = list(PRODUCTION_TURNAROUND_VIEWS)
        if not identity_spec:
            return {"status": "missing", "missing": ["identity_spec", *required], "verified_views": []}
        manifest = self.get_album(character.project_id, character.id)
        if not manifest:
            return {"status": "missing", "missing": required, "verified_views": []}
        if manifest.get("status") != "frozen":
            return {"status": "invalid", "missing": required, "verified_views": [], "manifest": manifest}
        missing, stale, verified, issues = [], [], [], {}
        identity_hash = self._json_hash(identity_spec)
        if (manifest.get("project_id") != character.project_id or manifest.get("character_id") != character.id
                or manifest.get("character_name") != character.name):
            stale.append("owner")
        if manifest.get("identity_spec_hash") != identity_hash:
            stale.append("identity_spec")
        if manifest.get("appearance_hash") and manifest["appearance_hash"] != self._json_hash(character.appearance or ""):
            stale.append("appearance")
        views = manifest.get("views") if isinstance(manifest.get("views"), dict) else {}
        root = self._album_path(character.project_id, character.id).parent.resolve()
        pixels, masters = set(), set()
        # Never trust a historical manifest to reduce the required coverage.
        for view in required:
            item = views.get(view)
            if not isinstance(item, dict) or not item.get("path"):
                missing.append(view);continue
            try:
                if (item.get("control_prompt") != self._view_control_prompt(view, identity_spec)
                        or item.get("expected_features") != turnaround_expected_features(view, identity_spec)):
                    stale.append(view)
                    issues[view] = "current view controls differ from the frozen identity"
                    continue
                path = self._owned_image(root, item["path"])
                if item.get("sha256") != self._file_hash(path):
                    stale.append(view);continue
                saved = item.get("review_evidence")
                if not isinstance(saved, dict):
                    missing.append(view);issues[view] = "review evidence not verified";continue
                evidence = self._review_evidence(character, view, path, identity_hash)
                if evidence != saved:
                    stale.append(view);issues[view] = "review evidence changed";continue
                if evidence["pixel_sha256"] in pixels:
                    stale.append(view);issues[view] = "duplicate view pixels";continue
                pixels.add(evidence["pixel_sha256"]);masters.add(evidence["reference_sha256"])
                verified.append(view)
            except (OSError, ValueError, TypeError):
                stale.append(view);issues[view] = "current view review evidence missing or not passed"
        if len(masters) > 1:
            stale.append("identity_reference")
        if {"owner", "identity_reference", "identity_spec", "appearance"}.intersection(stale):
            verified.clear()
        return {"status": "valid" if not missing and not stale else "stale", "missing": missing,
                "revision": manifest.get("revision"), "history": manifest.get("history", []),
                "regenerate_views": [v for v in required if v not in verified],
                "stale": sorted(set(stale)), "verified_views": verified, "review_issues": issues, "manifest": manifest}

    def get_album(self, project_id: int, character_id: int) -> dict | None:
        path = self._album_path(project_id, character_id)
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {"status": "invalid"}
        except (OSError, ValueError):
            return {"status": "invalid", "path": str(path)}

    def _album_path(self, project_id: int, character_id: int) -> Path:
        return storage_manager.base_path / "characters" / str(project_id) / str(character_id) / "turnaround_album.json"

    def _view_control_prompt(self, view: str, identity_spec: dict) -> str:
        anchor = identity_spec.get("identity_anchor", "")
        view_text = {
            "front": "front view, face readable, shoulders square to camera",
            "three_quarter_left": "45 degree left three-quarter view, both eyes readable, nose bridge contour visible",
            "three_quarter_right": "45 degree right three-quarter view, both eyes readable, nose bridge contour visible",
            "side": "strict side profile view, nose silhouette, hair outline, outfit side seam visible",
            "back": "back view, hairstyle back shape, outfit back silhouette, no face visible",
            "full_body": "full-body front model-sheet view, head-to-toe visible, same body scale",
            "expression_neutral": "front close-up neutral expression reference, relaxed face",
            "expression_intense": "front close-up intense short-drama expression reference, identity preserved",
        }[view]
        return f"{view_text}; preserve exact identity and wardrobe anchor: {anchor}"

    def _json_hash(self, payload: dict) -> str:
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()

    def _file_hash(self, path: Path) -> str:
        from src.services.generation_review import file_hash

        return file_hash(path)
