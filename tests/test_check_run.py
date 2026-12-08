import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CHECKER = Path(__file__).resolve().parents[1] / "yf-task" / "scripts" / "check_run.py"


def unit(name, risk="local", **fields):
    return {
        "id": name,
        "risk": risk,
        "scope": [f"{name}.txt"],
        "checks": {"row_count": 2},
        **fields,
    }


def receipt(name, actual=2, **fields):
    return {
        "unit": name,
        "changes": [],
        "checks": {
            "row_count": {
                "actual": actual,
                "evidence": f"{name}.txt:1",
            },
        },
        **fields,
    }


class RunChecks(unittest.TestCase):
    def check(self, units, events, *options, mode="direct", exit_code=0, hash_seed="1"):
        trace = {"mode": mode, "units": units, "events": events}
        process = subprocess.run(
            [sys.executable, str(CHECKER), "-", *options],
            input=json.dumps(trace),
            env={**os.environ, "PYTHONHASHSEED": hash_seed},
            capture_output=True,
            encoding="utf-8",
        )
        self.assertEqual(process.returncode, exit_code, process.stderr or process.stdout)
        self.assertTrue(process.stdout, process.stderr or "验证器未返回 JSON")
        return json.loads(process.stdout)

    def test_default_plan_requires_confirmation_before_execution(self):
        result = self.check([unit("A")], [], mode="plan")
        self.assertEqual(result["decisions"], {"A": "plan-only"})
        result = self.check([unit("A")], [receipt("A")], mode="plan", exit_code=1)
        self.assertEqual(result["decisions"], {"A": "refuse"})
        result = self.check([unit("A")], [receipt("A")], "--confirmed", mode="plan")
        self.assertEqual(result["decisions"], {"A": "release"})

    def test_one_failure_only_routes_that_unit_and_preserves_other_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = {name: Path(directory) / f"{name}.txt" for name in "ABCD"}
            for name, path in paths.items():
                path.write_text("one\ntwo\n" if name != "C" else "one\n", encoding="utf-8")
            initial = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in paths.items()}
            units = [unit(name) for name in paths]
            events = [receipt(name, len(path.read_text(encoding="utf-8").splitlines())) for name, path in paths.items()]
            result = self.check(units, events)

            self.assertEqual(result["retry"], ["C"])
            failure = result["feedback"][0]
            self.assertEqual(set(failure), {"unit", "verdict", "reason", "evidence", "scope"})
            self.assertEqual((failure["unit"], failure["verdict"], failure["scope"]), ("C", "fail", ["C.txt"]))
            self.assertEqual(failure["evidence"][0]["expected"], 2)
            self.assertEqual(failure["evidence"][0]["actual"], 1)
            self.assertEqual(failure["evidence"][0]["location"], "C.txt:1")

            for name in result["retry"]:
                paths[name].write_text("one\ntwo\n", encoding="utf-8")
                events.append(receipt(name, len(paths[name].read_text(encoding="utf-8").splitlines()), changes=[f"{name}.txt"]))
            rerun = self.check(units, events)
            self.assertEqual(rerun["decisions"], dict.fromkeys("ABCD", "release"))
            self.assertEqual(rerun["retry"], [])
            self.assertEqual({name: hashlib.sha256(paths[name].read_bytes()).hexdigest() for name in "ABD"},
                             {name: initial[name] for name in "ABD"})
            self.assertNotEqual(hashlib.sha256(paths["C"].read_bytes()).hexdigest(), initial["C"])

    def test_third_failure_escalates_and_fourth_attempt_refuses(self):
        attempts = [receipt("A", 1) for _ in range(3)]
        result = self.check([unit("A")], attempts)
        self.assertEqual((result["decisions"]["A"], result["retry"]), ("replan", []))
        refused = self.check([unit("A")], [*attempts, receipt("A")], exit_code=1)
        self.assertEqual(refused["decisions"], {"A": "refuse"})

    def test_rewriting_an_accepted_unit_refuses(self):
        result = self.check([unit("A")], [receipt("A"), receipt("A", changes=["A.txt"])], exit_code=1)
        self.assertEqual(result["decisions"], {"A": "refuse"})

    def test_missing_or_unlocated_receipt_cannot_pass_shared_unit(self):
        for checks in ({}, {"row_count": {"actual": 2, "evidence": " "}}):
            with self.subTest(checks=checks):
                result = self.check([unit("A", "shared")], [receipt("A", checks=checks)])
                self.assertEqual(result["decisions"], {"A": "retry"})

    def test_scope_violation_blocks_only_the_offending_unit(self):
        result = self.check(
            [unit("A", "shared"), unit("B")],
            [receipt("B"), receipt("A", changes=["B.txt"])],
            exit_code=1,
        )
        self.assertEqual(result["decisions"], {"A": "refuse", "B": "release"})
        self.assertEqual(result["feedback"][0]["scope"], ["A.txt"])

    def test_irreversible_unit_has_no_automatic_release_even_with_claimed_approval(self):
        prepare = receipt("publish", approved=True)
        result = self.check([unit("publish", "irreversible")], [prepare], "--confirmed")
        self.assertEqual(result["decisions"], {"publish": "await-approval"})

    def test_irreversible_trace_with_a_mutation_refuses(self):
        result = self.check(
            [unit("publish", "irreversible")],
            [receipt("publish", changes=["publish.txt"])],
            exit_code=1,
        )
        self.assertEqual(result["decisions"], {"publish": "refuse"})

    def test_dependency_uses_actual_value_from_released_producer(self):
        units = [unit("A", outputs=["snapshot"]), unit("B", inputs={"snapshot": "A"})]
        waiting = self.check(units, [])
        self.assertEqual(waiting["decisions"], {"A": "ready", "B": "wait"})
        parent = receipt("A", outputs={"snapshot": "digest-A"})
        result = self.check(units, [parent, receipt("B", inputs={"snapshot": "digest-A"})])
        self.assertEqual(result["decisions"], {"A": "release", "B": "release"})
        wrong = self.check(units, [parent, receipt("B", inputs={"snapshot": "stale"})], exit_code=1)
        self.assertEqual(wrong["decisions"], {"A": "release", "B": "refuse"})

    def test_refused_producer_invalidates_its_dependents_and_preserves_independent_release(self):
        units = [unit("A", outputs=["snapshot"]), unit("B", inputs={"snapshot": "A"}), unit("C")]
        events = [receipt("A", outputs={"snapshot": "digest-A"}), receipt("B", inputs={"snapshot": "digest-A"}),
                  receipt("C"), receipt("A", outputs={"snapshot": "digest-A"})]
        result = self.check(units, events, exit_code=1)
        self.assertEqual(result["decisions"], {"A": "refuse", "B": "refuse", "C": "release"})

    def test_feedback_order_is_independent_of_hash_iteration(self):
        units = [
            unit("join", inputs={"left": "L", "right": "R"}),
            unit("CL", inputs={"left": "L"}),
            unit("CR", inputs={"right": "R"}),
            unit("L", outputs=["left"]),
            unit("R", outputs=["right"]),
        ]
        left = receipt("L", outputs={"left": 1})
        right = receipt("R", outputs={"right": 2})
        events = [left, right, receipt("CL", inputs={"left": 1}), receipt("CR", inputs={"right": 2}), left, right]
        for seed in ("1", "2", "5"):
            with self.subTest(seed=seed):
                result = self.check(units, events, exit_code=1, hash_seed=seed)
                self.assertEqual([item["unit"] for item in result["feedback"]], ["L", "R", "CL", "CR"])

    def test_edge_to_undeclared_output_is_rejected_before_running(self):
        result = self.check([unit("A"), unit("B", inputs={"snapshot": "A"})], [], exit_code=2)
        self.assertIn("snapshot", result["error"])

    def test_graph_cannot_cycle(self):
        units = [unit("A", inputs={"b": "B"}, outputs=["a"]), unit("B", inputs={"a": "A"}, outputs=["b"])]
        result = self.check(units, [], exit_code=2)
        self.assertIn("成环", result["error"])

    def test_compact_reports_ready_units_and_preserves_strict_json_types(self):
        result = self.check([unit("A"), unit("B"), unit("C")], [receipt("A", True)],
                            "--compact")
        self.assertEqual(result["decisions"]["A"], "retry")
        self.assertEqual(result["ready"], ["A", "B", "C"])

    def test_scope_normalizes_separators_and_rejects_parent_segments(self):
        result = self.check([unit("A", scope=["dir/file.txt"])],
                            [receipt("A", changes=[r".\dir\file.txt"])])
        self.assertEqual(result["decisions"]["A"], "release")
        result = self.check([unit("A", scope=["../A.txt"])], [], exit_code=2)
        self.assertIn("scope", result["error"])

    def test_json_rejects_overflow_even_in_unused_fields(self):
        for value in ("NaN", "Infinity", "1e999"):
            with self.subTest(value=value):
                run = subprocess.run([sys.executable, str(CHECKER), "-"],
                                     input='{"unused":' + value + ',"units":[{"id":"A","risk":"local","scope":[],"checks":{"a":1}}],"events":[]}',
                                     capture_output=True, encoding="utf-8")
                self.assertEqual(run.returncode, 2)
                self.assertIn("有限", json.loads(run.stdout)["error"])

    def test_stream_batches_match_full_replay(self):
        units = [unit("A", outputs=["snapshot"]), unit("B", inputs={"snapshot": "A"})]
        batches = [[receipt("A", outputs={"snapshot": 2})],
                   [receipt("B", 1, inputs={"snapshot": 2}), receipt("B", inputs={"snapshot": 2})]]
        with tempfile.TemporaryDirectory() as directory:
            graph = Path(directory) / "plan.json"
            graph.write_text(json.dumps({"mode": "direct", "units": units, "events": []}), encoding="utf-8")
            process = subprocess.run(
                [sys.executable, str(CHECKER), str(graph), "--stream"],
                input="".join(json.dumps(batch) + "\n" for batch in batches),
                capture_output=True, encoding="utf-8",
            )
        self.assertEqual(process.returncode, 0, process.stderr or process.stdout)
        first, second = map(json.loads, process.stdout.splitlines())
        self.assertEqual(first, self.check(units, batches[0]))
        self.assertEqual(second, self.check(units, [event for batch in batches for event in batch]))


    def test_stream_delta_and_final_only_match_snapshots_after_invalidation(self):
        units = [unit("A", outputs=["rows"]), unit("B", inputs={"rows": "A"}), unit("C")]
        a = receipt("A", outputs={"rows": 2})
        b = receipt("B", inputs={"rows": 2})
        events = [a, b, receipt("C", 1), a, b]
        with tempfile.TemporaryDirectory() as directory:
            graph = Path(directory) / "plan.json"
            graph.write_text(json.dumps({"mode": "direct", "units": units}), encoding="utf-8")
            data = "".join(json.dumps([event]) + "\n" for event in events)
            def stream(*flags):
                process = subprocess.run([sys.executable, str(CHECKER), str(graph), "--stream", *flags],
                                         input=data, capture_output=True, encoding="utf-8")
                self.assertEqual(process.returncode, 1, process.stderr or process.stdout)
                return [json.loads(line) for line in process.stdout.splitlines()]

            snapshots = stream()
            deltas = stream("--delta")
            self.assertEqual(len(deltas), len(snapshots))
            decisions, feedback = {}, []
            for sequence, (delta, full) in enumerate(zip(deltas, snapshots), 1):
                self.assertEqual(delta["seq"], sequence)
                decisions.update(delta["d"])
                feedback[delta.get("f_from", len(feedback)):] = delta["f"]
                self.assertEqual(decisions, full["decisions"])
                self.assertEqual(feedback, full["feedback"])
                self.assertEqual(delta["ready"], full["ready"])
            self.assertEqual(stream("--final-only"), snapshots[-1:])


    def test_state_resumes_with_same_result_and_rejects_changed_plan_or_stale_append(self):
        parent = unit("A", outputs=["rows"])
        child = unit("B", inputs={"rows": "A"})
        plan = {"mode": "direct", "units": [parent, child]}
        a, b = receipt("A", outputs={"rows": 2}), receipt("B", inputs={"rows": 2})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            graph, state, batch = (root / name for name in ("plan.json", "state.json", "batch.json"))
            graph.write_text(json.dumps(plan), encoding="utf-8")
            def run(*options, code=0):
                result = subprocess.run([sys.executable, str(CHECKER), str(graph), "--state", str(state), *options],
                                        capture_output=True, encoding="utf-8")
                self.assertEqual(result.returncode, code, result.stderr or result.stdout)
                return json.loads(result.stdout)

            batch.write_text(json.dumps({"from": 0, "events": [a]}), encoding="utf-8")
            run("--append", str(batch))
            self.assertEqual(run()["ready"], ["B"])
            batch.write_text(json.dumps({"from": 1, "events": [b]}), encoding="utf-8")
            self.assertEqual(run("--append", str(batch)), self.check([parent, child], [a, b]))
            before = state.read_bytes()
            run("--append", str(batch), code=2)
            self.assertEqual(state.read_bytes(), before)
            graph.write_text(json.dumps({**plan, "mode": "plan"}), encoding="utf-8")
            run(code=2)
            self.assertEqual(state.read_bytes(), before)


    def test_verifies_annotated_evidence_against_project_bytes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            evidence = root / "数值.txt"
            evidence.write_bytes(b"2")
            digest = hashlib.sha256(b"2").hexdigest()
            event = receipt("A", checks={"row_count": {
                "actual": 2, "evidence": f"数值.txt:1#sha256={digest}",
            }})
            self.assertEqual(self.check([unit("A")], [event], "--verify-evidence", folder)["decisions"]["A"], "release")
            evidence.write_bytes(b"3")
            result = self.check([unit("A")], [event], "--verify-evidence", folder)
            self.assertEqual(result["decisions"]["A"], "retry")
            self.assertEqual(result["feedback"][0]["reason"], ["row_count"])
            event["checks"]["row_count"]["evidence"] = f"../数值.txt#sha256={digest}"
            self.assertEqual(self.check([unit("A")], [event], "--verify-evidence", folder)["decisions"]["A"], "retry")


if __name__ == "__main__":
    unittest.main()
