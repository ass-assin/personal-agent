"""故障描述到日志集合的映射。

直接沿用五指山 `daisy_feature_to_logs.py` 的 feature 名称、描述和文件模式，
避免两套系统对同一场景筛出不同日志。
"""

from __future__ import annotations

from typing import Any

DAISY_FEATURE_LOGS: list[dict[str, Any]] = [
    {
        "feature_name": "一键式升级",
        "description": "one_click_upgrade",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
        ],
    },
    {
        "feature_name": "一键式回退",
        "description": "one_click_rollback",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
        ],
    },
    {
        "feature_name": "daisy升级",
        "description": "daisy_upgrade",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
            r".*daisy/daisy_docker_upgrade.*log",
        ],
    },
    {
        "feature_name": "daisy回退",
        "description": "daisy_rollback",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
            r".*daisy/daisy_docker_rollback.*log",
        ],
    },
    {
        "feature_name": "分组升级",
        "description": "workgroup_upgrade",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
        ],
    },
    {
        "feature_name": "分组回退",
        "description": "workgroup_rollback",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
        ],
    },
    {
        "feature_name": "分批升级",
        "description": "upgradegroup_upgrade",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
        ],
    },
    {
        "feature_name": "分批回退",
        "description": "upgradegroup_rollback",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
        ],
    },
    {
        "feature_name": "主机替换或者自愈",
        "description": "host_replace",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
        ],
    },
    {
        "feature_name": "部署或安装",
        "description": "silence_install",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_docker_init.*log",
            r".*daisyseed.*log",
            r".*calla/api.*log",
            r".*/node_check/node_post_os_check.*log",
        ],
    },
    {
        "feature_name": "扩容",
        "description": "scale_out",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
            r".*ironic/pxe_install.log",
        ],
    },
    {
        "feature_name": "缩容或者清理",
        "description": "scale_in",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
        ],
    },
    {
        "feature_name": "改配",
        "description": "reconfig",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
            r".*calla/api.*log",
        ],
    },
    {
        "feature_name": "前端或界面或登录",
        "description": "frontend",
        "log_patterns": [
            r".*horizon/horizon.*log",
        ],
    },
    {
        "feature_name": "一键式扩容",
        "description": "one_click_scale_out",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
            r".*ironic/pxe_install.log",
            r".*/node_check/node_post_os_check.*log",
        ],
    },
    {
        "feature_name": "主机管理或主机发现",
        "description": "host_manage",
        "log_patterns": [
            r".*daisy/api.*log",
            r".*daisy/daisy_daemon.*log",
            r".*ironic/pxe_install.log",
        ],
    },
    {
        "feature_name": "版本管理",
        "description": "version_manage",
        "log_patterns": [
            r".*daisy/api.*log",
        ],
    },
    {
        "feature_name": "兜底升级",
        "description": "fallback_upgrade",
        "log_patterns": [
            r".*daisy/manual_upgrade_common_service.*log",
        ],
    },
    {
        "feature_name": "兜底回退",
        "description": "fallback_rollback",
        "log_patterns": [
            r".*daisy/roll_back_common_service.*log",
        ],
    },
    {
        "feature_name": "安全加固或增强",
        "description": "security_hardening",
        "log_patterns": [
            r".*daisy/modify_system_security_mode.*log",
        ],
    },
    {
        "feature_name": "T2T检查",
        "description": "t2t_check",
        "log_patterns": [
            r".*t2t-checker/t2t-checker.*log",
            r".*t2t-checker/check-result/.*\.txt$",
        ],
    },
]

LOG_TYPES = [
    "daisy_daemon.log",
    "daisy_docker_upgrade.log",
    "daisy_docker_rollback.log",
    "daisy_docker_init.log",
    "daisyseed.log",
    "start_deploy.log",
    "prepare_daisyseed.log",
    "pxe_install.log",
    "calla.log",
    "horizon.log",
    "t2t-checker.log",
]


def _candidate_spans(text_lower: str, feature: dict[str, Any]) -> tuple[int, int] | None:
    names = [
        str(feature.get("feature_name", "")).lower(),
        str(feature.get("description", "")).lower(),
    ]
    for name in names:
        if name and name in text_lower:
            start = text_lower.find(name)
            return start, start + len(name)
    # “主机替换或者自愈”“前端或界面或登录”这类组合词拆开匹配。
    raw_name = str(feature.get("feature_name", ""))
    for keyword in raw_name.replace("或者", "|").replace("或", "|").split("|"):
        keyword = keyword.strip().lower()
        if keyword and keyword in text_lower:
            start = text_lower.find(keyword)
            return start, start + len(keyword)
    return None


def match_features(text: str) -> list[dict[str, Any]]:
    """按最长匹配、位置不重叠的规则返回命中的 feature。"""

    text_lower = (text or "").lower()
    if not text_lower.strip():
        return []
    ordered = sorted(
        DAISY_FEATURE_LOGS,
        key=lambda f: max(
            len(str(f.get("feature_name", ""))),
            len(str(f.get("description", ""))),
        ),
        reverse=True,
    )
    occupied: set[int] = set()
    matched: list[tuple[int, dict[str, Any]]] = []
    for feature in ordered:
        span = _candidate_spans(text_lower, feature)
        if span is None:
            continue
        start, end = span
        positions = set(range(start, end))
        if positions & occupied:
            continue
        occupied.update(positions)
        matched.append((end - start, feature))
    matched.sort(key=lambda item: item[0], reverse=True)
    return [feature for _, feature in matched]


def patterns_for_features(features: list[dict[str, Any]]) -> list[str]:
    patterns: list[str] = []
    for feature in features:
        for pattern in feature.get("log_patterns", []):
            if pattern not in patterns:
                patterns.append(pattern)
    return patterns
