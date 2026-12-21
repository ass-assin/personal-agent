"""工具执行的洋葱模型流水线。

中间件按「先声明者先进入、后退出」的方式包裹执行器：

    run_tool
      └─ ValidateMiddleware      # 参数校验
           └─ AuthorizeMiddleware  # 权限 / 升级审批
                └─ SpillMiddleware # 结果溢出处理
                     └─ executor   # 解析依赖并调用工具实现

中间件可以：
* 检查或改写 `ToolCall`（例如更新策略、补全 prefix）；
* 返回 `ToolResult` 短接后续步骤（拒绝/提前返回）；
* 调用 `next(call)` 后对结果做后处理。

`next()` 每次中间件最多调用一次，避免重复执行带副作用的工具。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Protocol

ARGUMENT_ERROR_METADATA = "invalid_arguments"


class ToolText(str):
    """工具返回给模型看的文本，并附带流水线结果的 metadata。

    继承 str 是为了保持 `run_tool(...) -> str` 的历史调用方式不变；
    调用方可以通过 `.metadata` 读取结构化标记（例如参数错误），
    普通字符串调用方拿到的仍然是普通文本。
    """

    __slots__ = ("metadata",)

    def __new__(cls, text: str, metadata: dict[str, Any] | None = None):
        if not isinstance(text, str):
            raise TypeError("ToolText 的 text 必须是字符串")
        obj = super().__new__(cls, text)
        obj.metadata = dict(metadata or {})
        return obj


@dataclass(frozen=True)
class ToolCall:
    """一次工具调用在流水线中传递的状态。"""

    name: str
    args: dict
    policy: Any
    runtime: Any
    approve: Callable[..., Any]
    tool: Any = None
    requested: str | None = None
    justification: str | None = None
    prefix: str = ""
    # 中间件可共享的附加数据；不参与工具参数，也不会直接发给模型
    metadata: dict[str, Any] = field(default_factory=dict)
    # 当前 agent 的工具范围；None 表示沿用全局默认（按权限档全量）
    scope: Any = None


@dataclass(frozen=True)
class ToolResult:
    """工具结果及流水线附加元数据。"""

    text: str
    metadata: dict[str, Any] = field(default_factory=dict)


class ToolMiddleware(Protocol):
    """工具中间件协议。实现可以是类实例，也可以是普通函数。"""

    def __call__(
        self,
        call: ToolCall,
        next: Callable[[ToolCall], ToolResult],
    ) -> ToolResult:
        ...


ToolExecutor = Callable[[ToolCall], ToolResult]


def _middleware_name(middleware: ToolMiddleware) -> str:
    name = getattr(middleware, "name", None)
    if name:
        return str(name)
    return getattr(middleware, "__name__", type(middleware).__name__)


class ToolPipeline:
    """按洋葱顺序运行中间件，最后交给执行器。"""

    def __init__(
        self,
        executor: ToolExecutor,
        middlewares: Iterable[ToolMiddleware] = (),
    ) -> None:
        if not callable(executor):
            raise TypeError("ToolPipeline executor 必须可调用")
        self._executor = executor
        self._middlewares: list[ToolMiddleware] = []
        for middleware in middlewares:
            if not callable(middleware):
                raise TypeError("ToolMiddleware 必须可调用")
            self._middlewares.append(middleware)

    @property
    def middlewares(self) -> tuple[ToolMiddleware, ...]:
        return tuple(self._middlewares)

    def use(self, middleware: ToolMiddleware, *, outer: bool = True) -> ToolPipeline:
        """注册中间件。

        默认放在最外层，先看到原始调用，后看到最终结果；需要只包裹执行器的
        最终处理时传 `outer=False`。
        """
        if not callable(middleware):
            raise TypeError("ToolMiddleware 必须可调用")
        if outer:
            self._middlewares.insert(0, middleware)
        else:
            self._middlewares.append(middleware)
        return self

    def run(self, call: ToolCall) -> ToolResult:
        if not isinstance(call, ToolCall):
            return ToolResult("错误：工具流水线收到无效的 ToolCall")
        return self._invoke(0, call)

    def _invoke(self, index: int, call: ToolCall) -> ToolResult:
        if not isinstance(call, ToolCall):
            return ToolResult(
                "错误：工具流水线中间件传给 next() 的值无效，必须是 ToolCall")
        if index >= len(self._middlewares):
            try:
                result = self._executor(call)
            except Exception as exc:
                return ToolResult(
                    f"错误：工具流水线执行异常：{type(exc).__name__}: {exc}")
            return self._ensure_result(result, "执行器")

        middleware = self._middlewares[index]
        name = _middleware_name(middleware)
        called = False

        def next_call(updated: ToolCall) -> ToolResult:
            nonlocal called
            if called:
                return ToolResult(
                    f"错误：工具流水线中间件 {name} 重复调用 next()")
            called = True
            return self._invoke(index + 1, updated)

        try:
            result = middleware(call, next_call)
        except Exception as exc:
            return ToolResult(
                f"错误：工具流水线中间件 {name} 异常：{type(exc).__name__}: {exc}")
        return self._ensure_result(result, f"中间件 {name}")

    @staticmethod
    def _ensure_result(result: Any, source: str) -> ToolResult:
        if isinstance(result, ToolResult):
            if not isinstance(result.text, str):
                return ToolResult(
                    f"错误：工具流水线{source}返回的 ToolResult 文本必须返回字符串，"
                    f"收到 {type(result.text).__name__}")
            if not isinstance(result.metadata, dict):
                return ToolResult(
                    f"错误：工具流水线{source}返回的 ToolResult metadata 必须是字典，"
                    f"收到 {type(result.metadata).__name__}")
            return result
        return ToolResult(
            f"错误：工具流水线{source}返回了 {type(result).__name__}，"
            "必须返回 ToolResult")
