"""工具参数与实现签名校验。"""

from __future__ import annotations

import inspect

from ..runtime import schema

def _schema_error_text(tool: Tool, args: dict) -> str | None:
    """参数校验：先按 schema 判类型与取值，再按实现签名兜一层。

    签名这一层是防「schema 与实现不同步」的：schema 说有三个参数、实现改了
    两个，模型照着 schema 调用就会在这里得到一句人话，而不是 TypeError。
    两步都发生在升权之前，避免「批准了才发现参数是错的」。
    """
    parameters = tool.spec["function"]["parameters"]
    problems = schema.find_argument_violations(parameters, args)
    if problems:
        return schema.format_argument_error(tool.name, problems)
    return _signature_error_text(tool.impl, args, dependencies=tool.dependencies)


def _signature_error_text(impl: Callable, args: dict, *,
                          dependencies: tuple[str, ...] = ()) -> str | None:
    """试绑定实现签名：缺参/多参返回错误文案，否则 None。

    依赖按关键字注入（与 run_tool 的真实调用形状一致），顺序不再敏感：
    声明 dependencies=("jobs",) 时绑定等价于 impl(None, jobs=None, **args)。
    """
    kwargs = {dependency: None for dependency in dependencies}
    kwargs.update(args)
    try:
        inspect.signature(impl).bind(None, **kwargs)
    except TypeError as exc:
        return f"错误：参数不匹配：{exc}"
    return None
