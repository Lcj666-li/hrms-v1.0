"""工具定义与注册表。

设计要点：
1. 每个工具声明可见角色（roles），越权在 guard 层拦截，模型即使选错工具也调不动；
2. 写操作声明 write/requires_confirm，由编排层强制人工确认（HITL）；
3. 参数声明用于生成 function schema，并做调用前校验，避免模型传错参数直接打后端。

v1.5 调整：
- 参数可以带中文描述（param_docs），生成 function schema 时一并给模型。
  v1.0 只给类型不给描述，模型只能靠猜，日期格式和假种写法经常出错；
- validate_args 真正校验 date / month 格式（v1.0 声明了类型却没校验）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

PARAM_TYPES = {"str", "int", "date", "month"}

# 参数说明：让模型知道格式与取值范围，而不是靠猜。
PARAM_DOCS: dict[str, dict[str, str]] = {
    "month": {"month": "月份，格式 YYYY-MM，例如 2026-12"},
    "leave_type": {"leave_type": "假期类型名称，例如 年假 / 病假 / 事假 / 调休"},
    "start_date": {"start_date": "开始日期，格式 YYYY-MM-DD"},
    "end_date": {"end_date": "结束日期，格式 YYYY-MM-DD，不能早于开始日期"},
    "reason": {"reason": "请假事由，一句话即可"},
    "leave_id": {"leave_id": "请假单编号（整数），可从待审批列表里获得"},
    "comment": {"comment": "审批意见，可为空字符串"},
    "question": {"question": "要咨询的制度问题原文"},
}

_DATE_FORMAT = "%Y-%m-%d"
_MONTH_FORMAT = "%Y-%m"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    params: dict[str, str]
    roles: tuple[str, ...]
    write: bool = False
    requires_confirm: bool = False
    handler: Callable[..., Any] | None = None

    def info(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "params": self.params,
            "param_docs": {k: PARAM_DOCS.get(k, {}) for k in self.params},
            "roles": list(self.roles),
            "write": self.write,
            "requires_confirm": self.requires_confirm,
        }


REGISTRY: dict[str, ToolSpec] = {}


def tool(**kwargs) -> Callable:
    """注册工具。"""

    def decorator(fn: Callable) -> Callable:
        spec = ToolSpec(handler=fn, **kwargs)
        if spec.name in REGISTRY:
            raise ValueError(f"工具重名：{spec.name}")
        REGISTRY[spec.name] = spec
        return fn

    return decorator


def get_tool(name: str) -> ToolSpec:
    if name not in REGISTRY:
        raise KeyError(f"未知工具：{name}")
    return REGISTRY[name]


def list_tools(role: str) -> list[ToolSpec]:
    return [spec for spec in REGISTRY.values() if role in spec.roles]


def validate_args(spec: ToolSpec, args: dict) -> None:
    """调用前校验：缺参 / 多参 / 类型 / 日期与月份格式。"""

    missing = [k for k in spec.params if k not in args or args[k] in (None, "")]
    if missing:
        raise ValueError(f"工具 {spec.name} 缺少参数：{','.join(missing)}")
    unknown = [k for k in args if k not in spec.params]
    if unknown:
        raise ValueError(f"工具 {spec.name} 收到未知参数：{','.join(unknown)}")
    for key, kind in spec.params.items():
        value = args[key]
        if kind == "int" and not isinstance(value, int):
            raise ValueError(f"参数 {key} 需要 int，实际 {type(value).__name__}")
        if kind in ("date", "month") and not isinstance(value, str):
            raise ValueError(f"参数 {key} 需要字符串日期，实际 {type(value).__name__}")
        if kind == "date":
            _check_format(spec.name, key, value, _DATE_FORMAT, "YYYY-MM-DD")
        elif kind == "month":
            _check_format(spec.name, key, value, _MONTH_FORMAT, "YYYY-MM")

    # 日期区间自检：结束不能早于开始（工具内部还会再算一次，这里提前给出可读报错）
    if "start_date" in spec.params and "end_date" in spec.params:
        try:
            start = datetime.strptime(args["start_date"], _DATE_FORMAT).date()
            end = datetime.strptime(args["end_date"], _DATE_FORMAT).date()
        except (KeyError, TypeError, ValueError):
            return
        if end < start:
            raise ValueError(f"工具 {spec.name} 的 end_date 不能早于 start_date")


def _check_format(tool_name: str, key: str, value: str, fmt: str, label: str) -> None:
    try:
        datetime.strptime(value, fmt)
    except ValueError as exc:
        raise ValueError(f"工具 {tool_name} 的参数 {key} 格式应为 {label}，实际 {value!r}") from exc


@dataclass
class ToolCall:
    """一次工具调用：由 Planner 产出，由 Executor 执行。"""

    tool: str
    args: dict = field(default_factory=dict)
    why: str = ""


def to_openai_tool(spec: ToolSpec, max_desc: int = 64) -> dict:
    """把工具声明转成 OpenAI function calling 的 schema。

    v1.5：参数带上中文描述（来自 PARAM_DOCS），并给日期类参数加 format 提示，
    模型不必再猜"月"和"日"的写法。描述仍做长度截断以控制 token。
    """

    props: dict[str, dict] = {}
    for name, kind in spec.params.items():
        prop: dict[str, Any] = {"type": "integer" if kind == "int" else "string"}
        doc = PARAM_DOCS.get(name, {}).get(name)
        if doc:
            prop["description"] = doc
        if kind == "date":
            prop["format"] = "date"
        elif kind == "month":
            prop["description"] = (prop.get("description") or "") + "（YYYY-MM）"
        props[name] = prop
    return {
        "type": "function",
        "function": {
            "name": spec.name,
            "description": spec.description[:max_desc],
            "parameters": {"type": "object", "properties": props,
                           "required": list(spec.params.keys())},
        },
    }
