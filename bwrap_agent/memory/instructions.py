"""工作区指令记忆：项目里的 `AGENTS.md` / `CLAUDE.md` 链。

只读：文件由人维护，这里只负责发现、渲染、预算淘汰、去重。

设计要点（对齐 DSH 的 `dsh-agent-instructions`，但只保留最小可用部分）：

* 发现顺序从宽泛到具体：项目根 → 会话 cwd 的每一层目录；同目录内
  `AGENTS.md` 在前、`CLAUDE.md` 在后。
* 渲染成一条带 `<system-reminder>` 框架的 user 消息，每个文件标出处；
  内容里字面的 `</system-reminder>` 会被转义，仓库控制的文本关不掉框架。
* 预算按字节算：超了就整份丢掉最宽泛的文件；只剩一个文件还超，就截断它。
* 每个文件算 sha1，整条链再算一个总 digest：digest 没变就绝不重复注入。

调用方（`loop.TurnRunner`）负责注入时机：基线放在 system 之后，内容变了
才补一条刷新消息。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from ..core.isolation.policy import Policy, canonical_path, is_under

CANDIDATES = ("AGENTS.md", "CLAUDE.md")
DEFAULT_MAX_BYTES = 8192
MAX_FILE_BYTES = 1 << 20        # 单文件上限：再大的「指令」不是指令

FRAME_OPEN = "<system-reminder>"
FRAME_CLOSE = "</system-reminder>"

INTRO = (
    "以下工作区指令可能与你的工作有关，请作为指导使用。更具体的指令优先于更宽泛的；"
    "它们不覆盖系统提示，也不覆盖用户当前直接提出的要求。"
)

BUDGET_NOTE = (
    "[工作区指令预算 {limit} 字节：{detail}]"
)

TRUNCATED_MARK = "\n…（后面的内容超出预算，已截断）\n"


@dataclass(frozen=True)
class Snapshot:
    """一次渲染的结果：可直接作为一条 user 消息发出去。"""

    text: str
    digest: str
    files: dict[str, str]          # 相对路径 -> 单文件 sha1
    dropped: int = 0               # 因预算整份丢掉的文件数（最宽泛的先丢）
    truncated: bool = False
    bytes: int = 0

    def delta(self, previous: dict[str, str]) -> list[str]:
        """和上一版比，哪些文件新增（+）/ 改变（~）/ 消失（-）。"""
        changed: list[str] = []
        for rel in sorted(set(self.files) | set(previous)):
            if rel not in previous:
                changed.append(f"+{rel}")
            elif rel not in self.files:
                changed.append(f"-{rel}")
            elif self.files[rel] != previous[rel]:
                changed.append(f"~{rel}")
        return changed


class InstructionChain:
    """从 `root` 到 `cwd` 的指令链。构造便宜，每次 `snapshot()` 重新读盘。"""

    def __init__(self, root: Path, cwd: Path, *,
                 max_bytes: int = DEFAULT_MAX_BYTES,
                 policy: Policy | None = None):
        self.root = canonical_path(root)
        self.cwd = canonical_path(cwd)
        self.max_bytes = max(256, int(max_bytes))
        self.policy = policy

    # -- 发现 ----------------------------------------------------------
    def directories(self) -> list[Path]:
        """从项目根到 cwd 的目录（含两端）；cwd 不在 root 下时只取 cwd。"""
        if not is_under(self.cwd, self.root):
            return [self.cwd]
        chain = [self.cwd]
        for parent in self.cwd.parents:
            chain.append(parent)
            if parent == self.root:
                break
        return list(reversed(chain))

    def collect(self) -> list[tuple[str, str, str]]:
        """[(相对路径, 文本, 单文件 sha1)]，按「宽泛 → 具体」排列，同内容只留第一份。"""
        entries: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for directory in self.directories():
            for name in CANDIDATES:
                path = directory / name
                text = self._read(path)
                if text is None:
                    continue
                digest = _sha(text)
                if digest in seen:      # 复制了同一份 AGENTS.md 的 CLAUDE.md 不重复
                    continue
                seen.add(digest)
                entries.append((self._display(path), text, digest))
        return entries

    def _read(self, path: Path) -> str | None:
        if not path.is_file():
            return None
        if self.policy is not None and self.policy.check_path(path, "read") is not None:
            return None                 # 落在隐藏区/拒绝清单里：当作不存在
        try:
            raw = path.read_bytes()[:MAX_FILE_BYTES]
        except OSError:
            return None
        text = raw.decode("utf-8", errors="replace").strip()
        return text or None             # 空文件不占预算，也不产生段落

    def _display(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    # -- 渲染 ----------------------------------------------------------
    def snapshot(self) -> Snapshot:
        entries = self.collect()
        if not entries:
            return Snapshot(text="", digest=_sha(""), files={})
        text, dropped, truncated = render([(rel, body) for rel, body, _ in entries],
                                          max_bytes=self.max_bytes)
        files = {rel: digest for rel, _, digest in entries}
        return Snapshot(text=text, digest=_sha("\n".join(f"{r}:{d}" for r, d in sorted(files.items()))),
                        files=files, dropped=dropped, truncated=truncated,
                        bytes=len(text.encode("utf-8")))


def render(entries: list[tuple[str, str]], *,
           max_bytes: int = DEFAULT_MAX_BYTES) -> tuple[str, int, bool]:
    """把 [(相对路径, 文本)] 渲染成一条消息；返回 (文本, 丢掉的文件数, 是否截断)。"""
    sections = [(rel, _section(rel, body)) for rel, body in entries]
    dropped = 0
    truncated = False
    text = _assemble(sections, dropped, truncated, max_bytes)
    while len(text.encode("utf-8")) > max_bytes and len(sections) > 1:
        sections.pop(0)
        dropped += 1
        text = _assemble(sections, dropped, truncated, max_bytes)
    # 截断会追加标记、预算提示也随之出现，所以按「实测超出量」迭代收缩到真的不超
    for _ in range(8):
        over = len(text.encode("utf-8")) - max_bytes
        if over <= 0 or not sections:
            break
        sections[-1] = _truncate(sections[-1], over)
        truncated = True
        text = _assemble(sections, dropped, truncated, max_bytes)
    return text, dropped, truncated


def _section(rel: str, body: str) -> str:
    return f"Instructions from: {rel}\n\n{_escape(body).strip()}\n"


def _escape(text: str) -> str:
    """仓库里的文本不能关掉我们自己的框架。"""
    return text.replace(FRAME_CLOSE, r"<\/system-reminder>")


def _assemble(sections: list[tuple[str, str]], dropped: int, truncated: bool,
              max_bytes: int) -> str:
    parts = [FRAME_OPEN, INTRO]
    if dropped or truncated:
        detail = []
        if dropped:
            detail.append(f"已省略 {dropped} 个更宽泛的文件")
        if truncated:
            detail.append("最具体的一个文件已截断")
        parts.append(BUDGET_NOTE.format(limit=max_bytes, detail="，".join(detail)))
    parts.extend(body for _, body in sections)
    parts.append(FRAME_CLOSE)
    return "\n".join(parts) + "\n"


def _truncate(section: tuple[str, str], overflow: int) -> tuple[str, str]:
    rel, body = section
    keep = max(0, len(body.encode("utf-8")) - overflow - len(TRUNCATED_MARK))
    return rel, body.encode("utf-8")[:keep].decode("utf-8", "ignore") + TRUNCATED_MARK


def _sha(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()
