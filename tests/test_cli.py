from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_check_run import CHECKER, audit_result, receipt, unit


class CliChecks(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def invoke(self, *args, data=None, code=0, seed="1"):
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(CHECKER), *map(str, args)],
            input=data, env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(result.returncode, code, result.stderr or result.stdout)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def plan(self, units, **extra):
        path = self.root / "plan.json"
        path.write_text(json.dumps({"mode": "direct", "units": units, **extra}), encoding="utf-8")
        return path

    def test_compact_cli_keeps_exit_codes_and_confirmation(self):
        trace = json.dumps({"units": [unit("A")], "events": [receipt("A")]})
        refused, = self.invoke("-", "--compact", data=trace, code=1)
        accepted, = self.invoke("-", "--compact", "--confirmed", data=trace)
        self.assertEqual(refused["decisions"], {"A": "refuse"})
        self.assertEqual(accepted["decisions"], {"A": "release"})
        invalid, = self.invoke("-", data='{"unused":1e999}', code=2)
        self.assertIn("有限", invalid["error"])

    def test_feedback_order_is_independent_of_hash_iteration(self):
        units = [unit("join", inputs={"left": "L", "right": "R"}),
                 unit("CL", inputs={"left": "L"}), unit("CR", inputs={"right": "R"}),
                 unit("L", outputs=["left"]), unit("R", outputs=["right"])]
        left, right = receipt("L", outputs={"left": 1}), receipt("R", outputs={"right": 2})
        events = [left, right, receipt("CL", inputs={"left": 1}), receipt("CR", inputs={"right": 2}), left, right]
        data = json.dumps({"mode": "direct", "units": units, "events": events})
        for seed in ("1", "2", "5"):
            with self.subTest(seed=seed):
                result, = self.invoke("-", data=data, code=1, seed=seed)
                self.assertEqual([item["unit"] for item in result["feedback"]], ["L", "R", "CL", "CR"])

    def test_stream_batches_match_full_replay(self):
        units = [unit("A", outputs=["rows"]), unit("B", inputs={"rows": "A"})]
        a = [receipt("A", outputs={"rows": 2})]
        b = [receipt("B", 1, inputs={"rows": 2}), receipt("B", inputs={"rows": 2})]
        data = "\n\n".join(map(json.dumps, (a, b))) + "\n"
        self.assertEqual(self.invoke(self.plan(units), "--stream", data=data),
                         [audit_result(units, a), audit_result(units, a + b)])

    def test_stream_delta_and_final_only_match_snapshots_after_invalidation(self):
        units = [unit("A", outputs=["rows"]), unit("B", inputs={"rows": "A"}), unit("C")]
        a, b = receipt("A", outputs={"rows": 2}), receipt("B", inputs={"rows": 2})
        graph = self.plan(units, events=[receipt("C", 1)])
        data = "".join(json.dumps([event]) + "\n" for event in [a, b, receipt("C", 1), a, b])
        def stream(*options):
            return self.invoke(graph, "--stream", *options, data=data, code=1)

        snapshots, deltas = stream(), stream("--delta")
        self.assertEqual(len(deltas), len(snapshots))
        decisions, feedback = {}, []
        for sequence, (delta, full) in enumerate(zip(deltas, snapshots), 2):
            self.assertEqual(delta["seq"], sequence)
            decisions.update(delta["d"])
            feedback[delta.get("f_from", len(feedback)):] = delta["f"]
            self.assertEqual((decisions, feedback, delta["ready"]),
                             (full["decisions"], full["feedback"], full["ready"]))
        self.assertTrue(any("f_from" in delta for delta in deltas))
        self.assertEqual(stream("--final-only"), snapshots[-1:])

    def test_state_resumes_with_same_result_and_rejects_changed_plan_or_stale_append(self):
        units = [unit("A", outputs=["rows"]), unit("B", inputs={"rows": "A"})]
        graph, state, batch = self.plan(units), self.root / "state.json", self.root / "batch.json"
        a, b = receipt("A", outputs={"rows": 2}), receipt("B", inputs={"rows": 2})
        def resume(*args, code=0):
            result, = self.invoke(graph, "--state", state, *args, code=code)
            return result

        batch.write_text(json.dumps({"from": 0, "events": [a]}), encoding="utf-8")
        first = resume("--append", batch)
        self.assertEqual(first["ready"], ["B"])
        self.assertEqual(resume(), first)
        batch.write_text(json.dumps({"from": 1, "events": [b]}), encoding="utf-8")
        self.assertEqual(resume("--append", batch), audit_result(units, [a, b]))
        before = state.read_bytes()
        resume("--append", batch, code=2)
        self.assertEqual(state.read_bytes(), before)
        self.plan(units, mode="plan")
        resume(code=2)
        self.assertEqual(state.read_bytes(), before)

    def test_resolved_report_preserves_full_decisions_and_refusal_exit_code(self):
        units = [unit("A"), unit("B")]
        graph = self.plan(units, events=[receipt("A"), receipt("B", changes=["outside.txt"])])
        report = self.root / "report.json"
        full, = self.invoke(graph, code=1)
        short, = self.invoke(graph, "--summary-report", report, code=1)
        saved = report.read_bytes()
        self.assertEqual(json.loads(saved), full)
        self.assertEqual(short["sha256"], sha256(saved).hexdigest())
        self.assertEqual(short["counts"], {"release": 1, "refuse": 1})
        self.assertEqual(short["feedback_count"], len(full["feedback"]))
        self.invoke(graph, "--summary-report", report, code=2)
        self.assertEqual(report.read_bytes(), saved)
        original = graph.read_bytes()
        self.invoke(graph, "--summary-report", graph, code=2)
        self.assertEqual(graph.read_bytes(), original)

    def test_invalid_trace_does_not_publish_or_overwrite(self):
        graph = self.root / "invalid.json"
        report = self.root / "out.json"
        graph.write_bytes(b"{}")
        result, = self.invoke(graph, "--summary-report", report, code=2)
        self.assertFalse(report.exists())
        self.assertIn("error", result)

    def test_cli_verifies_evidence_root(self):
        evidence = self.root / "证据.txt"
        evidence.write_bytes(b"ok")
        digest = sha256(evidence.read_bytes()).hexdigest()
        event = receipt("A", checks={"row_count": {"actual": 2, "evidence": f"证据.txt:1#sha256={digest}"}})
        graph = self.plan([unit("A")], events=[event])
        result, = self.invoke(graph, "--verify-evidence", self.root)
        self.assertEqual(result["decisions"], {"A": "release"})
