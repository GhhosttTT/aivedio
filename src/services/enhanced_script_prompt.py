"""Parser-compatible shooting script prompt for local keyframe/video generation."""

from typing import Optional


def generate_enhanced_script_prompt(
    theme: Optional[str] = None,
    outline: Optional[str] = None,
    num_scenes: int = 16,
    num_characters: int = 2,
    style: str = "现代都市",
    num_chapters: int = 3,
) -> str:
    if not theme and not outline:
        raise ValueError("主题和大纲至少需要提供一个")
    if min(num_scenes, num_characters, num_chapters) < 1:
        raise ValueError("分镜、角色、章节数量必须大于零")

    return f"""你是短剧编剧和分镜导演。为本地图像/视频模型设计可拍摄、连续、可审核通过的短剧。
主题：{theme or '未指定'}
故事大纲：{outline or '未指定'}
风格：{style}
总分镜：{num_scenes}，角色：{num_characters}，叙事阶段：{num_chapters}。

Production story contract. These rules are mandatory:
1. Every prop must have a visible state chain. If a cup, note, phone, letter, weapon, door, or seat changes state, show the cause in the same scene or the immediately previous scene.
2. Every character action must have a visible motivation. Do not reveal identity, forgive, attack, leave, return, or give an object unless a prior beat makes the choice understandable.
3. Every location change needs a bridge. If a character moves from table to bar, corridor to room, or street to car, allocate a beat that visually explains the move.
4. One scene equals one filmable moment: one location, one main action, one visual focus. Do not combine stand up + reach + speak + reaction, or push cup + take note + read note in one scene.
5. For short projects with only a few scenes, simplify the story instead of compressing multiple actions into one shot.
6. Keep exactly {num_scenes} scenes. Before final output, silently check: causal logic >= 4, character motivation >= 4, continuity >= 4, filmability >= 4.

Short-drama pacing contract. These rules are mandatory:
1. Scenes 1-2 must contain a visible hook: secret, betrayal, threat, crisis, shocking evidence, identity clue, or irreversible choice.
2. Every 3-4 scenes must escalate conflict through confrontation, refusal, exposed evidence, emotional breakdown, or a higher-stakes decision.
3. The middle or final third must include one clear reversal: a hidden identity, misunderstood fact, new evidence, changed allegiance, or unexpected consequence.
4. The final two scenes must deliver either a strong payoff or an ending hook that makes the next episode necessary.
5. At least half of the scenes should be dialogue-driven or reaction-driven, because short drama relies on readable conflict and emotional response.

Short-drama production bible. These rules are mandatory:
1. Before the scenes, make each character's external goal, hidden secret, fear, relationship to every other important character, and episode-level change explicit inside the character description.
2. The protagonist must want something concrete in this episode. The opposing force must actively block it; do not use passive misunderstandings as the only conflict.
3. Give every scene a cause and a consequence. The consequence becomes the next scene's starting condition. Track important props, locations, injuries, messages, and character knowledge explicitly.
4. Keep one dramatic beat per scene. A beat may be an action, a reaction, a decision, a reveal, or a pause, but never several sequential actions joined by "然后/接着/随后".
5. Plan the episode as: hook -> immediate objective -> resistance -> escalation -> reveal or reversal -> choice -> payoff or cliffhanger. Do not place the reveal before the audience has seen the clue that makes it fair.
6. Dialogue must change the situation. Avoid greetings, exposition, and generic emotional statements unless they create a new decision or raise the stakes.

写作要求：
- 每镜在镜头规格中明确 duration_seconds，安排 3–5 秒。对白按每秒 4.5 个非空白字符估算，给反应留时间。
- 同框最多三人；多人争执用正反打、过肩和反应镜头拆开，保持角色视线与画面左右关系。
- 每个镜头明确焦距、机位与焦点；首帧只写动作发起前的可见状态，动作结果留在结果状态。
- 先安排冲突和转折，再把故事拆成能单独出图/出视频的镜头。
- 对照大纲逐项保留关键角色、地点、时间跨度、选择与结局。要求实地走访时要拍出现场，不以翻阅记录代替。
- 用可见证据串联起因和结果。跨日验证必须有时间转换，保持指标定义和样本一致，不能提前出现结果。
- 合并没有新信息的光标移动、连续点击和等待。每镜都带来新线索、阻力或选择。
- 写明视线落点、物件相对位置和切出画面。看屏幕用过肩镜头展示目标，精确数值另给插入镜头或台词。
- 把钩子、冲突升级、反转、结尾悬念写进“故事节点”和画面行动，不要只写在摘要里。
- 一个分镜只表现一个时间点、一个主要动作、一个视觉焦点。
- 递物拆成“物品特写”和“接收者反应”；进入房间再坐下拆成两个分镜。
- 环境只写地点与必要道具。服装、发型、道具和人物位置保持连续。
- 空镜允许没有人物；旁白可以在画外，出现角色只填写真正可见的人物。
- 用镜头表达情节，不把心理活动、复杂运镜过程塞入静态画面描述。
- 尊重指定风格，动画、插画风格可以使用，不要统一改成真人写实。
- 不要堆砌画质标签，不要省略分镜。

严格输出以下格式，保留【剧本】【角色】【分镜】三个标题：
【剧本】
100字以内的故事摘要，包含冲突和结局。

【角色】
- 实际姓名：年龄、性别、发型、一件标识服装；性格、外部目标、隐藏秘密、恐惧、与其他角色的关系、本集变化。可在行末加【别名：小名】【关系：对方姓名=关系】，多项用顿号分隔。

【分镜】
分镜1：
- 故事节点：本镜头推进什么情节，20字以内
- 前置状态：镜头开始时人物、地点和关键道具的状态，25字以内
- 触发原因：为什么此刻发生这个动作或反应，25字以内
- 阻碍或冲突：谁或什么阻止目标，25字以内；无冲突填 无
- 单一动作：本镜头唯一的主要动作或反应，25字以内
- 结果状态：动作结束后留下的可见结果，25字以内
- 环境描述：一个地点，必要道具，30字以内
- 场景编号：同一物理地点始终复用同一编号，例如 L01，换机位不换编号
- 场景锚点：同一地点复用3至5个固定物件及方位，用顿号分隔。换轴在镜头描述注明。道具尺寸在 start_state.scale 填手持级、桌面级或家具级。
- 人物站位：每人写“姓名：画面位置，面部角度，视线落点”，用分号分隔。角度用正面、左45度、右45度、侧脸或背面。空镜填无
- 人物描述：可见人物和一个动作或静态表情，30字以内
- 镜头描述：一个景别、一个角度、视觉焦点，20字以内
- 光线描述：一个主要光源，15字以内
- 氛围描述：延续指定风格，15字以内
- 出现角色：[实际姓名]（空镜填 []）
- 对话：一句简短对白，无对白填 无
- 说话人：实际姓名，无对白填 无
- 情感：一个情绪
- 镜头规格：单行 JSON，包含 shot_role（establishing/dialogue_reaction/emotion_reaction/action/prop_interaction）、required_engine_capabilities（从 identity_reference/performance_control/multi_character/motion_control/temporal_keyframes 中选择）、purpose、emotion、camera_movement、camera_intensity（low/medium/high）、action_intensity（low/medium/high）、performance_intensity（1-5）、duration_seconds（建议3-5秒）、continuity_constraints（字符串数组）、character_states（数组，每项包含character_name、emotion、action、start_state、end_state）、continuity_assets（数组）。有可见角色必须选择 identity_reference；对白或情绪特写选择 performance_control；动作或道具交互选择 motion_control；同镜头多角色选择 multi_character；确实需要中间关键帧约束才选择 temporal_keyframes。continuity_assets 每项包含 asset_id、kind（prop/wardrobe/injury/environment/blocking/other）、start_state（对象）、end_state（对象）、inherits_previous（布尔值）、transition_note；当道具、服装、伤口、环境或站位跨镜头继续时，用稳定 asset_id 记录可比对属性。状态发生变化时必须写 transition_note；明确左右手、道具归属、服装与伤口等本剧情需要的连续状态；不要杜撰额外角色。

继续分镜2至分镜{num_scenes}，使用相同字段和连续编号。
"""
