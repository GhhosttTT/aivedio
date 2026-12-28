"""Character identity planning and face-feature scoring.

This service is intentionally model-agnostic: it produces stable role anchors for
ComfyUI/Seedance-like workflows and a measurable rubric before any generator is
trusted with video.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any


FACIAL_FIELDS = [
    "face_shape",
    "eyes",
    "eyebrows",
    "nose",
    "mouth",
    "jawline",
    "hair",
    "skin_tone",
    "distinctive_mark",
]


@dataclass(frozen=True)
class ChoiceBank:
    face_shape: tuple[str, ...] = (
        "long oval face with a narrow chin",
        "round face with soft cheeks",
        "square face with a broad forehead",
        "heart-shaped face with a pointed chin",
        "diamond face with high cheekbones",
        "rectangular face with a strong vertical proportion",
        "short oval face with a soft chin",
        "inverted triangle face with a narrow jaw",
        "wide oval face with full cheeks",
        "slim V-shaped face with a delicate jaw",
        "broad cheekbone face with a compact chin",
        "mature oblong face with defined cheek hollows",
    )
    eyes: tuple[str, ...] = (
        "deep-set monolid dark brown eyes",
        "large double-eyelid amber eyes",
        "narrow almond black eyes",
        "slightly downturned hazel eyes",
        "sharp phoenix-shaped dark eyes",
        "round expressive grey-brown eyes",
        "hooded dark eyes with a calm gaze",
        "wide-set brown eyes with soft lower lids",
        "upturned almond eyes with clear whites",
        "small intense black eyes",
        "long-lashed warm brown eyes",
        "sleepy-lidded grey-brown eyes",
    )
    eyebrows: tuple[str, ...] = (
        "straight thick brows",
        "arched thin brows",
        "soft natural brows",
        "short angled brows",
        "low flat brows",
        "defined sword-shaped brows",
        "long tapered brows",
        "rounded gentle brows",
        "dense horizontal brows",
        "high arched dramatic brows",
        "sparse natural brows",
        "slightly asymmetric brows",
    )
    nose: tuple[str, ...] = (
        "straight high nose bridge with a small tip",
        "low rounded nose bridge with a soft tip",
        "long narrow nose with defined nostrils",
        "short button nose",
        "slightly aquiline nose",
        "wide nose bridge with a blunt tip",
        "delicate narrow nose bridge with a lifted tip",
        "medium straight nose with rounded nostrils",
        "strong nose bridge with a square tip",
        "flat soft nose bridge with small nostrils",
        "long elegant nose with a subtle bump",
        "compact nose with a defined alar base",
    )
    mouth: tuple[str, ...] = (
        "thin lips with a firm line",
        "full lips with a soft cupid bow",
        "small mouth with pale natural lips",
        "wide mouth with defined corners",
        "medium lips with a slight asymmetry",
        "heart-shaped lips with a clear upper bow",
        "soft bow-shaped lips with a fuller lower lip",
        "straight narrow mouth with muted color",
        "rounded lips with gentle corners",
        "wide natural lips with a relaxed line",
        "compact lips with a sharp cupid bow",
        "mature lips with subtle vertical texture",
    )
    jawline: tuple[str, ...] = (
        "soft rounded jawline",
        "sharp angular jawline",
        "wide square jaw",
        "slender tapered jaw",
        "short compact jaw",
        "long defined jaw",
        "gentle oval jawline",
        "prominent cheek-to-jaw transition",
        "narrow delicate jaw",
        "firm mature jawline",
        "broad lower face with a stable jaw",
        "soft V-shaped jawline",
    )
    hair: tuple[str, ...] = (
        "short black side-parted hair",
        "long dark brown straight hair with center part",
        "shoulder-length wavy chestnut hair",
        "messy black textured crop",
        "neat low ponytail with black hair",
        "short silver-grey bob",
        "long black hair with airy curtain bangs",
        "medium dark hair in a clean business bob",
        "short chestnut layered hair",
        "slicked-back black hair with a side fade",
        "loose dark waves tied half-up",
        "natural black pixie cut",
    )
    skin_tone: tuple[str, ...] = (
        "fair warm skin tone",
        "light olive skin tone",
        "medium tan skin tone",
        "cool pale skin tone",
        "deep warm skin tone",
        "freckled light skin tone",
        "neutral beige skin tone",
        "warm honey skin tone",
        "porcelain skin tone with natural redness",
        "golden medium skin tone",
        "cool ivory skin tone",
        "light tan skin tone with visible texture",
    )
    distinctive_mark: tuple[str, ...] = (
        "small mole under the left eye",
        "faint scar on the right eyebrow",
        "beauty mark near the upper lip",
        "single small ear cuff on the left ear",
        "subtle dimple on the right cheek",
        "no visible marks, clean face",
        "tiny mole on the right cheekbone",
        "faint birthmark near the jaw",
        "small scar at the left temple",
        "single gold stud earring on the right ear",
        "soft under-eye crease",
        "slight gap in the front teeth when smiling",
    )
    wardrobe: tuple[str, ...] = (
        "matte black trench coat over a white shirt",
        "cream knit cardigan with a dark green skirt",
        "navy suit with an open collar",
        "grey hoodie under a worn denim jacket",
        "burgundy silk blouse with black trousers",
        "beige utility jacket with a black turtleneck",
        "charcoal wool coat over a slate shirt",
        "white blouse under a cropped black blazer",
        "forest green dress with a narrow belt",
        "dark brown leather jacket over a plain tee",
        "pale blue shirt with tailored grey trousers",
        "black turtleneck with a long camel coat",
    )


LANGUAGE_HINTS = {
    "zh": "中文提示词优先锁定五官、发型、服装，再描述镜头。",
    "en": "English prompt prioritizes facial geometry, hair, wardrobe, then shot action.",
    "ja": "日本語プロンプトは顔立ち、髪型、衣装、動作の順で固定します。",
    "ko": "한국어 프롬프트는 얼굴 구조, 머리, 의상, 장면 동작 순서로 고정합니다.",
    "es": "El prompt en español fija primero rasgos faciales, cabello y vestuario.",
    "pt": "O prompt em portugues fixa rosto, cabelo, roupa e depois a acao.",
    "ar": "يثبت الوصف العربي ملامح الوجه والشعر والملابس قبل الحركة.",
    "id": "Prompt Indonesia mengunci wajah, rambut, busana, lalu aksi adegan.",
    "th": "พรอมป์ภาษาไทยล็อกใบหน้า ผม เสื้อผ้า แล้วจึงอธิบายการเคลื่อนไหว.",
    "vi": "Prompt tieng Viet co dinh khuon mat, toc, trang phuc roi den hanh dong.",
}


class CharacterIdentityService:
    def __init__(self, bank: ChoiceBank | None = None):
        self.bank = bank or ChoiceBank()

    @staticmethod
    def _seed_int(*parts: Any) -> int:
        raw = "|".join(str(part) for part in parts)
        return int(hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16], 16)

    def _pick(self, field: str, base: int, offset: int, used: set[str]) -> str:
        values = getattr(self.bank, field)
        for step in range(len(values)):
            value = values[(base + offset + step) % len(values)]
            token = f"{field}:{value}"
            if token not in used:
                used.add(token)
                return value
        value = values[(base + offset) % len(values)]
        used.add(f"{field}:{value}")
        return value

    def build_identity_spec(
        self,
        name: str,
        role: str = "",
        personality: str = "",
        project_id: int | None = None,
        existing_specs: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        existing_specs = existing_specs or []
        used = {
            f"{field}:{spec.get(field)}"
            for spec in existing_specs
            for field in FACIAL_FIELDS
            if spec.get(field)
        }
        base = self._seed_int(project_id or 0, name, role, personality)
        spec = {
            "version": 1,
            "name": name.strip(),
            "role": role.strip() or "short-drama character",
            "personality": personality.strip() or "clear dramatic motivation",
            "age_range": 18 + base % 22,
            "gender_presentation": "unspecified unless provided by script",
        }
        for index, field in enumerate(FACIAL_FIELDS):
            spec[field] = self._pick(field, base, index * 3, used)
        spec["wardrobe"] = self._pick("wardrobe", base, 31, used)
        self._apply_role_constraints(spec, role)
        spec["identity_anchor"] = self.identity_anchor(spec)
        spec["negative_identity"] = (
            "do not merge this character with another role, no face swapping, no random hair color, "
            "no changed eye shape, no changed nose bridge, no changed distinctive mark"
        )
        return spec

    @staticmethod
    def _apply_role_constraints(spec: dict[str, Any], role: str) -> None:
        """Honor explicit casting anchors before adding deterministic variety.

        The choice bank is useful for generic characters, but it must never
        override facts already present in the script such as gender, age,
        hairstyle, or wardrobe. Those facts are continuity constraints, not
        creative suggestions.
        """
        source = str(role or "")
        age_match = re.search(r"(\d{2})\s*岁", source)
        if age_match:
            spec["age_range"] = int(age_match.group(1))

        if re.search(r"男|先生|男性", source):
            spec["gender_presentation"] = "male"
        elif re.search(r"女|女士|女性", source):
            spec["gender_presentation"] = "female"

        hair = []
        if re.search(r"短黑发|黑色短发|短发", source):
            hair.append("short black hair")
        elif re.search(r"长黑发|黑色长发|长发", source):
            hair.append("long black hair")
        elif re.search(r"齐肩", source):
            hair.append("shoulder-length black hair")
        if re.search(r"卷发|波浪", source):
            hair.append("wavy hair")
        if hair:
            spec["hair"] = ", ".join(hair)

        wardrobe_match = re.search(
            r"((?:深灰|灰色|蓝色|深蓝|黑色|白色|浅蓝|藏蓝|灰)"
            r"(?:西装|衬衫|外套|夹克|风衣|毛衣|裙子|长裤))",
            source,
        )
        if wardrobe_match:
            wardrobe_map = {
                "深灰西装": "dark gray business suit",
                "灰色西装": "gray business suit",
                "蓝色衬衫": "blue button-up shirt",
                "深蓝西装": "navy business suit",
                "黑色外套": "black jacket",
                "白色衬衫": "white button-up shirt",
                "浅蓝衬衫": "light blue button-up shirt",
                "藏蓝外套": "navy jacket",
            }
            spec["wardrobe"] = wardrobe_map.get(
                wardrobe_match.group(1), wardrobe_match.group(1)
            )

    @staticmethod
    def identity_anchor(spec: dict[str, Any]) -> str:
        return (
            f"{spec.get('name', 'Character')}: {spec.get('face_shape')}, {spec.get('eyes')}, "
            f"{spec.get('eyebrows')}, {spec.get('nose')}, {spec.get('mouth')}, "
            f"{spec.get('jawline')}, {spec.get('hair')}, {spec.get('skin_tone')}, "
            f"{spec.get('distinctive_mark')}, wearing {spec.get('wardrobe')}."
        )

    def prompt_pack(self, spec: dict[str, Any], languages: list[str] | None = None) -> dict[str, Any]:
        languages = languages or ["zh", "en", "ja", "ko", "es", "pt", "ar", "id", "th", "vi"]
        anchor = spec.get("identity_anchor") or self.identity_anchor(spec)
        prompts = {}
        for language in languages:
            code = language.lower().strip()
            prompts[code] = {
                "instruction": LANGUAGE_HINTS.get(code, LANGUAGE_HINTS["en"]),
                "reference_portrait": (
                    f"{anchor} Front-facing clean reference portrait, neutral expression, even light, "
                    "plain background, sharp facial landmarks, no dramatic pose."
                ),
                "scene_prefix": (
                    f"Preserve exact identity: {anchor} Expression and pose may change naturally; "
                    "facial geometry, hair, skin tone, mark and wardrobe stay consistent."
                ),
                "negative": spec.get("negative_identity", ""),
            }
        return {"version": 1, "languages": prompts}

    def distinctiveness_report(self, specs: list[dict[str, Any]]) -> dict[str, Any]:
        pairs = []
        for left_index, left in enumerate(specs):
            for right in specs[left_index + 1:]:
                shared = [
                    field for field in FACIAL_FIELDS + ["wardrobe"]
                    if left.get(field) and left.get(field) == right.get(field)
                ]
                total = len(FACIAL_FIELDS) + 1
                distance = round(1 - len(shared) / total, 2)
                pairs.append({
                    "left": left.get("name"),
                    "right": right.get("name"),
                    "distance": distance,
                    "shared_fields": shared,
                    "status": "passed" if distance >= 0.72 else "too_similar",
                })
        status = "passed" if all(pair["status"] == "passed" for pair in pairs) else "needs_revision"
        return {"status": status, "pairs": pairs}

    def identity_contrast_matrix(self, specs: list[dict[str, Any]], max_contrast_fields: int = 5) -> dict[str, Any]:
        specs = [spec for spec in specs if isinstance(spec, dict) and spec.get("name")]
        report = self.distinctiveness_report(specs)
        characters = []
        for spec in specs:
            characters.append({
                "name": spec.get("name"),
                "key_features": {
                    field: spec.get(field)
                    for field in FACIAL_FIELDS + ["wardrobe"]
                    if spec.get(field)
                },
                "identity_anchor": spec.get("identity_anchor") or self.identity_anchor(spec),
                "negative_identity": spec.get("negative_identity", ""),
            })
        pairs = []
        for pair in report.get("pairs", []):
            left = next((spec for spec in specs if spec.get("name") == pair.get("left")), {})
            right = next((spec for spec in specs if spec.get("name") == pair.get("right")), {})
            contrast_fields = []
            for field in FACIAL_FIELDS + ["wardrobe"]:
                if left.get(field) and right.get(field) and left.get(field) != right.get(field):
                    contrast_fields.append({
                        "field": field,
                        "left": left.get(field),
                        "right": right.get(field),
                    })
                if len(contrast_fields) >= max_contrast_fields:
                    break
            pairs.append({
                **pair,
                "contrast_fields": contrast_fields,
                "must_keep_apart": (
                    f"{pair.get('left')} and {pair.get('right')} must remain visually distinct; "
                    "penalize same-face casting, merged facial geometry, copied hair, or swapped wardrobe."
                ),
            })
        return {
            "version": 1,
            "status": report.get("status"),
            "characters": characters,
            "pairs": pairs,
        }

    def identity_contrast_prompt(self, specs: list[dict[str, Any]], max_pairs: int = 4) -> str:
        specs = [spec for spec in specs if isinstance(spec, dict) and spec.get("name")]
        if len(specs) < 2:
            return ""
        matrix = self.identity_contrast_matrix(specs)
        contrasts = []
        for pair in matrix.get("pairs", []):
            fields = pair.get("contrast_fields") or []
            if not fields:
                contrasts.append(
                    f"{pair.get('left')} and {pair.get('right')} are at risk of same-face casting; regenerate one identity bible."
                )
            else:
                detail = ", ".join(
                    f"{field['field']} differs ({field['left']} vs {field['right']})"
                    for field in fields[:3]
                )
                contrasts.append(
                    f"{pair.get('left')} must not look like {pair.get('right')}: {detail}"
                )
            if len(contrasts) >= max_pairs:
                break
        if not contrasts:
            for left_index, left in enumerate(specs):
                for right in specs[left_index + 1:]:
                    contrasts.append(
                        f"{left.get('name')} and {right.get('name')} are at risk of same-face casting; regenerate one identity bible."
                    )
                    if len(contrasts) >= max_pairs:
                        break
                if len(contrasts) >= max_pairs:
                    break
        return (
            "Identity contrast contract: distinct faces; "
            + " | ".join(contrasts)
            + ". No same-face cast."
        )

    def score_observed_spec(self, expected: dict[str, Any], observed: dict[str, Any]) -> dict[str, Any]:
        scores = {}
        total = 0
        for field in FACIAL_FIELDS + ["wardrobe"]:
            expected_value = str(expected.get(field, "")).strip().lower()
            observed_value = str(observed.get(field, "")).strip().lower()
            if not observed_value:
                score = 0
                evidence = "missing observed value"
            elif expected_value == observed_value:
                score = 5
                evidence = "exact structured match"
            elif expected_value and any(part in observed_value for part in expected_value.split()[:3]):
                score = 3
                evidence = "partial text overlap; needs visual review"
            else:
                score = 1
                evidence = f"expected '{expected.get(field)}', observed '{observed.get(field)}'"
            scores[field] = {"score": score, "evidence": evidence}
            total += score
        average = round(total / len(scores), 2)
        return {
            "status": "passed" if average >= 4 and min(item["score"] for item in scores.values()) >= 3 else "needs_review",
            "average": average,
            "scores": scores,
            "limitation": "Text scoring checks structured feature agreement; generated images still need VLM or human review.",
        }


def load_identity_spec(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if isinstance(data, dict) and data.get("version") == 1:
        return data
    return None
