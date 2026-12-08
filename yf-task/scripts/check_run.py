"""检查工作图和运行轨迹，计算可放行、须修正和须人工批准的单元。"""

import argparse
from collections import Counter
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
import json
from math import copysign, isfinite
from os import link
from pathlib import Path, PurePosixPath
import re
import sys
from tempfile import NamedTemporaryFile


TERMINAL = {"release", "replan", "refuse", "await-approval"}
RISKS = ("local", "shared", "irreversible")


def mapping(value, location):
    if not isinstance(value, dict) or any(not isinstance(key, str) or not key.strip() for key in value):
        raise ValueError(f"{location} 必须是键名非空的对象")
    return value


def names(value, location):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{location} 必须是非空字符串组成的数组")
    if len(set(value)) != len(value):
        raise ValueError(f"{location} 存在重复项")
    return value


def paths(value, location):
    original = names(value, location)
    canonical = []
    for raw in original:
        path = PurePosixPath(raw.replace("\\", "/"))
        if (path.is_absolute() or not path.parts or ".." in path.parts
                or ":" in raw or "\x00" in raw or any(part.endswith((".", " ")) for part in path.parts)):
            raise ValueError(f"{location} 需要项目内的相对文件路径：{raw}")
        canonical.append(path.as_posix())
    return names(canonical, location)


def load_graph(trace):
    specs = trace.get("units")
    if not isinstance(specs, list) or not specs:
        raise ValueError("units 必须含至少一个单元")
    units = {}
    for index, entry in enumerate(specs):
        entry = mapping(entry, f"units[{index}]")
        name = entry.get("id")
        if not isinstance(name, str) or not name.strip() or name in units:
            raise ValueError(f"units[{index}] 的 id 为空或重复")
        if entry.get("risk") not in RISKS:
            raise ValueError(f"{name} 的 risk 无效")
        expected = mapping(entry.get("checks"), f"{name}.checks")
        if not expected:
            raise ValueError(f"{name} 缺少预先定义的检查条件")
        units[name] = {
            **entry,
            "scope": paths(entry.get("scope"), f"{name}.scope"),
            "inputs": mapping(entry.get("inputs", {}), f"{name}.inputs"),
            "outputs": names(entry.get("outputs", []), f"{name}.outputs"),
        }
    declared = {name: set(unit["outputs"]) for name, unit in units.items() if unit["outputs"]}
    edges = {}
    for name, unit in units.items():
        for output, producer in unit["inputs"].items():
            if not isinstance(producer, str) or output not in declared.get(producer, ()):
                raise ValueError(f"{name} 的依赖 {output} 没有声明过该输出的生产单元")
        edges[name] = list(dict.fromkeys(unit["inputs"].values()))
    try:
        order = list(TopologicalSorter(edges).static_order())
    except CycleError as error:
        raise ValueError("节点依赖图成环：" + " -> ".join(error.args[1])) from error
    return units, order


def same_value(expected, actual):
    kind = type(expected)
    if kind is not type(actual):
        return False
    if kind is dict:
        return expected.keys() == actual.keys() and all(same_value(value, actual[key]) for key, value in expected.items())
    if kind is list:
        return len(expected) == len(actual) and all(same_value(a, b) for a, b in zip(expected, actual))
    if kind is float and expected == actual == 0:
        return copysign(1, expected) == copysign(1, actual)
    return expected == actual


def finite_float(raw):
    value = float(raw)
    if not isfinite(value):
        raise ValueError(f"JSON 数字必须有限：{raw}")
    return value


def fact(check, expected, actual, location):
    return {"check": check, "expected": expected, "actual": actual, "location": location}


def feedback(unit, facts):
    return {
        "unit": unit["id"],
        "verdict": "fail",
        "reason": [item["check"] for item in facts],
        "evidence": facts,
        "scope": unit["scope"],
    }


def verify_evidence(evidence, root):
    if "#sha256=" not in evidence:
        return True
    match = re.fullmatch(r"(.+?)(?::[0-9]+(?:-[0-9]+)?)?#sha256=([0-9a-fA-F]{64})", evidence)
    if not match:
        return False
    try:
        relative = paths([match[1]], "证据路径")[0]
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return False
        digest = sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(131072), b""):
                digest.update(block)
        return digest.hexdigest() == match[2].lower()
    except (OSError, RuntimeError, ValueError):
        return False


def inspect_attempt(unit, event, released_outputs, location, evidence_root=None):
    changes = paths(event.get("changes"), f"{location}/changes")
    allowed = [] if unit["risk"] == "irreversible" else unit["scope"]
    if set(changes) - set(allowed):
        return "refuse", [fact("写入范围", allowed, changes, location)]

    parents = unit["inputs"]
    missing = sorted(set(parents.values()) - released_outputs.keys())
    if missing:
        return "refuse", [fact("上游放行", [], missing, location)]
    expected_inputs = {output: released_outputs[producer][output] for output, producer in parents.items()}
    actual_inputs = mapping(event.get("inputs", {}), f"{location}/inputs")
    if not same_value(expected_inputs, actual_inputs):
        return "refuse", [fact("上游输出", expected_inputs, actual_inputs, location)]

    checks = mapping(event.get("checks"), f"{location}/checks")
    expected = unit["checks"]
    unexpected = sorted(checks.keys() - expected.keys())
    if unexpected:
        return "refuse", [fact("计划中的检查", sorted(expected), sorted(checks), location)]

    failures = []
    for check, target in expected.items():
        saved = checks.get(check)
        if not isinstance(saved, dict) or "actual" not in saved:
            failures.append(fact(check, target, "缺少实际值", f"{location}/checks"))
            continue
        actual = saved["actual"]
        evidence = saved.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            failures.append(fact(check, {"actual": target, "evidence": "来源定位"}, saved, f"{location}/checks"))
        elif not same_value(target, actual):
            failures.append(fact(check, target, actual, evidence))
        elif evidence_root is not None and not verify_evidence(evidence, evidence_root):
            failures.append(fact(check, "有效的项目内证据哈希", "证据不存在或哈希不符", evidence))
    if failures:
        return "retry", failures

    outputs = mapping(event.get("outputs", {}), f"{location}/outputs")
    if set(outputs) != set(unit["outputs"]):
        return "retry", [fact("输出契约", sorted(unit["outputs"]), sorted(outputs), location)]
    return ("await-approval" if unit["risk"] == "irreversible" else "release"), []


class RunAudit:
    def __init__(self, trace, confirmed, source, evidence_root=None):
        trace = mapping(trace, source)
        mode = trace.get("mode", "plan")
        if mode not in ("plan", "direct"):
            raise ValueError("mode 必须是 plan 或 direct")
        self.units, self.order = load_graph(trace)
        self.source = source
        self.evidence_root = evidence_root
        self.may_execute = mode == "direct" or confirmed
        self.decisions = dict.fromkeys(self.units, "ready" if self.may_execute else "plan-only")
        self.released_outputs = {}
        self.failure_count = dict.fromkeys(self.units, 0)
        self.feedback = []
        self.event_count = 0

    def append(self, events):
        if not isinstance(events, list):
            raise ValueError("events 必须是数组")
        for event in events:
            location = f"{self.source}#/events/{self.event_count}"
            event = mapping(event, location)
            name = event.get("unit")
            if not isinstance(name, str) or name not in self.units:
                raise ValueError(f"{location} 指向未规划的单元")
            unit = self.units[name]
            if not self.may_execute:
                decision, facts = "refuse", [fact("方案确认", "已确认", "未确认即执行", location)]
            elif self.decisions[name] in TERMINAL:
                decision, facts = "refuse", [fact("停止条件", "停止此单元", self.decisions[name], location)]
            else:
                decision, facts = inspect_attempt(unit, event, self.released_outputs, location, self.evidence_root)

            if decision == "retry":
                self.failure_count[name] += 1
                if self.failure_count[name] >= 3:
                    decision = "replan"
            self.decisions[name] = decision
            if decision == "release":
                self.released_outputs[name] = event.get("outputs", {})
            else:
                self.released_outputs.pop(name, None)
            if facts:
                self.feedback.append(feedback(unit, facts))
            self.event_count += 1

    def report(self):
        # 只在快照中传播下游状态，后续批次仍按原事件顺序审计。
        decisions = self.decisions.copy()
        released = set(self.released_outputs)
        returns = self.feedback.copy()
        if self.may_execute:
            for name in self.order:
                unit = self.units[name]
                missing = sorted(set(unit["inputs"].values()) - released)
                if missing and decisions[name] == "ready":
                    decisions[name] = "wait"
                elif missing and decisions[name] != "refuse":
                    decisions[name] = "refuse"
                    released.discard(name)
                    returns.append(feedback(unit, [fact("上游放行", [], missing, f"{self.source}#/units/{name}")]))
        return {
            "decisions": decisions,
            "retry": [name for name, decision in decisions.items() if decision == "retry"],
            "ready": [name for name, decision in decisions.items() if decision in {"ready", "retry"}],
            "feedback": returns,
        }

    def checkpoint(self, plan_hash):
        return {
            "schema": 1, "plan_sha256": plan_hash, "may_execute": self.may_execute,
            "evidence_root": str(self.evidence_root) if self.evidence_root is not None else None,
            "decisions": self.decisions, "released_outputs": self.released_outputs,
            "failure_count": self.failure_count, "event_count": self.event_count, "feedback": self.feedback,
        }

    def restore(self, checkpoint, plan_hash):
        data = mapping(checkpoint, "续跑状态")
        if (data.get("schema") != 1 or data.get("plan_sha256") != plan_hash
                or data.get("may_execute") is not self.may_execute
                or data.get("evidence_root") != (str(self.evidence_root) if self.evidence_root is not None else None)):
            raise ValueError("续跑状态的计划哈希、格式或授权与本次调用不匹配")
        decisions = mapping(data.get("decisions"), "状态 decisions")
        outputs = mapping(data.get("released_outputs"), "状态 released_outputs")
        failures = mapping(data.get("failure_count"), "状态 failure_count")
        events = data.get("event_count")
        history = data.get("feedback")
        allowed = (TERMINAL | {"ready", "retry"}) if self.may_execute else {"plan-only", "refuse"}
        if (decisions.keys() != self.units.keys() or failures.keys() != self.units.keys()
                or any(not isinstance(value, str) or value not in allowed for value in decisions.values())
                or any(type(value) is not int or not 0 <= value <= 3 for value in failures.values())
                or type(events) is not int or events < 0 or not isinstance(history, list)
                or len(history) > events or any(not isinstance(item, dict) for item in history)):
            raise ValueError("续跑状态的单元、决策或计数无效")
        released = {name for name, decision in decisions.items() if decision == "release"}
        if outputs.keys() != released or any(
            self.units[name]["risk"] == "irreversible" or not self.may_execute
            or mapping(outputs[name], f"状态输出 {name}").keys() != set(self.units[name]["outputs"])
            for name in released
        ):
            raise ValueError("续跑状态的放行输出与计划不匹配")
        self.decisions = {name: decisions[name] for name in self.units}
        self.released_outputs, self.failure_count = outputs, failures
        self.event_count, self.feedback = events, history


def evaluate(trace, confirmed, source, evidence_root=None):
    audit = RunAudit(trace, confirmed, source, evidence_root)
    audit.append(trace.get("events"))
    return audit.report()


def parse_json(raw):
    return json.loads(raw, parse_float=finite_float, parse_constant=finite_float)


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def stream_delta(previous, current, sequence):
    decisions = previous["decisions"] if previous is not None else {}
    before = previous["feedback"] if previous is not None else []
    after = current["feedback"]
    # 上游失效生成的快照反馈可能被后续事件替换，按公共前缀修订。
    prefix = next((i for i, (old, new) in enumerate(zip(before, after)) if old != new),
                  min(len(before), len(after)))
    result = {
        "seq": sequence,
        "d": {name: value for name, value in current["decisions"].items() if decisions.get(name) != value},
        "f": after[prefix:],
        "ready": current["ready"],
    }
    if prefix < len(before):
        result["f_from"] = prefix
    return result


def resume(audit, plan_hash, path, initial_events, append):
    # 锁保护“回读、追加、保存”，暂存文件替换保护已有状态。
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    try:
        lock.touch(exist_ok=False)
    except FileExistsError as error:
        raise ValueError(f"续跑状态正在使用：{path}") from error
    staged = None
    try:
        present = path.exists()
        if present:
            audit.restore(parse_json(path.read_bytes().decode("utf-8-sig")), plan_hash)
        else:
            audit.append(initial_events)
        if append is not None:
            batch = parse_json(append.read_bytes().decode("utf-8-sig"))
            if isinstance(batch, dict):
                offset = batch.get("from")
                if type(offset) is not int or offset != audit.event_count:
                    raise ValueError(f"续跑事件序号不匹配，当前应从 {audit.event_count} 开始")
                batch = batch.get("events")
            audit.append(batch)
        result = audit.report()
        if append is not None or not present:
            with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
                staged = Path(stream.name)
                stream.write(compact_json(audit.checkpoint(plan_hash)) + "\n")
            staged.replace(path)
        return result
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
        lock.unlink(missing_ok=True)



def save_summary_report(path, result):
    payload = (compact_json(result) + "\n").encode("utf-8")
    staged = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".yf-task-report-", delete=False) as stream:
            staged = Path(stream.name)
            stream.write(payload)
        link(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
    return {
        "report": str(path),
        "sha256": sha256(payload).hexdigest(),
        "counts": dict(sorted(Counter(result["decisions"].values()).items())),
        "feedback_count": len(result["feedback"]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", help="UTF-8 JSON 轨迹路径，- 从标准输入读取")
    parser.add_argument("--confirmed", action="store_true", help="仅在用户已确认普通模式方案时传入")
    parser.add_argument("--compact", action="store_true", help="输出单行 JSON")
    parser.add_argument("--stream", action="store_true", help="保留已加载的工作图，按 stdin 中的 JSON 数组逐批审计")
    stream_output = parser.add_mutually_exclusive_group()
    stream_output.add_argument("--delta", action="store_true", help="逐批输出变化，首批给出完整决策表")
    stream_output.add_argument("--final-only", action="store_true", help="结束输入时只输出一次完整快照")
    parser.add_argument("--state", type=Path, help="保存或续用本地审计状态")
    parser.add_argument("--append", type=Path, help="向 --state 追加本次 JSON 事件批")
    parser.add_argument("--verify-evidence", type=Path, metavar="项目目录",
                        help="校验已标注 SHA-256 的证据文件，路径以该目录为根")
    parser.add_argument("--summary-report", type=Path, metavar="新报告.json",
                        help="单次审计保留完整报告文件，仅输出状态计数和 SHA-256")
    args = parser.parse_args()
    if (args.state and (args.stream or args.trace == "-")) or (args.append and not args.state):
        parser.error("--state 需要计划路径且用于非流模式，--append 需要 --state")
    if args.summary_report is not None and (args.state or args.stream):
        parser.error("--summary-report 用于单次审计")
    if (args.delta or args.final_only) and not args.stream:
        parser.error("--delta 和 --final-only 需要 --stream")
    if args.stream and args.trace == "-":
        parser.error("--stream 需要单独的工作图文件，stdin 用于事件批次")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    source = args.trace if args.trace != "-" else "stdin.json"
    try:
        raw = Path(args.trace).read_bytes() if args.trace != "-" else sys.stdin.buffer.read()
        trace = parse_json(raw.decode("utf-8-sig"))
        evidence_root = args.verify_evidence.resolve() if args.verify_evidence else None
        if evidence_root is not None and not evidence_root.is_dir():
            raise ValueError("证据项目目录不存在")
        if args.state:
            state = args.state.resolve()
            sources = [Path(args.trace), args.append]
            if state in {path.resolve() for path in sources if path is not None}:
                raise ValueError("状态文件路径必须与计划和追加事件文件不同")
            audit = RunAudit(trace, args.confirmed, source, evidence_root)
            result = resume(audit, sha256(raw).hexdigest(), state, trace.get("events", []), args.append)
        elif args.stream:
            audit = RunAudit(trace, args.confirmed, source, evidence_root)
            audit.append(trace.get("events", []))
            result = None
            for line in sys.stdin.buffer:
                if line.strip():
                    audit.append(parse_json(line.decode("utf-8")))
                    if not args.final_only:
                        previous, result = result, audit.report()
                        payload = stream_delta(previous, result, audit.event_count) if args.delta else result
                        print(compact_json(payload), flush=True)
            if result is None:
                result = audit.report()
            if args.final_only:
                print(compact_json(result), flush=True)
            return int("refuse" in result["decisions"].values())
        else:
            result = evaluate(trace, args.confirmed, source, evidence_root)
        if args.summary_report is not None:
            print(compact_json(save_summary_report(args.summary_report, result)))
            return int("refuse" in result["decisions"].values())
    except (OSError, ValueError, RecursionError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False))
        return 2
    print(compact_json(result) if args.compact or not sys.stdout.isatty()
          else json.dumps(result, ensure_ascii=False, indent=2))
    return int("refuse" in result["decisions"].values())


if __name__ == "__main__":
    sys.exit(main())
