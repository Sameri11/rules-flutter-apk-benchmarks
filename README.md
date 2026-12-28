# rules_flutter APK and host-test benchmarks

Compares stock Flutter/Gradle with [rules_flutter](https://github.com/Sameri11/rules_flutter) Bazel builds of the same Android app's debug APK, and stock `flutter test` with `bazel test` on the same app's host tests. One harness serves every app: an app is a manifest under `apps/<app>/app.json`, and the harness logic never branches per app. Both benchmarks run the same jobs from one reusable workflow; the [host-test benchmark](#host-test-benchmark) section lists where tests differ.

## Running

Use **Actions → Stock vs Bazel APK benchmark → Run workflow**.

| Input | Meaning |
|---|---|
| `apps` | App ids under `apps/`, comma or space separated. Each app gets its own pair jobs and its own record. |
| `a_engine`, `b_engine` | `stock` or `bazel` for arm A and arm B. |
| `a_app_ref`, `b_app_ref` | App ref per arm. Empty uses the manifest's `default_ref`. Only allowed when one app is selected. |
| `a_rules_ref`, `b_rules_ref` | rules_flutter ref per Bazel arm, default `main`. |
| `pairs` | `4` for verdicts; `1` is a smoke run, recorded with `smoke: true` and `valid: false`. |
| `abis` | ABI set for every selected app; empty uses each manifest's `abis`. |
| `diagnostics` | Upload credential-scanned Bazel traces and compact execution logs. |

The default compares stock (A) with Bazel (B) at each app's default ref. For a rules speed claim, set both arms to `bazel`, A at `main` and B at the candidate rules ref, keeping the app ref the same.

The workflow needs the repository secrets `BAZEL_CACHE_HOST`, `BAZEL_CACHE_PROJECT_ID` and `BAZEL_CACHE_TOKEN_RW` for the remote cache. Runs of both benchmarks share one queue and run one at a time; a new dispatch waits rather than cancelling a waiting one.

## Method

For fixed app and rules revisions, each app runs four matched pairs on `ubuntu-24.04`. A pair job runs arm A and arm B back-to-back on the same runner, in alternating AB, BA, AB, BA order, so the verdict rests on within-job differences rather than on separate runners. Within a pair, each arm runs its cold, warm and edit rows, then tears down its state before the other arm starts. Output bases, repository caches and local seeds are arm-local; no generated build state carries across arms.

A resolve job turns refs into commits. A preparation job per app and Bazel arm checks the app's committed `MODULE.bazel.lock` against the arm's rules revision with `--lockfile_mode=update`, and records the line diff. Every row of that arm then builds with the prepared lock and `--lockfile_mode=error`.

### Engines and commands

The stock row runs the manifest's `stock.argv` in the app's `flutter_dir`, with `--target-platform` set from the ABI set. `HOME`, `GRADLE_USER_HOME` and `PUB_CACHE` are isolated per row, and a Gradle init script rewrites Maven Central URLs to Google's Central mirror in place, preserving repository order.

The Bazel row builds the manifest's `bazel.target` with `--nosystem_rc --nohome_rc --noworkspace_rc`, an isolated output base, `--disk_cache=`, an empty per-row `--repository_cache`, the rules checkout's `.bazelrc.android.downloader` Maven mirror config, `--android_platforms` from the ABI set, the manifest's `bazel.flags`, Flutter debug mode, `-c fastbuild`, Android manifest permission merge, Java 17 toolchain and runtime, desugaring, `--jobs=128`, per-mnemonic metrics and `--@@protobuf+//bazel/toolchains:prefer_prebuilt_protoc`. The Bazel version is the app's `.bazelversion`, run through a pinned Bazelisk, and the build's own event stream must report it. The rules checkout lives at `.ci-rules` in the app checkout, where the app's `MODULE.bazel` points its `local_path_override`s.

These settings are harness policy: a manifest cannot override them. `bazel.flags` may only add app flags.

### Scenarios and caches

- **Cold:** one clean build per arm from fresh paths with no restored local seed.
- **Warm:** a clean source build using that arm's own per-pair dependency seed; project build outputs are not restored locally.
- **Edit:** Bazel applies the manifest's `edit` to one Dart file and rebuilds using that arm's seed. Stock CI has no incremental edit action, so its warm row is compared with Bazel's edit row.

The stock seed holds the Flutter SDK, the pub cache, `~/.gradle/caches/`, `~/.gradle/wrapper/` and the debug keystore: what `actions/setup-java` with `cache: gradle` and `gradle/actions/setup-gradle` save. Project-local Gradle state is not seeded. The Bazel seed holds the Flutter SDK, pub cache, Bazelisk and the Bazel binary only; it restores no output base, disk cache or repository cache, and build outputs come from Bazel's remote action cache. Seeds are capped at 8 GiB (stock) and 3 GiB (Bazel).

The seed key and the remote-cache salt include run, attempt, app, pair and arm. Cold rows upload their own remote actions with `--noremote_accept_cached`; that arm's warm and edit rows alone read them, read-only. The remote backend is not purged.

### Timing and cost

The row clock starts at the row reset and ends after the APK passes package, SDK, signature and native-library validation. It includes setup, seed restore, locked `pub get`, the app's setup hook, build and validation, but not the pair job's checkout, lock staging or the other arm's rows.

Every row records CPU model, vCPU count, RAM, runner image and runner name. Public compute has no charge; the cost proxy is the full-job minutes of each pair job, rounded up per job, at $0.006 per minute (2-core) and $0.012 per minute (4-core). Bazel rows also record the critical path, profile build-phase components and per-mnemonic action counts and durations.

### Validity and verdict

A valid app record needs exactly four completed pairs and successful proof collection:

- each row's identity, app commit, rules commit, timed argv, seed key, remote-cache salt and empty repository cache;
- APK validation: package id, SDK levels, debuggable, signer count, native code equal to the ELF members, `libflutter.so` under exactly the requested ABIs, every manifest `native_libs` entry under each requested ABI, no Bazel library outside the requested ABIs, the edit marker present exactly in edit builds;
- digest gates across pairs: Bazel cold and warm APKs identical, Bazel edit APKs identical and different from cold; stock warm equal to its cold row, and stock cold rows differing only by their debug signer;
- checked sources unchanged by the build.

For each scenario, let Δ = B−A per pair, d̂ the mean of the four deltas, and half-width `2.353 × sample_sd(Δ) / 2` (paired 90% t interval, 3 df). "B faster" or "B slower" needs the interval to exclude zero and |d̂| ≥ 10 s; otherwise the verdict is "no clear difference". e1, e2 and ô (order effect) are descriptive only. Cross-engine APK hashes are reported, not compared. An invalid record has no verdicts.

#### Resolution

The interval excludes zero exactly when |d̂| is larger than its half-width, so the smallest difference a run can call is max(half-width, 10 s). With four pairs the half-width is `1.18 × sample_sd(Δ)`: it is set by how much the four pair deltas disagree, not by how long the builds take. Runner hardware varies between jobs, and each pair runs both arms in one job, so per-pair noise cancels in Δ only as far as the two arms see the same machine state. A difference smaller than the resolution reads "no clear difference"; it is not evidence that the engines are equal.

Worked example, Smooth, run [51011176085](https://github.com/Sameri11/rules-flutter-apk-benchmarks/actions/runs/51011176085):

| Scenario | sample_sd(Δ) | Half-width | Smallest callable difference | d̂ | Verdict |
|---|---|---|---|---|---|
| cold | 27.1 s | 31.9 s | 31.9 s | +387.3 s | B slower |
| warm | 4.3 s | 5.0 s | 10 s (the floor) | −25.6 s | B faster |
| edit | 5.8 s | 6.9 s | 10 s (the floor) | −32.6 s | B faster |

The run before it, on Smooth's own harness ([50796232943](https://github.com/Sameri11/smooth-app/actions/runs/50796232943)), had a warm half-width of 59.3 s, so its warm d̂ of −53.9 s read "no clear difference". Both intervals contain −25.6 s: the later run resolved a difference the earlier one could not.

### Failure classes

Every validity issue is classed `infrastructure` or `finding`. A row or lock job is `infrastructure` when the failure itself names a transient network cause: HTTP 429 or 5xx, a connect or read timeout, a reset or refused connection, or a failed host lookup. Only the failure is read: Bazel `ERROR:` blocks (with their fetch traceback), Gradle's "What went wrong" block, or else the last 40 lines of the failed step (curl, `flutter precache`, `sdkmanager`). Warnings are not read, so Bazel's 404 warnings for fallback URLs that a later URL served do not count. A permanent fetch failure, such as a 404 or Gradle "Could not find", is a `finding`. A record whose issues are all `infrastructure` has `failure_class: infrastructure`: redispatch it; it is not a benchmark finding. Release downloads are not mirrored: the timed fetch work stays what a real consumer CI does.

## Host-test benchmark

Use **Actions → Stock vs Bazel host-test benchmark → Run workflow**. It takes the APK benchmark's inputs except `abis`, and it rejects any selected app without a `tests` section in its manifest. Everything above applies (pairs, order, seeds, remote-cache salts, prepared lock, row clock, verdict rule, failure classes) except:

- **Commands.** Stock runs `flutter test --no-pub --machine` in each of the manifest's `tests.packages`, after a locked `pub get` in each. Bazel runs `bazel test` on `tests.targets` with the shared policy flags (isolated output base and caches, `--jobs=128`, `--remote_download_outputs=toplevel`, remote and lockfile settings) plus `--keep_going --test_output=errors` and a JSON execution log; none of the APK flags. Rows install no Android SDK packages.
- **Rows.** Stock: cold and warm. Bazel: cold, warm, a test-only edit (`tests.edits.test`) and a library edit (`tests.edits.library`). Verdicts compare cold with cold, and stock warm with Bazel warm, test edit and library edit.
- **Lock preparation.** `bazel test --nobuild` exits non-zero after a successful analysis, so the lock job's update run is logged, not judged; a full strict `bazel test --lockfile_mode=error` decides.
- **Clock.** The row clock ends after the results are validated.

A row is valid only when:

- the cases it ran (package, suite, name, all passing) equal the manifest's pinned inventory: `tests.case_count` cases with SHA-256 `tests.inventory_sha256`, or `tests.edited_inventory_sha256` for the test edit row; stock suites equal the package's `test/**/*_test.dart` files;
- the expected Bazel labels (one target per `test/**/*_test.dart` file), Bazel's event-stream results and its JUnit files name the same labels, each with one passing, uncached-locally result, and every executed test kernel compile ran in a persistent worker;
- cold: no result came from the remote cache and every test's kernel was compiled; warm: every result came from the remote cache and no kernel was compiled; each edit row: the edited target re-ran and its kernel was recompiled;
- on cold rows, after the clock stops, each of `tests.controls` (a broken assertion and a broken library input) is applied in turn and the named test target must fail with the named case; the source is restored and its hash checked. Bazel controls only read the remote cache.

Records go to `results/<app>/host-tests/<run-id>-<attempt>.json` (`"kind": "tests"`, schema 1).

With `diagnostics`, every row that passes validation also uploads the files its cases were read from (stock `--machine` output, Bazel JUnit files). `python3 harness/host_tests.py inventory <app> <row dir> [--edited]` re-checks one downloaded row against the manifest's inventory.

## Results

The report job writes one APK record per app to `results/<app>/<run-id>-<attempt>.json` on this repository's `benchmark-results` branch (schema 3); host-test records live under `results/<app>/host-tests/`. The run summary shows each app's verdict table, every row, seeds, cost and classified issues. `python3 harness/report.py show <record.json>` renders a stored record. A partial or failed attempt is invalid; redispatch rather than mixing attempts.

Earlier Smooth records (schemas 1 and 2, from the harness that lived in the Smooth repository) remain on [`Sameri11/smooth-app` `benchmark-results`](https://github.com/Sameri11/smooth-app/tree/benchmark-results/results). They are historical; this harness does not render them. The former host-test records there, up to run [51274195946](https://github.com/Sameri11/smooth-app/actions/runs/51274195946), used a smaller fixture and another method, so they do not compare with the ones here.

### Current baselines

Four-pair runs, `valid: true`, A stock and B Bazel at the same app commit. Each cell is d̂ with its 90% interval in seconds.

APK:

| App | Run | App commit | Rules commit | Cold | Warm | Edit |
|---|---|---|---|---|---|---|
| `smooth` | [51011176085](https://github.com/Sameri11/rules-flutter-apk-benchmarks/actions/runs/51011176085) | `fe258359104b5b037863f7692ae2a5c5000c2d8d` | `fb511dcc1f906394cbca006179f3363aaf97629a` | B slower +387.3 [+355.4, +419.2] | B faster −25.6 [−30.6, −20.5] | B faster −32.6 [−39.5, −25.8] |
| `buzz` | [51276471164](https://github.com/Sameri11/rules-flutter-apk-benchmarks/actions/runs/51276471164) | `ed6633b4f6beeede7ac89f2f91648dd8f507d7d0` | `fb511dcc1f906394cbca006179f3363aaf97629a` | B slower +575.0 [+431.8, +718.3] | B faster −73.9 [−106.4, −41.3] | B faster −79.3 [−109.2, −49.4] |
| `daily-you` | [51130636522](https://github.com/Sameri11/rules-flutter-apk-benchmarks/actions/runs/51130636522) | `4020895d2bb489a445a183c9d4179d8c18280b58` | `8d97029b4d7e01bfff3e89ac12668efe1c0a5467` | B slower +403.9 [+301.4, +506.4] | B faster −56.3 [−76.6, −36.1] | B faster −56.9 [−68.6, −45.2] |

Host tests:

| App | Run | App commit | Rules commit | Cold | Warm | Test edit | Library edit |
|---|---|---|---|---|---|---|---|
| `smooth` | [52273934452](https://github.com/Sameri11/rules-flutter-apk-benchmarks/actions/runs/52273934452) | `a52bacd1176e0a6e9e13db38f699966732be4d7e` | `8fff8960537870e687827de657da2216b87110cf` | B slower +195.6 [+69.5, +321.7] | B faster −138.0 [−155.0, −120.9] | B faster −108.9 [−121.9, −95.9] | B faster −33.9 [−55.2, −12.6] |

The cold verdict depends on the runner host: the deltas are +233.7 to +265.1 s on the three Azure-hosted pairs and +36.0 s on the AWS-hosted one. An earlier valid run of the same commits, [52263873405](https://github.com/Sameri11/rules-flutter-apk-benchmarks/actions/runs/52263873405), drew two pairs of each host and read "no clear difference" for cold (+120.5 [−0.5, +241.5]). It read the same for the library edit (+10.0 [−86.7, +106.7]), because one Bazel row's command ran about 160 s longer in Bazel's combined load, analysis and build phase, without a longer critical path; its other three deltas were −29.4 to −32.3 s. Its warm and test-edit verdicts were "B faster" too.

The `daily-you` manifest's `default_ref` is a child of the baseline commit that changes only a comment. The `smooth` manifest's `default_ref` has moved to `a52bacd1176e0a6e9e13db38f699966732be4d7e`, which adds the host-test targets' data and refreshed test lock files; the APK baseline above keeps its recorded commit.

## Adding an app

1. Make a fork branch whose root `MODULE.bazel` builds the APK with rules_flutter consumed through `local_path_override` from `.ci-rules/rules_flutter_core` and `.ci-rules/rules_flutter_android`. Commit its `MODULE.bazel.lock`, a `.bazelversion`, and a stock `pubspec.lock`.
2. Add `apps/<app>/app.json` (schema below) and, if the app needs one, a setup hook script next to it.
3. Run `python3 harness/manifest.py validate <app>`, then dispatch a `pairs=1` smoke with `apps=<app>`.

The setup hook runs with `bash` in the row's tree after the tools are installed and before the timed build, inside the row clock. The tree's checked sources must be unchanged after the build, so a hook may generate files but not edit checked sources.

## Manifest schema

`apps/<app>/app.json`; `<app>` is lower-case letters, digits and dashes. Paths are relative, without `..`.

| Field | Required | Meaning |
|---|---|---|
| `repository` | yes | `owner/name` of the app repository. |
| `default_ref` | yes | App ref (preferably a full commit) used when the dispatch gives none. |
| `flutter_dir` | yes | Directory of the Flutter app inside the repository; stock builds and `pub get` run there. |
| `flutter_version` | yes | `{"fvmrc": "<path>"}` reads `flutter` from that file in the app checkout; `{"hermit": "<bin dir>"}` reads the version from the single `.flutter-<x.y.z>.pkg` in that Hermit directory, and fails on zero or several; `{"version": "<x.y.z>"}` pins it in the manifest. The stable release is fetched and its SHA-256 checked. |
| `jdk` | yes | `17` or `21`; selects the runner's preinstalled JDK. |
| `abis` | no | Subset of `arm64-v8a`, `armeabi-v7a`, `x86_64`; default `["x86_64"]`. |
| `android_sdk_packages` | no | Extra `sdkmanager` packages beyond the Flutter SDK's platform, build tools and NDK. |
| `setup_hook` | no | Script path relative to `apps/<app>/`. |
| `stock.argv` | yes | Stock build command. Starts with `flutter`, contains `--target-platform {target_platforms}` once. |
| `stock.apk` | yes | APK path relative to `flutter_dir`. |
| `stock.digest_policy` | yes | `unsigned-content` (cold rows may differ only by debug signer) or `sha256`. |
| `bazel.target` | yes | APK target label. |
| `bazel.apk` | yes | APK path relative to `bazel-bin`. |
| `bazel.flags` | no | Extra Bazel flags. Flags the harness sets (output base, caches, downloader, platforms, jobs, compilation mode, remote and lockfile settings) are rejected. |
| `edit.file` | yes | Dart file the edit row changes. |
| `edit.replacements` | yes | `[{"old", "new"}]`, applied in order; each `old` must occur exactly once when applied. |
| `edit.marker` | yes | String the edited source and the edited APK's kernel contain and the unedited ones do not. |
| `edit.sha256_before`, `edit.sha256_after` | no | Pins for the file before and after the edit. |
| `apk.package` | yes | Expected package id. |
| `apk.min_sdk`, `apk.target_sdk`, `apk.compile_sdk` | yes | Expected SDK levels from the APK badging. |
| `apk.native_libs` | yes | Libraries every requested ABI must contain, e.g. `["libflutter.so"]`. |
| `apk.signers` | yes | Expected signer count. |
| `checked_sources` | yes | Git pathspecs whose tracked contents must be unchanged by a build. |
| `tests` | no | Host-test benchmark settings; required by that benchmark. |
| `tests.targets` | yes | Bazel test targets the Bazel rows run. |
| `tests.packages` | yes | Package directories where stock runs `pub get` and `flutter test`. |
| `tests.case_count`, `tests.inventory_sha256`, `tests.edited_inventory_sha256` | yes | Pinned case inventory, unedited and after the test edit. |
| `tests.edits.test`, `tests.edits.library` | yes | Edits shaped like `edit`, plus `target` (the test that must re-run) and `kernel_target` (its kernel, which must be recompiled). |
| `tests.controls.assertion`, `tests.controls.input` | yes | Broken-input edits shaped like `edit`, plus `target` and `failing_case`, a case name that must fail. |

## Limits

Four pairs is a small sample. The remote-cache backend is shared, despite per-row salts; network and hosted-runner variance remain. Warm cache sizes and contents differ by design between engines. The mirror's latency is not claimed to be representative. Each record names its exact app, Flutter, Android toolchain and rules revisions, and its results are scoped to them.

## License

Apache-2.0; see [LICENSE](LICENSE).
