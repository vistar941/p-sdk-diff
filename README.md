# p-sdk-diff

Compare the arm64 iPhoneOS SDK bundled with Xcode against the closest earlier saved SDK. The public workflow sends normalized Symbol Graph JSON and HTML review artifacts to a separate private repository.

## Run on GitHub

1. Initialize a private repository with a default branch. Keep the default branch free of `iphoneos/`. Reserve `ios/` branches for the workflow and keep them after PRs close.
2. Create a fine-grained token restricted to that repository with **Contents** and **Pull requests** read/write access. Ensure that [HTML pull request artifacts](https://docs.github.com/en/rest/pulls/artifacts) are available to the destination.
3. In this repository, add two **Actions secrets**. Set `REPORTS_REPOSITORY` to the destination's `owner/repository` and `REPORTS_TOKEN` to the token. Keep both out of variables, workflow inputs and public logs. Restrict write access and review workflow changes before merging.
4. On `main`, run **Actions → iOS SDK diff → Run workflow**. Enter the desired Xcode version in `xcode`. A blank value uses the optional repository variable `IOS_XCODE`, then the default Xcode on `xcode-27`.
5. Open the closed private PR to review the report. No manual merge is needed. To schedule a run at 03:17 UTC daily, set the repository variable `IOS_DAILY` to `true`.

Only the baseline and publication steps receive the secrets. The public workflow neither uploads Actions artifacts nor caches the private checkout. Its log contains Xcode and module progress. PR and push tests run separately without destination access.

## Version branches

Each snapshot lives on `ios/<SDK version>-<SDK build>`. The workflow branches from the closest lower SDK available at execution time, or the default branch for an initial snapshot. It opens a PR against that parent, attaches the HTML and closes the PR without merging. Backfilling an older release leaves existing comparisons intact.

Versions sort numerically. Within a version, builds with a trailing lowercase letter are treated as seeds preceding unsuffixed builds. Build train, letter, numeric serial and suffix break ties. This is a heuristic for release order. RC and final releases that share an SDK build share a snapshot.

## Xcode selection and retries

| Input example | Selection |
| --- | --- |
| `27.3` | Exact version, preferring stable, RC, then the highest numbered beta installed on this Mac |
| `27.3 beta`, `27.3 beta 2` | Highest installed beta for that version, or a specific beta |
| `27.3 RC`, `27.3 stable` | Only an RC or only a stable release, based on the resolved app name |
| `27.3 (27C5035i)` | Exact version and build, useful when a beta bundle lacks a sequence number |
| `Xcode_27.3.app` | Explicit app name or symlink in `/Applications` |

Xcode 16 requests use `macos-15` (use `16.4` for iOS 18.5), Xcode 26 uses `macos-26`, and Xcode 27 or later uses `xcode-27`. Availability depends on the installed tools in each image. The workflow checks the actual Xcode version even for the runner default and app aliases.

The Linux planning job validates the request. Up to 20 sequential macOS jobs can run, including the first attempt. Only a missing Xcode triggers another allocation. The matching job verifies the iPhoneOS SDK and executes the entire pipeline on that VM. Other failures stop the workflow. The run fails if all 20 miss. This can help during a rolling image deployment. All runners may have the same image, and no job downloads Xcode.

## Imported Objective-C classes

The manual workflow input `exclude_objc_sendable` defaults to `true`. Scheduled runs also enable it. For a local snapshot, set `EXCLUDE_OBJC_SENDABLE=false` on the `snapshot.py` command to retain the original conformances.

Swift can inconsistently emit `conformsTo` relationships for imported Objective-C classes. With the flag enabled, Swift snapshots omit only the edges from class USRs beginning with `c:objc(cs)` to `Swift.Sendable` or `Swift.SendableMetatype`. This also hides genuine changes to those two conformances. Native Swift types, Clang graphs, declarations, `@Sendable` attributes, generic constraints and all other protocols remain in the snapshot.

The manifest records the flag. Policy changes apply to new SDK builds. That comparison ignores the affected relationships on both sides so a configuration change does not appear as an SDK change.

## Review a snapshot

Use **Module** to filter the summary and its counts across languages. Each detail page lists the modules on that page. Choose **All modules** to reset the filter. Native HTML disclosures keep their open state across selections. Browsers without CSS `:has()` support show the full report.

- The initial `ios-summary` HTML artifact lists counts by module and language. Later summaries show changed modules. The last column gives the detail file suffix for each module and language. For example, `002–004` means `ios-changes-002` through `ios-changes-004`. Each detail page targets 1 MB (1,000,000 UTF-8 bytes) of rendered change entries. The page wrapper, styles and module picker are extra. A single oversized change stays together on its own page. Extension context is reconstructed where the graph supplies it. The output is for review and may omit source syntax.
- Counts refer to unique USRs per module and extractor. Variants such as completion-handler and async imports share one record. A USR change appears as removal and addition. Swift may infer different protocol conformances across extractions. Review conformance-only changes with care.
- The workflow skips a saved SDK version and build if the corresponding PR has a summary for its head commit. It can resume an interrupted upload from the pushed snapshot. It never force-pushes or merges.
- Failed, missing or unexpectedly empty tasks keep prior data. Check the PR warnings and `iphoneos/manifest.json`. Empty first-time graphs are recorded in the manifest. Missing key modules, an incomplete baseline or a large discovery drop stop publication. A module disappearing entirely requires review before treating all of its APIs as removed.

## Implementation

| File | Responsibility |
| --- | --- |
| [.github/workflows/ios.yml](.github/workflows/ios.yml) | Trusted macOS job, Xcode selection, lifecycle and cleanup |
| [.github/workflows/tests.yml](.github/workflows/tests.yml) | Secret-free validation on pull requests and pushes to main |
| [scripts/select_xcode.py](scripts/select_xcode.py) | Validate the request and select an installed Xcode on each assigned Mac |
| [scripts/extract.py](scripts/extract.py) | Discover Swift modules, frameworks, subframeworks and module-mapped system headers. Run Swift and Clang with bounded parallelism |
| [scripts/conformances.py](scripts/conformances.py) | Configure and filter Swift Sendable relationships for imported Objective-C classes |
| [scripts/snapshot.py](scripts/snapshot.py) | Normalize records, preserve relationships and variants, compare by USR and write stable shards |
| [scripts/report.py](scripts/report.py) | Render escaped HTML and a Markdown PR description |
| [scripts/private.py](scripts/private.py) | Verify private visibility, clone, check build, push the snapshot, open a PR and attach HTML to its head commit |

Swift extraction requests public symbols, explicit external extension blocks and no synthesized inherited members. Clang uses C for compatible header sets and Objective-C for mixed sets, including their C declarations. Module discovery is based on SDK layouts and module maps. This does not cover every possible compilation configuration, private runtime symbols, SPI-only extraction or simulator SDKs.

Snapshots use `iphoneos/<module>/<language>/<type>.json`. Nested types use dotted names. Global declarations share `_globals`. Records keep the symbol variants and outgoing relationships, excluding volatile source locations. Files over 256 KiB split by successive hexadecimal digits of SHA-256 of the USR. The manifest remembers splits. An oversized single record uses ordered `.part.json` strings that concatenate into the original JSON.

## Local smoke test

Use macOS, Python 3.9+ and Xcode 16, 26 or later with the device SDK. Run from the project root. Use a fresh temporary directory for each extraction. The local commands below make no GitHub requests.

```sh
python3 -m unittest discover -s tests -v
work="$(mktemp -d)"
python3 scripts/extract.py "$work" --modules UIKit SwiftUI SwiftUICore CoreGraphics
python3 scripts/snapshot.py "$work" "$work/preview"
open "$work/reports/ios-summary.html"
```

Omit `--modules` for the complete scan. A selected-module run cannot be published. To compare two local SDKs, run extraction under another `DEVELOPER_DIR` in a fresh work directory, then pass the same disposable preview directory as the second argument to `snapshot.py`. This updates that directory in place. Keep raw graphs, logs and generated snapshots outside the public repository.
