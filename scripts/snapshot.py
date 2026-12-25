"""Build deterministic per-type files and compare USRs within each module."""

import json
import os
import re
import shutil
import sys
from collections import defaultdict
from hashlib import sha256
from pathlib import Path

from conformances import exclude_objc_sendable, without_objc_sendable
from report import Report

LIMIT = 256 * 1024
TYPES = {"class", "struct", "enum", "protocol", "union", "extension", "actor"}
LANGUAGES = ("swift", "objective-c", "c")


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return sha256(value.encode()).hexdigest()


def normalize(symbol):
    symbol.pop("location", None)
    if "docComment" in symbol:
        doc = symbol["docComment"]
        doc.pop("uri", None)
        for line in doc.get("lines", []):
            line.pop("range", None)
    for field in ("availability", "attributes"):
        if isinstance(symbol.get(field), list):
            symbol[field].sort(key=encode)
    return symbol


def records(folder):
    variants = defaultdict(dict)
    edges = defaultdict(dict)
    for file in sorted(folder.glob("*.symbols.json")):
        # Swift can also emit cross-import overlays during another module's run.
        origin = file.name.split("@")[0]
        if (
            "@" in file.name
            and origin != folder.parent.name
            and (folder.parent.parent / origin / "swift" / file.name).is_file()
        ):
            continue
        graph = json.loads(file.read_bytes())
        for symbol in graph["symbols"]:
            usr = symbol["identifier"]["precise"]
            variants[usr][encode(normalize(symbol))] = symbol
        for edge in graph["relationships"]:
            edges[edge["source"]][encode(edge)] = edge
    result = {}
    for usr in variants.keys() | edges.keys():
        result[usr] = {
            "symbols": [variants[usr][k] for k in sorted(variants[usr])],
            "relationships": [edges[usr][k] for k in sorted(edges[usr])],
        }
    return result


def owner(record):
    symbol = next(iter(record["symbols"]), {})
    path = symbol.get("pathComponents", [])
    kind = symbol.get("kind", {}).get("identifier", "").split(".", 1)[-1]
    for edge in record["relationships"]:
        if edge["kind"] == "extensionTo" and edge.get("targetFallback"):
            return edge["targetFallback"]
    if kind in TYPES:
        return ".".join(path) or "_globals"
    for edge in record["relationships"]:
        if (
            edge["kind"] in ("memberOf", "requirementOf", "optionalRequirementOf")
            and edge["target"].startswith("s:e:")
            and edge.get("targetFallback")
        ):
            return edge["targetFallback"]
    return ".".join(path[:-1]) or "_globals"


def filename(group):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", group).strip(".")[:150]
    if not safe or safe != group:
        return (safe or "type") + "-" + digest(group)[:12]
    return safe


def shards(rows, splits, prefix=""):
    # Remember internal nodes even if the type subsequently shrinks.
    if prefix not in splits:
        data = ("[\n" + ",\n".join(row for _, row in rows) + "\n]\n").encode()
        if len(data) <= LIMIT or len(rows) == 1:
            yield prefix, data
            return
        splits.add(prefix)
    buckets = defaultdict(list)
    for key, row in rows:
        buckets[key[len(prefix)]].append((key, row))
    for part, subset in buckets.items():
        yield from shards(subset, splits, prefix + part)


def write_shard(file, content):
    if len(content) <= LIMIT:
        file.write_bytes(content)
        return
    # A single imported C tuple may exceed the limit even in its own bucket.
    # Split the serialized record losslessly, keeping each part valid JSON.
    text = content.decode()
    parts = [text[start : start + LIMIT // 6] for start in range(0, len(text), LIMIT // 6)]
    for number, part in enumerate(parts):
        path = file.with_suffix(f".{number:05d}.part.json")
        path.write_text(encode(part) + "\n")


def save(folder, data, layout):
    groups = defaultdict(list)
    for usr, record in sorted(data.items()):
        groups[owner(record)].append((digest(usr), encode(dict(usr=usr, **record))))
    used = {name.casefold(): name for name in layout}
    for group, rows in sorted(groups.items()):
        name = filename(group)
        if used.get(name.casefold(), name) != name:
            name += "-" + digest(group)[:12]
        used[name.casefold()] = name
        splits = set(layout.get(name, []))
        for prefix, content in shards(rows, splits):
            file = folder / name / (prefix + ".json") if prefix else folder / (name + ".json")
            file.parent.mkdir(exist_ok=True, parents=True)
            write_shard(file, content)
        if splits:
            layout[name] = sorted(splits)


def load(folder):
    data = {}
    for file in folder.rglob("*.json"):
        if re.search(r"\.\d{5}\.part\.json$", file.name):
            if not file.name.endswith(".00000.part.json"):
                continue
            prefix = file.name.rsplit(".", 3)[0]
            files = sorted(file.parent.glob(prefix + ".*.part.json"))
            content = "".join(json.loads(part.read_bytes()) for part in files)
        else:
            content = file.read_bytes()
        for row in json.loads(content):
            usr = row.pop("usr")
            if usr in data:
                raise ValueError("Duplicate stored USR")
            data[usr] = row
    return data


def process(work, root):
    exclude = exclude_objc_sendable()
    retry = work / "retry/iphoneos"
    if retry.exists():
        info = json.loads((retry / "manifest.json").read_text())
        if info.get("exclude_objc_sendable", False) != exclude:
            raise ValueError("Retry snapshot uses a different conformance policy")
        saved = info["counts"]
    else:
        info = json.loads((work / "extraction.json").read_text())
    info["exclude_objc_sendable"] = exclude
    manifest = root / "manifest.json"
    previous = json.loads(manifest.read_text()) if manifest.exists() else {}
    if previous and (previous.get("schema") != 1 or previous["partial"] != info["partial"]):
        raise ValueError("Cannot apply partial extraction or replace unknown schema")
    if root.exists() and not previous and any(root.iterdir()):
        raise ValueError("Missing snapshot manifest")
    report = Report(work / "reports", previous, info)
    layout = previous.get("layout", {})
    counts = previous.get("counts", {})
    tasks = info.pop("tasks")
    if previous and len(tasks) < len(previous["tasks"]) * 0.8:
        raise ValueError("Module discovery unexpectedly incomplete")
    for key in sorted(tasks.keys() | counts.keys()):
        module, tool = key.split("/")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", module) or tool not in {"swift", "clang"}:
            raise ValueError("Invalid task")
        folder = root / module
        old = counts.get(key, {})
        if old and old["language"] not in LANGUAGES:
            raise ValueError("Invalid baseline language")
        if key not in tasks:
            tasks[key] = "missing"
        # A retained task may still follow the policy of an older snapshot.
        filtered_before = old.get(
            "exclude_objc_sendable", previous.get("exclude_objc_sendable", False)
        )
        data = {}
        if tasks[key] == "ok":
            if retry.exists():
                language = saved[key]["language"]
                if language not in LANGUAGES:
                    raise ValueError("Invalid retry language")
                data = load(retry / module / language)
            else:
                data = records(work / "raw" / key)
        if not data and tasks[key] == "ok":
            tasks[key] = "empty"
        if not data:
            if old and tool == "swift" and filtered_before != exclude:
                old["exclude_objc_sendable"] = filtered_before
            if old or tasks[key] != "empty":
                report.failure(key, tasks[key], bool(old))
            continue
        languages = {
            s["identifier"]["interfaceLanguage"] for r in data.values() for s in r["symbols"]
        }
        if len(languages) != 1 or not languages.issubset(LANGUAGES):
            raise ValueError(f"Unexpected languages for {key}: {languages}")
        language = languages.pop()
        if (language == "swift") != (tool == "swift"):
            raise ValueError("Inconsistent tool and language")
        before = {}
        if old:
            source = folder / old["language"]
            before = load(source)
            if len(before) != old["count"]:
                raise ValueError("Incomplete baseline")
        # Compare on the common subset when the baseline used a different policy.
        if language == "swift" and exclude:
            data = without_objc_sendable(data)
            if not filtered_before:
                before = without_objc_sendable(before)
        comparison = data
        if language == "swift" and filtered_before and not exclude:
            comparison = without_objc_sendable(data)
        report.compare(module, language, before, comparison)
        if old:
            shutil.rmtree(source)
        save(folder / language, data, layout.setdefault(key, {}))
        counts[key] = {"language": language, "count": len(data)}
    if not info["partial"]:
        for key in ("UIKit/swift", "UIKit/clang", "Foundation/swift", "Swift/swift"):
            if tasks.get(key) != "ok":
                raise ValueError("Missing required SDK component: " + key)
    root.mkdir(parents=True, exist_ok=True)
    info.update(schema=1, layout=layout, counts=counts, tasks=tasks)
    manifest.write_text(json.dumps(info, sort_keys=True, indent=2) + "\n")
    report.finish()


if __name__ == "__main__":
    try:
        process(Path(sys.argv[1]), Path(sys.argv[2]) / "iphoneos")
    except Exception as exc:
        if os.environ.get("GITHUB_ACTIONS") != "true":
            raise
        # Exception messages can include private baseline data.
        raise SystemExit(f"Snapshot comparison failed ({type(exc).__name__}).") from None
