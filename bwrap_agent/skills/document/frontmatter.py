"""技能 frontmatter 的最小 YAML 解析与转义辅助。"""

from __future__ import annotations

import json
import re

from ..roots import is_skill_name


def parse_skill_document(text: str) -> tuple[dict, str]:
    """解析 `---` frontmatter，返回 (字段字典, 去首尾空白的正文)。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("缺少 frontmatter 起始 ---")
    close = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            close = index
            break
    if close is None:
        raise ValueError("frontmatter 没有闭合的 ---")
    meta = _parse_simple_yaml(lines[1:close])
    for legacy in ("disableModelInvocation", "modelInvocable", "userInvocable"):
        if legacy in meta:
            raise ValueError(f"旧字段 {legacy} 不再支持，请改用 kebab-case 字段")
    name = meta.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("frontmatter 缺少非空字符串 name")
    name = name.strip()
    if not is_skill_name(name):
        raise ValueError(f"技能名不合法：{name!r}（必须是小写字母、数字和单个连字符）")
    description = meta.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("frontmatter 缺少非空字符串 description")
    description = description.strip()
    when = meta.get("whenToUse", "")
    if when is None:
        when = ""
    if not isinstance(when, str):
        raise ValueError("whenToUse 必须是字符串")
    when = when.strip()
    # 在解析阶段先校验布尔字段，防止坏值被目录阶段悄悄忽略。
    for key in ("disable-model-invocation", "user-invocable"):
        if key in meta:
            frontmatter_boolean(meta[key], key)
    parsed = dict(meta)
    parsed["name"] = name
    parsed["description"] = description
    parsed["whenToUse"] = when
    body = "\n".join(lines[close + 1:]).strip()
    return parsed, body


def frontmatter_boolean(value: object, field: str = "value") -> bool:
    """DSH 风格布尔解析：只接受明确真/假值，其余报 invalid。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value == 1:
            return True
        if value == 0:
            return False
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "yes", "on", "1"):
            return True
        if normalized in ("false", "no", "off", "0"):
            return False
    raise ValueError(f"{field} 不是合法布尔值：{value!r}")


def escape_text(text: object) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def escape_attr(text: object) -> str:
    return escape_text(text).replace('"', "&quot;")

def _parse_simple_yaml(lines: list[str]) -> dict:
    result: dict = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if line[0].isspace():
            # 缩进行由上一个顶层键消费；走到这里说明是不合法/孤立缩进，跳过。
            i += 1
            continue
        match = re.match(r"^([A-Za-z0-9_-]+):(?:\s*(.*))?$", line)
        if not match:
            raise ValueError(f"frontmatter 行无法解析：{line!r}")
        key = match.group(1)
        rest = (match.group(2) or "").strip()
        if rest[:1] in ("|", ">"):
            value, i = _parse_block_scalar(lines, i + 1, rest[0], rest[1:])
            result[key] = value
            continue
        if rest == "":
            # 空值：若后面跟着缩进块，忽略它（未知的嵌套字段是允许的 YAML）；
            # 已知字段留空，后续校验会报缺失。
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i][0].isspace()):
                i += 1
            result[key] = ""
            continue
        result[key] = _parse_scalar(rest)
        i += 1
    return result


def _parse_block_scalar(lines: list[str], start: int, style: str,
                        header: str) -> tuple[str, int]:
    collected: list[str] = []
    i = start
    while i < len(lines):
        line = lines[i]
        if line.strip() and not line[0].isspace():
            break
        collected.append(line)
        i += 1
    # 去掉尾部空行（由 chomping 忽略；技能字段都会 strip）。
    while collected and not collected[-1].strip():
        collected.pop()
    nonblank = [line for line in collected if line.strip()]
    indent = min((len(line) - len(line.lstrip(" ")) for line in nonblank), default=0)
    dedented = [line[indent:] if len(line) >= indent else "" for line in collected]
    if style == "|":
        value = "\n".join(dedented)
    else:
        paragraphs: list[str] = []
        current: list[str] = []
        for line in dedented:
            if line.strip():
                current.append(line.strip())
            else:
                if current:
                    paragraphs.append(" ".join(current))
                    current = []
                paragraphs.append("")
        if current:
            paragraphs.append(" ".join(current))
        value = "\n".join(paragraphs)
    return value.strip(), i


def _parse_scalar(raw: str) -> object:
    raw = raw.strip()
    if not raw:
        return ""
    if raw.startswith('"'):
        decoder = json.JSONDecoder()
        try:
            value, index = decoder.raw_decode(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"frontmatter 双引号字符串非法：{raw!r}") from exc
        rest = raw[index:].strip()
        if rest and not rest.startswith("#"):
            raise ValueError(f"frontmatter 双引号字符串后有多余内容：{raw!r}")
        return value
    if raw.startswith("'"):
        out: list[str] = []
        index = 1
        closed = False
        while index < len(raw):
            char = raw[index]
            if char == "'":
                if index + 1 < len(raw) and raw[index + 1] == "'":
                    out.append("'")
                    index += 2
                    continue
                index += 1
                closed = True
                break
            out.append(char)
            index += 1
        if not closed:
            raise ValueError(f"frontmatter 单引号字符串没有闭合：{raw!r}")
        rest = raw[index:].strip()
        if rest and not rest.startswith("#"):
            raise ValueError(f"frontmatter 单引号字符串后有多余内容：{raw!r}")
        return "".join(out)
    # 去行尾注释（前面有空白才算注释；# 在普通文本里保留）
    raw = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
    lower = raw.lower()
    if lower in ("null", "~"):
        return None
    if lower == "true":
        return True
    if lower == "false":
        return False
    if re.fullmatch(r"-?\d+", raw):
        try:
            return int(raw)
        except ValueError:
            pass
    if re.fullmatch(r"-?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", raw):
        try:
            return float(raw)
        except ValueError:
            pass
    return raw
