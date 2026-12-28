#!/usr/bin/env python3
"""Collect, validate, summarize and persist one run: one record per app.

`report.py show <record.json>` renders the summary of a stored record.
"""
import base64
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from datetime import datetime

import manifest
from failures import failed_step_output, transient_failure_lines

REPO = os.environ.get("GITHUB_REPOSITORY", "")
RUN = os.environ.get("GITHUB_RUN_ID", "")
ATTEMPT = int(os.environ.get("GITHUB_RUN_ATTEMPT", "0"))
WORKFLOW_SHA = os.environ.get("GITHUB_SHA", "")
TOKEN = os.environ.get("GH_TOKEN", "")
INFRASTRUCTURE = "infrastructure"
FINDING = "finding"
# Stock CI has no incremental edit build or test run, so its clean warm row stands in for edits.
KINDS = {
    "apk": {"rows": {"stock": ("cold", "warm"), "bazel": ("cold", "warm", "lib")},
            "compared": {"stock": {"cold": "cold", "warm": "warm", "edit": "warm"},
                         "bazel": {"cold": "cold", "warm": "warm", "edit": "lib"}},
            "timed": {"stock": "stock-flutter-build-apk", "bazel": "bazel-build-apk"},
            "measure": "validated_apk", "schema": 3, "directory": "", "pair_job": "APK pair",
            "proof_kind": "current-debug-apk-timing", "title": "paired debug APK benchmark",
            "subject": "Record APK benchmark"},
    "tests": {"rows": {"stock": ("cold", "warm"), "bazel": ("cold", "warm", "test", "lib")},
              "compared": {"stock": {"cold": "cold", "warm": "warm", "test_edit": "warm", "library_edit": "warm"},
                           "bazel": {"cold": "cold", "warm": "warm", "test_edit": "test", "library_edit": "lib"}},
              "timed": {"stock": "stock-flutter-test", "bazel": "bazel-test"},
              "measure": "validated_result", "schema": 1, "directory": "host-tests/",
              "pair_job": "Host test pair", "proof_kind": "current-host-test-timing",
              "title": "paired host-test benchmark", "subject": "Record host-test benchmark"},
}
KIND = os.environ.get("BENCHMARK_KIND")
SPEC = KINDS.get(KIND)
# The caller workflow's job; GitHub prefixes every called-workflow job name with it.
CALLER_JOB = "benchmark"
SEED_CAPS = {"stock": 8 * 1024**3, "bazel": 3 * 1024**3}
VERDICT_PAIRS = 4
THRESHOLD_SECONDS = 10


def gh(*args, check=True):
    result = subprocess.run(["gh", *args], text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env={**os.environ, "GH_TOKEN": TOKEN})
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or "gh command failed")
    return result


def proofs_from_log(log):
    """Decodes every row proof a pair job printed, keyed by row id."""
    proofs = {}
    for match in re.finditer(r"APK_TIMING_META (\S+) (\{[^\r\n]+\})", log):
        row_id = match[1]
        if row_id in proofs:
            raise ValueError(f"repeated timing proof for {row_id}")
        meta = json.loads(match[2])
        if meta.get("encoding") != "gzip+base64" or not 1 <= meta.get("chunks", 0) <= 2048:
            raise ValueError(f"invalid proof metadata for {row_id}")
        chunks = {}
        pattern = r"APK_TIMING_CHUNK " + re.escape(row_id) + r" (\d+)/(\d+) ([A-Za-z0-9+/=]+)"
        for chunk in re.finditer(pattern, log):
            index, count = int(chunk[1]), int(chunk[2])
            if count != meta["chunks"] or not 1 <= index <= count or index in chunks:
                raise ValueError(f"invalid proof chunk for {row_id}")
            chunks[index] = chunk[3]
        if len(chunks) != meta["chunks"]:
            raise ValueError(f"incomplete proof chunks for {row_id}")
        raw = gzip.decompress(base64.b64decode("".join(chunks[i] for i in range(1, len(chunks) + 1))))
        if hashlib.sha256(raw).hexdigest() != meta.get("sha256"):
            raise ValueError(f"proof digest mismatch for {row_id}")
        proofs[row_id] = json.loads(raw)
    return proofs


def median(values):
    values = sorted(values)
    return (values[(len(values) - 1) // 2] + values[len(values) // 2]) / 2


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def persist_results(outputs, subject):
    """Write each app's record to results/<app>/[<kind dir>/]<run>-<attempt>.json on the results branch."""
    branch = "benchmark-results"
    with tempfile.TemporaryDirectory(prefix="benchmark-results-") as directory:
        path = Path(directory)
        subprocess.run(["git", "init", "-q", "-b", branch], cwd=path, check=True)
        subprocess.run(["git", "config", "user.name", "github-actions[bot]"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], cwd=path, check=True)
        remote = gh("api", f"repos/{REPO}/git/ref/heads/{branch}", check=False)
        if remote.returncode == 0:
            subprocess.run(["git", "remote", "add", "origin", f"https://github.com/{REPO}.git"], cwd=path, check=True)
            subprocess.run(["git", "fetch", "--depth=1", "origin", branch], cwd=path, check=True)
            subprocess.run(["git", "checkout", "-B", branch, "FETCH_HEAD"], cwd=path, check=True)
        for app, output in outputs.items():
            target = path / "results" / app / f"{SPEC['directory']}{RUN}-{ATTEMPT}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(output)
            subprocess.run(["git", "add", str(target.relative_to(path))], cwd=path, check=True)
        subprocess.run(["git", "commit", "-m", f"{subject} {RUN}-{ATTEMPT}"], cwd=path, check=True)
        push_env = {**os.environ, "GIT_ASKPASS": "echo", "GIT_TERMINAL_PROMPT": "0"}
        subprocess.run(["git", "-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {base64.b64encode(('x-access-token:'+TOKEN).encode()).decode()}",
                        "push", "https://github.com/" + REPO + ".git", branch], cwd=path, env=push_env, check=True)


def pair_job_name(app, pair):
    return f"{app['id']} / {SPEC['pair_job']} {pair['pair']} / {pair['order']}"


def lock_job_name(app, arm):
    return f"{app['id']} / Prepare module lock / {arm}"


def seed_key(app, pair, arm, engine):
    return f"apk-pair-{RUN}-{ATTEMPT}-{WORKFLOW_SHA}-{app['id']}-{pair}-{arm}-{engine}-cold"


def epoch_seconds(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def check_test_argv(app, engine, argv):
    if engine == "stock":
        if not argv or not argv[0].endswith("/flutter") or argv[1:] != ["test", "--no-pub", "--machine"]:
            raise ValueError("stock timed test argv differs from the benchmark command")
        return
    required = ("test", "--disk_cache=", "--lockfile_mode=error", "--jobs=128",
                "--remote_download_outputs=toplevel", "--keep_going", "--test_output=errors",
                "--noexecution_log_sort", *app["tests"]["targets"])
    path_flags = ("--output_base=", "--repository_cache=", "--bazelrc=", "--build_event_json_file=",
                  "--execution_log_json_file=")
    if (not argv or not argv[0].endswith("/bazel")
            or any(value not in argv for value in required)
            or not all(any(arg.startswith(prefix) for arg in argv) for prefix in path_flags)):
        raise ValueError("Bazel timed test argv is missing required benchmark flags")


def check_tests(app, scenario, engine, tests):
    spec = app["tests"]
    cases = tests.get("cases") or {}
    expected = spec["edited_inventory_sha256"] if scenario == "test" else spec["inventory_sha256"]
    if cases.get("count") != spec["case_count"] or cases.get("inventory_sha256") != expected:
        raise ValueError("case inventory differs from the manifest")
    facts = tests.get("bazel") or {}
    if engine == "bazel" and not (facts.get("declared", 0) > 0 and
                                  facts.get("declared") == facts.get("bep_results") == facts.get("junit_labels")):
        raise ValueError("Bazel test gate facts missing or inconsistent")
    controls = tests.get("controls") or []
    if scenario == "cold" and (len(controls) != len(spec["controls"])
                               or not all(c.get("rejected") for c in controls)):
        raise ValueError("broken-input controls were not all rejected")


def check_argv(app, engine, argv):
    if engine == "stock":
        expected = manifest.stock_argv(app, "flutter")[1:]
        if (not argv or not argv[0].endswith("/flutter")
                or len(argv) != len(expected) + 1 or argv[1:] != expected):
            raise ValueError("stock timed build argv differs from the benchmark command")
        return
    required = ("build", "--disk_cache=", "--lockfile_mode=error", "--jobs=128",
                "--remote_download_outputs=toplevel", manifest.bazel_platforms(app),
                *app["bazel"]["flags"],
                "-c", "fastbuild", "--merge_android_manifest_permissions",
                "--experimental_record_metrics_for_all_mnemonics",
                "--@@protobuf+//bazel/toolchains:prefer_prebuilt_protoc", app["bazel"]["target"])
    path_flags = ("--output_base=", "--repository_cache=", "--downloader_config=",
                  "--bazelrc=", "--build_event_json_file=")
    if (not argv or not argv[0].endswith("/bazel")
            or any(value not in argv for value in required)
            or not all(any(arg.startswith(prefix) for arg in argv) for prefix in path_flags)
            or not any(arg.startswith("--downloader_config=") and
                       arg.endswith("/.ci-rules/.bazelrc.android.downloader") for arg in argv)):
        raise ValueError("Bazel timed build argv is missing required benchmark flags")


def check_row(app, row, proof, spec):
    pair, arm, scenario, engine = row["pair"], row["arm"], row["scenario"], spec["engine"]
    if (proof.get("head"), str(proof.get("run_id")), str(proof.get("attempt")), proof.get("app")) != (
            WORKFLOW_SHA, RUN, str(ATTEMPT), app["id"]):
        raise ValueError("proof run/workflow/app identity mismatch")
    body = proof["body"]
    row["failure_class"] = body.get("failure_class")
    ident = body.get("identity", {})
    if (ident.get("head"), str(ident.get("run_id")), str(ident.get("attempt")), ident.get("app"),
            ident.get("engine"), ident.get("scenario"), ident.get("pair"), ident.get("arm")) != (
            WORKFLOW_SHA, RUN, str(ATTEMPT), app["id"], engine, scenario, pair, arm):
        raise ValueError("proof row identity mismatch")
    if ident.get("abis") != app["abis"] or ident.get("repository") != app["repository"]:
        raise ValueError("row ABI set or repository differs from the app")
    if ident.get("app_commit") != spec["app_sha"]:
        raise ValueError("row app commit differs from the arm")
    if engine == "bazel" and ident.get("rules_revision") != spec["rules_sha"]:
        raise ValueError("row rules commit differs from the arm")
    if body.get("workflow_job_status") != "success":
        failure = (body.get("failure") or {}).get("message", "")
        raise ValueError("row steps did not attest success" + (f": {failure[:300]}" if failure else ""))
    if proof.get("kind") != SPEC["proof_kind"]:
        raise ValueError("proof kind differs from the workflow's kind")
    measure = SPEC["measure"] + "_seconds"
    timed = [command for command in body.get("commands", []) if command.get("name") == SPEC["timed"][engine]]
    count = len(app["tests"]["packages"]) if KIND == "tests" and engine == "stock" else 1
    if len(timed) != count or not all(isinstance(command.get("argv"), list) for command in timed):
        raise ValueError("timed build command and argv missing from proof")
    for command in timed:
        (check_argv if KIND == "apk" else check_test_argv)(app, engine, command["argv"])
    argv = timed[0]["argv"]
    clock = body.get("workflow_clock") or {}
    start, end = clock.get("job_start_epoch"), clock.get("row_end_epoch")
    row.update(engine=engine, **{measure: body.get("required_result_duration_seconds")},
               row_seconds=round(end - start, 3) if finite(start) and finite(end) else None,
               row_start_epoch=start,
               repository_cache_before=body.get("repository_cache_before"),
               remote_cache=body.get("remote_cache"), workflow_clock=clock,
               cache=body.get("cache_metrics"),
               timed_build_argv=argv, lock_diff=body.get("lock_diff"),
               rules_commit=ident.get("rules_revision") or None, app_commit=ident.get("app_commit"),
               runner=body.get("runner"), bazel_profile=body.get("bazel_profile"),
               bazel_critical_path=body.get("bazel_critical_path"),
               diagnostics=body.get("diagnostics"))
    if KIND == "apk":
        row["artifact"] = body.get("artifact")
    else:
        tests = body.get("tests") or {}
        row.update(tests=tests, command_seconds=tests.get("command_seconds"))
    if not finite(row[measure]) or not finite(row["row_seconds"]):
        raise ValueError("missing timed result/row duration")
    if KIND == "tests":
        check_tests(app, scenario, engine, row["tests"])
    key = seed_key(app, pair, arm, engine)
    if engine == "bazel":
        lock = row["lock_diff"] or {}
        if (not isinstance(lock.get("regenerated"), bool)
                or not isinstance(lock.get("diff_stat"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", lock.get("lock_sha256", ""))):
            raise ValueError("Bazel module lock refresh proof missing")
        inventory = row["repository_cache_before"] or {}
        if not inventory or any(v.get("bytes") != 0 or v.get("files") != 0 for v in inventory.values()):
            raise ValueError("Bazel repository cache is not empty")
        if (row["remote_cache"] or {}).get("salt", "") != f"{RUN}/{ATTEMPT}/{app['id']}/{pair}/{arm}":
            raise ValueError("remote cache salt mismatch")
    operations = (row["cache"] or {}).get("operations", [])
    if scenario == "cold":
        pack = next((o for o in operations if o.get("command") == "pack"), {})
        cap = SEED_CAPS[engine]
        if pack.get("status") != "ok" or pack.get("key") != key or pack.get("combined_bytes", cap + 1) > cap:
            raise ValueError("local seed pack/key/cap proof failed")
    else:
        restore = next((o for o in operations if o.get("command") == "restore"), {})
        if not (clock.get("cache_hit") is True and clock.get("cache_expected_key") == key and
                clock.get("cache_matched_key") == key and restore.get("status") == "ok" and
                restore.get("key") == key):
            raise ValueError("exact seed restore proof failed")
        if not any(o.get("command") == "pack" and o.get("status") == "skipped" for o in operations):
            raise ValueError("reader published a seed")


def digest_gates(app, arms, pairs, table):
    errors = []
    if not pairs:
        return ["no pair definitions available"]
    for arm, spec in arms.items():
        artifact = lambda pair, scenario: (table.get((pair, arm, scenario), {}).get("artifact") or {})
        indices = [p["pair"] for p in pairs]
        def has_row(pair, scenario):
            row = table.get((pair, arm, scenario))
            return row is not None and finite(row.get("validated_apk_seconds")) and bool(row.get("artifact"))
        present = [p for p in indices if all(has_row(p, s) for s in
                                              (("cold", "warm", "lib") if spec["engine"] == "bazel"
                                               else ("cold", "warm")))]
        if spec["engine"] == "bazel":
            plain = [artifact(p, s).get("sha256") for p in present for s in ("cold", "warm")]
            edits = [artifact(p, "lib").get("sha256") for p in present]
            if plain and (not plain[0] or any(x != plain[0] for x in plain)):
                errors.append(f"arm {arm}: Bazel APK digests differ across cold/warm rows")
            if edits and (not edits[0] or any(x != edits[0] for x in edits) or
                          (plain and edits[0] == plain[0])):
                errors.append(f"arm {arm}: Bazel Dart-edit APK digest gate failed")
            continue
        present = [p for p in indices if table.get((p, arm, "cold")) and table.get((p, arm, "warm"))]
        for p in present:
            if not artifact(p, "cold").get("sha256") or artifact(p, "warm").get("sha256") != artifact(p, "cold").get("sha256"):
                errors.append(f"arm {arm}: stock warm APK differs from its cold row in pair {p}")
        if not present:
            continue
        if app["stock"]["digest_policy"] == "sha256":
            digests = {artifact(p, "cold").get("sha256") for p in present}
            if len(digests) != 1:
                errors.append(f"arm {arm}: stock cold APK digests differ across pairs")
            continue
        first = artifact(present[0], "cold")
        identity = (first.get("kernel_sha256"), first.get("bytes"), first.get("member_count"),
                    first.get("native_inventory"))
        signer = first.get("signing", {}).get("digests")
        for p in present[1:]:
            other = artifact(p, "cold")
            if ((other.get("kernel_sha256"), other.get("bytes"), other.get("member_count"),
                 other.get("native_inventory")) != identity
                    or other.get("signing", {}).get("digests") == signer):
                errors.append(f"arm {arm}: stock cold in pair {p} is not signature-only variation")
    return errors


def verdict(differences):
    if len(differences) != VERDICT_PAIRS:
        return None
    mean = sum(differences) / VERDICT_PAIRS
    sample_sd = math.sqrt(sum((delta - mean) ** 2 for delta in differences) / (VERDICT_PAIRS - 1))
    half_width = 2.353 * sample_sd / 2
    lower, upper = mean - half_width, mean + half_width
    e1 = (differences[0] + differences[1]) / 2
    e2 = (differences[2] + differences[3]) / 2
    order_effect = (sum(differences[1::2]) / 2 - sum(differences[::2]) / 2) / 2
    excludes_zero = lower > 0 or upper < 0
    if excludes_zero and abs(mean) >= THRESHOLD_SECONDS:
        label = "B faster" if mean < 0 else "B slower"
    else:
        label = "no clear difference"
    return {"label": label, "e1_seconds": e1, "e2_seconds": e2,
            "balanced_b_minus_a_seconds": mean, "half_width_seconds": half_width,
            "interval_seconds": [lower, upper], "order_effect_seconds": order_effect}


def arm_stats(values):
    return {"median": median(values), "min": min(values), "max": max(values)} if values else None


def comparisons_for(arms, pairs, table, valid):
    comparisons = []
    measure = SPEC["measure"]
    for scenario in SPEC["compared"]["stock"]:
        rows_from = {arm: SPEC["compared"][spec["engine"]][scenario] for arm, spec in arms.items()}
        group = {arm: [table.get((p["pair"], arm, rows_from[arm]), {}) for p in pairs] for arm in arms}
        complete = all(finite(row.get(measure + "_seconds")) for rows in group.values() for row in rows)
        seconds = {arm: [row.get(measure + "_seconds") for row in rows] for arm, rows in group.items()}
        differences = ([round(b - a, 3) for a, b in zip(seconds["a"], seconds["b"])]
                       if complete else [])
        critical = {}
        for arm, rows in group.items():
            values = [(row.get("bazel_critical_path") or {}).get("seconds") for row in rows]
            values = [v for v in values if finite(v)]
            critical[arm] = median(values) if values else None
        row_wall = {arm: arm_stats([r["row_seconds"] for r in rows if finite(r.get("row_seconds"))])
                    for arm, rows in group.items()}
        comparisons.append({
            "scenario": scenario, "rows_from": rows_from, "n_pairs": len(pairs) if complete else 0,
            "orders": [p["order"] for p in pairs],
            measure + "_seconds": seconds,
            measure + "_stats": {arm: arm_stats(values) if complete else None
                                 for arm, values in seconds.items()},
            "row_seconds_stats": row_wall,
            "b_minus_a_seconds": differences,
            "median_b_minus_a_seconds": median(differences) if differences else None,
            "order_balanced_verdict": verdict(differences) if valid and complete else None,
            "bazel_critical_path_median_seconds": critical,
            "verdict": (verdict(differences)["label"] if valid and complete and len(differences) == VERDICT_PAIRS
                        else "invalid")})
    return comparisons


def list_jobs():
    lines = gh("api", "--paginate", "--jq", ".jobs[]",
               f"repos/{REPO}/actions/runs/{RUN}/attempts/{ATTEMPT}/jobs?per_page=100").stdout
    by_name = {}
    for line in lines.splitlines():
        if line.strip():
            job = json.loads(line)
            by_name.setdefault(job["name"].removeprefix(CALLER_JOB + " / "), []).append(job)
    return by_name


def job_log(job):
    return gh("api", "--allow-escape-sequences", f"repos/{REPO}/actions/jobs/{job['id']}/logs").stdout


class Issues:
    """Validity issues, each marked infrastructure (redispatch) or finding."""

    def __init__(self):
        self.items = []

    def add(self, message, kind=FINDING):
        self.items.append({"issue": message, "class": kind})

    def messages(self):
        return [item["issue"] for item in self.items]


def collect_locks(app, arms, by_name, issues):
    """Returns the lock job records and whether a lock job failed on a download."""
    records, infrastructure = [], False
    for arm, spec in arms.items():
        if spec["engine"] != "bazel":
            continue
        name = lock_job_name(app, arm)
        matches = by_name.get(name, [])
        record = {"name": name, "arm": arm, "job_ids": [j["id"] for j in matches]}
        records.append(record)
        if len(matches) != 1:
            issues.add(f"{name}: missing or duplicate job")
            continue
        job = matches[0]
        record["conclusion"] = job.get("conclusion")
        if job.get("conclusion") == "success":
            continue
        try:
            lines = transient_failure_lines(failed_step_output(job_log(job)))
        except Exception as exc:
            lines = []
            issues.add(f"{name}: could not read job log: {exc}")
        record["transient_failure_lines"] = lines
        infrastructure = infrastructure or bool(lines)
        issues.add(f"{name}: job concluded {job.get('conclusion')}",
                   INFRASTRUCTURE if lines else FINDING)
    return records, infrastructure


def collect_apk(app, arms, pairs, by_name, issues, lock_infrastructure):
    rows, pair_jobs = [], []
    for pair in pairs:
        name = pair_job_name(app, pair)
        order = (pair["first"], pair["second"])
        expected = [(arm, scenario) for arm in order for scenario in SPEC["rows"][arms[arm]["engine"]]]
        matches = by_name.get(name, [])
        record = {"name": name, "pair": pair["pair"], "order": pair["order"],
                  "job_ids": [j["id"] for j in matches]}
        pair_jobs.append(record)
        proofs, succeeded = {}, False
        # A pair job that failed at its lock download inherits the lock job's class.
        job_class = INFRASTRUCTURE if lock_infrastructure else FINDING
        log = ""
        if len(matches) != 1:
            issues.add(f"{name}: missing or duplicate job", job_class)
        else:
            job = matches[0]
            record.update(job_id=job["id"], conclusion=job.get("conclusion"))
            succeeded = job.get("status") == "completed" and job.get("conclusion") == "success"
            try:
                if job.get("started_at") and job.get("completed_at"):
                    record["provider_seconds"] = epoch_seconds(job["completed_at"]) - epoch_seconds(job["started_at"])
                # Failed jobs still print the proofs of the rows they ran; they carry the failure class.
                if job.get("conclusion") != "skipped":
                    log = job_log(job)
                    proofs = proofs_from_log(log)
                if job.get("runner_name"):
                    for proof in proofs.values():
                        proof.setdefault("body", {}).setdefault("runner", {})["runner_name"] = job["runner_name"]
            except Exception as exc:
                issues.add(f"{name} ({job['id']}): {exc}")
            classes = {(proof.get("body") or {}).get("failure_class") for proof in proofs.values()}
            if INFRASTRUCTURE in classes and "build" not in classes:
                job_class = INFRASTRUCTURE
            elif "build" in classes:
                job_class = FINDING
            elif not succeeded and transient_failure_lines(failed_step_output(log)):
                # No row explains the failure, e.g. a checkout or setup step failed first.
                job_class = INFRASTRUCTURE
            if not succeeded:
                issues.add(f"{name} ({job['id']}): job concluded {job.get('conclusion')}", job_class)
        pair_rows = []
        for arm, scenario in expected:
            row_id = f"{pair['pair']}-{arm}-{scenario}"
            row = {"name": f"{name} / {arm} / {scenario}", "row_id": row_id, "pair": pair["pair"],
                   "order": pair["order"], "arm": arm, "scenario": scenario}
            try:
                if row_id not in proofs:
                    raise ValueError("row proof missing")
                check_row(app, row, proofs[row_id], arms[arm])
            except Exception as exc:
                row["evidence_error"] = str(exc)
                if row_id in proofs:
                    kind = INFRASTRUCTURE if row.get("failure_class") == INFRASTRUCTURE else FINDING
                else:
                    kind = job_class if not succeeded else FINDING
                issues.add(f"{row['name']}: {exc}", kind)
            rows.append(row)
            pair_rows.append(row)
        starts = {arm: [r.get("row_start_epoch") for r in pair_rows if r["arm"] == arm] for arm in order}
        if (all(finite(x) for values in starts.values() for x in values)
                and max(starts[order[0]]) >= min(starts[order[1]])):
            issues.add(f"{name}: arm blocks did not run in order {pair['order']}")
        if all(r.get("runner") for r in pair_rows):
            runners = {(r["runner"] or {}).get("runner_name") for r in pair_rows}
            if len(runners) != 1 or None in runners:
                issues.add(f"{name}: rows did not record one runner")
    return rows, pair_jobs


def app_result(entry, arm_specs, pairs, by_name, listing_error):
    app = manifest.load(entry["app"], ",".join(entry["abis"]))
    arms = {arm: {**spec, "app_sha": entry[f"{arm}_app_sha"]} for arm, spec in arm_specs.items()}
    issues = Issues()
    if listing_error:
        issues.add(listing_error)
    lock_jobs, lock_infrastructure = collect_locks(app, arms, by_name, issues)
    rows, pair_jobs = collect_apk(app, arms, pairs, by_name, issues, lock_infrastructure)
    table = {(r["pair"], r["arm"], r["scenario"]): r for r in rows}
    for error in digest_gates(app, arms, pairs, table) if KIND == "apk" else []:
        issues.add(error)
    for arm, spec in arms.items():
        locks = {(r["lock_diff"] or {}).get("lock_sha256") for r in rows
                 if r["arm"] == arm and r.get("lock_diff")}
        if spec["engine"] == "bazel" and len(locks) > 1:
            issues.add(f"arm {arm}: lock refresh proof differs across rows")
    valid_rows = not issues.items
    comparisons = comparisons_for(arms, pairs, table, valid_rows) if pairs else []
    smoke = len(pairs) < VERDICT_PAIRS
    errors = issues.messages()
    if smoke:
        errors.append(f"smoke run: {len(pairs)} pair(s), verdicts need {VERDICT_PAIRS}")
    if not issues.items:
        failure_class = None
    elif all(item["class"] == INFRASTRUCTURE for item in issues.items):
        failure_class = INFRASTRUCTURE
    else:
        failure_class = FINDING
    minutes = sum(math.ceil(j["provider_seconds"] / 60) for j in pair_jobs if finite(j.get("provider_seconds")))
    seeds = [{"pair": r["pair"], "arm": r["arm"], "engine": r.get("engine"),
              "combined_bytes": next((o.get("combined_bytes") for o in (r.get("cache") or {}).get("operations", [])
                                      if o.get("command") == "pack" and o.get("status") == "ok"), None)}
             for r in rows if r["scenario"] == "cold"]
    runners = [{"row": r["row_id"], "cpu_model": (r.get("runner") or {}).get("cpu_model"),
                "vcpus": (r.get("runner") or {}).get("cpu_count"),
                "memory_bytes": (r.get("runner") or {}).get("memory_bytes"),
                "image_version": (r.get("runner") or {}).get("run_image_version"),
                "runner_name": (r.get("runner") or {}).get("runner_name")} for r in rows]
    kind = {} if KIND == "apk" else {"kind": KIND}
    return {**kind, "schema_version": SPEC["schema"], "mode": "paired", "app": app["id"], "repository": app["repository"],
            "abis": app["abis"], "run_id": RUN, "run_attempt": ATTEMPT,
            "workflow_commit": WORKFLOW_SHA, "arms": arms, "pairs": pairs, "n_pairs": len(pairs),
            "smoke": smoke, "valid": not errors, "issues": errors,
            "issue_classes": issues.items, "failure_class": failure_class,
            "diagnostics": os.environ.get("APK_DIAGNOSTICS") == "true",
            "verdict_rule": {"pairs": VERDICT_PAIRS, "threshold_seconds": THRESHOLD_SECONDS,
                             "interval": "paired 90% t interval: mean +/- 2.353*sample_sd/2",
                             "order_effect": "(mean_BA_delta-mean_AB_delta)/2"},
            "runner_class": "ubuntu-24.04 standard public runner", "runners": runners,
            "seed_cache_proofs": seeds, "comparisons": comparisons, "pair_jobs": pair_jobs,
            "lock_jobs": lock_jobs,
            "cost": {"jobs": len(pair_jobs), "rounded_job_minutes": minutes, "public_compute_usd": 0,
                     "2_core_proxy_usd": round(minutes * .006, 3), "4_core_proxy_usd": round(minutes * .012, 3)},
            "rows": rows}


def short(sha):
    return sha[:9] if sha else "—"


def stats_text(stats):
    return f"{stats['median']:.1f} s [{stats['min']:.1f}, {stats['max']:.1f}]" if stats else "—"


def summary_lines(result):
    spec = KINDS[result.get("kind", "apk")]
    if result.get("schema_version") != spec["schema"]:
        raise ValueError(f"this harness renders schema {spec['schema']} records of this kind only")
    measure = spec["measure"]
    lines = [f"# {result['app']}: {spec['title']}", "",
             f"Valid: **{str(result['valid']).lower()}**" + (" (smoke run)" if result.get("smoke") else ""),
             f"App repository: `{result['repository']}`  ",
             f"ABIs: {', '.join(result['abis'])}  ",
             f"Workflow commit: `{result['workflow_commit']}`  ",
             f"Pairs: {result['n_pairs']} ({', '.join(p['order'] for p in result['pairs'])})", "",
             "| Arm | Engine | App commit | Rules commit |", "|---|---|---|---|"]
    for arm, spec in result["arms"].items():
        lines.append(f"| {arm.upper()} | {spec['engine']} | `{short(spec.get('app_sha'))}` | "
                     f"`{short(spec.get('rules_sha')) if spec['engine'] == 'bazel' else '—'}` |")
    lines += ["", "| Scenario | A median [range] | B median [range] | B−A per pair (s) | e1 (s) | e2 (s) | d̂ ± half-width (s) | 90% interval (s) | ô (s) | Verdict |",
              "|---|---:|---:|---|---:|---:|---:|---:|---:|---|"]
    for c in result["comparisons"]:
        stats = c[measure + "_stats"]
        rows_from = c["rows_from"]
        label = c["scenario"] + ("" if rows_from["a"] == rows_from["b"] else
                                 f" (A rows: {rows_from['a']}, B rows: {rows_from['b']})")
        balanced = c.get("order_balanced_verdict") or {}
        interval = balanced.get("interval_seconds")
        interval_text = (f"[{interval[0]:+.1f}, {interval[1]:+.1f}]" if interval else "—")
        estimate_text = (f"{balanced['balanced_b_minus_a_seconds']:+.1f} ± "
                         f"{balanced['half_width_seconds']:.1f}" if interval else "—")
        lines.append(f"| {label} | {stats_text(stats.get('a'))} | {stats_text(stats.get('b'))} | "
                     f"{', '.join(f'{d:+.1f}' for d in c['b_minus_a_seconds']) or '—'} | "
                     f"{balanced.get('e1_seconds', '—')} | {balanced.get('e2_seconds', '—')} | "
                     f"{estimate_text} | {interval_text} | "
                     f"{balanced.get('order_effect_seconds', '—')} | {c['verdict']} |")
    lines += ["", "Bazel critical-path medians (s): " + "; ".join(
        f"{c['scenario']} A {c['bazel_critical_path_median_seconds'].get('a') or '—'} / "
        f"B {c['bazel_critical_path_median_seconds'].get('b') or '—'}" for c in result["comparisons"])]
    apk = measure == "validated_apk"
    lines += ["", "## Every row", "",
              "| Pair | Arm | Row | " + ("APK (s)" if apk else "Result (s)") + " | Row (s) | CPU | vCPU | RAM (GiB) | Image | Runner | "
              + ("APK SHA-256" if apk else "Cases | Inventory SHA-256") + " |",
              "|---|---|---|---:|---:|---|---:|---:|---|---|---|" + ("" if apk else "---:|")]
    for row in result["rows"]:
        runner = row.get("runner") or {}
        ram = runner.get("memory_bytes")
        cases = ((row.get("tests") or {}).get("cases") or {})
        result_text = (f"`{(row.get('artifact') or {}).get('sha256', '—')}`" if apk else
                       f"{cases.get('count', '—')} | `{cases.get('inventory_sha256', '—')}`")
        lines.append(f"| {row['pair']} ({row['order']}) | {row['arm'].upper()} | {row['scenario']} | "
                     f"{row.get(measure + '_seconds', '—')} | {row.get('row_seconds', '—')} | "
                     f"{runner.get('cpu_model', '—')} | {runner.get('cpu_count', '—')} | "
                     f"{round(ram / 2**30, 1) if finite(ram) else '—'} | {runner.get('run_image_version', '—')} | "
                     f"{runner.get('runner_name', '—')} | {result_text} |")
    lines += ["", "## Seeds", ""] + [
        f"- pair {s['pair']} arm {s['arm'].upper()} ({s['engine']}): {s['combined_bytes'] or 'missing'} bytes"
        for s in result["seed_cache_proofs"]]
    cost = result["cost"]
    lines += ["", f"Cost proxy: {cost['jobs']} pair jobs, {cost['rounded_job_minutes']} rounded minutes, "
                  f"${cost['4_core_proxy_usd']:.3f} at the 4-core rate."]
    if result["issues"]:
        lines += ["", "## Validity issues", ""]
        if result.get("failure_class") == INFRASTRUCTURE:
            lines += ["Every issue is an infrastructure failure (a download failed): redispatch; "
                      "this is not a benchmark finding.", ""]
        classes = {item["issue"]: item["class"] for item in result.get("issue_classes", [])}
        lines += [f"- {issue}" + (f" ({classes[issue]})" if issue in classes else "")
                  for issue in result["issues"]]
    return lines


def main():
    if SPEC is None:
        raise SystemExit("BENCHMARK_KIND must be apk or tests")
    arm_specs = json.loads(os.environ["APK_ARMS"])
    apps = json.loads(os.environ["APK_APPS"])
    pairs = json.loads(os.environ["APK_PAIRS"])
    listing_error = None
    try:
        by_name = list_jobs()
    except Exception as exc:
        listing_error, by_name = f"could not list workflow jobs: {exc}", {}
    results = {entry["app"]: app_result(entry, arm_specs, pairs, by_name, listing_error) for entry in apps}
    outputs = {}
    summary = []
    for app, result in results.items():
        outputs[app] = json.dumps(result, indent=2, sort_keys=True) + "\n"
        (Path(tempfile.gettempdir()) / f"benchmark-{app}.json").write_text(outputs[app])
        summary += summary_lines(result) + [""]
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
        stream.write("\n".join(summary) + "\n")
    # Only dispatched runs are benchmark records; a push run checks the harness itself.
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        persist_results(outputs, SPEC["subject"])
    else:
        print(f"not published: {os.environ.get('GITHUB_EVENT_NAME')} run")
    return 0 if all(r["valid"] or (r["smoke"] and r["failure_class"] is None) for r in results.values()) else 1


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["show"]:
            print("\n".join(summary_lines(json.loads(Path(sys.argv[2]).read_text()))))
            raise SystemExit(0)
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"report failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
