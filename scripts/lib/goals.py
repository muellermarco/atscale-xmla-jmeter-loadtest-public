"""Result goals for a load test stage: parse LOADTEST_GOALS and check samples against them.

Purpose
    The customer states what a good result is, for example
        LOADTEST_GOALS=p95<=5s, p99<=15s, median<=2s, errors<=1%, qpm>=200
    and a stage can override single goals:
        LOADTEST_GOALS_100U=p95<=8s
    build-report.py checks every goal on all samples of the stage (PASS or
    FAIL), and also counts how many distinct queries meet each latency goal.

Inputs
    goal text (str), samples (list of dicts with elapsed ms, success,
    timestamp_ms, label, target).

Outputs
    parse_goals() -> list[Goal]; evaluate() -> dict with rows and a verdict.

Run
    Imported by scripts/5-report/build-report.py and scripts/loadtest.py.
    python3 scripts/lib/goals.py "p95<=5s, errors<=1%"   prints the parsed goals.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass

LATENCY_METRICS = {"median": 50.0, "p50": 50.0, "p90": 90.0, "p95": 95.0, "p99": 99.0, "max": 100.0}
METRICS = (*LATENCY_METRICS, "errors", "qpm")
_GOAL = re.compile(r"^\s*([a-z0-9]+)\s*(<=|>=|<|>)\s*([0-9]+(?:\.[0-9]+)?)\s*(ms|s|%)?\s*$", re.I)
# Inline sampler labels start "Q07 MDX 1a2b3c4d - Label: ...": that prefix names one query.
_QUERY_KEY = re.compile(r"^(Q\d+ \S+ \S+)")
STAGE_TOKEN = re.compile(r"^loadtest-(\d+)u(-burst)?$")
OFFENDERS = 5


@dataclass(frozen=True)
class Goal:
    metric: str     # median, p90, p95, p99, max, errors, qpm
    op: str         # <=, >=, <, >
    value: float    # ms for latency, percent for errors, queries per minute for qpm
    text: str       # as the customer wrote it, normalised

    def met(self, observed: float | None) -> bool:
        if observed is None:
            return False
        return {"<=": observed <= self.value, "<": observed < self.value,
                ">=": observed >= self.value, ">": observed > self.value}[self.op]


def _goal(part: str) -> Goal:
    m = _GOAL.match(part)
    if not m:
        raise ValueError(f"goal {part!r}: write it as <metric><op><number>[unit], e.g. p95<=5s, errors<=1%, qpm>=200")
    metric, op, number, unit = m.group(1).lower(), m.group(2), float(m.group(3)), (m.group(4) or "").lower()
    if metric == "p50":
        metric = "median"
    if metric not in METRICS:
        raise ValueError(f"goal {part!r}: unknown metric {metric!r}; use one of {', '.join(sorted(set(METRICS) - {'p50'}))}")
    if metric in LATENCY_METRICS:
        if unit not in ("s", "ms"):
            raise ValueError(f"goal {part!r}: give a latency in s or ms, e.g. {metric}<=5s")
        value = number * 1000 if unit == "s" else number
        shown = f"{number:g}{unit}"
    elif metric == "errors":
        if unit not in ("%", ""):
            raise ValueError(f"goal {part!r}: give the error rate in %, e.g. errors<=1%")
        value, shown = number, f"{number:g}%"
    else:
        if unit:
            raise ValueError(f"goal {part!r}: qpm is a plain number of queries per minute, e.g. qpm>=200")
        value, shown = number, f"{number:g}"
    return Goal(metric, op, value, f"{metric}{op}{shown}")


def parse_goals(text: str | None) -> list[Goal]:
    """'p95<=5s, errors<=1%' -> goals. Empty text -> no goals. Raises ValueError on bad input."""
    goals: dict[str, Goal] = {}
    for part in (text or "").replace(";", ",").split(","):
        if part.strip():
            g = _goal(part)
            goals[f"{g.metric}{g.op[0]}"] = g  # a later goal for the same metric and direction wins
    return list(goals.values())


def stage_token(stage_id: str) -> str:
    """'loadtest-100u' -> '100U', 'loadtest-100u-burst' -> '100B', other ids -> upper-cased id."""
    m = STAGE_TOKEN.match(stage_id or "")
    if not m:
        return re.sub(r"[^A-Z0-9]+", "_", (stage_id or "").upper()).strip("_")
    return f"{m.group(1)}{'B' if m.group(2) else 'U'}"


def goals_for_stage(stage_id: str, environ: dict | None = None) -> tuple[list[Goal], str]:
    """LOADTEST_GOALS with LOADTEST_GOALS_<STAGE> on top. Returns (goals, description of the source)."""
    env = os.environ if environ is None else environ
    base = parse_goals(env.get("LOADTEST_GOALS", ""))
    key = f"LOADTEST_GOALS_{stage_token(stage_id)}"
    override = parse_goals(env.get(key, ""))
    if not override:
        return base, "LOADTEST_GOALS" if base else ""
    merged = {f"{g.metric}{g.op[0]}": g for g in base}
    merged.update({f"{g.metric}{g.op[0]}": g for g in override})
    return list(merged.values()), f"LOADTEST_GOALS + {key}"


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(pct / 100 * (len(s) - 1))))
    return s[k]


def observe(goal: Goal, samples: list[dict]) -> float | None:
    """The stage's value for the goal's metric: ms, percent or queries per minute."""
    if not samples:
        return None
    if goal.metric in LATENCY_METRICS:
        return _percentile([s["elapsed"] for s in samples], LATENCY_METRICS[goal.metric])
    if goal.metric == "errors":
        return 100.0 * sum(1 for s in samples if not s["success"]) / len(samples)
    start = min(s["timestamp_ms"] for s in samples)
    end = max(s["timestamp_ms"] + s["elapsed"] for s in samples)
    minutes = (end - start) / 60000.0
    return sum(1 for s in samples if s["success"]) / minutes if minutes > 0 else None


def fmt_observed(goal: Goal, value: float | None) -> str:
    if value is None:
        return "n/a"
    if goal.metric in LATENCY_METRICS:
        return f"{value / 1000:.2f}s"
    if goal.metric == "errors":
        return f"{value:.2f}%"
    return f"{value:.1f}"


def query_key(label: str) -> str:
    """The query a sample belongs to (Q07 MDX 1a2b3c4d), or '' for CSV-driven plans."""
    m = _QUERY_KEY.match(label or "")
    return m.group(1) if m else ""


def per_query(goal: Goal, samples: list[dict]) -> dict | None:
    """How many distinct queries meet a latency goal on their own samples, and the slowest ones."""
    if goal.metric not in LATENCY_METRICS:
        return None
    by_query: dict[str, list[float]] = {}
    for s in samples:
        key = query_key(s.get("label", ""))
        if key:
            by_query.setdefault(key, []).append(s["elapsed"])
    if not by_query:
        return None
    values = {k: _percentile(v, LATENCY_METRICS[goal.metric]) for k, v in by_query.items()}
    failing = sorted(((v, k) for k, v in values.items() if not goal.met(v)), reverse=True)
    return {"queries": len(values), "meeting": len(values) - len(failing),
            "slowest": [{"query": k, "value_ms": round(v)} for v, k in failing[:OFFENDERS]]}


def evaluate(goals: list[Goal], samples: list[dict]) -> dict:
    """Rows of goal, observed, status for all samples, plus the per-query count."""
    rows = []
    for g in goals:
        value = observe(g, samples)
        rows.append({"goal": g.text, "metric": g.metric, "observed": value,
                     "observed_text": fmt_observed(g, value), "met": g.met(value),
                     "per_query": per_query(g, samples)})
    return {"rows": rows, "passed": bool(rows) and all(r["met"] for r in rows)}


def evaluate_by_target(goals: list[Goal], samples: list[dict]) -> list[dict]:
    """The verdict per catalog/model target; [] for a run with fewer than two targets."""
    targets = sorted({s["target"] for s in samples if s.get("target")})
    if len(targets) < 2:
        return []
    out = []
    for t in targets:
        result = evaluate(goals, [s for s in samples if s.get("target") == t])
        out.append({"catalog": t[0], "model": t[1], "passed": result["passed"],
                    "rows": [{k: r[k] for k in ("goal", "observed_text", "met")} for r in result["rows"]]})
    return out


if __name__ == "__main__":
    try:
        for parsed in parse_goals(" ".join(sys.argv[1:])):
            print(parsed.text)
    except ValueError as exc:
        sys.exit(str(exc))
