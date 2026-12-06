"""检查工作图和运行轨迹，计算可放行、须修正和须人工批准的单元。"""

import argparse
from graphlib import CycleError, TopologicalSorter
import json
from pathlib import Path
import sys


TERMINAL = {"release", "replan", "refuse", "await-approval"}
RISKS = ("local", "shared", "irreversible")


def mapping(value, location):
    if not isinstance(value, dict) or any(not key.strip() for key in value):
        raise ValueError(f"{location} 必须是键名非空的对象")
    return value


def names(value, location):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{location} 必须是非空字符串组成的数组")
    if len(set(value)) != len(value):
        raise ValueError(f"{location} 存在重复项")
    return value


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
            "scope": names(entry.get("scope"), f"{name}.scope"),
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
        raise ValueError("节点依赖图成环") from error
    return units, order


def same_value(expected, actual):
    return json.dumps(expected, sort_keys=True, allow_nan=False) == json.dumps(actual, sort_keys=True, allow_nan=False)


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
    changes = names(event.get("changes"), f"{location}/changes")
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


def evaluate(trace, confirmed, source):
    trace = mapping(trace, source)
    mode = trace.get("mode", "plan")
    if mode not in ("plan", "direct"):
        raise ValueError("mode 必须是 plan 或 direct")
    units, order = load_graph(trace)
    events = trace.get("events")
    if not isinstance(events, list):
        raise ValueError("events 必须是数组")

    may_execute = mode == "direct" or confirmed
    decisions = dict.fromkeys(units, "ready" if may_execute else "plan-only")
    released_outputs = {}
    failure_count = dict.fromkeys(units, 0)
    returns = []
    for index, event in enumerate(events):
        location = f"{source}#/events/{index}"
        event = mapping(event, location)
        name = event.get("unit")
        if not isinstance(name, str) or name not in units:
            raise ValueError(f"{location} 指向未规划的单元")
        unit = units[name]
        if not may_execute:
            decision, facts = "refuse", [fact("方案确认", "已确认", "未确认即执行", location)]
        elif decisions[name] in TERMINAL:
            decision, facts = "refuse", [fact("停止条件", "停止此单元", decisions[name], location)]
        else:
            decision, facts = inspect_attempt(unit, event, released_outputs, location)

        if decision == "retry":
            failure_count[name] += 1
            if failure_count[name] >= 3:
                decision = "replan"
        decisions[name] = decision
        if decision == "release":
            released_outputs[name] = event.get("outputs", {})
        else:
            released_outputs.pop(name, None)
        if facts:
            returns.append(feedback(unit, facts))

    if may_execute:
        for name in order:
            unit = units[name]
            missing = sorted(set(unit["inputs"].values()) - released_outputs.keys())
            if missing and decisions[name] == "ready":
                decisions[name] = "wait"
            elif missing and decisions[name] != "refuse":
                decisions[name] = "refuse"
                released_outputs.pop(name, None)
                returns.append(feedback(unit, [fact("上游放行", [], missing, f"{source}#/units/{name}")]))
    return {
        "decisions": decisions,
        "retry": [name for name, decision in decisions.items() if decision == "retry"],
        "feedback": returns,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", help="UTF-8 JSON 轨迹路径，- 从标准输入读取")
    parser.add_argument("--confirmed", action="store_true", help="仅在用户已确认普通模式方案时传入")
    args = parser.parse_args()
    source = args.trace if args.trace != "-" else "stdin.json"
    try:
        raw = Path(args.trace).read_text(encoding="utf-8-sig") if args.trace != "-" else sys.stdin.buffer.read().decode("utf-8-sig")
        trace = json.loads(raw)
        json.dumps(trace, allow_nan=False)
        result = evaluate(trace, args.confirmed, source)
    except (OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}))
        return 2
    print(json.dumps(result, indent=2))
    return int("refuse" in result["decisions"].values())


if __name__ == "__main__":
    sys.exit(main())
