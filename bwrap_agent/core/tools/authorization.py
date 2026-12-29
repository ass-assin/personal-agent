"""工具并发判定、权限检查与逐次升权审批。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ..isolation import escalation
from ..isolation.policy import Denial, Policy
from .paths import _target_path_of_call
from .registry import TOOL_PERMISSIONS, TOOL_REGISTRY, ToolScope
from .validation import _schema_error_text

def may_run_concurrently(name: str, args: dict, policy: Policy,
                         scope: ToolScope | None = None) -> bool:
    """这个调用能否和相邻调用并发执行。

    四关：参数本身合法、工具自己声明可以（默认不可以）、模型没申请升权、
    当前策略下不会被拒。最后一关最容易被忽略：被拒的调用要去问真人，而审批
    必须独占终端，两个 input() 同时弹会把提示符弄花，所以它只能单独跑。

    参数不合法也单独跑，是为了不占并发位：模型连发三个坏调用时，它们应该
    各自立刻拿到「参数不合法」而不是排队等一个只读工具跑完。
    """
    tool = TOOL_REGISTRY.get(name)
    if tool is None or args.get("sandbox_permissions") is not None:
        return False
    if scope is not None and not scope.permits_name(name):
        return False
    try:
        if _schema_error_text(tool, args) is not None:
            return False
        if not tool.concurrency_safe(args):
            return False
        return _path_denial_of_call(name, args, policy) is None
    except Exception:
        return False


@dataclass(frozen=True)
class _Decision:
    """判定结果：用哪个策略执行、执行前先说一句什么、或者干脆不执行。"""

    policy: Policy | None
    refusal: str = ""   # policy 为 None 时回给模型的文本
    prefix: str = ""    # 正常执行时拼在结果前面的一句话


def _authorize_tool_call(name: str, args: dict, policy: Policy, requested, justification,
          approve: Callable, scope: ToolScope | None = None,
          runtime=None) -> _Decision:
    """判定层：fence →（可选）升权 → 决定用哪个策略执行。

    三种「被拒」和一种「主动要求」都在这里分流：
    
    - 没被拒但带了升权字段 → shell 走「请求驱动」升权（内核拒绝发生在执行中，
    - 被拒且没带升权字段 → 拒绝文案（带升权提示）；
    - 被拒且带了升权字段 → 校验 + 问人，批准则本次放宽；
    
      我们无从先验判断，只能由模型带着请求重试）；其余工具明说「没生效」。
    """
    if scope is not None and not scope.permits_name(name):
        return _Decision(None, (
            f"[sandbox: tool not granted] 工具 {name} 不在当前 agent 的 "
            "ToolScope 授权范围内。\n"
            "这是固定的工具边界，单次升权不能增加工具名；请改用已授权工具，"
            "或向用户说明需要做什么。"))
    tool = TOOL_REGISTRY.get(name)
    session = getattr(runtime, "session", None) if runtime is not None else None
    agent = getattr(session, "agent", None) if session is not None else None
    if (tool is not None and tool.root_only and agent is not None
            and not getattr(agent, "is_root", False)):
        return _Decision(None, (
            f"[sandbox: tool not granted] 工具 {name} 仅根 agent 可用。\n"
            "子 agent 不能读取或修改根会话的目标；请由根 agent 管理目标。"))
    denial = _path_denial_of_call(name, args, policy)
    if denial is None:
        return _no_denial_decision(name, args, policy, requested, justification, approve)
    if requested is None:
        return _Decision(None, escalation.render_denial(denial, policy.mode))
    return _request_escalation(name, denial, policy, requested, justification, approve)


def _no_denial_decision(name: str, args: dict, policy: Policy, requested,
          justification, approve: Callable) -> _Decision:
    """没被 fence 拒时，升权字段该怎么处理。

    shell 的拒绝由内核在执行中给出，fence 看不见，所以只要带了请求就得当真：
    问人、批准后以更宽模式跑这一条命令。
    """
    if requested is None:
        if justification:  # 只给 justification 是协议用错：说清「没生效」而不是静默
            notice = escalation.render_escalation_ignored(
                name, policy.mode, stray_justification=True)
            return _Decision(policy, prefix=notice + "\n")
        return _Decision(policy)
    if TOOL_PERMISSIONS[name] != "exec":
        notice = escalation.render_escalation_ignored(name, policy.mode)
        return _Decision(policy, prefix=notice + "\n")
    denial = Denial(
        "requested",
        "模型要求以更宽的模式执行一条 shell 命令（bash 的写由内核拦，"
        "fence 无法预先判定）。",
        _shell_subject(args),
    )
    return _request_escalation(name, denial, policy, requested, justification, approve)


def _shell_subject(args: dict) -> str:
    """升权弹窗里显示的「对象」：命令首行，截断到 120 字符。"""
    raw = args.get("command")
    text = " ".join(str(raw).split()) if raw is not None else ""
    if not text:
        return "(空命令)"
    return text[:120] + ("…" if len(text) > 120 else "")


def _path_denial_of_call(name: str, args: dict, policy: Policy) -> Denial | None:
    """两层判定：工具级授予集 → 路径级 fence。"""
    permission = TOOL_PERMISSIONS[name]
    # 第 1 层：这个模式根本不给这类工具
    if permission not in policy.permissions():
        return Denial(
            "permission",
            f"当前模式 {policy.mode} 未授予 {permission} 权限，工具 {name} 不可用。",
            f"{permission} 权限（{name}）",
        )
    # 第 2 层：路径级 fence
    target = _target_path_of_call(name, args, policy)
    action = "read" if permission == "read" else "write"
    return policy.check_path(target, action) if target is not None else None


def _request_escalation(name: str, denial: Denial, policy: Policy, requested,
              justification, approve: Callable) -> _Decision:
    """模型主动申请升权：校验 → 问人 → 只对本次调用放宽。"""
    try:
        to_mode = escalation.resolve_target_mode(policy.mode, requested, justification)
    except ValueError as exc:
        return _Decision(None, f"[sandbox: escalation invalid] {exc}\n"
                               f"{escalation.render_denial(denial, policy.mode)}")
    if (escalation.shell_needs_extra_confirm(name, to_mode)
            and not escalation.shell_danger_allowed()):
        return _Decision(None, escalation.render_danger_blocked(name, to_mode))
    req = escalation.EscalationRequest(
        tool=name,
        subject=denial.subject,
        from_mode=policy.mode,
        to_mode=to_mode,
        justification=str(justification).strip(),
    )
    if not approve(req):
        return _Decision(None, _denied_text(denial, policy.mode, to_mode))
    wider = policy.with_mode(to_mode)
    if TOOL_PERMISSIONS[name] not in wider.permissions():
        return _Decision(None, f"[sandbox: tool not granted] 即使 {to_mode} 也未授予 "
                               f"{TOOL_PERMISSIONS[name]} 权限")
    # 记号同时给模型、终端和日志：模型要知道「这次真的放宽了」，日志要能统计。
    # 只印这一行（不再另 print 一次），否则终端上会出现两句一样的授权提示。
    return _Decision(wider, prefix=f"[sandbox: escalation granted] {name} "
                                   f"以 {to_mode} 执行一次（仅本次）\n")


def _denied_text(denial: Denial, mode: str, to_mode: str) -> str:
    """人拒绝了这次升权：告诉模型别再撞同一面墙。"""
    return (
        f"[sandbox: escalation denied] 用户拒绝了这次升权（{mode} → {to_mode}）。\n"
        f"{denial.detail}\n"
        "请换一个在允许范围内的做法，或直接向用户说明需要什么；不要用同一条命令反复重试。"
    )
