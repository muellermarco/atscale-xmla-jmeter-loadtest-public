"""Tests for the customer workflow: scripts/loadtest.py and its lt_*.py modules.

Purpose
    Check goals, stage lists, the review file, query set merge, config/.env
    editing, the share bundle, the preflight helpers, the query timeout in
    the plans and the goals verdict in the report.
Inputs
    In-memory records and temporary folders. No AtScale instance, no JMeter.
    Nothing in the repository (config/.env, queries/, results-archive/) is
    read or changed: every test that writes points the modules at a
    temporary folder.
Run
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import contextlib
import csv
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))
sys.path.insert(0, str(REPO / "scripts"))

import _paths  # noqa: E402
import goals  # noqa: E402
import lt_check  # noqa: E402
import lt_common  # noqa: E402
import lt_init  # noqa: E402
import lt_review  # noqa: E402
import lt_run  # noqa: E402
import lt_sets  # noqa: E402
import lt_share  # noqa: E402
import lt_stages  # noqa: E402
import pgwire  # noqa: E402
import loadtest  # noqa: E402


def load(rel_path: str, name: str):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, REPO / rel_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


gen = load("scripts/3-generate/generate-jmx.py", "generate_jmx")
report = load("scripts/5-report/build-report.py", "build_report")
process = load("scripts/5-report/process-results.py", "process_results")


def sample(elapsed, success=True, label="Q01 MDX aaaaaaaa - Label: x", ts=0.0, target=None, stage="loadtest-10u"):
    return {"elapsed": float(elapsed), "success": success, "label": label, "timestamp_ms": ts,
            "target": target, "stage": stage}


def record(rec_id, sql="SELECT 1", weight=1, catalog="Cat A", model="m1"):
    return {"id": rec_id, "sql": sql, "language": "MDX", "catalogId": "c", "catalogName": catalog,
            "modelId": "m", "modelName": model, "weight": weight}


@contextlib.contextmanager
def quiet():
    with contextlib.redirect_stdout(io.StringIO()):
        yield


@contextlib.contextmanager
def sandbox():
    """Point query sets, config/.env and the archive at a temporary folder."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env_file = root / "config" / ".env"
        patches = [
            mock.patch.object(_paths, "EXTRACTED_ROOT", root / "queries" / "1-extracted"),
            mock.patch.object(_paths, "CONVERTED_ROOT", root / "queries" / "2-converted"),
            mock.patch.object(_paths, "JMETER_ROOT", root / "queries" / "3-ready" / "jmeter"),
            mock.patch.object(_paths, "POSTMAN_ROOT", root / "queries" / "3-ready" / "postman"),
            mock.patch.object(lt_common, "ENV_PATH", env_file),
            mock.patch.object(lt_common, "ENV_EXAMPLE", root / "missing.example"),
            mock.patch.object(lt_sets, "ARCHIVE_DIR", root / "results-archive"),
            mock.patch.object(lt_share, "SHARE_DIR", root / "share"),
            mock.patch.dict(os.environ, {"QUERY_SET": ""}),
        ]
        for p in patches:
            p.start()
        try:
            yield root
        finally:
            for p in reversed(patches):
                p.stop()


def make_set(root: Path, name: str, records: list[dict], window=("2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z")):
    d = root / "queries" / "1-extracted" / name
    d.mkdir(parents=True)
    (d / "export.json").write_text(json.dumps(records))
    (d / "set.json").write_text(json.dumps({"set": name, "window": {"start": window[0], "end": window[1]},
                                            "records": len(records),
                                            "targets": [{"catalog": "Cat A", "model": "m1"}]}))
    return _paths.query_set(name)


class Goals(unittest.TestCase):
    def test_parse_units_and_names(self):
        parsed = goals.parse_goals("p95<=5s, p99 <= 1500ms, median<=2s, errors<=1%, qpm>=200")
        self.assertEqual([g.text for g in parsed], ["p95<=5s", "p99<=1500ms", "median<=2s", "errors<=1%", "qpm>=200"])
        self.assertEqual(parsed[0].value, 5000)
        self.assertEqual(parsed[1].value, 1500)

    def test_parse_errors(self):
        for bad in ("p95<=5", "p42<=5s", "errors<=1s", "qpm>=200s", "p95 = 5s"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                goals.parse_goals(bad)
        self.assertEqual(goals.parse_goals(""), [])

    def test_stage_override(self):
        environ = {"LOADTEST_GOALS": "p95<=5s, errors<=1%", "LOADTEST_GOALS_100U": "p95<=8s"}
        merged, source = goals.goals_for_stage("loadtest-100u", environ)
        self.assertEqual(sorted(g.text for g in merged), ["errors<=1%", "p95<=8s"])
        self.assertIn("LOADTEST_GOALS_100U", source)
        burst, _ = goals.goals_for_stage("loadtest-100u-burst", environ)
        self.assertIn("p95<=5s", [g.text for g in burst])
        self.assertEqual(goals.stage_token("loadtest-100u-burst"), "100B")

    def test_evaluate_and_per_query(self):
        samples = [sample(1000, label=f"Q01 MDX aaaaaaaa - x", ts=i * 1000) for i in range(10)]
        samples += [sample(9000, label="Q02 DAX bbbbbbbb - x", ts=11000 + i) for i in range(2)]
        samples.append(sample(100, success=False, label="Q03 MDX cccccccc - x", ts=12000))
        result = goals.evaluate(goals.parse_goals("p95<=5s, errors<=10%"), samples)
        p95, errors = result["rows"]
        self.assertFalse(p95["met"])
        self.assertEqual(p95["per_query"]["queries"], 3)
        self.assertEqual(p95["per_query"]["meeting"], 2)
        self.assertEqual(p95["per_query"]["slowest"][0]["query"], "Q02 DAX bbbbbbbb")
        self.assertTrue(errors["met"])
        self.assertFalse(result["passed"])

    def test_by_target(self):
        samples = [sample(100, target=("A", "m1")), sample(9000, target=("B", "m2"))]
        rows = goals.evaluate_by_target(goals.parse_goals("p95<=5s"), samples)
        self.assertEqual([(r["catalog"], r["passed"]) for r in rows], [("A", True), ("B", False)])
        self.assertEqual(goals.evaluate_by_target(goals.parse_goals("p95<=5s"), samples[:1]), [])


class Stages(unittest.TestCase):
    def test_parse_users_always_has_1u(self):
        stages = lt_stages.parse_users("100b, 10,30,10")
        self.assertEqual([s.name for s in stages], ["1u", "10u", "30u", "100b"])
        self.assertEqual(stages[-1].plan_file, "loadtest-100u-burst.jmx")
        self.assertEqual(stages[1].stage_id, "loadtest-10u")

    def test_default_and_errors(self):
        self.assertEqual([s.name for s in lt_stages.parse_users("")], ["1u", "10u", "30u", "50u", "100u", "100b"])
        for bad in ("ten", "0", "5000", "10x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                lt_stages.parse_users(bad)

    def test_rows(self):
        rows = lt_stages.stage_rows(lt_stages.parse_users("10,100b"), "0.5", "1")
        by_stage = {r["stage"]: r for r in rows}
        self.assertEqual(by_stage["loadtest-10u"]["ramp_up_sec"], 5)
        self.assertEqual(by_stage["loadtest-100u-burst"]["ramp_up_sec"], lt_stages.BURST_RAMP_SEC)
        self.assertEqual(by_stage["loadtest-1u"]["think_min_sec"], 1.0)
        with self.assertRaises(ValueError):
            lt_stages.stage_rows([], "-1", None)

    def test_parse_stage_name(self):
        self.assertEqual(lt_stages.parse_stage_name("10").stage_id, "loadtest-10u")
        self.assertEqual(lt_stages.parse_stage_name("100B").stage_id, "loadtest-100u-burst")
        with self.assertRaises(ValueError):
            lt_stages.parse_stage_name("big")


class Review(unittest.TestCase):
    def test_premark(self):
        recs = [record("a", weight=9), record("b", sql="/* issued by AtScale MCP run_query */ SELECT", weight=9),
                record("c", sql='SELECT * FROM "x"."y" LIMIT 1', weight=3), record("d", weight=1)]
        reasons = lt_review.premark(recs)
        self.assertEqual(set(reasons), {"b", "c", "d"})
        self.assertNotIn("d", lt_review.premark([record("d", weight=1), record("e", weight=4)]))

    def test_write_precedence_and_counts(self):
        recs = [record("a", weight=9), record("b", weight=1), record("c", weight=5)]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "review.csv"
            carried = {("a", "cat a", "m1"): True, ("c", "cat a", "m1"): False, ("b", "other", "m9"): True}
            counts = lt_review.write_review(path, recs, earlier={"a": False}, carried=carried)
            self.assertEqual(lt_review.read_decisions(path), {"a": False, "b": False, "c": False})
            self.assertEqual((counts["kept_decision"], counts["carried"], counts["new"], counts["premarked_no"]), (1, 1, 1, 1))
            self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_read_excel_variants(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "review.csv"
            path.write_bytes("keep;id;catalog\r\nNein;a;Zürich\r\nja;b;x\r\n".encode("cp1252"))
            self.assertEqual(lt_review.read_decisions(path), {"a": False, "b": True})
            path.write_text("keep,id\nmaybe,a\n")
            with self.assertRaises(ValueError):
                lt_review.read_decisions(path)

    def test_apply_keeps_undecided(self):
        kept, dropped = lt_review.apply([record("a"), record("b")], {"a": False})
        self.assertEqual(([r["id"] for r in kept], dropped), (["b"], 1))

    def test_decisions_from_other_sets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, keep in (("old", "no"), ("new", "yes"), ("self", "no")):
                (root / name).mkdir()
                (root / name / "review.csv").write_text(f"keep,id\n{keep},a\n")
            os.utime(root / "old" / "review.csv", (1, 1))
            self.assertEqual(lt_review.decisions_from_other_sets(root, exclude="self"), {("a", "", ""): True})


class EnvFile(unittest.TestCase):
    def test_update_keeps_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("# comment\nQUERY_SET=old\n# KEY=commented\nOTHER=x\n")
            with mock.patch.dict(os.environ, {}):
                lt_common.update_env_file({"QUERY_SET": "new", "KEY": "v w"}, path)
            self.assertEqual(path.read_text(), "# comment\nQUERY_SET=new\n# KEY=commented\nOTHER=x\n\nKEY=v w\n")
            self.assertEqual(lt_common.read_env_file(path)["KEY"], "v w")
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_mask(self):
        self.assertEqual(lt_common.mask("ATSCALE_API_TOKEN", "abcdef"), "<6 characters>")
        self.assertEqual(lt_common.mask("XMLA_ENDPOINT", "https://h/engine/xmla/tok123"), "https://h/engine/xmla/<token>")
        self.assertEqual(lt_common.mask("ATSCALE_TABLE", "m1"), "m1")


class Sets(unittest.TestCase):
    def test_merge(self):
        with sandbox() as root, quiet():
            a = make_set(root, "a", [record("q1", weight=3), record("q2", weight=1)], ("2026-12-01T00:00:00Z", "2026-12-03T00:00:00Z"))
            make_set(root, "b", [record("q1", weight=2), record("q3", weight=4)], ("2026-12-02T00:00:00Z", "2026-12-05T00:00:00Z"))
            (a.extracted / "review.csv").write_text("keep,id\nno,q2\nyes,q1\n")
            lt_sets.merge(["a", "b"], "ab", replace=False)
            merged = {r["id"]: r["weight"] for r in json.loads((root / "queries/1-extracted/ab/export.json").read_text())}
            self.assertEqual(merged, {"q1": 5, "q2": 1, "q3": 4})
            info = json.loads((root / "queries/1-extracted/ab/set.json").read_text())
            self.assertEqual(info["window"], {"start": "2026-12-01T00:00:00Z", "end": "2026-12-05T00:00:00Z"})
            self.assertEqual(lt_review.read_decisions(root / "queries/1-extracted/ab/review.csv"), {"q1": True, "q2": False, "q3": True})
            self.assertIn("QUERY_SET=ab", (root / "config/.env").read_text())
            with self.assertRaises(lt_common.UserError):
                lt_sets.merge(["a", "b"], "ab", replace=False)

    def test_merge_keeps_targets_apart(self):
        with sandbox() as root, quiet():
            make_set(root, "a", [record("q1", weight=3, catalog="Cat A", model="m1")])
            b = make_set(root, "b", [record("q1", weight=2, catalog="Cat B", model="m2")])
            (b.extracted / "review.csv").write_text("keep,id,catalog,model\nno,q1,Cat B,m2\n")
            lt_sets.merge(["a", "b"], "ab", replace=False)
            merged = json.loads((root / "queries/1-extracted/ab/export.json").read_text())
            self.assertEqual(sorted((r["catalogName"], r["weight"]) for r in merged), [("Cat A", 3), ("Cat B", 2)])
            self.assertEqual(len({r["id"][:8] for r in merged}), 2)
            rows = lt_review.read_rows(root / "queries/1-extracted/ab/review.csv")
            self.assertEqual({(c, keep) for keep, c, _m in rows.values()}, {("Cat A", True), ("Cat B", False)})

    def test_bad_keep_value_is_a_user_error(self):
        with sandbox() as root, quiet():
            a = make_set(root, "a", [record("q1")])
            make_set(root, "b", [record("q2")])
            (a.extracted / "review.csv").write_text("keep,id\nmaybe,q1\n")
            with self.assertRaises(lt_common.UserError):
                lt_sets.merge(["a", "b"], "ab", replace=False)

    def test_export_refuses_existing_set(self):
        with sandbox() as root, quiet():
            make_set(root, "x", [record("q1")])
            with self.assertRaises(lt_common.UserError):
                lt_sets.export("x", replace=False, passthrough=[])

    def test_runs_of(self):
        with sandbox() as root:
            for folder, info in (("20261201-1000_x_plan", {"query_set": "x"}), ("20261201-1100_y_plan", {"query_set": "y"}),
                                 ("20261201-0900_x_old", {})):
                (root / "results-archive" / folder).mkdir(parents=True)
                (root / "results-archive" / folder / "run-info.json").write_text(json.dumps(info))
            self.assertEqual([p.name for p in lt_sets.runs_of("x")], ["20261201-0900_x_old", "20261201-1000_x_plan"])


class Share(unittest.TestCase):
    def test_strip_and_run_window(self):
        rec = {"queryId": "1", "queryText": "SELECT secret", "phases": [{"name": "p", "sql": "x", "ms": 3}]}
        self.assertEqual(lt_share._strip_text(rec), {"queryId": "1", "phases": [{"name": "p", "ms": 3}]})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run-window.json"
            path.write_text(json.dumps({"start": "s", "xmla_endpoint": "https://h:443/engine/xmla/<token>"}))
            self.assertEqual(json.loads(lt_share._run_window(path)), {"start": "s", "xmla_host": "https://h:443"})

    def test_secret_scan(self):
        with mock.patch.dict(os.environ, {"ATSCALE_API_TOKEN": "tok-1234567890", "XMLA_ENDPOINT": "https://h/engine/xmla/xmlatok999"}):
            lt_share._scan([("a.md", b"clean")])
            for leaked in (b"Bearer tok-1234567890", b"/xmla/xmlatok999"):
                with self.subTest(leaked=leaked), self.assertRaises(lt_common.UserError):
                    lt_share._scan([("a.md", leaked)])

    def test_bundle(self):
        with sandbox() as root, quiet():
            qs = make_set(root, "s", [record("q1")])
            run_dir = root / "results-archive" / "20261201-1000_s_plan"
            (run_dir / "jmeter-dashboard").mkdir(parents=True)
            (run_dir / "run-info.json").write_text(json.dumps({"query_set": "s", "model": "m1"}))
            (run_dir / "summary-report.md").write_text("Cat A / m1")
            (run_dir / "jmeter-dashboard" / "index.html").write_text("big")
            (run_dir / "query-diagnostics.jsonl").write_text(json.dumps({"queryId": "1", "queryText": "x"}) + "\n")
            out = lt_share.share([qs], anonymize=True, label="s")
            import zipfile
            with zipfile.ZipFile(out) as zf:
                names = zf.namelist()
                self.assertNotIn("s/20261201-1000_s_plan/jmeter-dashboard/index.html", names)
                self.assertEqual(zf.read("s/20261201-1000_s_plan/summary-report.md").decode(), "catalog of target 1 / model of target 1")
                self.assertNotIn("queryText", zf.read("s/20261201-1000_s_plan/query-diagnostics.jsonl").decode())


class Preflight(unittest.TestCase):
    CATS = [{"name": "Cat A", "id": "c", "models": [{"name": "m1", "id": "m", "label": ""}, {"name": "m2", "id": "n", "label": ""}]},
            {"name": "Cat B", "id": "d", "models": [{"name": "m2", "id": "o", "label": ""}]}]

    def test_targets_from_env(self):
        with mock.patch.dict(os.environ, {"ATSCALE_TABLE": "m1,Cat B/m2,m2", "ATSCALE_SCHEMA": ""}):
            got = lt_check.targets_from_env(self.CATS)
        self.assertEqual(got, [lt_check.Target("Cat A", "m1"), lt_check.Target("Cat B", "m2"), lt_check.Target("", "m2")])
        with mock.patch.dict(os.environ, {"ATSCALE_TABLE": "m2", "ATSCALE_SCHEMA": "Cat B"}):
            self.assertEqual(lt_check.targets_from_env(self.CATS), [lt_check.Target("Cat B", "m2")])

    def test_check_targets(self):
        results = lt_check.check_targets([lt_check.Target("Cat A", "m1"), lt_check.Target("Cat A", "zz"),
                                          lt_check.Target("Nope", "m1")], self.CATS)
        self.assertEqual([r.status for r in results], ["PASS", "FAIL", "FAIL"])
        self.assertIn("m1, m2", results[1].fix)

    def test_targets_from_set_without_catalog(self):
        with sandbox() as root, mock.patch.dict(os.environ, {"ATSCALE_SCHEMA": "Cat A"}):
            qs = make_set(root, "s", [record("q1")])
            (qs.extracted / "set.json").write_text(json.dumps({"targets": [{"catalog": None, "model": "m1"}]}))
            self.assertEqual(lt_check.targets_from_set(qs), [lt_check.Target("Cat A", "m1")])

    def test_check_goals(self):
        with mock.patch.dict(os.environ, {"LOADTEST_GOALS": "p95<=5s", "LOADTEST_GOALS_10U": "p95<5"}):
            self.assertEqual(lt_check.check_goals().status, "FAIL")
        with mock.patch.dict(os.environ, {"LOADTEST_GOALS": ""}):
            self.assertEqual(lt_check.check_goals().status, "WARN")

    def test_java_stub(self):
        failing = mock.Mock(returncode=1)
        with mock.patch.object(lt_check.shutil, "which", side_effect=lambda c: "/usr/bin/java" if c == "java" else None), \
             mock.patch.object(lt_check.subprocess, "run", return_value=failing):
            self.assertIsNone(lt_check.jmeter_on_path())

    def test_tls_like_pgjdbc(self):
        import ssl
        self.assertEqual(pgwire._tls_context("prefer", False).verify_mode, ssl.CERT_NONE)
        self.assertEqual(pgwire._tls_context("verify-full", False).verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(pgwire._tls_context("verify-full", True).verify_mode, ssl.CERT_NONE)
        self.assertEqual(pgwire.parse_jdbc_url("jdbc:postgresql://h/db?ssl=true")[3], "verify-full")

    def test_jdbc_url(self):
        self.assertEqual(pgwire.parse_jdbc_url("jdbc:postgresql://h:15432/atscale_catalogs"), ("h", 15432, "atscale_catalogs", "prefer"))
        self.assertEqual(pgwire.parse_jdbc_url("jdbc:postgresql://h/db?sslmode=require")[1:], (5432, "db", "require"))
        self.assertEqual(pgwire.parse_jdbc_url("jdbc:postgresql://h/db?sslmode=disable")[3], "disable")
        with self.assertRaises(ValueError):
            pgwire.parse_jdbc_url("postgresql://h/db")


class InitPicks(unittest.TestCase):
    def test_parse_picks(self):
        self.assertEqual(lt_init._parse_picks("3, 1-2,3", 5), [3, 1, 2])
        for bad in ("", "0", "6", "a", "2-x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                lt_init._parse_picks(bad, 5)

    def test_normalise_host(self):
        self.assertEqual(lt_init._normalise_host("atscale.example.com/"), "https://atscale.example.com")
        self.assertEqual(lt_init._normalise_host("http://localhost:8080"), "http://localhost:8080")


class PlanTimeout(unittest.TestCase):
    def test_udvs_and_samplers(self):
        queries = [{"filename": "a.xml", "body": "<Statement>SELECT FROM [m]</Statement><Catalog>c</Catalog>", "language": "MDX",
                    "catalog": "c", "model": "m", "source_model": "m", "source_id": "aaaaaaaa"},
                   {"filename": "b.sql", "body": 'SELECT 1 FROM "c"."m"', "language": "SQL",
                    "catalog": "c", "model": "m", "source_model": "m", "source_id": "bbbbbbbb"}]
        text = gen.render_jmx_inline(queries, stage_id="loadtest-1u", threads=1, cycles=1, ramp_up_sec="threads",
                                     think_min=0, think_max=0, catalog_default="c", model_default="m", label_default="x")
        self.assertIn("${__P(QueryTimeoutSec,300)}", text)
        self.assertIn('<stringProp name="HTTPSampler.response_timeout">${QueryTimeoutMs}</stringProp>', text)
        self.assertIn('<stringProp name="queryTimeout">${QueryTimeoutSec}</stringProp>', text)


class ReportTarget(unittest.TestCase):
    ENV = {"ATSCALE_SCHEMA": "Other Catalog", "ATSCALE_TABLE": "Other Model"}

    def test_labels_win_over_env(self):
        # The .env names another model than the run used: the labels decide.
        samples = [sample(100, target=("Sales Insights - SF", "Internet Sales"))]
        with mock.patch.dict(os.environ, self.ENV):
            target = report.run_target(samples)
        self.assertEqual((target["catalog"], target["model"]), ("Sales Insights - SF", "Internet Sales"))
        self.assertEqual(report.target_text(target), "Sales Insights - SF / Internet Sales")

    def test_env_fallback_without_labels(self):
        samples = [sample(100)]
        with mock.patch.dict(os.environ, self.ENV):
            self.assertEqual(report.target_text(report.run_target(samples)), "Other Catalog / Other Model")
        unresolved = "Q01 MDX a - Label: x - Catalog: ${CatalogName} - Model: ${ModelName} - Threads: 1"
        self.assertIsNone(report.label_target(unresolved))
        with mock.patch.dict(os.environ, {"ATSCALE_SCHEMA": "x", "ATSCALE_TABLE": "cat/m"}):
            self.assertEqual(report.env_target(), ("cat", "m"))
        with mock.patch.dict(os.environ, {"ATSCALE_SCHEMA": "x", "ATSCALE_TABLE": "a/m1,m2"}):
            self.assertEqual(report.env_target(), ("x", ""))

    def test_run_info_uses_report_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = {"target": {"catalog": "C", "model": "M", "source": "results.jtl labels"}}
            (Path(tmp) / "summary.json").write_text(json.dumps({"meta": meta}))
            with mock.patch.dict(os.environ, self.ENV):
                self.assertEqual(process.run_targets(Path(tmp)), {"catalog": "C", "model": "M"})


class ReportGoals(unittest.TestCase):
    def test_goals_meta(self):
        samples = [sample(1000, stage="loadtest-3u", ts=i) for i in range(5)]
        with mock.patch.dict(os.environ, {"LOADTEST_GOALS": "p95<=5s", "LOADTEST_GOALS_3U": "p95<=0.5s"}):
            meta = report.goals_meta(samples)
        self.assertFalse(meta["passed"])
        self.assertEqual(meta["rows"][0]["goal"], "p95<=0.5s")
        md = "\n".join(report.render_goals_markdown(meta))
        self.assertIn("## Goals: FAIL", md)
        with mock.patch.dict(os.environ, {"LOADTEST_GOALS": ""}):
            self.assertIsNone(report.goals_meta(samples))
        self.assertIn("No result goals set", report.render_goals_markdown(None)[0])

    def test_bad_goal_text_still_gives_a_report(self):
        with mock.patch.dict(os.environ, {"LOADTEST_GOALS": "p95<5"}):
            meta = report.goals_meta([sample(100)])
        self.assertIn("give a latency", meta["error"])
        self.assertIn("## Goals: not checked", report.render_goals_markdown(meta)[0])

    def test_goals_per_stage(self):
        samples = [sample(100, stage="loadtest-1u"), sample(9000, stage="loadtest-100u")]
        with mock.patch.dict(os.environ, {"LOADTEST_GOALS": "p95<=5s", "LOADTEST_GOALS_100U": "p95<=10s"}):
            meta = report.goals_meta(samples)
        self.assertEqual([r["goal"] for r in meta["rows"]], ["loadtest-100u: p95<=10s", "loadtest-1u: p95<=5s"])
        self.assertTrue(meta["passed"])

    def test_query_set_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "s1").mkdir()
            (Path(tmp) / "s1" / "set.json").write_text(json.dumps({"window": {"start": "a", "end": "b"}}))
            with mock.patch.object(report, "EXTRACTED_ROOT", Path(tmp)):
                meta = report.query_set_meta({"plan": "queries\\3-ready\\jmeter\\s1\\loadtest-1u-allqueries.jmx"})
        self.assertEqual(meta, {"query_set": "s1", "export_window": {"start": "a", "end": "b"}})
        self.assertEqual(report.query_set_meta({"plan": "other.jmx"}), {})


class ProcessResults(unittest.TestCase):
    def test_plan_folder_stages_csv_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan_dir = Path(tmp) / "jmeter" / "s1"
            plan_dir.mkdir(parents=True)
            rows = lt_stages.stage_rows(lt_stages.parse_users("10"))
            lt_stages.write_stages_csv(plan_dir / "stages.csv", rows)
            plan = plan_dir / "loadtest-10u-allqueries.jmx"
            self.assertEqual(process.pick_stages_csv("loadtest-10u", plan), plan_dir / "stages.csv")
            self.assertEqual(process.pick_stages_csv("loadtest", plan), process.STAGES_LOADTEST)
        self.assertEqual(process.query_set_of(Path("queries/3-ready/jmeter/s1/p.jmx")), "s1")
        self.assertIsNone(process.query_set_of(Path("p.jmx")))

    def test_default_stage_files_exist(self):
        self.assertTrue(process.STAGES_LOADTEST.is_file())
        self.assertTrue(process.STAGES_SMOKETEST.is_file())

    def test_old_run_info_stages_path_falls_back(self):
        # Runs archived before config/stages/ moved to scripts/defaults/.
        old = lt_run._recorded_stages_csv("config/stages/stages-smoketest.csv")
        self.assertEqual(old, process.STAGES_SMOKETEST)
        self.assertEqual(lt_run._recorded_stages_csv(None), process.STAGES_LOADTEST)


class Cli(unittest.TestCase):
    def test_parser(self):
        args = loadtest.build_parser().parse_args(["run", "10u", "--set", "s1", "--yes", "--timeout", "60"])
        self.assertEqual((args.stage, args.set, args.yes, args.timeout, args.mode), ("10u", "s1", True, 60, "cache"))
        args = loadtest.build_parser().parse_args(["export", "--name", "n", "--days", "3", "--", "--top", "20"])
        self.assertEqual((args.name, args.days, args.passthrough), ("n", 3.0, ["--", "--top", "20"]))

    def test_find_stage_message(self):
        with sandbox() as root:
            qs = _paths.query_set("s1")
            qs.jmeter.mkdir(parents=True)
            with self.assertRaises(lt_common.UserError) as ctx:
                lt_run.find_stage(qs, "10u")
            self.assertIn("Add 10 to LOADTEST_USERS", str(ctx.exception))

    def test_verdict_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp, quiet():
            run_dir = Path(tmp)
            failed_goals = {"headline": {"samples": 10, "errors": 1, "goals": {"passed": False, "source": "x", "rows": []}}}
            (run_dir / "run-info.json").write_text(json.dumps(failed_goals))
            self.assertEqual(lt_run.verdict(run_dir, strict=False), 0)
            self.assertEqual(lt_run.verdict(run_dir, strict=True), lt_run.EXIT_GOALS_MISSED)
            (run_dir / "run-info.json").write_text(json.dumps({"headline": {"samples": 4, "errors": 4}}))
            self.assertEqual(lt_run.verdict(run_dir, strict=False), lt_run.EXIT_ALL_FAILED)


if __name__ == "__main__":
    unittest.main()
