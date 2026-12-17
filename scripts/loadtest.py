#!/usr/bin/env python3
"""loadtest: one command for the whole AtScale load test.

Purpose
    Wraps the numbered scripts (scripts/1-setup ... scripts/5-report) so a
    customer needs no script names and no options for the usual path:

        loadtest init              guided setup of config/.env
        loadtest check             preflight: tools, tokens, endpoints, one probe query per target
        loadtest export            export the query log into a new query set, plus review.csv
        loadtest sets              list the query sets;  loadtest use <set>  switches
        loadtest merge A B ...     combine query sets into one
        loadtest prepare           convert the kept queries and create one plan per stage
        loadtest smoke             run the 1-user stage
        loadtest run [<stage>]     run one stage (no stage: list them)
        loadtest report [<run>]    rebuild the report of an archived run
        loadtest share             zip the runs for AtScale, without query text or secrets
        loadtest status            where you are and what comes next

    The numbered scripts still work on their own; nothing here replaces them.

Inputs
    config/.env (created by `loadtest init`).

Run
    Windows: loadtest.bat <command>      macOS/Linux: ./loadtest.sh <command>
    Or: python3 scripts/loadtest.py <command>
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import _env  # noqa: E402
import _paths  # noqa: E402
import lt_check  # noqa: E402
import lt_common  # noqa: E402
import lt_init  # noqa: E402
import lt_run  # noqa: E402
import lt_sets  # noqa: E402
import lt_share  # noqa: E402
from lt_common import UserError, current_set, say  # noqa: E402


def _optional_set(name: str | None) -> _paths.QuerySet | None:
    try:
        return current_set(name)
    except UserError:
        return None


def cmd_init(a) -> int:
    lt_init.run_init(a.insecure)
    return 0


def cmd_check(a) -> int:
    qs = _optional_set(a.set)
    say(f"Checking {'query set ' + qs.name if qs else 'the setup (no query set yet)'}:")
    return 0 if lt_check.print_results(lt_check.run_checks(qs, a.insecure)) else 1


def cmd_export(a) -> int:
    passthrough = list(a.passthrough)
    for flag, value in (("--days", a.days), ("--start", a.start), ("--end", a.end), ("--model", a.models)):
        if value is not None:
            passthrough += [flag, str(value)]
    if a.insecure:
        passthrough.append("--insecure")
    lt_sets.export(a.name, a.replace, passthrough)
    return 0


def cmd_sets(_a) -> int:
    lt_sets.list_sets()
    return 0


def cmd_use(a) -> int:
    lt_sets.use(a.name)
    return 0


def cmd_merge(a) -> int:
    lt_sets.merge(a.sets, a.name, a.replace)
    return 0


def cmd_prepare(a) -> int:
    lt_run.prepare(current_set(a.set), a.users)
    return 0


def cmd_run(a) -> int:
    qs = current_set(a.set)
    if not a.stage:
        lt_run.list_stages(qs)
        return 0
    return lt_run.run_stage(qs, a.stage, mode=a.mode, timeout=a.timeout, skip_check=a.skip_check,
                            assume_yes=a.yes, strict=a.strict, insecure=a.insecure)


def cmd_smoke(a) -> int:
    a.stage = "1u"
    return cmd_run(a)


def cmd_report(a) -> int:
    lt_run.report(a.run)
    return 0


def cmd_share(a) -> int:
    if a.all:
        sets = [current_set(n) for n in _paths.existing_sets()]
        label = "all-sets"
    else:
        qs = current_set(a.set)
        sets, label = [qs], qs.name
    lt_share.share(sets, a.anonymize, label)
    return 0


def cmd_status(a) -> int:
    lt_sets.status(a.set)
    return 0


def _run_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--mode", choices=["cache", "nocache", "noaggs"], default="cache",
                   help="cache (default): query cache and aggregates on; nocache: no query cache; noaggs: every query goes to the warehouse")
    p.add_argument("--timeout", type=int, default=None, metavar="SEC", help="seconds before a query fails with a timeout (default 300)")
    p.add_argument("--skip-check", action="store_true", help="do not run the preflight check first")
    p.add_argument("--yes", action="store_true", help="no confirmation question for 50 users or more")
    p.add_argument("--strict", action="store_true", help=f"exit code {lt_run.EXIT_GOALS_MISSED} when a goal is missed (for scripts and CI)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="loadtest", description=__doc__.split("Inputs")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--set", help="query set for this command only (default: QUERY_SET in config/.env)")
    common.add_argument("--insecure", action="store_true", help="skip TLS certificate checks (self-signed demo instances only)")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.add_parser("init", parents=[common], help="guided setup of config/.env").set_defaults(func=cmd_init)
    sub.add_parser("check", parents=[common], help="preflight check").set_defaults(func=cmd_check)
    p = sub.add_parser("export", parents=[common], help="export the query log into a new query set")
    p.add_argument("--name", help="set name (default: date and time, e.g. 20261217-0930)")
    p.add_argument("--replace", action="store_true", help="export again into an existing set (keeps its review decisions)")
    p.add_argument("--days", type=float, help="days back from now (default 7)")
    p.add_argument("--start", help="window start, ISO UTC, e.g. 2026-12-01T00:00:00Z")
    p.add_argument("--end", help="window end, ISO UTC")
    p.add_argument("--models", help="models to export (default ATSCALE_TABLE)")
    p.add_argument("passthrough", nargs=argparse.REMAINDER, help="after --: more options for scripts/1-setup/export-queries.py")
    p.set_defaults(func=cmd_export)
    sub.add_parser("sets", parents=[common], help="list the query sets").set_defaults(func=cmd_sets)
    p = sub.add_parser("use", parents=[common], help="make a query set the current one")
    p.add_argument("name")
    p.set_defaults(func=cmd_use)
    p = sub.add_parser("merge", parents=[common], help="combine query sets into a new one")
    p.add_argument("sets", nargs="+")
    p.add_argument("--name", help="name of the new set (default merged-<date-time>)")
    p.add_argument("--replace", action="store_true")
    p.set_defaults(func=cmd_merge)
    p = sub.add_parser("prepare", parents=[common], help="convert the kept queries and create the stage plans")
    p.add_argument("--users", help="stages for this run only, e.g. 1,10,100b (default LOADTEST_USERS)")
    p.set_defaults(func=cmd_prepare)
    p = sub.add_parser("smoke", parents=[common], help="run the 1-user stage")
    _run_options(p)
    p.set_defaults(func=cmd_smoke)
    p = sub.add_parser("run", parents=[common], help="run one stage; without a stage, list them")
    p.add_argument("stage", nargs="?", help="e.g. 1u, 10u, 100b")
    _run_options(p)
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("report", parents=[common], help="rebuild the report of an archived run")
    p.add_argument("run", nargs="?", help="run folder (default: the latest run)")
    p.set_defaults(func=cmd_report)
    p = sub.add_parser("share", parents=[common], help="zip the runs to send to AtScale")
    p.add_argument("--all", action="store_true", help="all query sets")
    p.add_argument("--anonymize", action="store_true", help="replace catalog and model names")
    p.set_defaults(func=cmd_share)
    sub.add_parser("status", parents=[common], help="where you are and what comes next").set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    _env.load_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    if getattr(args, "passthrough", None) and args.passthrough[:1] == ["--"]:
        args.passthrough = args.passthrough[1:]
    try:
        return args.func(args)
    except UserError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
