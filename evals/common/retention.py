"""评测产物保留策略：run 目录会过期，趋势写进轻量账本。

一次全量评测的副本目录约几百 KB（含日志与产物），一天跑几次就会堆起来。业界
通行做法是「重物过期、指标留存」：CI 的 artifacts 有 retention-days（GitHub
Actions 默认 90 天）、MLflow 用 `gc` 清空已删除 run 的产物、pytest-html 直接
覆盖报告。这里采用同一套思路：

* 目录：只保留最近 ``keep`` 次（默认 5）且不超过 ``max_age_days`` 天（默认 30）；
* 指标：每次跑的 pass/steps/token 追加到 ``evals/history.jsonl``，删目录不丢趋势；
* ``keep=0`` 表示只留账本、跑完即删，适合 CI 里不想留任何产物；
* 计数规则下最新的一两次天然不会被删（``index < len-keep``），所以常规配置不会
  把刚跑完的副本清掉。

目录名形如 ``20261213-151920`` / ``20261213-151920-replay`` / ``20261213-151920-fl``，按名字排序即时间序，
所以不依赖 mtime（拷来拷去也不会乱）。解析不了名字的目录一律不动。
"""

from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNS_DIR = ROOT / "evals" / "runs"
HISTORY = ROOT / "evals" / "history.jsonl"
REPLAY_SUFFIX = "-replay"
FL_SUFFIX = "-fl"
RUN_SUFFIXES = {"eval": "", "replay": REPLAY_SUFFIX, "fl": FL_SUFFIX}


def _strip_suffix(name: str) -> str:
    for suffix in (REPLAY_SUFFIX, FL_SUFFIX):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def parse_stamp(name: str) -> datetime | None:
    """从目录名解析时间戳；不是本 runner 生成的目录返回 None。"""
    stem = _strip_suffix(name)
    parts = stem.split("-")
    offset = 0
    if len(parts) == 3 and parts[2].isdigit():
        stem = "-".join(parts[:2])
        offset = int(parts[2])
    elif len(parts) != 2:
        return None
    try:
        stamp = datetime.strptime(stem, "%Y%m%d-%H%M%S")
    except ValueError:
        return None
    return stamp + timedelta(microseconds=offset)


def create_run_root(runs_dir: Path, *, kind: str = "eval") -> Path:
    """原子地创建本次运行的目录；同一秒内多次运行用数字后缀避让。"""
    suffix = RUN_SUFFIXES.get(kind, "")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    runs_dir.mkdir(parents=True, exist_ok=True)
    for index in range(1000):
        name = f"{stamp}{suffix}" if index == 0 else f"{stamp}-{index}{suffix}"
        path = runs_dir / name
        try:
            path.mkdir()
            return path
        except FileExistsError:
            continue
    raise RuntimeError(f"无法为 {runs_dir} 创建唯一 run 目录")


def kind_of(name: str) -> str:
    if name.endswith(REPLAY_SUFFIX):
        return "replay"
    if name.endswith(FL_SUFFIX):
        return "fl"
    return "eval"


def append_history(record: dict) -> None:
    """追加一行趋势记录；history.jsonl 只是账本，坏了不影响评测。"""
    record = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), **record}
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    with HISTORY.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def prune(keep: int = 5, max_age_days: float | None = 30.0,
          kind: str = "eval", runs_dir: Path | None = None) -> list[str]:
    """删除过期的 run 目录，返回被删目录名（按旧到新）。"""
    base = runs_dir or RUNS_DIR
    if keep is None and max_age_days is None:
        return []
    if not base.is_dir():
        return []

    dirs: list[tuple[datetime, Path]] = []
    for path in base.iterdir():
        if not path.is_dir() or kind_of(path.name) != kind:
            continue
        stamp = parse_stamp(path.name)
        if stamp is not None:
            dirs.append((stamp, path))
    dirs.sort(key=lambda item: item[0])

    cutoff = None
    if max_age_days is not None:
        cutoff = datetime.now() - timedelta(days=float(max_age_days))

    deleted: list[str] = []
    # 从旧到新看：超出条数或超过时限的删掉。
    for index, (stamp, path) in enumerate(dirs):
        too_many = keep is not None and index < len(dirs) - int(keep)
        too_old = cutoff is not None and stamp < cutoff
        if not (too_many or too_old):
            continue
        shutil.rmtree(path, ignore_errors=True)
        deleted.append(path.name)
    return deleted


def summary_line(deleted: list[str], keep: int | None,
                 max_age_days: float | None) -> str:
    if not deleted:
        return ""
    if keep == 0:
        policy = "跑完即删"
    else:
        parts = []
        if keep is not None:
            parts.append(f"最近 {keep} 次")
        if max_age_days is not None:
            parts.append(f"{max_age_days:g} 天内")
        policy = "/".join(parts)
    return (f"历史清理：保留{policy}，删除 {len(deleted)} 个旧目录"
            f"（趋势见 evals/history.jsonl）")
