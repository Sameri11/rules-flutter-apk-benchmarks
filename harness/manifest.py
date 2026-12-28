#!/usr/bin/env python3
"""Load and validate the per-app benchmark manifests under apps/<id>/app.json.

The schema below is the whole contract between an app and the harness; README.md
documents each field. `python3 harness/manifest.py validate` checks every app.
"""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re
import sys

REPO = Path(__file__).resolve().parents[1]
APPS = REPO / "apps"
DEFAULT_ABIS = ["x86_64"]
ABIS = {
    "x86_64": {"flutter": "android-x64", "bazel": "@rules_android//:x86_64"},
    "arm64-v8a": {"flutter": "android-arm64", "bazel": "@rules_android//:arm64-v8a"},
    "armeabi-v7a": {"flutter": "android-arm", "bazel": "@rules_android//:armeabi-v7a"},
}
TARGET_PLATFORMS = "{target_platforms}"
DIGEST_POLICIES = ("unsigned-content", "sha256")
SHA256 = r"[0-9a-f]{64}"
# Test labels name source paths, so their target part may contain slashes.
LABEL = r"//[A-Za-z0-9_./-]*:[A-Za-z0-9_./-]+"


class ManifestError(ValueError):
    pass


def _fail(app, path, message):
    raise ManifestError(f"apps/{app}/app.json: {path}: {message}")


def _keys(app, path, value, required, optional=()):
    if not isinstance(value, dict):
        _fail(app, path, "must be an object")
    missing = [key for key in required if key not in value]
    unknown = sorted(set(value) - set(required) - set(optional))
    if missing:
        _fail(app, path, "missing " + ", ".join(missing))
    if unknown:
        _fail(app, path, "unknown " + ", ".join(unknown))


def _string(app, path, value, pattern=None):
    if not isinstance(value, str) or not value or "\n" in value:
        _fail(app, path, "must be a nonempty single-line string")
    if pattern and not re.fullmatch(pattern, value):
        _fail(app, path, f"must match {pattern}")
    return value


def _relative(app, path, value):
    _string(app, path, value)
    parts = PurePosixPath(value).parts
    if value.startswith("/") or "\\" in value or ".." in parts:
        _fail(app, path, "must be a relative path inside the app repository")
    return value


def _strings(app, path, value, item=None, nonempty=True):
    if not isinstance(value, list) or (nonempty and not value):
        _fail(app, path, "must be a nonempty list" if nonempty else "must be a list")
    for index, entry in enumerate(value):
        (item or _string)(app, f"{path}[{index}]", entry)
    if len(set(value)) != len(value):
        _fail(app, path, "has duplicate entries")
    return value


def _sdk(app, path, value):
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        _fail(app, path, "must be a positive integer")


def _abis(app, path, value):
    _strings(app, path, value)
    unknown = [abi for abi in value if abi not in ABIS]
    if unknown:
        _fail(app, path, "unknown ABI " + ", ".join(unknown) + "; known: " + ", ".join(ABIS))
    return value


def validate(app, data):
    _keys(app, "$", data,
          ("repository", "default_ref", "flutter_dir", "flutter_version", "jdk", "stock", "bazel",
           "edit", "apk", "checked_sources"),
          ("abis", "android_sdk_packages", "setup_hook", "tests"))
    _string(app, "repository", data["repository"], r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
    _string(app, "default_ref", data["default_ref"])
    _relative(app, "flutter_dir", data["flutter_dir"])
    version = data["flutter_version"]
    if not isinstance(version, dict) or len(version) != 1:
        _fail(app, "flutter_version", "must have exactly one of fvmrc, hermit, version")
    _keys(app, "flutter_version", version, (), ("fvmrc", "hermit", "version"))
    if "fvmrc" in version:
        _relative(app, "flutter_version.fvmrc", version["fvmrc"])
    elif "hermit" in version:
        _relative(app, "flutter_version.hermit", version["hermit"])
    else:
        _string(app, "flutter_version.version", version["version"], r"[0-9]+\.[0-9]+\.[0-9]+")
    if data["jdk"] not in (17, 21):
        _fail(app, "jdk", "must be 17 or 21 (the runner's JAVA_HOME_<n>_X64)")
    _abis(app, "abis", data.get("abis", DEFAULT_ABIS))
    _strings(app, "android_sdk_packages", data.get("android_sdk_packages", []), nonempty=False)
    if "setup_hook" in data:
        hook = _relative(app, "setup_hook", data["setup_hook"])
        if not (APPS / app / hook).is_file():
            _fail(app, "setup_hook", f"apps/{app}/{hook} does not exist")

    stock = data["stock"]
    _keys(app, "stock", stock, ("argv", "apk", "digest_policy"))
    argv = stock["argv"]
    if not isinstance(argv, list) or not argv or argv[0] != "flutter":
        _fail(app, "stock.argv", "must be a list starting with flutter")
    for index, arg in enumerate(argv):
        if not isinstance(arg, str) or not arg:
            _fail(app, f"stock.argv[{index}]", "must be a nonempty string")
    slots = [i for i, arg in enumerate(argv) if TARGET_PLATFORMS in arg]
    if (len(slots) != 1 or argv[slots[0]] != TARGET_PLATFORMS
            or argv[slots[0] - 1] != "--target-platform"
            or any(arg.startswith("--target-platform=") for arg in argv)):
        _fail(app, "stock.argv", f"must pass --target-platform {TARGET_PLATFORMS} exactly once")
    _relative(app, "stock.apk", stock["apk"])
    if stock["digest_policy"] not in DIGEST_POLICIES:
        _fail(app, "stock.digest_policy", "must be one of " + ", ".join(DIGEST_POLICIES))

    bazel = data["bazel"]
    _keys(app, "bazel", bazel, ("target", "apk"), ("flags",))
    _string(app, "bazel.target", bazel["target"], r"//[A-Za-z0-9_./-]*:[A-Za-z0-9_.-]+")
    _relative(app, "bazel.apk", bazel["apk"])
    if not bazel["apk"].endswith(".apk"):
        _fail(app, "bazel.apk", "must name an .apk file")
    flags = _strings(app, "bazel.flags", bazel.get("flags", []), nonempty=False)
    for index, flag in enumerate(flags):
        if not flag.startswith("--"):
            _fail(app, f"bazel.flags[{index}]", "must be a --flag")
        if flag.split("=", 1)[0] in POLICY_FLAGS:
            _fail(app, f"bazel.flags[{index}]", "is fixed by the harness")

    edit = data["edit"]
    _edit(app, "edit", edit)

    apk = data["apk"]
    _keys(app, "apk", apk, ("package", "min_sdk", "target_sdk", "compile_sdk", "native_libs", "signers"))
    _string(app, "apk.package", apk["package"], r"[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)+")
    for key in ("min_sdk", "target_sdk", "compile_sdk", "signers"):
        _sdk(app, f"apk.{key}", apk[key])
    _strings(app, "apk.native_libs", apk["native_libs"], _native_lib)
    if "libflutter.so" not in apk["native_libs"]:
        _fail(app, "apk.native_libs", "must include libflutter.so")

    _strings(app, "checked_sources", data["checked_sources"], _relative)
    if "tests" in data:
        tests = data["tests"]
        _keys(app, "tests", tests,
              ("targets", "packages", "case_count", "inventory_sha256", "edited_inventory_sha256",
               "edits", "controls"))
        _strings(app, "tests.targets", tests["targets"])
        for index, target in enumerate(tests["targets"]):
            _string(app, f"tests.targets[{index}]", target, LABEL)
        _strings(app, "tests.packages", tests["packages"])
        if not isinstance(tests["case_count"], int) or isinstance(tests["case_count"], bool) or tests["case_count"] <= 0:
            _fail(app, "tests.case_count", "must be a positive integer")
        for key in ("inventory_sha256", "edited_inventory_sha256"):
            _string(app, f"tests.{key}", tests[key], SHA256)
        _keys(app, "tests.edits", tests["edits"], ("test", "library"))
        for key in ("test", "library"):
            edit = tests["edits"][key]
            _edit(app, f"tests.edits.{key}", edit, ("target", "kernel_target"))
            _string(app, f"tests.edits.{key}.target", edit["target"], LABEL)
            _string(app, f"tests.edits.{key}.kernel_target", edit["kernel_target"], LABEL)
        controls = tests["controls"]
        _keys(app, "tests.controls", controls, ("assertion", "input"))
        for key in ("assertion", "input"):
            _edit(app, f"tests.controls.{key}", controls[key], ("target", "failing_case"))
            _string(app, f"tests.controls.{key}.target", controls[key]["target"], LABEL)
            _string(app, f"tests.controls.{key}.failing_case", controls[key]["failing_case"])
    return data


def _edit(app, path, edit, required=()):
    _keys(app, path, edit, ("file", "replacements", "marker", *required), ("sha256_before", "sha256_after"))
    _relative(app, path + ".file", edit["file"])
    replacements = edit["replacements"]
    if not isinstance(replacements, list) or not replacements:
        _fail(app, path + ".replacements", "must be a nonempty list")
    for index, item in enumerate(replacements):
        _keys(app, f"{path}.replacements[{index}]", item, ("old", "new"))
        for field in ("old", "new"):
            if not isinstance(item[field], str) or not item[field]:
                _fail(app, f"{path}.replacements[{index}].{field}", "must be a nonempty string")
        if item["old"] == item["new"]:
            _fail(app, f"{path}.replacements[{index}]", "old and new are equal")
    _string(app, path + ".marker", edit["marker"])
    for field in ("sha256_before", "sha256_after"):
        if field in edit:
            _string(app, path + "." + field, edit[field], SHA256)


def _native_lib(app, path, value):
    _string(app, path, value, r"lib[A-Za-z0-9_.+-]+\.so")


POLICY_FLAGS = {
    "--disk_cache", "--downloader_config", "--repository_cache", "--repo_env", "--android_platforms",
    "--jobs", "-c", "--compilation_mode", "--remote_cache", "--remote_executor",
    "--remote_accept_cached", "--remote_upload_local_results", "--remote_download_outputs",
    "--remote_cache_async", "--remote_instance_name", "--remote_cache_header", "--bazelrc",
    "--experimental_remote_scrubbing_config", "--lockfile_mode", "--profile",
    "--execution_log_compact_file", "--build_event_json_file", "--output_base",
    "--@rules_flutter_core//flutter:mode",
}


def app_ids():
    return sorted(path.parent.name for path in APPS.glob("*/app.json"))


def load(app, abis=None):
    """Returns the validated manifest with `id` and the resolved `abis` filled in."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", app or ""):
        raise ManifestError(f"invalid app id {app!r}")
    path = APPS / app / "app.json"
    if not path.is_file():
        raise ManifestError(f"unknown app {app!r}; known: {', '.join(app_ids())}")
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ManifestError(f"apps/{app}/app.json: invalid JSON: {exc}") from exc
    validate(app, data)
    data = {**data, "id": app}
    data.setdefault("abis", list(DEFAULT_ABIS))
    data.setdefault("android_sdk_packages", [])
    data["bazel"].setdefault("flags", [])
    if abis:
        data["abis"] = _abis(app, "abis override", parse_list(abis))
    return data


def parse_list(text):
    return [item for item in re.split(r"[,\s]+", text.strip()) if item]


def stock_argv(app, flutter):
    platforms = ",".join(ABIS[abi]["flutter"] for abi in app["abis"])
    return [str(flutter), *(platforms if arg == TARGET_PLATFORMS else arg for arg in app["stock"]["argv"][1:])]


def bazel_platforms(app):
    return "--android_platforms=" + ",".join(ABIS[abi]["bazel"] for abi in app["abis"])


def flutter_version(app, app_root):
    source = app["flutter_version"]
    if "version" in source:
        return source["version"]
    if "hermit" in source:
        # Hermit pins a package by a marker file named .flutter-<version>.pkg in its bin directory.
        pins = sorted((Path(app_root) / source["hermit"]).glob(".flutter-*.pkg"))
        if len(pins) != 1:
            raise ManifestError(f"{source['hermit']} must hold exactly one .flutter-*.pkg, found {len(pins)}")
        version = pins[0].name[len(".flutter-"):-len(".pkg")]
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise ManifestError(f"{pins[0].name} does not pin an exact Flutter release")
        return version
    path = Path(app_root) / source["fvmrc"]
    version = json.loads(path.read_text()).get("flutter")
    if not isinstance(version, str) or not version:
        raise ManifestError(f"{source['fvmrc']} has no Flutter version")
    return version


def main(argv):
    if argv[:1] == ["validate"]:
        ids = argv[1:] or app_ids()
        if not ids:
            raise ManifestError("no apps/*/app.json found")
        for app in ids:
            load(app)
            print(f"apps/{app}/app.json: ok")
        return 0
    if argv[:1] == ["flutter-version"] and len(argv) == 3:
        print(flutter_version(load(argv[1]), argv[2]))
        return 0
    if argv[:1] == ["sdk-packages"] and len(argv) == 2:
        for package in load(argv[1])["android_sdk_packages"]:
            print(package)
        return 0
    if argv[:1] == ["setup-hook"] and len(argv) == 2:
        hook = load(argv[1]).get("setup_hook")
        print(APPS / argv[1] / hook if hook else "")
        return 0
    raise SystemExit("usage: manifest.py validate [app...] | flutter-version <app> <app-root>"
                     " | sdk-packages <app> | setup-hook <app>")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
