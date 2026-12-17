"""会话状态类工具：待办、长期记忆、用户提问与技能加载。"""

from __future__ import annotations

from ... import config, skills as skills_mod
from ...memory.store import MemoryStore
from ..interaction.ask_user import (
    AskOption, AskRequest, AskResult, AskUserHandler,
    MAX_DESCRIPTION_CHARS, MAX_LABEL_CHARS, MAX_OPTIONS, MAX_QUESTION_CHARS,
    MIN_OPTIONS,
)
from ..isolation.policy import Policy
from .constants import TODO_MAX_CHARS, TODO_MAX_ITEMS, TODO_STATUSES
from .paths import _denial_text_for_path

def todo_write(policy: Policy, state: dict, items: list) -> str:
    """整份替换本轮待办。状态挂在 TurnRunner 上（`state`），不落盘。"""
    if not isinstance(items, list) or not items:
        return "错误：items 必须是非空数组"
    if len(items) > TODO_MAX_ITEMS:
        return f"错误：清单最多 {TODO_MAX_ITEMS} 项，先合并同类的"
    clean: list[dict] = []
    seen: dict[str, int] = {}
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            return f"错误：第 {i} 项不是对象（要 {{content, status}}）"
        content = str(item.get("content") or "").strip()
        status = str(item.get("status") or "")
        if not content:
            return f"错误：第 {i} 项没有 content"
        if len(content) > TODO_MAX_CHARS:
            return f"错误：第 {i} 项太长（最多 {TODO_MAX_CHARS} 字符）"
        if status not in TODO_STATUSES:
            return f"错误：第 {i} 项 status 只能是 {'/'.join(TODO_STATUSES)}"
        first = seen.get(content)
        if first is not None:
            return (f"错误：第 {i} 项与第 {first} 项内容相同"
                    "（每项要能区分，否则进度没法数）")
        seen[content] = i
        clean.append({"content": content, "status": status})
    running = [i for i, item in enumerate(clean, 1) if item["status"] == "in_progress"]
    if len(running) > 1 and not config.TODO_ALLOW_PARALLEL:
        return (f"错误：同时只能有一项 in_progress，你现在标了第 "
                f"{'/'.join(str(i) for i in running)} 项")
    state["todos"] = clean
    return render_todos(clean)


def render_todos(items: list[dict]) -> str:
    """给人看的清单：`[x] 完成 / [~] 进行中 / [ ] 待办`。"""
    marks = {"completed": "x", "in_progress": "~", "pending": " "}
    done = sum(1 for item in items if item["status"] == "completed")
    running = sum(1 for item in items if item["status"] == "in_progress")
    lines = [f"[计划 {done}/{len(items)} 完成]"]
    for i, item in enumerate(items, 1):
        lines.append(f"[{marks[item['status']]}] {i}. {item['content']}")
    lines.append(f"待办 {len(items) - done - running} / 进行中 {running} / 已完成 {done}")
    return "\n".join(lines)


def memory_add(policy: Policy, text: str) -> str:
    """把一条结论追加到 `memory/MEMORY.md`（受同一个 fence 约束）。"""
    body = " ".join(str(text).split())
    if not body:
        return "错误：记忆内容为空"
    target = policy.memory_path()
    if (msg := _denial_text_for_path(policy, target, "write")):
        return msg
    try:
        entry, total = MemoryStore(target).remember(body)
    except (OSError, ValueError) as exc:
        return f"错误：写入长期记忆失败：{exc}"
    return (f"已记住（共 {total} 条）：{body}\n"
            f"下次运行开始时会自动出现在上下文里；要改或删，直接编辑 {target}。")


def ask_user(
    policy: Policy,
    ask_handler: AskUserHandler | None,
    question: str,
    options: list[dict],
    multi_select: bool = False,
) -> str:
    """结构化提问工具：把模型的问题交给用户，回答作为工具结果返回。"""
    question_text = str(question).strip()
    if not question_text:
        return "错误：问题不能为空"
    if len(question_text) > MAX_QUESTION_CHARS:
        return f"错误：问题太长（最多 {MAX_QUESTION_CHARS} 字符）"
    if not isinstance(options, list) or not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        return f"错误：options 需要 {MIN_OPTIONS}-{MAX_OPTIONS} 个选项"
    parsed: list[AskOption] = []
    seen_labels: set[str] = set()
    for index, item in enumerate(options, start=1):
        if not isinstance(item, dict):
            return f"错误：第 {index} 个选项应该是对象"
        label = str(item.get("label") or "").strip()
        description = str(item.get("description") or "").strip()
        if not label:
            return f"错误：第 {index} 个选项缺少 label"
        if len(label) > MAX_LABEL_CHARS:
            return (f"错误：第 {index} 个选项 label 太长"
                    f"（最多 {MAX_LABEL_CHARS} 字符）")
        if len(description) > MAX_DESCRIPTION_CHARS:
            return (f"错误：第 {index} 个选项 description 太长"
                    f"（最多 {MAX_DESCRIPTION_CHARS} 字符）")
        key = label.lower()
        if key in seen_labels:
            return f"错误：第 {index} 个选项 label 与前面重复：{label}"
        seen_labels.add(key)
        parsed.append(AskOption(label=label, description=description))
    request = AskRequest(
        question=question_text, options=tuple(parsed),
        multi_select=bool(multi_select))
    if ask_handler is not None:
        result = ask_handler(request)
    else:
        result = AskResult("unavailable", reason="当前上下文禁用了提问")
    if result.ok:
        prefix = {"multi_selection": "用户多选：",
                  "selection": "用户选择："}.get(result.source, "用户回答：")
        return prefix + result.answer
    reason = result.reason or result.status
    return (f"错误：ask_user 不可用（unavailable：{reason}）。"
            "请基于已有信息继续；若必须由用户决定，"
            "在最终回答中列出选项和需要用户确认的事项。")


def skill_load(policy: Policy, skills: skills_mod.SkillRegistry, name: str) -> str:
    """加载一个模型可见技能的完整正文（技能目录由 TurnRunner / run_tool 注入）。"""
    return skills.load_for_model(name, policy=policy)
