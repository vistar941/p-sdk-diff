"""Discover and extract device SDK modules. Only scratch files go here."""

import argparse
import concurrent.futures
import json
import re
import subprocess
from pathlib import Path

MODULE = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def environment():
    def sdk(flag):
        return output("xcrun", "--sdk", "iphoneos", "--show-sdk-" + flag)

    version = sdk("version")
    info = {
        "version": version,
        "build": sdk("build-version"),
        "xcode": output("xcodebuild", "-version").replace("\n", " "),
        "target": f"arm64-apple-ios{version}",
    }
    return Path(sdk("path")), info


def discover(sdk):
    tasks = {}
    for name, tool, headers in module_inputs(sdk):
        if MODULE.fullmatch(name):
            tasks.setdefault((name, tool), {}).update(dict.fromkeys(headers))
    for (name, tool), headers in sorted(tasks.items()):
        yield name, tool, list(headers)


def module_inputs(sdk):
    frameworks = sdk / "System/Library/Frameworks"
    names = {p.stem for p in (sdk / "usr/lib/swift").glob("*.swiftmodule")}
    roots = [frameworks, frameworks.parent / "SubFrameworks"]
    for fw in sorted(f for root in roots for f in root.rglob("*.framework") if not f.is_symlink()):
        modules = fw / "Modules"
        names.update(p.stem for p in modules.glob("*.swiftmodule"))
        headers = sorted((fw / "Headers").rglob("*.h"))
        if fw.parent.parent.suffix == ".framework":
            parent_map = fw.parent.parent / "Modules/module.modulemap"
            if parent_map.exists():
                # Textual headers require the including header's context.
                text = parent_map.read_text()
                excluded = re.findall(r'(?:textual|exclude) header "([^"]+)"', text)
                excluded += re.findall(r'requires x86[^{}]*?header "([^"]+)"', text)
                headers = [h for h in headers if str(h.relative_to(fw / "Headers")) not in excluded]
        if headers:
            yield fw.stem, "clang", headers
        module_map = modules / "module.modulemap"
        if (
            module_map.exists()
            and fw.parent in roots
            and not re.search(r"^\s*requires\s+!swift", module_map.read_text(), re.MULTILINE)
        ):
            names.add(fw.stem)
    include = sdk / "usr/include"
    index = include / "module.modulemap"
    imports = (
        set(re.findall(r"extern module (\w+)", index.read_text())) if index.exists() else set()
    )
    for path in sorted(include.glob("*.modulemap")):
        data = re.sub(r"//[^\n]*|/\*.*?\*/", "", path.read_text(), flags=re.DOTALL)
        blocks = re.split(r"^module\s+(\w+)\b", data, flags=re.MULTILINE)
        for name, block in zip(blocks[1::2], blocks[2::2]):
            paths = re.findall(r'^\s*(?:umbrella\s+)?header\s+"([^"]+\.h)"', block, re.MULTILINE)
            headers = [include / h for h in dict.fromkeys(paths) if (include / h).is_file()]
            if headers:
                yield name, "clang", headers
                if (
                    not imports or name in imports or path == index
                ) and "requires found_incompatible_headers" not in block:
                    names.add(name)
    for name in sorted(names):
        yield name, "swift", []


def run_task(task, sdk, target, work):
    name, tool, headers = task
    key = f"{name}/{tool}"
    dest = work / "raw" / key
    dest.mkdir(parents=True)
    cache = str(work / "cache")
    if tool == "swift":
        commands = [
            [
                "xcrun",
                "swift-symbolgraph-extract",
                "-module-name",
                name,
                "-sdk",
                sdk,
                "-target",
                target,
                "-minimum-access-level",
                "public",
                "-emit-extension-block-symbols",
                "-skip-synthesized-members",
                "-module-cache-path",
                cache,
                "-output-dir",
                dest,
            ]
        ]
    else:
        # C declarations in mixed headers are also covered by Objective-C mode.
        base = [
            "xcrun",
            "clang",
            "-extract-api",
            "-isysroot",
            sdk,
            "-target",
            target,
            "-fmodules",
            "-fblocks",
            "-fmodules-cache-path=" + cache,
            "--product-name=" + name,
            "-Wno-everything",
            "-o",
            dest / "api.symbols.json",
        ]
        for parent in headers[0].parents:
            if parent.suffix == ".framework" and parent.parent.parent.suffix == ".framework":
                base.extend(["-F", parent.parent])
                break
        objc = base + ["-x", "objective-c-header", "-fobjc-arc"]
        commands = [objc + headers]
        # Some SDK headers require their framework's umbrella header to be imported first.
        ordered = sorted(headers, key=lambda header: header.name != name + ".h")
        if ordered != headers:
            commands.append(objc + ordered)
        if not any(
            re.search(rb"@(interface|class|protocol|import)\b", h.read_bytes()) for h in headers
        ):
            commands.insert(0, base + ["-x", "c-header", *headers])
    log = work / f"{name}-{tool}.log"
    with log.open("wb") as stderr:
        for command in commands:
            if tool == "clang":
                # A failed invocation can leave a partial graph behind.
                (dest / "api.symbols.json").unlink(missing_ok=True)
            try:
                result = subprocess.run(
                    command,
                    stderr=stderr,
                    stdout=subprocess.DEVNULL,
                    timeout=300,
                    cwd=work,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return key, "timeout"
            if not result.returncode and any(dest.glob("*.symbols.json")):
                return key, "ok"
    return key, "failed"


def extract(work, selected, workers):
    sdk, info = environment()
    tasks = [t for t in discover(sdk) if not selected or t[0] in selected]
    keys = {(name, tool) for name, tool, _ in tasks}
    if not tasks or len(keys) != len(tasks) or selected - {t[0] for t in tasks}:
        raise ValueError("Empty, duplicate or unknown module selection")
    work.mkdir(parents=True, exist_ok=True)
    (work / "raw").mkdir()
    print(info, len(tasks), "tasks", flush=True)
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(run_task, t, sdk, info["target"], work) for t in tasks]
        for job in concurrent.futures.as_completed(jobs):
            key, status = job.result()
            results[key] = status
            if status != "ok" or len(results) % 25 == 0:
                print(len(results), key, status, flush=True)
    info.update(tasks=results, partial=bool(selected))
    (work / "extraction.json").write_text(json.dumps(info, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("work", type=Path)
    parser.add_argument("--modules", nargs="+", default=[])
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    extract(args.work.resolve(), set(args.modules), args.workers)
