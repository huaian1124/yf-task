"""检查工作图和运行轨迹，计算可放行、须修正和须人工批准的单元。"""

import argparse
from collections import Counter
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
import json
from math import copysign, isfinite
from os import linesep, link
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
    canonical = []
    for raw in names(value, location):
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
    empty_outputs = frozenset()
    for index, entry in enumerate(specs):
        entry = mapping(entry, f"units[{index}]")
        name = entry.get("id")
        if not isinstance(name, str) or not name.strip() or name in units:
            raise ValueError(f"units[{index}] 的 id 为空或重复")
        if entry.get("risk") not in RISKS:
            raise ValueError(f"{name} 的 risk 无效")
        if not mapping(entry.get("checks"), f"{name}.checks"):
            raise ValueError(f"{name} 缺少预先定义的检查条件")
        units[name] = {
            **entry,
            "scope": paths(entry.get("scope"), f"{name}.scope"),
            "inputs": mapping(entry.get("inputs", {}), f"{name}.inputs"),
            "outputs": frozenset(names(entry.get("outputs", []), f"{name}.outputs")) or empty_outputs,
        }
    edges = {}
    for name, unit in units.items():
        for output, producer in unit["inputs"].items():
            if not isinstance(producer, str) or producer not in units or output not in units[producer]["outputs"]:
                raise ValueError(f"{name} 的依赖 {output} 没有声明过该输出的生产单元")
        edges[name] = list(dict.fromkeys(unit["inputs"].values()))
    try:
        upstream = [(name, set(edges[name])) for name in TopologicalSorter(edges).static_order() if edges[name]]
    except CycleError as error:
        raise ValueError("节点依赖图成环：" + " -> ".join(error.args[1])) from error
    return units, upstream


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
    return dict(unit=unit["id"], verdict="fail", reason=[item["check"] for item in facts],
                evidence=facts, scope=unit["scope"])


def verify_evidence(evidence, root, digests=None):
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
        if digests is None:
            digests = {}
        if path not in digests:
            digest = sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(131072), b""):
                    digest.update(block)
            digests[path] = digest.hexdigest()
        return digests[path] == match[2].lower()
    except (OSError, RuntimeError, ValueError):
        return False


def inspect_attempt(unit, event, released_outputs, location, evidence_root=None, require_hashes=False):
    changes = paths(event.get("changes"), f"{location}/changes")
    allowed = [] if unit["risk"] == "irreversible" else unit["scope"]
    if changes and set(changes).difference(allowed):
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
    if checks.keys() - expected.keys():
        return "refuse", [fact("计划中的检查", sorted(expected), sorted(checks), location)]

    failures = []
    digests = {}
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
        elif require_hashes and "#sha256=" not in evidence:
            failures.append(fact(check, "项目内文件#sha256=摘要", "缺少证据哈希", evidence))
        elif evidence_root is not None and not verify_evidence(evidence, evidence_root, digests):
            failures.append(fact(check, "有效的项目内证据哈希", "证据不存在或哈希不符", evidence))
    if failures:
        return "retry", failures

    outputs = mapping(event.get("outputs", {}), f"{location}/outputs")
    if outputs.keys() != unit["outputs"]:
        return "retry", [fact("输出契约", sorted(unit["outputs"]), sorted(outputs), location)]
    return ("await-approval" if unit["risk"] == "irreversible" else "release"), []


class RunAudit:
    def __init__(self, trace, confirmed, source, evidence_root=None, require_hashes=False):
        trace = mapping(trace, source)
        mode = trace.get("mode", "plan")
        if mode not in ("plan", "direct"):
            raise ValueError("mode 必须是 plan 或 direct")
        self.units, self.upstream = load_graph(trace)
        self.source = source
        if require_hashes and evidence_root is None:
            raise ValueError("严格核验需要证据根目录")
        self.require_hashes = require_hashes
        self.evidence_root = evidence_root
        self.may_execute = mode == "direct" or confirmed
        self.decisions = dict.fromkeys(self.units, "ready" if self.may_execute else "plan-only")
        self.released_outputs = {}
        self.failure_count = dict.fromkeys(self.units, 0)
        self.feedback = []
        self.event_count = 0
        self.evidence = {}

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
                decision, facts = inspect_attempt(unit, event, self.released_outputs, location,
                                                  self.evidence_root, self.require_hashes)

            if decision == "retry":
                self.failure_count[name] += 1
                if self.failure_count[name] >= 3:
                    decision = "replan"
            self.decisions[name] = decision
            if decision == "release":
                self.released_outputs[name] = event.get("outputs", {})
            else:
                self.released_outputs.pop(name, None)
            if self.evidence_root is not None:
                if decision in {"release", "await-approval"}:
                    self.evidence[name] = [record["evidence"] for record in event["checks"].values()
                                           if "#sha256=" in record["evidence"]]
                else:
                    self.evidence.pop(name, None)
            if facts:
                self.feedback.append(feedback(unit, facts))
            self.event_count += 1

    def report(self):
        # 只在快照中传播下游状态，后续批次仍按原事件顺序审计。
        decisions = self.decisions.copy()
        released = set(self.released_outputs)
        returns = self.feedback.copy()
        if self.may_execute:
            for name, parents in self.upstream:
                missing = parents - released
                if missing and decisions[name] == "ready":
                    decisions[name] = "wait"
                elif missing and decisions[name] != "refuse":
                    decisions[name] = "refuse"
                    released.discard(name)
                    evidence = fact("上游放行", [], sorted(missing), f"{self.source}#/units/{name}")
                    returns.append(feedback(self.units[name], [evidence]))
        retry = [name for name, decision in decisions.items() if decision == "retry"]
        ready = [name for name, decision in decisions.items() if decision in {"ready", "retry"}]
        return dict(decisions=decisions, retry=retry, ready=ready, feedback=returns)

    def state_identity(self, plan_hash):
        root = str(self.evidence_root) if self.evidence_root is not None else None
        return dict(schema=2 if self.require_hashes else 1, plan_sha256=plan_hash,
                    may_execute=self.may_execute, evidence_root=root)

    def checkpoint(self, plan_hash):
        return dict(**self.state_identity(plan_hash), decisions=self.decisions, released_outputs=self.released_outputs,
                    failure_count=self.failure_count, event_count=self.event_count, feedback=self.feedback,
                    evidence=self.evidence)

    def restore(self, checkpoint, plan_hash):
        data = mapping(checkpoint, "续跑状态")
        if any(key not in data or not same_value(value, data[key]) for key, value in self.state_identity(plan_hash).items()):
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
        pending = {name for name, decision in decisions.items() if decision == "await-approval"}
        refused = sum(value == "refuse" for value in decisions.values())
        if (events < len(history) + len(released) + len(pending)
                or len(history) < sum(failures.values()) + refused):
            raise ValueError("续跑状态的事件数与反馈或已通过单元不符")
        for name, decision in decisions.items():
            count = failures[name]
            if ((decision == "await-approval" and self.units[name]["risk"] != "irreversible")
                    or (decision in {"ready", "plan-only"} and count)
                    or (decision == "retry" and count not in (1, 2))
                    or (decision == "replan" and count != 3)
                    or (count == 3 and decision not in {"replan", "refuse"})):
                raise ValueError(f"{name} 的续跑决策与风险或失败次数不符")
        if outputs.keys() != released or any(
            self.units[name]["risk"] == "irreversible" or not self.may_execute
            or mapping(outputs[name], f"状态输出 {name}").keys() != self.units[name]["outputs"]
            for name in released
        ):
            raise ValueError("续跑状态的放行输出与计划不匹配")
        if self.evidence_root is not None:
            evidence = mapping(data.get("evidence", {}), "状态 evidence")
            if evidence.keys() != released | pending:
                raise ValueError("续跑状态缺少证据索引，请用原计划和完整事件重放")
            digests = {}
            for name, records in evidence.items():
                if not isinstance(records, list) or (self.require_hashes and len(records) != len(self.units[name]["checks"])):
                    raise ValueError(f"{name} 的历史证据清单不完整")
                if any(
                    not isinstance(item, str) or "#sha256=" not in item
                    or not verify_evidence(item, self.evidence_root, digests) for item in records
                ):
                    raise ValueError(f"{name} 的历史证据失效，请重新审计")
            self.evidence = evidence
        self.decisions = {name: decisions[name] for name in self.units}
        self.released_outputs, self.failure_count = outputs, failures
        self.event_count, self.feedback = events, history


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 对象含重复字段")
    return result


def parse_json(raw):
    return json.loads(raw, parse_float=finite_float, parse_constant=finite_float, object_pairs_hook=unique_fields)


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def stream_delta(previous, current, sequence, stable=0):
    previous = previous if previous is not None else {"decisions": {}, "feedback": []}
    decisions, before = previous["decisions"], previous["feedback"]
    after = current["feedback"]
    # 已审计事件的反馈只追加，快照生成的下游反馈从此前缀之后比较。
    end = min(len(before), len(after))
    prefix = next((i for i in range(stable, end) if before[i] != after[i]), end)
    changed = {name: value for name, value in current["decisions"].items() if decisions.get(name) != value}
    result = dict(seq=sequence, d=changed, f=after[prefix:], ready=current["ready"])
    if prefix < len(before):
        result["f_from"] = prefix
    return result


def write_atomic(path, payload, *, replace=False):
    stream = NamedTemporaryFile(dir=path.parent, prefix=".yf-task-", delete=False)
    staged = Path(stream.name)
    try:
        with stream:
            stream.write(payload)
        if replace:
            staged.replace(path)
        else:
            link(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def resume(audit, plan_hash, path, initial_events, append):
    # 锁保护“回读、追加、保存”，暂存文件替换保护已有状态。
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    try:
        lock.touch(exist_ok=False)
    except FileExistsError as error:
        raise ValueError(f"续跑状态正在使用：{path}") from error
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
            saved = compact_json(audit.checkpoint(plan_hash)) + linesep
            write_atomic(path, saved.encode("utf-8"), replace=True)
        return result
    finally:
        lock.unlink(missing_ok=True)


def save_summary_report(path, result):
    payload = (compact_json(result) + "\n").encode("utf-8")
    write_atomic(path, payload)
    counts = dict(sorted(Counter(result["decisions"].values()).items()))
    return dict(report=str(path), sha256=sha256(payload).hexdigest(),
                counts=counts, feedback_count=len(result["feedback"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", help="UTF-8 JSON 轨迹路径，- 从标准输入读取")
    parser.add_argument("--confirmed", action="store_true", help="用户已确认方案")
    parser.add_argument("--compact", action="store_true", help="输出单行 JSON")
    parser.add_argument("--stream", action="store_true", help="从标准输入逐批审计 JSON 数组")
    stream_output = parser.add_mutually_exclusive_group()
    stream_output.add_argument("--delta", action="store_true", help="首批完整，之后仅输出变化")
    stream_output.add_argument("--final-only", action="store_true", help="只输出末态快照")
    parser.add_argument("--state", type=Path, help="保存或续用本地审计状态")
    parser.add_argument("--append", type=Path, help="向 --state 追加本次 JSON 事件批")
    verification = parser.add_mutually_exclusive_group()
    verification.add_argument("--verify-evidence", type=Path, metavar="项目目录",
                              help="核验已标注的证据哈希，允许文字定位")
    verification.add_argument("--require-hashes", type=Path, metavar="项目目录",
                              help="每项检查都须提供可验证的项目内文件哈希")
    parser.add_argument("--summary-report", type=Path, metavar="新报告.json",
                        help="单次审计保存完整报告并输出简报")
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
        root = args.verify_evidence or args.require_hashes
        evidence_root = root.resolve() if root else None
        if evidence_root is not None and not evidence_root.is_dir():
            raise ValueError("证据项目目录不存在")
        state = args.state.resolve() if args.state else None
        if state and state in {path.resolve() for path in (Path(args.trace), args.append) if path is not None}:
            raise ValueError("状态文件路径必须与计划和追加事件文件不同")
        audit = RunAudit(trace, args.confirmed, source, evidence_root, args.require_hashes is not None)
        if state:
            result = resume(audit, sha256(raw).hexdigest(), state, trace.get("events", []), args.append)
        else:
            audit.append(trace.get("events", [] if args.stream else None))
            result = None
            for line in sys.stdin.buffer if args.stream else ():
                if line.isspace():
                    continue
                stable = len(audit.feedback) if args.delta and result is not None else 0
                audit.append(parse_json(line.decode("utf-8")))
                if not args.final_only:
                    previous, result = result, audit.report()
                    delta = stream_delta(previous, result, audit.event_count, stable) if args.delta else result
                    print(compact_json(delta), flush=True)
            result = result if result is not None else audit.report()
        if args.summary_report is not None:
            print(compact_json(save_summary_report(args.summary_report, result)))
        elif not args.stream or args.final_only:
            compact = args.stream or args.compact or not sys.stdout.isatty()
            print(compact_json(result) if compact else json.dumps(result, ensure_ascii=False, indent=2),
                  flush=args.stream)
    except (OSError, ValueError, RecursionError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False))
        return 2
    return int("refuse" in result["decisions"].values())


if __name__ == "__main__":
    sys.exit(main())
