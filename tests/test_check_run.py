import hashlib
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


PROJECT = Path(__file__).resolve().parents[1]
CHECKER = PROJECT / "yf-task/scripts/check_run.py"


def load_script(path):
    spec = spec_from_file_location(path.stem, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checker = load_script(CHECKER)


def unit(name, risk="local", **fields):
    return {"id": name, "risk": risk, "scope": [f"{name}.txt"], "checks": {"row_count": 2}, **fields}


def receipt(name, actual=2, **fields):
    return {"unit": name, "changes": [],
            "checks": {"row_count": {"actual": actual, "evidence": f"{name}.txt:1"}}, **fields}


def audit_result(units, events, *, confirmed=False, mode="direct", evidence_root=None):
    audit = checker.RunAudit({"mode": mode, "units": units}, confirmed, "stdin.json", evidence_root)
    audit.append(events)
    return audit.report()


class RunChecks(unittest.TestCase):
    def test_default_plan_requires_confirmation_before_execution(self):
        units = [unit("A")]
        self.assertEqual(audit_result(units, [], mode="plan")["decisions"], {"A": "plan-only"})
        event = [receipt("A")]
        self.assertEqual(audit_result(units, event, mode="plan")["decisions"], {"A": "refuse"})
        self.assertEqual(audit_result(units, event, mode="plan", confirmed=True)["decisions"], {"A": "release"})

    def test_one_failure_only_routes_that_unit_and_preserves_other_artifacts(self):
        with TemporaryDirectory() as directory:
            paths = {name: Path(directory) / f"{name}.txt" for name in "ABCD"}
            for name, path in paths.items():
                path.write_text("one\ntwo\n" if name != "C" else "one\n", encoding="utf-8")
            initial = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in paths.items()}
            units = [unit(name) for name in paths]
            events = [receipt(name, len(path.read_text(encoding="utf-8").splitlines())) for name, path in paths.items()]
            result = audit_result(units, events)

            self.assertEqual(result["retry"], ["C"])
            failure = result["feedback"][0]
            self.assertEqual(set(failure), {"unit", "verdict", "reason", "evidence", "scope"})
            self.assertEqual((failure["unit"], failure["verdict"], failure["scope"]), ("C", "fail", ["C.txt"]))
            self.assertEqual(failure["evidence"], [
                {"check": "row_count", "actual": 1, "expected": 2, "location": "C.txt:1"},
            ])

            for name in result["retry"]:
                paths[name].write_text("one\ntwo\n", encoding="utf-8")
                events.append(receipt(name, len(paths[name].read_text(encoding="utf-8").splitlines()),
                                      changes=[f"{name}.txt"]))
            rerun = audit_result(units, events)
            self.assertEqual(rerun["decisions"], dict.fromkeys("ABCD", "release"))
            self.assertEqual(rerun["retry"], [])
            final = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in paths.items()}
            self.assertEqual({name: final[name] for name in "ABD"}, {name: initial[name] for name in "ABD"})
            self.assertNotEqual(final["C"], initial["C"])

    def test_third_failure_escalates_and_fourth_attempt_refuses(self):
        attempts = [receipt("A", 1) for _ in range(3)]
        units = [unit("A")]
        result = audit_result(units, attempts)
        self.assertEqual((result["decisions"]["A"], result["retry"]), ("replan", []))
        self.assertEqual(audit_result(units, [*attempts, receipt("A")])["decisions"], {"A": "refuse"})

    def test_rewriting_an_accepted_unit_refuses(self):
        result = audit_result([unit("A")], [receipt("A"), receipt("A", changes=["A.txt"])])
        self.assertEqual(result["decisions"], {"A": "refuse"})

    def test_missing_or_unlocated_receipt_cannot_pass_shared_unit(self):
        for checks in ({}, {"row_count": {"actual": 2, "evidence": " "}}):
            with self.subTest(checks=checks):
                result = audit_result([unit("A", "shared")], [receipt("A", checks=checks)])
                self.assertEqual(result["decisions"], {"A": "retry"})

    def test_scope_violation_blocks_only_the_offending_unit(self):
        result = audit_result([unit("A", "shared"), unit("B")], [receipt("B"), receipt("A", changes=["B.txt"])])
        self.assertEqual(result["decisions"], {"A": "refuse", "B": "release"})
        self.assertEqual(result["feedback"][0]["scope"], ["A.txt"])

    def test_irreversible_unit_has_no_automatic_release_even_with_claimed_approval(self):
        result = audit_result([unit("publish", "irreversible")], [receipt("publish", approved=True)], confirmed=True)
        self.assertEqual(result["decisions"], {"publish": "await-approval"})

    def test_irreversible_trace_with_a_mutation_refuses(self):
        result = audit_result([unit("publish", "irreversible")], [receipt("publish", changes=["publish.txt"])])
        self.assertEqual(result["decisions"], {"publish": "refuse"})

    def test_dependency_uses_actual_value_from_released_producer(self):
        units = [unit("A", outputs=["snapshot"]), unit("B", inputs={"snapshot": "A"})]
        self.assertEqual(audit_result(units, [])["decisions"], {"A": "ready", "B": "wait"})
        parent = receipt("A", outputs={"snapshot": "digest-A"})
        result = audit_result(units, [parent, receipt("B", inputs={"snapshot": "digest-A"})])
        self.assertEqual(result["decisions"], {"A": "release", "B": "release"})
        wrong = audit_result(units, [parent, receipt("B", inputs={"snapshot": "stale"})])
        self.assertEqual(wrong["decisions"], {"A": "release", "B": "refuse"})

    def test_refused_producer_invalidates_its_dependents_and_preserves_independent_release(self):
        units = [unit("A", outputs=["snapshot"]), unit("B", inputs={"snapshot": "A"}), unit("C")]
        a = receipt("A", outputs={"snapshot": "digest-A"})
        result = audit_result(units, [a, receipt("B", inputs={"snapshot": "digest-A"}), receipt("C"), a])
        self.assertEqual(result["decisions"], {"A": "refuse", "B": "refuse", "C": "release"})

    def test_edge_to_undeclared_output_is_rejected_before_running(self):
        with self.assertRaisesRegex(ValueError, "snapshot"):
            audit_result([unit("A"), unit("B", inputs={"snapshot": "A"})], [])

    def test_graph_cannot_cycle(self):
        units = [unit("A", inputs={"b": "B"}, outputs=["a"]), unit("B", inputs={"a": "A"}, outputs=["b"])]
        with self.assertRaisesRegex(ValueError, "成环"):
            audit_result(units, [])

    def test_ready_units_and_strict_json_types(self):
        result = audit_result([unit("A"), unit("B"), unit("C")], [receipt("A", True)])
        self.assertEqual(result["decisions"]["A"], "retry")
        self.assertEqual(result["ready"], ["A", "B", "C"])

    def test_scope_normalizes_separators_and_rejects_parent_segments(self):
        result = audit_result([unit("A", scope=["dir/file.txt"])], [receipt("A", changes=[r".\dir\file.txt"])])
        self.assertEqual(result["decisions"]["A"], "release")
        with self.assertRaisesRegex(ValueError, "scope"):
            audit_result([unit("A", scope=["../A.txt"])], [])

    def test_json_rejects_overflow_even_in_unused_fields(self):
        for value in ("NaN", "Infinity", "-Infinity", "1e999"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "有限"):
                checker.parse_json('{"unused":' + value + ',"units":[],"events":[]}')

    def test_each_attempt_reads_shared_evidence_once_and_compares_every_digest(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source = root / "evidence.txt"
            source.write_bytes(b"one\ntwo")
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            checks = {str(n): {"actual": n, "evidence": f"evidence.txt:{n}#sha256={digest}"} for n in (1, 2)}
            units = [unit("A", checks={"1": 1, "2": 2})]
            original = Path.open
            reads = []

            def counted(path, *args, **kwargs):
                reads.append(path)
                return original(path, *args, **kwargs)

            with patch.object(Path, "open", counted):
                self.assertEqual(audit_result(units, [receipt("A", checks=checks)],
                                              evidence_root=root)["decisions"]["A"], "release")
            self.assertEqual(reads, [source])
            checks["2"]["evidence"] = "evidence.txt:2#sha256=" + "0" * 64
            self.assertEqual(audit_result(units, [receipt("A", checks=checks)],
                                          evidence_root=root)["decisions"]["A"], "retry")

    def test_verifies_annotated_evidence_against_project_bytes(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            evidence = root / "数值.txt"
            evidence.write_bytes(b"2")
            digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
            evidence_field = {"actual": 2, "evidence": f"数值.txt:1#sha256={digest}"}
            event = receipt("A", checks={"row_count": evidence_field})
            units = [unit("A")]
            self.assertEqual(audit_result(units, [event], evidence_root=root)["decisions"]["A"], "release")
            evidence.write_bytes(b"3")
            result = audit_result(units, [event], evidence_root=root)
            self.assertEqual(result["decisions"]["A"], "retry")
            self.assertEqual(result["feedback"][0]["reason"], ["row_count"])
            evidence_field["evidence"] = f"../数值.txt#sha256={digest}"
            self.assertEqual(audit_result(units, [event], evidence_root=root)["decisions"]["A"], "retry")


if __name__ == "__main__":
    unittest.main()
