"""Render documented runner inventory without executing any upstream content."""

import re
import sys
from pathlib import Path

from select_xcode import Request, components

START = "<!-- xcode:start -->"
END = "<!-- xcode:end -->"


def table(source):
    versions = []
    sdks = {}
    section = ""
    for line in source.splitlines():
        if line.startswith("#"):
            section = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if section == "### Xcode" and cells[0][:1].isdigit():
            version, build, path = cells[:3]
            version = version.removesuffix(" (default)")
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,2}", version):
                raise ValueError("Unknown Xcode version")
            if components(version)[0] < 27:
                continue
            if not re.fullmatch(r"[0-9]+[A-Z][0-9]+[a-z]?", build):
                raise ValueError("Unknown Xcode build")
            release = re.search(
                r"(beta|release[ _-]candidate|rc)[ ._-]*(\d*)\.app$", path, re.IGNORECASE
            )
            label = version
            if release:
                label += " Beta" if release[1].lower() == "beta" else " RC"
                if release[2]:
                    label += " " + release[2]
            versions.append((version, label, build))
        elif section == "#### Installed SDKs" and cells[0].startswith("iOS "):
            sdk = re.fullmatch(r"iphoneos([0-9]+(?:\.[0-9]+){0,2})", cells[1])
            if not sdk:
                raise ValueError("Unknown iOS SDK")
            for version in cells[2].split(","):
                key = components(version.strip())
                if sdks.setdefault(key, sdk[1]) != sdk[1]:
                    raise ValueError("Ambiguous SDK mapping")
    if not versions:
        raise ValueError("Missing Xcode inventory")
    rows = ["| Xcode | Build | iOS SDK | Workflow input |", "| --- | --- | --- | --- |"]
    for version, label, build in sorted(versions, key=lambda v: components(v[0]), reverse=True):
        sdk = sdks.get(components(version))
        if not sdk:
            raise ValueError(f"Missing iOS SDK for Xcode {version}")
        value = f"{version} ({build})"
        Request.parse(value)
        rows.append(f"| {label} | {build} | {sdk} | `{value}` |")
    return "\n".join(rows)


def update(readme, source):
    if (
        readme.count(START) != 1
        or readme.count(END) != 1
        or readme.index(START) > readme.index(END)
    ):
        raise ValueError("Invalid inventory markers")
    return readme.split(START)[0] + START + "\n" + table(source) + "\n" + END + readme.split(END)[1]


if __name__ == "__main__":
    path = Path("README.md")
    path.write_text(update(path.read_text(), sys.stdin.read()))
