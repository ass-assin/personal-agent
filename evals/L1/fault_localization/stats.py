"""故障定界 A/B 统计汇总。

输入是 run_case 产出的单次结果列表，输出：
* 按 case × arm 聚合的通过率（Wilson 95% 区间）与指标 mean/std；
* 按 arm 汇总的总体通过率与成本；
* 相对 baseline 的配对比较：通过率差、McNemar 精确检验 p 值、
  指标均值差的 bootstrap 95% 区间。

小样本下区间和 p 值只作参考，不能替代重复运行；默认按 case+run 编号配对。
"""

from __future__ import annotations

import math
import random
import statistics

METRICS = ("steps", "tool_calls", "tool_errors", "tokens_in",
           "tokens_out", "duration_s")


def _mean_std(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"mean": None, "std": None}
    mean = statistics.fmean(values)
    # 单次运行没有波动可言，不能用 0.0 冒充稳定。
    std = statistics.pstdev(values) if len(values) > 1 else None
    return {"mean": round(mean, 3),
            "std": round(std, 3) if std is not None else None}


def wilson_interval(successes: int, total: int, z: float = 1.96) -> dict:
    """二项比例的 Wilson 置信区间；total<=0 时返回 None。"""
    if total <= 0:
        return {"low": None, "high": None, "level": 0.95}
    p = successes / total
    denom = 1.0 + z * z / total
    center = (p + z * z / (2.0 * total)) / denom
    half = z * math.sqrt(p * (1.0 - p) / total + z * z / (4.0 * total * total)) / denom
    return {"low": round(max(0.0, center - half), 4),
            "high": round(min(1.0, center + half), 4),
            "level": 0.95}


def mcnemar_exact_p(baseline_only: int, arm_only: int) -> float:
    """配对二分类的 McNemar 精确检验（双侧二项）。"""
    n = baseline_only + arm_only
    if n == 0:
        return 1.0
    k = min(baseline_only, arm_only)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def bootstrap_mean_ci(values: list[float], *, samples: int = 2000,
                      seed: int = 0, level: float = 0.95) -> dict:
    """均值的 bootstrap 百分位区间；确定性 seed，单样本只给均值。"""
    if not values:
        return {"mean": None, "low": None, "high": None}
    mean = statistics.fmean(values)
    if len(values) == 1:
        return {"mean": round(mean, 3), "low": None, "high": None}
    rng = random.Random(seed)
    n = len(values)
    means = sorted(
        statistics.fmean(values[rng.randrange(n)] for _ in range(n))
        for _ in range(samples)
    )
    alpha = (1.0 - level) / 2.0
    low = means[int(alpha * (samples - 1))]
    high = means[int((1.0 - alpha) * (samples - 1))]
    return {"mean": round(mean, 3), "low": round(low, 3), "high": round(high, 3)}


def _check_summary(items: list[dict]) -> dict:
    result: dict[str, dict] = {}
    for item in items:
        for check in item.get("checks") or []:
            ctype = str(check.get("type") or "?")
            entry = result.setdefault(ctype, {"passed": 0, "total": 0})
            entry["total"] += 1
            if check.get("ok"):
                entry["passed"] += 1
    for entry in result.values():
        entry["pass_rate"] = round(entry["passed"] / entry["total"], 4)
    return dict(sorted(result.items()))


def _metric_values(items: list[dict], name: str) -> list[float]:
    values: list[float] = []
    for item in items:
        value = (item.get("metrics") or {}).get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            values.append(float(value))
    return values


def _group_row(items: list[dict]) -> dict:
    runs = len(items)
    passed = sum(1 for item in items if item.get("pass"))
    return {
        "runs": runs,
        "passed": passed,
        "pass_rate": round(passed / runs, 4) if runs else 0.0,
        "pass_rate_ci": wilson_interval(passed, runs),
        "checks": _check_summary(items),
        "metrics": {name: _mean_std(_metric_values(items, name))
                    for name in METRICS},
    }


def summarize_results(results: list[dict]) -> list[dict]:
    """按 case × arm 聚合多次运行。"""
    groups: dict[tuple[str, str], list[dict]] = {}
    for result in results:
        key = (str(result["case"]), str(result["arm"]))
        groups.setdefault(key, []).append(result)
    rows: list[dict] = []
    for (case, arm), items in sorted(groups.items()):
        rows.append({"case": case, "arm": arm, **_group_row(items)})
    return rows


def summarize_arms(results: list[dict]) -> list[dict]:
    """按 arm 聚合所有 case 的运行。"""
    groups: dict[str, list[dict]] = {}
    for result in results:
        groups.setdefault(str(result["arm"]), []).append(result)
    rows: list[dict] = []
    for arm, items in sorted(groups.items()):
        cases = sorted({str(item["case"]) for item in items})
        rows.append({"arm": arm, "cases": len(cases), **_group_row(items)})
    return rows


def _pair_block(pair_keys: list[tuple[str, int]],
                baseline: dict[tuple[str, int], dict],
                arm: dict[tuple[str, int], dict]) -> dict:
    n = len(pair_keys)
    both_passed = both_failed = baseline_only = arm_only = 0
    for key in pair_keys:
        base_pass = bool(baseline[key].get("pass"))
        arm_pass = bool(arm[key].get("pass"))
        if base_pass and arm_pass:
            both_passed += 1
        elif base_pass and not arm_pass:
            baseline_only += 1
        elif arm_pass and not base_pass:
            arm_only += 1
        else:
            both_failed += 1
    base_rate = sum(1 for key in pair_keys if baseline[key].get("pass")) / n
    arm_rate = sum(1 for key in pair_keys if arm[key].get("pass")) / n
    metric_diffs: dict[str, dict] = {}
    for name in METRICS:
        diffs: list[float] = []
        for key in pair_keys:
            base_val = (baseline[key].get("metrics") or {}).get(name)
            arm_val = (arm[key].get("metrics") or {}).get(name)
            if (isinstance(base_val, (int, float)) and not isinstance(base_val, bool)
                    and isinstance(arm_val, (int, float))
                    and not isinstance(arm_val, bool)):
                diffs.append(float(arm_val) - float(base_val))
        metric_diffs[name] = bootstrap_mean_ci(diffs)
    return {
        "paired_runs": n,
        "baseline_pass_rate": round(base_rate, 4),
        "arm_pass_rate": round(arm_rate, 4),
        "pass_rate_diff": round(arm_rate - base_rate, 4),
        "both_passed": both_passed,
        "both_failed": both_failed,
        "baseline_only_passed": baseline_only,
        "arm_only_passed": arm_only,
        "mcnemar_p": round(mcnemar_exact_p(baseline_only, arm_only), 4),
        "metric_diffs": metric_diffs,
    }


def paired_comparisons(results: list[dict], baseline_arm: str = "baseline",
                       *, seed: int = 0) -> list[dict]:
    """每个 arm 与 baseline 按 (case, run) 配对比较。"""
    del seed  # bootstrap 的 seed 固定在 bootstrap_mean_ci 内，保证可复现
    by_arm: dict[str, dict[tuple[str, int], dict]] = {}
    for result in results:
        arm = str(result["arm"])
        key = (str(result["case"]), int(result["run"]))
        by_arm.setdefault(arm, {})[key] = result
    if baseline_arm not in by_arm:
        return []
    baseline = by_arm[baseline_arm]
    comparisons: list[dict] = []
    for arm in sorted(by_arm):
        if arm == baseline_arm:
            continue
        arm_index = by_arm[arm]
        keys = sorted(set(baseline) & set(arm_index))
        if not keys:
            continue
        cases = sorted({case for case, _ in keys})
        case_blocks = []
        for case in cases:
            case_keys = [key for key in keys if key[0] == case]
            case_blocks.append({
                "case": case,
                **_pair_block(case_keys, baseline, arm_index),
            })
        comparisons.append({
            "arm": arm,
            "baseline": baseline_arm,
            "paired_runs": len(keys),
            "overall": _pair_block(keys, baseline, arm_index),
            "cases": case_blocks,
        })
    return comparisons


def build_summary(results: list[dict], baseline_arm: str = "baseline") -> dict:
    return {
        "by_case_arm": summarize_results(results),
        "by_arm": summarize_arms(results),
        "paired": paired_comparisons(results, baseline_arm),
    }


def _fmt_stat(stat: dict, digits: int = 2) -> str:
    mean = stat.get("mean")
    if mean is None:
        return "—"
    std = stat.get("std")
    if std is None:
        return f"{mean:.{digits}f}(n=1)"
    return f"{mean:.{digits}f}±{std:.{digits}f}"


def _fmt_ci(stat: dict) -> str:
    if stat.get("low") is None or stat.get("high") is None:
        return "—"
    return f"[{stat['low']:+.1f}, {stat['high']:+.1f}]"


def format_summary(summary: dict, baseline_arm: str = "baseline") -> str:
    lines = [
        "按 case × arm 汇总（std 为总体标准差，通过率括号内为 Wilson 95% 区间）：",
        "case                          arm            n  pass   rate(95%CI)                "
        "steps           tools           tokens_in          tokens_out         sec",
        "-" * 150,
    ]
    for row in summary.get("by_case_arm", []):
        ci = row["pass_rate_ci"]
        ci_text = ("—" if ci.get("low") is None
                   else f"[{ci['low']:.2f},{ci['high']:.2f}]")
        metrics = row["metrics"]
        lines.append(
            f"{row['case']:<28}  {row['arm']:<12} {row['runs']:>2}  "
            f"{row['passed']}/{row['runs']:<4} {row['pass_rate'] * 100:>5.1f}% "
            f"{ci_text:<12} "
            f"{_fmt_stat(metrics['steps'], 1):>14}  "
            f"{_fmt_stat(metrics['tool_calls'], 1):>14}  "
            f"{_fmt_stat(metrics['tokens_in'], 0):>18}  "
            f"{_fmt_stat(metrics['tokens_out'], 0):>18}  "
            f"{_fmt_stat(metrics['duration_s'], 1):>8}"
        )
    lines.append("")
    lines.append("按 arm 汇总：")
    lines.append(
        "arm            cases   n   pass   rate(95%CI)       steps           "
        "tokens_in          tokens_out         sec             tool_errors"
    )
    lines.append("-" * 140)
    for row in summary.get("by_arm", []):
        ci = row["pass_rate_ci"]
        ci_text = ("—" if ci.get("low") is None
                   else f"[{ci['low']:.2f},{ci['high']:.2f}]")
        metrics = row["metrics"]
        lines.append(
            f"{row['arm']:<12} {row['cases']:>5} {row['runs']:>4}  "
            f"{row['passed']}/{row['runs']:<4} {row['pass_rate'] * 100:>5.1f}% "
            f"{ci_text:<12} "
            f"{_fmt_stat(metrics['steps'], 1):>14}  "
            f"{_fmt_stat(metrics['tokens_in'], 0):>17}  "
            f"{_fmt_stat(metrics['tokens_out'], 0):>17}  "
            f"{_fmt_stat(metrics['duration_s'], 1):>8}  "
            f"{_fmt_stat(metrics['tool_errors'], 2):>16}"
        )
    paired = summary.get("paired") or []
    if paired:
        lines.append("")
        lines.append(f"相对 baseline={baseline_arm} 的配对比较（配对键=case+run）：")
        for comparison in paired:
            overall = comparison["overall"]
            diffs = overall["metric_diffs"]
            lines.append(
                f"- {comparison['arm']} vs {comparison['baseline']}："
                f"配对 {overall['paired_runs']} 次，通过率 "
                f"{overall['baseline_pass_rate'] * 100:.1f}% → "
                f"{overall['arm_pass_rate'] * 100:.1f}% "
                f"({overall['pass_rate_diff'] * 100:+.1f}pp)，"
                f"McNemar p={overall['mcnemar_p']:.3f}；"
                f"输入token Δ{_fmt_stat(diffs['tokens_in'], 0)} "
                f"CI{_fmt_ci(diffs['tokens_in'])}，"
                f"耗时 Δ{_fmt_stat(diffs['duration_s'], 1)}s "
                f"CI{_fmt_ci(diffs['duration_s'])}"
            )
        lines.append("注：小样本（每格 < 3 次）时 p 值与区间仅作参考，先补重复运行再下结论。")
    return "\n".join(lines)
