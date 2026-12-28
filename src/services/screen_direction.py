"""Keep the evidence in view when a performer is studying a display."""
import re
from dataclasses import dataclass

SCREEN_VIEW = (
    "over the shoulder shot from behind, monitor in front of the subject filling the center "
    "of the frame, subject at the edge of frame facing the display, gaze fixed on screen"
)
SCREEN_NEGATIVE = "looking at viewer, looking at camera, frontal portrait, selfie, monitors behind subject"


def screen_direction(visual: str, count: int) -> str:
    """Only infer blocking for explicit screen shots. Preserve reaction shots and group layouts."""
    if count != 1 or not re.search(r"双屏|电脑屏幕|显示器|数据看板|电脑界面|过肩[^，。]{0,8}屏幕", visual):
        return ""
    if re.search(r"正脸|面部|脸部|对镜|看向镜头|转身|转头|背对屏幕|看向窗|侧拍|侧面|侧脸|反打|背景|身后", visual):
        return ""
    if not re.search(r"过肩|盯|凝视|注视|核对|对照|查看|看向|看着|比对", visual):
        return ""
    return SCREEN_VIEW.replace("monitor in", "two computer monitors in") if "双屏" in visual else SCREEN_VIEW


@dataclass(frozen=True)
class PropBeat:
    opening: str
    motion: str
    ending: str
    negative: str


def prop_beat(text: str, count: int) -> PropBeat | None:
    """Separate the initial pose from the action and final pose for single-actor shots."""
    if count != 1 or re.search(r"不曾|没有|并未|不要|拒绝|未能|画外|回忆|假如", text):
        return None
    if re.search(r"已摊开|已经摊开|已展开|已合上|已签字", text):
        return None
    if re.search(r"屏幕|电子签|在手机上|线上签|电脑上|点击|平板电脑", text):
        return None
    if re.search(r"摊在|摊开|平铺|展开", text) and re.search(r"对比图|报告|报表|表格|文件(?!夹)|纸张", text):
        return PropBeat(
            "one paper sheet held above the desk by its edge, free space on the table below, hands in frame",
            "The hand lowers the raised sheet to the desk. The leading edge touches down first, then the palm smooths it flat.",
            "paper lies flat on the desk, hand resting at the edge",
            "writing, signing, pen, pencil, extra people, vanishing paper, floating fingers",
        )
    if re.search(r"合上|合拢|关上", text) and re.search(r"文件夹|活页夹|档案夹", text):
        return PropBeat(
            "one open folder containing white papers, fingertips touching the raised cover, desk in frame",
            "The hand folds the raised cover along the spine and presses it flat until it fully covers the white papers.",
            "one closed folder on the desk covering its papers",
            "loose pages escaping, extra folders, opening a book, writing, new hands",
        )
    if re.search(r"(?:签字笔|钢笔|圆珠笔|一支笔|把笔)(?:轻轻|慢慢|向前)?推(?:向|到|给|回)", text):
        return PropBeat(
            "a single pen lying flat and horizontal on the near side of the table, extended index finger touching the middle of the barrel, open palm, free space ahead",
            "The fingers slide the pen across the tabletop toward the opposite seat. The hand releases it and pulls back. The pen stays flat.",
            "the pen rests on the tabletop nearer the opposite seat, hand withdrawn",
            "writing grip, holding a pen, vertical pen, writing, signature, drawing, bent pen, disappearing pen, duplicate pens, extra fingers",
        )
    if re.search(r"(?:单|书|文件|协议|合同|纸|表|栏)(?:上|中|处)?(?:签字|签名|签下)", text):
        return PropBeat(
            "one straight pen held in a writing grip just above the blank signature line, whole pen visible",
            "The pen tip touches the paper and traces a short signature. The hand lifts the tip slightly. "
            "The same rigid pen stays full length in the same grip throughout.",
            "pen tip lifted just above the signed line, same pen and hand remain visible",
            "shrinking pen, bending pen, vanishing pen, changing grip, extra fingers, duplicate pens",
        )
    return None


def detail_beat(visual: str, count: int, action: str = "") -> PropBeat | None:
    """A hand-only insert can have no visible cast. Never turn an empty room into a hand shot."""
    if count not in (0, 1) or not re.search(r"(?:手部|手指|桌面|道具|文件夹|笔尖|签字栏)(?:大)?特写|只拍(?:手|桌面)", visual):
        return None
    if re.search(r"空镜|无人|无手|不出现手|不露手|看向镜头|面部特写|双人|电子签|屏幕|手机", visual):
        return None
    beat = prop_beat(action or visual, 1)
    if not beat:
        return None
    return PropBeat(
        "tight desk insert, face outside frame, " + beat.opening,
        "Locked close-up of the tabletop. " + beat.motion,
        beat.ending,
        "portrait, face, subtitles, floating text, " + beat.negative,
    )


def gaze_lift(action: str, visual: str, count: int) -> PropBeat | None:
    """A directed reaction begins with the eyes down, then holds the off-camera eyeline."""
    if count != 1 or not re.search(r"抬眼看向|抬起眼看向|抬眸望向", action):
        return None
    if re.search(r"镜头|屏幕|背影|正对观众|没|未|不敢|并不|拒绝|闭眼|突然|猛地", visual + action):
        return None
    directions = set(re.findall(r"朝([左右])", visual))
    if len(directions) != 1:
        return None
    side = "left" if "左" in directions else "right"
    return PropBeat(
        f"eyes lowered, face angled to frame {side}, both eyes visible",
        f"Eyes rise first, then the chin lifts slightly and smoothly. The gaze settles off camera to frame {side}.",
        f"steady raised gaze held off camera to frame {side}",
        "looking down throughout, looking into camera, sudden head turn, smeared eyes, distorted glasses",
    )


def prop_direction(visual: str, count: int) -> tuple[str, str]:
    """Describe contact and framing without asking the image model to write UI text."""
    if count != 1 or re.search(r"画外|特写脸|面部特写|脸部特写|背影|看向镜头", visual):
        return "", ""
    beat = prop_beat(visual, count)
    if beat:
        return beat.opening, beat.negative
    if "手机" in visual and re.search(r"滑动|轻点|点开|操作|翻找|查看", visual):
        return (
            "single smartphone fully in frame near the center, hands and phone visible together, "
            "eyes down toward phone, fingertip near the display",
            "cropped phone, phone outside frame, extra phones, looking at camera",
        )
    if re.search(r"对比图|报告|报表|文件|纸张", visual) and re.search(r"推向|推回", visual):
        if not re.search(r"写|签字|钢笔|铅笔|签名|触控笔", visual):
            return (
                "paper documents flat on the table in the foreground, open hand on paper, "
                "framing includes the desk and hands, one person alone",
                "pen, pencil, writing, signing, second person, cropped paperwork",
            )
    return "", ""


def screen_preview_motion(visual: str, count: int) -> tuple[str, str] | None:
    """Animate an existing screen-facing still without asking I2V to rebuild the camera angle."""
    if not screen_direction(visual, count) or not re.search(r"盯|注视|凝视|指向", visual):
        return None
    if re.search(r"移动|推镜|拉镜|摇镜|运镜|抬手|起身|键入|点击(?!事件|率|量|次数)|敲击|说话|开口", visual):
        return None
    if "指向" in visual:
        return (
            "Steady over-the-shoulder shot. The seated person briefly points at one line on the "
            "monitor then rests the hand again. Keep the display, screen contents, head and desk in place.",
            "camera movement, scene cut, turning around, zoom, flicker, shifting colors, warped display, extra fingers",
        )
    return (
        "Locked camera, same composition as the opening frame. The person stays seated and studies "
        "the numbers on the display, eyes scan slightly, one subtle blink. Head angle and face stay "
        "consistent. The desk, charts and monitors remain stationary. " + visual,
        "camera movement, angle change, turning toward camera, scene cut, screen crossing the face, "
        "warped display, distorted eyes, changing face, extra fingers, subtitles, flicker",
    )


def adjust_screen_reference(prompt, adapter):
    """For inferred rear views only, reduce the frontal bias of the portrait reference."""
    if ("gaze fixed on screen" not in prompt or "over the shoulder shot from behind" not in prompt
            or adapter["class_type"] != "IPAdapterFaceID"):
        return
    inputs = adapter["inputs"]
    for key, ceiling in (("weight", 0.34), ("end_at", 0.72)):
        value = inputs.get(key)
        if isinstance(value, (float, int)) and (key != "end_at" or inputs.get("start_at", 0) < ceiling):
            inputs[key] = min(value, ceiling)



def dialogue_preview_motion(visual: str, count: int) -> tuple[str, str] | None:
    """Keep the single-speaker Wan conditioning focused on the visible beat."""
    if count != 1 or not visual.strip():
        return None
    action = gaze_lift(visual, visual, count) or prop_beat(visual, count)
    movement = action.motion if action else "One small controlled gesture. " + visual[:180]
    if "握着副本向前倾身" in visual:
        movement = "He leans slightly forward, holding the same sheet of paper, eyes fixed on the person across the desk."
    performance = "The speaker talks with subtle lip movement. Steady facial proportions, stable background."
    if "过肩" in visual or "只拍手" in visual:
        performance = "Keep the camera behind the subject. Preserve the visible object. No turn to face the camera."
    return (
        "Continuous locked camera shot, same person and setting as the first frame. " + movement +
        " " + performance,
        "horizontal streaks, tearing, glitch, scene change, pan, zoom, deformed face, flicker, duplicate person, "
        "distorted mouth, subtitles, text, melting hands, motion blur" + (", " + action.negative if action else ""),
    )
