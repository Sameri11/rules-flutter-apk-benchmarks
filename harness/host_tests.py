#!/usr/bin/env python3
"""Parses and gates host-test results: flutter test --machine, BEP, JUnit and execution logs.

Every function reads files or text and raises HostTestError when a result cannot be trusted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

KERNEL_MNEMONIC = "DartTestKernel"
# Bazel test flags the timed run adds to the shared argv.
BAZEL_TEST_FLAGS = ("--keep_going", "--test_output=errors", "--noexecution_log_sort")


class HostTestError(RuntimeError):
    pass


def inventory_sha256(records):
    normalized = [list(record) for record in sorted(records)]
    return hashlib.sha256(json.dumps(normalized, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def check_inventory(records, count, sha256):
    observed = inventory_sha256(records)
    if len(records) != count or observed != sha256:
        raise HostTestError(f"case inventory mismatch: {len(records)} cases, digest {observed}; "
                            f"expected {count} cases, digest {sha256}")
    return observed


def source_suites(tree: Path, package):
    return sorted(path.relative_to(tree / package).as_posix()
                  for path in (tree / package / "test").rglob("*_test.dart"))


def label_parts(label):
    package, _, name = label.removeprefix("//").partition(":")
    if not package or not name:
        raise HostTestError(f"malformed test label {label!r}")
    return package, name


def declared_labels(tree: Path, packages):
    # flutter_test_suite names each member after its file without .dart.
    return {f"//{package}:{suite.removesuffix('.dart')}"
            for package in packages for suite in source_suites(tree, package)}


def parse_machine(text, package):
    """Returns (suite files, case records, done, error events) from flutter test --machine."""
    suites, tests, records = {}, {}, []
    done, errors = None, 0
    for number, line in enumerate(text.splitlines(), 1):
        # stderr is interleaved: the tool's download and progress lines are not events.
        if not line.startswith(("{", "[")):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as error:
            raise HostTestError(f"{package}: machine output line {number} is invalid JSON: {error}")
        if isinstance(event, list):
            continue
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise HostTestError(f"{package}: invalid machine event on line {number}")
        kind = event["type"]
        try:
            if kind == "suite":
                path = event["suite"]["path"]
                marker = package + "/"
                if marker not in path:
                    raise HostTestError(f"{package}: suite path outside package: {path}")
                rel = path.split(marker, 1)[1]
                if not rel.startswith("test/"):
                    raise HostTestError(f"{package}: suite outside test/: {rel}")
                suites[event["suite"]["id"]] = rel
            elif kind == "testStart":
                test = event["test"]
                tests[test["id"]] = (suites[test["suiteID"]], test["name"])
            elif kind == "testDone":
                file, name = tests[event["testID"]]
                result = ("skip" if event.get("skipped") or event.get("result") == "skipped"
                          else event.get("result"))
                outcome = {"success": "pass", "failure": "fail", "error": "error", "skip": "skip"}.get(result)
                if outcome is None:
                    raise HostTestError(f"{package}: unknown Flutter machine test result {result!r}")
                # Hidden passes and skips are loading and teardown pseudo-tests.
                if not (event.get("hidden") and outcome in ("pass", "skip")):
                    records.append((package, file, name, outcome))
            elif kind == "error":
                errors += 1
            elif kind == "done":
                done = event["success"]
        except (KeyError, TypeError) as error:
            raise HostTestError(f"{package}: incomplete machine event: {error}")
    if not isinstance(done, bool):
        raise HostTestError(package + ": machine output has no done event")
    return sorted(set(suites.values())), records, done, errors


def machine_records(package, text, returncode):
    """Returns (suite files, case records) of a fully passing flutter test --machine run."""
    suites, records, done, errors = parse_machine(text, package)
    if returncode or not done or errors or any(record[3] != "pass" for record in records):
        raise HostTestError(f"{package}: stock tests failed (exit {returncode}, done {done}, "
                            f"{errors} errors, {sum(r[3] != 'pass' for r in records)} non-passing cases)")
    return suites, records


def stock_records(tree: Path, package, text, returncode):
    suites, records = machine_records(package, text, returncode)
    if suites != source_suites(tree, package):
        raise HostTestError(f"{package}: stock suites differ from the source test inventory")
    return records


def failed_cases(records):
    return [record[2] for record in records if record[3] in ("fail", "error")]


def _json_objects(path: Path):
    decoder, text, position = json.JSONDecoder(), path.read_text(), 0
    while position < len(text):
        if text[position].isspace():
            position += 1
            continue
        item, position = decoder.raw_decode(text, position)
        yield item


def parse_bep(path: Path):
    """Returns ({label: [TestResult]}, {label: [TestSummary]}) from a JSON build event stream."""
    if not path.is_file():
        raise HostTestError("Bazel wrote no build event stream")
    results, summaries = {}, {}
    for event in _json_objects(path):
        for key, table in (("testResult", results), ("testSummary", summaries)):
            if key in event:
                label = event.get("id", {}).get(key, {}).get("label")
                if not isinstance(label, str):
                    raise HostTestError(f"Bazel {key} event has no label")
                table.setdefault(label, []).append(event[key])
    return results, summaries


def kernel_spawns(path: Path):
    if not path.is_file():
        raise HostTestError("Bazel wrote no execution log")
    return [item for item in _json_objects(path) if item.get("mnemonic") == KERNEL_MNEMONIC]


def junit_cases(xml: Path):
    """Returns [(classname, name, outcome)] from one JUnit file."""
    try:
        root = ET.parse(xml).getroot()
    except ET.ParseError as error:
        raise HostTestError(f"invalid JUnit file {xml}: {error}")
    cases = []
    for case in root.iter("testcase"):
        name = case.get("name")
        if name is None:
            raise HostTestError(f"JUnit testcase without a name in {xml}")
        outcome = ("fail" if case.find("failure") is not None else
                   "error" if case.find("error") is not None else
                   "skip" if case.find("skipped") is not None else "pass")
        cases.append((case.get("classname", ""), name, outcome))
    return cases


def package_relative(classname, package):
    marker = package + "/"
    if classname.startswith(marker):
        return classname[len(marker):]
    index = classname.find("/" + marker)
    if index < 0:
        raise HostTestError(f"{classname!r} does not name {package}")
    return classname[index + 1 + len(marker):]


def junit_xml(tree: Path, label):
    package, name = label_parts(label)
    return tree / "bazel-testlogs" / package / name / "test.xml"


def junit_records(tree: Path, packages):
    """Returns (case records, labels with a JUnit file) from bazel-testlogs."""
    records, labels = [], set()
    for package in packages:
        directory = tree / "bazel-testlogs" / package
        for xml in sorted(directory.rglob("test.xml")) if directory.exists() else []:
            rel = xml.relative_to(directory).as_posix()
            if not rel.startswith("test/") or not rel.endswith("/test.xml"):
                raise HostTestError(f"unexpected JUnit path {package}/{rel}")
            name = rel.removesuffix("/test.xml")
            labels.add(f"//{package}:{name}")
            for classname, case, outcome in junit_cases(xml):
                if package_relative(classname, package) != name + ".dart":
                    raise HostTestError(f"JUnit testcase {case!r} names another file than {xml}")
                records.append((package, name + ".dart", case, outcome))
    return records, labels


def kept_records(row_dir: Path, packages):
    """Case records from a row's kept diagnostics: stock machine output, else Bazel JUnit files."""
    machine = row_dir / "machine"
    if machine.is_dir():
        return [record for package in packages
                for record in machine_records(package, (machine / (package + ".jsonl")).read_text(), 0)[1]]
    records, labels = junit_records(row_dir, packages)
    if not labels:
        raise HostTestError(f"{row_dir} holds neither machine output nor JUnit files")
    return records


def _worker(spawn):
    return "worker" in str(spawn.get("runner", "")).lower()


def bazel_gates(scenario, declared, results, summaries, junit_labels, kernels, edit=None):
    """Checks one Bazel row's results and cache behaviour; returns its facts."""
    if not declared:
        raise HostTestError("no declared test targets")
    if set(results) != declared or set(summaries) != declared:
        raise HostTestError(f"BEP test labels differ from the declared targets: {len(declared)} declared, "
                            f"{len(results)} results, {len(summaries)} summaries")
    if junit_labels != declared:
        raise HostTestError(f"JUnit labels differ from the declared targets: {len(junit_labels)} of {len(declared)}")
    for label in sorted(declared):
        if len(results[label]) != 1 or results[label][0].get("status") != "PASSED":
            raise HostTestError(label + " must have exactly one PASSED test result")
        if len(summaries[label]) != 1 or summaries[label][0].get("overallStatus") != "PASSED":
            raise HostTestError(label + " must have exactly one PASSED test summary")
    if any(result.get("cachedLocally") for values in results.values() for result in values):
        raise HostTestError("a test result came from the local output-base cache")
    hits = {label for label, values in results.items()
            if values[0].get("executionInfo", {}).get("cachedRemotely")}
    executed = [spawn for spawn in kernels if not spawn.get("cacheHit", False)]
    fallback = sorted({str(spawn.get("targetLabel")) for spawn in executed if not _worker(spawn)})
    if fallback:
        raise HostTestError("test kernels compiled outside the persistent worker: " + ", ".join(fallback[:5]))
    if scenario == "cold":
        compiled = {spawn.get("targetLabel") for spawn in executed}
        missing = sorted(label for label in declared if label + "_kernel" not in compiled)
        if hits or missing:
            raise HostTestError(f"cold gate: {len(hits)} remote test hits, "
                                f"{len(missing)} targets without a compiled kernel")
    if scenario == "warm" and (hits != declared or executed):
        raise HostTestError(f"warm gate: {len(hits)} of {len(declared)} remote test hits, "
                            f"{len(executed)} kernels compiled")
    edited_target_ran = edited_kernel_ran = None
    if edit is not None:
        target, kernel = edit["target"], edit["kernel_target"]
        if target not in declared:
            raise HostTestError(f"edited target {target} is not a declared test target")
        edited_target_ran = target not in hits
        edited_kernel_ran = any(spawn.get("targetLabel") == kernel for spawn in executed)
        if not (edited_target_ran and edited_kernel_ran):
            raise HostTestError(f"edit gate: {target} ran={edited_target_ran}, {kernel} compiled={edited_kernel_ran}")
    return {"declared": len(declared), "bep_results": len(results), "junit_labels": len(junit_labels),
            "remote_hits": len(hits), "remote_misses": len(declared) - len(hits),
            "executed_kernels": len(executed), "worker_kernels": sum(map(_worker, executed)),
            "edited_target_ran": edited_target_ran, "edited_kernel_ran": edited_kernel_ran}


def main(argv=None):
    import manifest
    parser = argparse.ArgumentParser(description="Re-checks a kept row's cases against the app's pinned inventory.")
    parser.add_argument("command", choices=("inventory",))
    parser.add_argument("app")
    parser.add_argument("row_dir", type=Path, help="one row's directory from a diagnostics artifact")
    parser.add_argument("--edited", action="store_true", help="expect the test edit's inventory")
    args = parser.parse_args(argv)
    tests = manifest.load(args.app).get("tests")
    if tests is None:
        raise SystemExit(f"app {args.app!r} has no tests section")
    try:
        records = kept_records(args.row_dir, tests["packages"])
        observed = check_inventory(records, tests["case_count"],
                                   tests["edited_inventory_sha256" if args.edited else "inventory_sha256"])
    except HostTestError as error:
        print(f"rejected: {error}", file=sys.stderr)
        return 1
    print(f"{len(records)} cases, inventory {observed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
