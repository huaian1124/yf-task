"""检查工作图和运行轨迹，计算可放行、须修正和须人工批准的单元。"""

import argparse
from graphlib import CycleError, TopologicalSorter
import json
from math import copysign, isfinite
from pathlib import Path, PurePosixPath
import sys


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
    edges = {}
    for name, unit in units.items():
        for output, producer in unit["inputs"].items():
            if not isinstance(producer, str) or producer not in units or output not in units[producer]["outputs"]:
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


def inspect_attempt(unit, event, released_outputs, location):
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
    if failures:
        return "retry", failures

    outputs = mapping(event.get("outputs", {}), f"{location}/outputs")
    if set(outputs) != set(unit["outputs"]):
        return "retry", [fact("输出契约", sorted(unit["outputs"]), sorted(outputs), location)]
    return ("await-approval" if unit["risk"] == "irreversible" else "release"), []


class RunAudit:
    def __init__(self, trace, confirmed, source):
        trace = mapping(trace, source)
        mode = trace.get("mode", "plan")
        if mode not in ("plan", "direct"):
            raise ValueError("mode 必须是 plan 或 direct")
        self.units, self.order = load_graph(trace)
        self.source = source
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
                decision, facts = inspect_attempt(unit, event, self.released_outputs, location)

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


def evaluate(trace, confirmed, source):
    audit = RunAudit(trace, confirmed, source)
    audit.append(trace.get("events"))
    return audit.report()


def parse_json(raw):
    return json.loads(raw, parse_float=finite_float, parse_constant=finite_float)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", help="UTF-8 JSON 轨迹路径，- 从标准输入读取")
    parser.add_argument("--confirmed", action="store_true", help="仅在用户已确认普通模式方案时传入")
    parser.add_argument("--compact", action="store_true", help="输出单行 JSON")
    parser.add_argument("--stream", action="store_true", help="保留已加载的工作图，按 stdin 中的 JSON 数组逐批审计")
    args = parser.parse_args()
    if args.stream and args.trace == "-":
        parser.error("--stream 需要单独的工作图文件，stdin 用于事件批次")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    source = args.trace if args.trace != "-" else "stdin.json"
    try:
        raw = Path(args.trace).read_text(encoding="utf-8-sig") if args.trace != "-" else sys.stdin.buffer.read().decode("utf-8-sig")
        trace = parse_json(raw)
        if args.stream:
            audit = RunAudit(trace, args.confirmed, source)
            audit.append(trace.get("events", []))
            result = audit.report()
            for line in sys.stdin.buffer:
                if line.strip():
                    audit.append(parse_json(line.decode("utf-8")))
                    result = audit.report()
                    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)
            return int("refuse" in result["decisions"].values())
        result = evaluate(trace, args.confirmed, source)
    except (OSError, ValueError, RecursionError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")) if args.compact
          else json.dumps(result, ensure_ascii=False, indent=2))
    return int("refuse" in result["decisions"].values())


if __name__ == "__main__":
    sys.exit(main())
