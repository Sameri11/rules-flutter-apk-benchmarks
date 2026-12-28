#!/usr/bin/env python3
"""Resolves a dispatch into exact commits and the job matrices.

Reads the dispatch inputs from the environment and writes GitHub step outputs:
`arms` (engine and rules commit per arm), `apps` (repository, ABI set and app commit per
arm), `pairs`, `lock_matrix` (one entry per app and Bazel arm) and `pair_matrix` (one entry
per app and pair).
"""
import json
import os
import subprocess
import sys
import tempfile

import manifest

RULES_REPOSITORY = "Sameri11/rules_flutter"
ENGINES = ("stock", "bazel")


def resolve(repository, ref):
    """Returns the commit `ref` names in `repository`; a full SHA must exist there."""
    with tempfile.TemporaryDirectory(prefix="resolve-") as directory:
        def git(*args):
            return subprocess.run(["git", "-C", directory, *args], check=True, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()
        git("init", "-q")
        try:
            git("fetch", "-q", "--depth=1", f"https://github.com/{repository}.git", ref)
        except subprocess.CalledProcessError as exc:
            raise SystemExit(f"cannot fetch {ref!r} from {repository}: {exc.stderr.strip()}") from exc
        return git("rev-parse", "FETCH_HEAD^{commit}")


def main():
    app_ids = manifest.parse_list(os.environ.get("APPS", ""))
    if not app_ids:
        raise SystemExit("apps input names no app")
    if len(set(app_ids)) != len(app_ids):
        raise SystemExit("apps input repeats an app")
    overrides = {arm: os.environ.get(f"{arm.upper()}_APP_REF", "").strip() for arm in ("a", "b")}
    if any(overrides.values()) and len(app_ids) != 1:
        raise SystemExit("a_app_ref and b_app_ref need exactly one app; leave them empty for several")
    if os.environ.get("PAIRS") not in ("1", "4"):
        raise SystemExit("pairs must be 1 or 4")
    abis = os.environ.get("ABIS", "").strip() or None

    arms = {}
    for arm in ("a", "b"):
        engine = os.environ.get(f"{arm.upper()}_ENGINE", "")
        if engine not in ENGINES:
            raise SystemExit(f"unknown engine for arm {arm}: {engine!r}")
        rules_ref = os.environ.get(f"{arm.upper()}_RULES_REF", "").strip() or "main"
        arms[arm] = {"engine": engine,
                     "rules_sha": resolve(RULES_REPOSITORY, rules_ref) if engine == "bazel" else ""}

    pairs = [{"pair": i, "order": "AB" if i % 2 == 0 else "BA",
              "first": "a" if i % 2 == 0 else "b", "second": "b" if i % 2 == 0 else "a"}
             for i in ([0] if os.environ["PAIRS"] == "1" else [0, 1, 2, 3])]

    kind = os.environ.get("BENCHMARK_KIND")
    if kind not in ("apk", "tests"):
        raise SystemExit("BENCHMARK_KIND must be apk or tests")
    apps, lock_matrix, pair_matrix = [], [], []
    for app_id in app_ids:
        app = manifest.load(app_id, abis)
        if kind == "tests" and "tests" not in app:
            raise SystemExit(f"app {app_id!r} has no tests section in apps/{app_id}/app.json")
        entry = {"app": app_id, "repository": app["repository"], "abis": app["abis"], "jdk": app["jdk"]}
        for arm in ("a", "b"):
            entry[f"{arm}_app_sha"] = resolve(app["repository"], overrides[arm] or app["default_ref"])
        apps.append(entry)
        shared = {"app": app_id, "repository": app["repository"], "abis": ",".join(app["abis"]),
                  "jdk": str(app["jdk"])}
        for arm in ("a", "b"):
            if arms[arm]["engine"] == "bazel":
                lock_matrix.append({**shared, "arm": arm, "app_sha": entry[f"{arm}_app_sha"],
                                    "rules_sha": arms[arm]["rules_sha"]})
        for pair in pairs:
            row = {**shared, "pair": pair["pair"], "order": pair["order"]}
            for slot in ("first", "second"):
                arm = pair[slot]
                row.update({slot: arm, f"{slot}_engine": arms[arm]["engine"],
                            f"{slot}_app_sha": entry[f"{arm}_app_sha"],
                            f"{slot}_rules_sha": arms[arm]["rules_sha"]})
            pair_matrix.append(row)

    outputs = {"arms": arms, "apps": apps, "pairs": pairs,
               "lock_matrix": {"include": lock_matrix}, "pair_matrix": {"include": pair_matrix},
               "has_locks": bool(lock_matrix)}
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        for key, value in outputs.items():
            out.write(f"{key}={json.dumps(value, separators=(',', ':'))}\n")
    for app in apps:
        print(f"{app['app']}: A {app['a_app_sha']} B {app['b_app_sha']} ABIs {','.join(app['abis'])}")
    for arm, spec in arms.items():
        print(f"arm {arm}: {spec['engine']}" + (f" rules {spec['rules_sha']}" if spec["rules_sha"] else ""))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except manifest.ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
