"""从路径/故障描述中提取节点 token 的小工具。"""

from __future__ import annotations

import re

from .models import normalize_ip_token

_IPV4_RE = re.compile(
    r"(?<![0-9A-Za-z])(\d{1,3}(?:[.\-]\d{1,3}){3})(?![0-9A-Za-z])"
)
_IPV6_LIKE_RE = re.compile(
    r"(?<![0-9A-Za-z])([0-9A-Fa-f]{1,4}(?:[:\-_][0-9A-Fa-f]{1,4}){2,7})(?![0-9A-Za-z])"
)


def extract_node_tokens(value: str) -> list[str]:
    text = str(value)
    tokens: list[str] = []
    for regex in (_IPV4_RE, _IPV6_LIKE_RE):
        for match in regex.finditer(text):
            token = normalize_ip_token(match.group(1))
            if token not in tokens:
                tokens.append(token)
    return tokens


def extract_node_token(value: str) -> str:
    tokens = extract_node_tokens(value)
    return tokens[0] if tokens else ""
