"""Stage list for `loadtest prepare`: LOADTEST_USERS -> stages CSV rows.

Purpose
    The customer lists the user counts to prepare, e.g. LOADTEST_USERS=1,10,30,100b.
    Each entry becomes one stage and one plan: "10" -> loadtest-10u-allqueries.jmx
    (10 users, 1 s ramp-up per user), "100b" -> loadtest-100u-burst.jmx (100
    users started within BURST_RAMP_SEC). 1 user is always included: it is the
    smoke test and the single-user baseline.

Inputs
    LOADTEST_USERS, LOADTEST_RAMP_SEC_PER_USER, LOADTEST_THINK_SEC (config/.env).

Outputs
    write_stages_csv() writes the CSV that generate-jmx.py --all-stages and
    build-report.py read.

Run
    Imported by scripts/loadtest.py.
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_USERS = "1,10,30,50,100,100b"
DEFAULT_RAMP_SEC_PER_USER = 1.0
DEFAULT_THINK_SEC = 0.75
BURST_RAMP_SEC = 3
MAX_USERS = 2000
_ENTRY = re.compile(r"^(\d+)\s*([ub]?)$", re.I)
COLUMNS = ["stage", "order", "users_min", "users_max", "ramp_up_sec", "hold_sec", "think_min_sec",
           "think_max_sec", "target_qpm_min", "target_qpm_max", "plan_file", "purpose"]


@dataclass(frozen=True)
class Stage:
    users: int
    burst: bool

    @property
    def name(self) -> str:
        """What the customer types: 10u, 100b."""
        return f"{self.users}{'b' if self.burst else 'u'}"

    @property
    def stage_id(self) -> str:
        return f"loadtest-{self.users}u{'-burst' if self.burst else ''}"

    @property
    def plan_file(self) -> str:
        return f"loadtest-{self.users}u-burst.jmx" if self.burst else f"loadtest-{self.users}u-allqueries.jmx"


def parse_users(text: str | None) -> list[Stage]:
    """'1,10,100b' -> stages, sorted, without duplicates, always with 1u. Raises ValueError."""
    stages = {Stage(1, False)}
    for part in (text or DEFAULT_USERS).split(","):
        part = part.strip()
        if not part:
            continue
        m = _ENTRY.match(part)
        if not m:
            raise ValueError(f"LOADTEST_USERS entry {part!r}: use a user count like 10, or 100b for a burst start")
        users = int(m.group(1))
        if not 1 <= users <= MAX_USERS:
            raise ValueError(f"LOADTEST_USERS entry {part!r}: users must be 1 to {MAX_USERS}")
        stages.add(Stage(users, m.group(2).lower() == "b"))
    return sorted(stages, key=lambda s: (s.users, s.burst))


def parse_stage_name(text: str) -> Stage:
    """'10u', '10', '100b' -> Stage. Raises ValueError."""
    m = _ENTRY.match((text or "").strip())
    if not m:
        raise ValueError(f"stage {text!r}: use a name like 1u, 10u or 100b")
    return Stage(int(m.group(1)), m.group(2).lower() == "b")


def _number(value: str | None, default: float, what: str) -> float:
    if value is None or not str(value).strip():
        return default
    try:
        number = float(value)
    except ValueError as exc:
        raise ValueError(f"{what} must be a number of seconds, got {value!r}") from exc
    if number < 0:
        raise ValueError(f"{what} must be 0 or more, got {value!r}")
    return number


def stage_rows(stages: list[Stage], ramp_per_user: str | None = None, think: str | None = None) -> list[dict]:
    per_user = _number(ramp_per_user, DEFAULT_RAMP_SEC_PER_USER, "LOADTEST_RAMP_SEC_PER_USER")
    pause = _number(think, DEFAULT_THINK_SEC, "LOADTEST_THINK_SEC")
    rows = []
    for order, st in enumerate(stages):
        ramp = BURST_RAMP_SEC if st.burst else max(1, round(st.users * per_user))
        start = f"all users start within {ramp}s" if st.burst else f"{ramp}s ramp-up"
        rows.append({
            "stage": st.stage_id, "order": order, "users_min": st.users, "users_max": st.users,
            "ramp_up_sec": ramp, "hold_sec": 0, "think_min_sec": pause, "think_max_sec": pause,
            "target_qpm_min": 0, "target_qpm_max": 0, "plan_file": st.plan_file,
            "purpose": f"{st.users} user{'s' if st.users != 1 else ''} x all queries each, {start}, {pause:g}s pause before each query",
        })
    return rows


def write_stages_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def prepared_stages(jmeter_dir: Path) -> list[dict]:
    """Rows of the set's stages.csv whose plan exists."""
    path = jmeter_dir / "stages.csv"
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if (jmeter_dir / (r.get("plan_file") or "")).is_file()]


def stage_name_of(row: dict) -> str:
    """The short name (10u, 100b) of a stages.csv row."""
    m = re.match(r"^loadtest-(\d+)u(-burst)?$", row.get("stage", ""))
    return f"{m.group(1)}{'b' if m.group(2) else 'u'}" if m else row.get("stage", "")
