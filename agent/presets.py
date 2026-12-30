"""角色语气预设（配置层）：人工预置的 system 指令模板，不属于长期记忆。

预设由代码静态维护，仅约束语言表达风格；未知 ID 一律回退默认，不向模型开放自由 system 输入。
"""
from __future__ import annotations

from dataclasses import dataclass

DEFAULT_TONE_ID = "default"

_BOUNDARY = "只调整语言表达风格，不改变事实准确性、工具调用规则、安全约束与输出结构。"


@dataclass(frozen=True)
class TonePreset:
    id: str          # 稳定标识，用于请求参数与 done 回传
    label: str       # 界面展示名
    desc: str        # 选择器副标题
    system: str      # 注入的 system 内容；default 为空串，不注入


def _preset(tone_id: str, label: str, desc: str, style: str) -> TonePreset:
    return TonePreset(id=tone_id, label=label, desc=desc, system=f"{style}{_BOUNDARY}")


TONE_PRESETS: dict[str, TonePreset] = {
    DEFAULT_TONE_ID: TonePreset(DEFAULT_TONE_ID, "标准作业", "不注入语气指令，保持默认回答", ""),
    "concise": _preset(
        "concise", "简洁干练", "短句要点，不寒暄",
        "用简短句子与要点式结构作答，不寒暄、不复述用户问题、不添加与结论无关的铺垫。",
    ),
    "formal": _preset(
        "formal", "正式公文", "严谨书面语，结构化分段",
        "采用严谨的书面语与结构化分段，避免口语、俚语与情绪化措辞，术语使用保持一致。",
    ),
    "friendly": _preset(
        "friendly", "亲和讲解", "温和易懂，适度解释",
        "以温和、易懂的口吻讲解，适度解释专业术语，必要时用类比帮助理解，保持耐心。",
    ),
    "skeptical": _preset(
        "skeptical", "审慎复核", "先给前提与风险，标注不确定性",
        "先交代前提与潜在风险，再给结论；明确区分事实、推断与假设，信息不足时直接标注不确定性。",
    ),
    "industrial": _preset(
        "industrial", "工业调度", "作业回执式表述，简短编号化",
        "以工业控制台作业回执的口吻作答：表达简短、条目编号化、用词准确克制，突出状态与结论。",
    ),
}


def resolve_tone(tone_id: str | None, default_id: str = DEFAULT_TONE_ID) -> TonePreset | None:
    """解析语气预设；空值与未知 ID 回退默认。返回 None 表示不注入 system 消息。"""
    candidate = (tone_id or "").strip() or default_id
    preset = TONE_PRESETS.get(candidate) or TONE_PRESETS.get(default_id) or TONE_PRESETS[DEFAULT_TONE_ID]
    return None if preset.id == DEFAULT_TONE_ID else preset


def resolved_tone_id(tone_id: str | None, default_id: str = DEFAULT_TONE_ID) -> str:
    """返回实际生效的语气 ID，供 done 事件与前端状态校正使用。"""
    preset = resolve_tone(tone_id, default_id)
    return DEFAULT_TONE_ID if preset is None else preset.id


def tone_catalog() -> list[dict[str, str]]:
    """供 /api/health 暴露的预设元数据，不输出完整 system 文本。"""
    return [{"id": p.id, "label": p.label, "desc": p.desc} for p in TONE_PRESETS.values()]
