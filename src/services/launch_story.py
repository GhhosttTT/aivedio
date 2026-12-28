"""Coverage for the launch/retention story. Optional inserts never carry a required plot turn."""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Beat:
    place: str
    purpose: str
    actor: str
    camera: str
    opening: str
    action: str
    ending: str
    line: str = ""
    emotion: str = "专注"
    extra: int = 0


def launch_cast(outline: str) -> tuple[str, str, str] | None:
    """Use this template only for a matching launch brief with identifiable lead roles."""
    if not all(term in outline for term in ("留存", "灰度", "走访", "周五", "老板")):
        return None
    names = []
    for role in ("主角|产品经理", "研发负责人|工程师", "设计师"):
        match = re.search(rf"(?:{role})([\u4e00-\u9fff]{{2,4}}?)(?=是|和|与|在|带|走访|发现|[，。、：\s]|$)", outline)
        if not match:
            return None
        names.append(match.group(1))
    return tuple(names) if len(set(names)) == 3 else None


def launch_story(supplied: list[dict], count: int, roles: tuple[str, str, str]) -> dict:
    p, e, designer = roles
    boss, user = "老板", "店主"
    cast = {
        p: "29岁女产品经理，黑色短发、深灰西装、白衬衫，负责增长产品。",
        e: "31岁男研发负责人，短黑发、蓝衬衫，负责埋点和发布。",
        designer: "28岁女设计师，黑色低马尾、米色开衫，负责交互设计。",
        boss: "45岁男负责人，银边眼镜、藏青西服，负责发布决策。",
        user: "36岁女店主，齐肩卷发、墨绿围裙，使用产品管理进货清单。",
    }
    for item in supplied:
        if item.get("name") in cast and item.get("description"):
            cast[item["name"]] = item["description"]

    monday = "周一上午，产品办公室"
    desk = f"周一上午，{p}工位"
    visit = "周二下午，用户走访，杂货店收银台"
    night = "周二深夜，办公室白板旁"
    lab = "周三上午，测试工位"
    review = "周五上午，发布评审会"
    launch = "周五下午，发布工位"
    after = "周日早晨，周六回访统计已结束，办公室"
    beats = [
        Beat(monday, "发布危机", boss, "中景，平视", "周五排期格空白", "老板把红色上线磁贴按在周五一栏", "磁贴固定在周五", "周五必须上线，别丢了这批用户。", "笃定"),
        Beat(monday, "团队默认按期上线", e, "近景，侧拍", "排期表在右侧", f"{e}朝排期表点头", "视线停在周五", "", "轻松", 8),
        Beat(desk, "发现数据冲突", p, "过肩中景，平视双屏", "左屏为上周试用看板，右屏为同批回访记录", f"{p}盯住右屏空白的次日回访栏", "视线定在空栏，双屏均在面前", "第二天，一个都没回来？", "警觉"),
        Beat(desk, "证据对照", "", "屏幕插入特写，正面", "上周试用组筛选已锁定", "双屏显示高点击与次日零回访", "两列日期相差一天，样本相同", extra=1),
        Beat(desk, "揭穿口径", e, "过肩近景，电脑屏幕居中", "旧留存公式展开", f"{e}指向公式里的首日点击事件", "指尖停在错误事件下方", "我把当天点击算成次日回访了。", "心虚"),
        Beat(monday, "拒绝盲发", p, "近景，朝左", "低头看着手里的全量发布单", f"{p}抬眼看向老板", "目光停在桌对面，签名栏仍空白", "先暂停全量。这张单我不能签。", "坚定"),
        Beat(monday, "质问延期", boss, "反打近景，朝右", "老板手持发布单副本", "老板握着副本向前倾身", "老板目光紧盯桌对面，副本仍在手里", "还有四天。你拿什么证明值得等？", "质疑"),
        Beat(monday, "承担风险", p, "近景，朝右", "老板等她回答", f"{p}直视画外的老板", "目光不再躲闪", "给我一天，我们去见用户。", "坚定", 4),
        Beat(visit, "走访现场", p, "中景，平视", "收银台上放着进货单", f"{p}指向进货单的昨日日期", "指尖停在昨天那一行", "昨天存的清单，今天从哪儿继续？", "探询"),
        Beat(visit, "走访分工", e, "近景，侧拍", "收银台旁放着记录本", f"{e}在本子上标下昨日日期", "日期与纸单一致", "", "专注", 2),
        Beat(visit, "用户质问清单去向", user, "侧面近景，手机在前景", "手机停在首页", "店主在首页来回滑动", "首页只有新建入口", "昨天明明存了，怎么又得抄？", "无奈"),
        Beat(visit, "代价", "", "俯拍特写", "两张进货单并排", "两张纸露出相同的商品和不同日期", "重复抄写的痕迹清晰可见", extra=9),
        Beat(visit, "发现入口藏错位置", designer, "过肩近景，手机居中", "手机仍在首页", f"{designer}点开头像菜单", "菜单底部露出历史清单", "原来藏在这里，谁会想到点头像？", "惊讶"),
        Beat(visit, "揭穿丢单误会", e, "侧面近景", "历史清单中有昨日记录", f"{e}核对昨日清单的保存时间", "指尖停在昨日日期", "数据还在，入口得挪。", "恍然", 3),
        Beat(night, "连夜重写方案", p, "俯拍近景，白板图居中", "白板首页草图只有新建按钮", f"{p}在首页草图顶端画出继续上次卡片", "卡片位于新建按钮上方", "只动这一个入口。", "果断"),
        Beat(night, "拒绝大改版", designer, "特写，侧拍", "卡片草图旁是改版清单", f"{designer}划掉其余改版项目", "只剩首页卡片一项", "", "专注", 10),
        Beat(night, "修正统计", e, "过肩近景，电脑屏幕居中", "旧公式以当天点击为条件", f"{e}把留存条件改为同一试用用户次日回访", "新条件限定次日与同一用户", "跨了天，还是这个人，才算回来。", "谨慎"),
        Beat(lab, "新旧统计结果冲突", "", "屏幕插入特写，正面", "同一个测试账号只在首日点击", "旧报表显示回访，新报表显示零回访", "新报表排除了首日点击", extra=5),
        Beat(lab, "最小修复", e, "过肩中景，测试机居中", "测试版本等待安装", f"{e}把新版本装到测试机", "首页顶部出现昨日清单卡片", "", "期待"),
        Beat(lab, "找回清单", designer, "手部近景，侧拍", "昨日清单卡片位于首页顶部", f"{designer}轻点昨日清单卡片", "昨日清单展开，商品仍在", "", "欣喜", 6),
        Beat(review, "评审压力", boss, "近景，朝左", "全量发布单未签，桌上有一支签字笔", "老板把签字笔推向桌对面", f"签字笔停在{p}手边，全量单仍未签", "今天能全量吗？", "焦急", 11),
        Beat(review, "拒绝全量，用证据争取灰度", p, "中景，桌面前景", "回访表平放在桌上，手中举着一张首页对比图", f"{p}把对比图摊在回访表旁", "两张纸并排，旧入口与新卡片可对照", "全量我不签。只试一组，另一组照旧。", "坚定"),
        Beat(review, "质问风险", boss, "反打近景，朝左", "老板低头看着摊开的对比图", f"老板抬眼看向{p}", f"目光离开对比图，停在画面左侧的{p}身上", "要是明天还是没人回来呢？", "犹豫", 7),
        Beat(review, "拒绝无条件扩量", p, "近景，朝右", "全量发布文件夹敞开，手指搭在封面边缘", f"{p}合上全量发布文件夹", "文件夹合拢，全量单留在里面，未签字", "那就回滚，不扩量。", "坚定", 12),
        Beat(review, "赢得信任", boss, "侧面近景，签字栏入画", "灰度单单独放在老板面前，老板手持另一支笔" if count >= 27 else "灰度单单独放在老板面前，笔尖悬在签字栏上方", "老板在小范围灰度单上签字", "灰度单签字栏留下笔迹，全量单仍未签", "只批灰度，周日看回访。", "谨慎"),
        Beat(launch, "启动对照", e, "过肩近景，电脑屏幕居中", "试用用户已随机分为两组", f"{e}启动小范围灰度", "实验组用新入口，对照组保留旧版", "", "紧张"),
        Beat("周六上午，杂货店收银台", "用户回访", user, "侧面近景，手机在前景", "店主的首页有昨日卡片", "店主轻点昨日清单", "昨天的进货明细出现在手机上", "这回不用抄了。", "释然", 13),
        Beat(after, "等待结束", "", "报告插入特写，正面", "统计窗口覆盖周六全天", "回访报表标出两组各自的次日回访比例", "实验组回访比例高于对照组", extra=14),
        Beat(after, "数据回归真实，拒绝仓促扩量", e, "过肩近景，平视双屏", "两组周六全天回访已结算", f"{e}指向实验组较高的回访柱", "对照组与实验组共用相同刻度", "新组回访高，样本还小，不能扩。", "释然"),
        Beat(after, "留下发布前验证机制", p, "侧面中景，清单占前景", "发布清单缺少验证项", f"{p}把指标口径和用户实测两项贴上发布检查板", "两项验证排在发布签字之前", "以后上线前，先拿出这两份证据。", "坚定"),
    ]
    # Preserve independent decisions. In short cuts the pen push and binder close are optional.
    meeting_state = {
        "全量发布": {"签字": "未签", "文件夹": "敞开"},
        "灰度发布": {"签字": "未签"},
        "首页对比图": {"位置": "手中"},
    }
    changes = {
        "评审压力": ("签字笔", {"位置": f"{p}手边"}),
        "拒绝全量，用证据争取灰度": ("首页对比图", {"位置": "桌面回访表旁"}),
        "拒绝无条件扩量": ("全量发布", {"文件夹": "合拢"}),
        "赢得信任": ("灰度发布", {"签字": "已签"}),
    }

    # Keep setup and payoff at every supported length. Extra coverage is ordered by value.
    scenes = []
    for beat in beats:
        if beat.extra > count - 16:
            continue
        assets = []
        if beat.place == review:
            if beat.purpose == "评审压力":
                meeting_state["签字笔"] = {"位置": "老板手边"}
            if beat.purpose == "赢得信任":
                meeting_state["灰度签字笔"] = {"位置": "老板手中", "形态": "笔杆完整"}
            target, patch = changes.get(beat.purpose, (None, {}))
            for name, state in meeting_state.items():
                before = state.copy()
                if name == target:
                    state.update(patch)
                assets.append({
                    "asset_id": f"prop:{name}", "kind": "prop", "start_state": before,
                    "end_state": state.copy(), "transition_note": beat.action if before != state else "",
                })
        light = "夜间台灯" if beat.place == night else "自然窗光"
        duration = 3.6 if beat.line else 3.0
        previous = scenes[-1] if scenes else None
        trigger = previous["result_state"] if previous else "试用报告显示增长"
        obstacle = {
            monday: "延期可能失去客户，周五上线承诺与验证时间冲突", desk: "看板与真实回访记录冲突",
            visit: "首页找不到昨日清单", night: "周五前只能做最小改动",
            lab: "必须验证新入口和留存口径", review: "全量上线缺乏真实回访证据",
            launch: "次日回访需要完整统计窗口", after: "试用样本仍小，不能贸然扩量",
        }.get(beat.place, "昨日清单可能仍难以找到")
        scenes.append({
            "scene_number": len(scenes) + 1, "story_beat": beat.purpose,
            "precondition": beat.opening, "trigger": trigger, "obstacle": obstacle,
            "single_action": beat.action, "result_state": beat.ending,
            "environment": beat.place, "character_description": cast.get(beat.actor, "无人入镜"),
            "description": f"{beat.place}，{beat.opening}，{beat.action}，{beat.camera}",
            "camera": beat.camera, "lighting": light, "atmosphere": "克制的职场现实主义",
            "characters": [beat.actor] if beat.actor else [],
            "dialogue": beat.line or None, "speaker": beat.actor if beat.line else None,
            "emotion": beat.emotion if beat.actor else "",
            "shot_spec": {
                "camera_movement": "locked camera", "duration_seconds": duration,
                "continuity_constraints": [beat.camera], "continuity_assets": assets,
            },
        })
    return {
        "script": f"周一老板要求周五全量上线。{p}发现首日点击被误算为次日留存，拒签发布单。"
                  f"她与{e}、{designer}走访店主，发现历史清单入口太隐蔽。团队连夜修正口径和入口，"
                  "在评审会上争取到灰度。周日复盘真实回访，把指标核对和用户实测列入发布前检查。",
        "characters": [{"name": name, "description": desc} for name, desc in cast.items()
                       if any(name in scene["characters"] for scene in scenes)],
        "scenes": scenes,
    }

def trial_prompt(shot: dict) -> str:
    """Editable opening poses for the workplace outline, before the action completes."""
    roles = {
        "女产品经理": "29 year old Chinese businesswoman, straight black pixie haircut, charcoal gray suit, white shirt",
        "男负责人": "45 year old Chinese businessman wearing silver rimmed glasses, navy suit, white shirt",
        "女设计师": "28 year old Chinese woman with low black ponytail, beige cardigan",
        "男研发负责人": "31 year old Chinese man, short black hair, blue shirt",
        "女店主": "36 year old Chinese woman with shoulder length curls, dark green apron",
    }
    cast = next((v for k, v in roles.items() if k in str(shot.get("character_description"))), "")
    pose = {
        "发布危机": "side view, holding a red magnet near a weekly planning board in a conference room",
        "发现数据冲突": "over shoulder, facing two monitors displaying contrasting bar charts in the office",
        "揭穿口径": "side profile, studying a formula on a computer monitor, hand near the screen",
        "拒绝盲发": "looking down at an unsigned document held at a conference table, face angled left",
        "质问延期": "holding a sheet of paper, skeptical expression, looking right across the conference table",
        "用户质问清单去向": "side closeup behind a grocery counter, frowning at a smartphone in her hand",
        "发现入口藏错位置": "over shoulder, phone in foreground, screen facing her, at a grocery counter",
        "连夜重写方案": "office at night, holding a marker over a wireframe sketch on whiteboard",
        "修正统计": "over shoulder at night, fingers resting on keyboard, code on monitor",
        "最小修复": "at workbench with phone connected to laptop, focused expression",
        "拒绝全量，用证据争取灰度": "at conference table, holding a chart just above a report lying flat",
        "赢得信任": "close side view, pen hovering above blank signature line on document on conference table",
        "启动对照": "over shoulder in office, hand on mouse, chart on monitor",
        "数据回归真实，拒绝仓促扩量": "side view, studying a pair of bar charts on computer monitor",
        "留下发布前验证机制": "in office, holding a note beside a whiteboard with checklist",
    }.get(shot.get("story_beat"))
    if not pose and "进货单" in str(shot.get("single_action")):
        pose = "at grocery counter looking down at yesterday's invoice, phone beside it"
    # A portrait-first prompt often drops the device, or puts it behind the actor.
    inserts = {
        "发现数据冲突": "two wide computer monitors side by side with analytics charts in front of a seated woman, back view, short cropped black hair, dark gray suit",
        "揭穿口径": "a desktop monitor filled with code, a man's index finger near the display, blue shirt sleeve in foreground",
        "发现入口藏错位置": "close-up of a smartphone screen in a woman's hand above a grocery checkout, thumb near the profile icon, beige cardigan sleeve, blurry store shelves",
        "赢得信任": "tight insert of a single mature male hand in a dark navy suit sleeve holding a fountain pen just above a signature line, document on conference table",
        "最小修复": "smartphone connected by a cable to an open laptop on a test bench, blue shirt cuff at bottom of frame",
        "修正统计": "computer monitor with code, blue shirt sleeve, hands on a keyboard in the foreground, desk lamp at night",
        "启动对照": "computer monitor with a release dashboard, a blue shirt sleeve and a hand on the mouse at an office desk",
    }
    insert = inserts.get(shot.get("story_beat"))
    if cast and insert:
        return f"Over the shoulder shot from behind, ({insert}:1.25), face out of frame, realistic film still, soft light"
    if not cast or not pose:
        return ""
    return f"Cinematic photograph, modern Chinese workplace drama, solo, {cast}, {pose}, realistic skin, soft light, 50mm"
