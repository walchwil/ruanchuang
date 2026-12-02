"""Framework-independent classroom preference contracts and bounded prompt data.

Preferences describe presentation, never a student's intelligence or mastery.
Only validated values are rendered; profile text cannot introduce instructions.
"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ClassroomPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    response_length: Literal["concise", "balanced", "detailed"] | None = None
    explanation_order: Literal["core_first", "intuition_first", "derivation_first"] | None = None
    math_detail: Literal["key_steps", "full_derivation"] | None = None
    examples: Literal["one_concrete", "only_if_needed"] | None = None
    clarification: Literal["minimal", "when_needed"] | None = None


class ClassroomProfileSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    user_id: int = Field(..., ge=1)
    revision: int = Field(..., ge=0)
    preferences: ClassroomPreferences
    updated_at: datetime | None = None


class ClassroomProfileWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: int = Field(..., ge=1)
    expected_revision: int = Field(..., ge=0)
    preferences: ClassroomPreferences

    @model_validator(mode="before")
    @classmethod
    def normalize_gateway_owner(cls, values):
        # The existing gateway injects both spellings into authenticated JSON.
        if isinstance(values, dict) and "userId" in values:
            values = dict(values)
            alias = values.pop("userId")
            if "user_id" in values and values["user_id"] != alias:
                raise ValueError("Profile account aliases disagree")
            values["user_id"] = alias
        return values


class ClassroomPersonalization(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    user_id: int = Field(..., ge=1)
    availability: Literal["available", "unset", "unavailable"]
    profile_revision: int | None = Field(default=None, ge=0)
    preferences: ClassroomPreferences
    style_guidance: str = Field(..., max_length=800)
    understanding_status: Literal["unknown"] = "unknown"


_STYLE = {
    "response_length": {
        "concise": "简短作答，保留解决困惑必需的条件与关键步骤。",
        "balanced": "给出适量解释，避免重复铺陈。",
        "detailed": "需要时展开解释，仍先给核心结论。",
    },
    "explanation_order": {
        "core_first": "先解释当前困惑的核心，再补必要依据。",
        "intuition_first": "先建立直觉，再回到真实概念、变量或公式。",
        "derivation_first": "优先用相关推导说明原因，标清每步前提。",
    },
    "math_detail": {
        "key_steps": "数学解释保留决定理解的关键步骤。",
        "full_derivation": "涉及数学时可完整展开当前问题所需推导。",
    },
    "examples": {
        "one_concrete": "必要时使用一个具体例子，避免堆叠类比。",
        "only_if_needed": "只有例子能帮助消除当前困惑时才添加。",
    },
    "clarification": {
        "minimal": "仅在关键歧义会影响答案时提出一个最小澄清。",
        "when_needed": "必要时澄清或使用最小辨别例子，不强制连续提问。",
    },
}


def build_personalization(
    user_id: int,
    snapshot: ClassroomProfileSnapshot | None = None,
    *,
    unavailable: bool = False,
    overrides: ClassroomPreferences | None = None,
) -> ClassroomPersonalization:
    """Prepare data before a model call; current explicit requests override stored style.

    Callers should checkpoint this snapshot with their request instead of reading
    a newer profile in the middle of a replay. This helper has no network or writes.
    """
    if snapshot is not None and snapshot.user_id != user_id:
        raise ValueError("Classroom profile account mismatch")
    values = snapshot.preferences.model_dump(exclude_none=True) if snapshot else {}
    if overrides is not None:
        values.update(overrides.model_dump(exclude_none=True))
    preferences = ClassroomPreferences(**values)
    lines = [_STYLE[key][value] for key, value in values.items()]
    if not lines:
        lines.append("课堂默认先直答当前困惑，再给最少必要解释。")
    lines.append("以上是表达偏好，不是理解能力证据；当前明确请求优先，不能省略关键条件或改变事实。")
    return ClassroomPersonalization(
        user_id=user_id,
        availability="unavailable" if unavailable else "available" if snapshot and snapshot.revision else "unset",
        profile_revision=None if unavailable else snapshot.revision if snapshot else 0,
        preferences=preferences,
        style_guidance="\n".join(lines),
    )
