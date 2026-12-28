"""Validate the Xcode request and inspect the assigned Mac."""

import os
import plistlib
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

LEGACY_RUNNERS = {16: "macos-15", 26: "macos-26"}
VERSION = re.compile(
    r"(?P<version>\d+(?:\.\d+){0,2})"
    r"(?:[ ._-]*(?P<channel>beta|rc|release[ _-]candidate|stable)[ ._-]*(?P<number>\d+)?)?"
    r"(?:\s*\((?P<build>[0-9]+[A-Za-z][0-9]+[A-Za-z]?)\))?",
    re.IGNORECASE,
)


def components(version):
    numbers = tuple(map(int, version.split(".")))
    return numbers + (0,) * (3 - len(numbers))


@dataclass(frozen=True)
class Request:
    version: tuple = ()
    channel: str = ""
    number: int = 0
    build: str = ""
    app: str = ""

    def __post_init__(self):
        if self.version and self.version[0] < 27 and self.version[0] not in LEGACY_RUNNERS:
            raise ValueError("Use Xcode 16 or 26 and later")

    @property
    def runner(self):
        return LEGACY_RUNNERS.get(self.version[0] if self.version else None, "xcode-27")

    @classmethod
    def parse(cls, value):
        value = value.strip()
        if not value:
            return cls()
        if re.fullmatch(r"Xcode[\w.-]*\.app", value):
            match = re.match(r"Xcode[_-]?(\d+)", value)
            return cls((int(match[1]),) if match else (), app=value)
        match = VERSION.fullmatch(value)
        if not match:
            raise ValueError("Use an Xcode version such as 27.3, 27.3 beta 2 or 27.3 (27C5035i)")
        channel = (match["channel"] or "").lower()
        if channel.startswith("release"):
            channel = "rc"
        if match["number"] and (channel == "stable" or int(match["number"]) == 0):
            raise ValueError("Invalid Xcode release number")
        return cls(
            components(match["version"]), channel, int(match["number"] or 0), match["build"] or ""
        )


def inventory(applications):
    seen = set()
    for app in sorted(applications.glob("Xcode*.app")):
        path = app.resolve()
        if path in seen or not (path / "Contents/Developer").is_dir():
            continue
        seen.add(path)
        plist = path / "Contents/version.plist"
        if not plist.is_file():
            continue
        with plist.open("rb") as stream:
            metadata = plistlib.load(stream)
        version = metadata["CFBundleShortVersionString"]
        build = metadata["ProductBuildVersion"]
        # The version plist often omits the beta number. Inspect the real bundle,
        # since an unqualified version alias may point at a beta or RC.
        release = re.search(
            r"(beta|release[ _-]candidate|rc)[ ._-]*(\d+)?$", path.stem, re.IGNORECASE
        )
        channel = "stable"
        number = 0
        if release:
            channel = "beta" if release[1].lower() == "beta" else "rc"
            number = int(release[2] or 0)
        print(f"Available: Xcode {version} ({build}) · {path.name}")
        yield path, components(version), channel, number, build


def select(request, applications=Path("/Applications")):
    if request.app:
        path = applications / request.app
        return path.resolve() if (path / "Contents/Developer").is_dir() else None
    matches = []
    for path, version, channel, number, build in inventory(applications):
        if request.version != version or (request.build and request.build != build):
            continue
        if request.channel and request.channel != channel:
            continue
        if request.number and request.number != number:
            continue
        matches.append(({"stable": 2, "rc": 1, "beta": 0}[channel], number, path))
    return max(matches)[2] if matches else None


def output(key, value):
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        print(f"{key}={value}", file=stream)


def main():
    request = Request.parse(os.getenv("XCODE_REQUEST", ""))
    if sys.argv[1] == "plan":
        output("runner", request.runner)
        return
    attempt = int(os.environ["GITHUB_JOB"].split("_")[-1])
    print(f"Runner {attempt}/20 · image {os.getenv('ImageVersion', 'unknown')}")
    env = os.environ.copy()
    if request.version or request.app:
        app = select(request)
        if app is None:
            if attempt == 20:
                raise SystemExit("Requested Xcode unavailable on all 20 runners.")
            print("Requested Xcode missing. Trying a new runner.")
            output("missing", "true")
            return
        env["DEVELOPER_DIR"] = str(app / "Contents/Developer")
        with open(os.environ["GITHUB_ENV"], "a") as stream:
            print("DEVELOPER_DIR=" + env["DEVELOPER_DIR"], file=stream)
    # An unversioned app alias or the runner default can point at an older Xcode.
    version = subprocess.run(
        ["xcodebuild", "-version"], env=env, check=True, text=True, stdout=subprocess.PIPE
    ).stdout
    print(version.strip())
    major = re.match(r"Xcode (\d+)\b", version)
    if not major or (int(major[1]) < 27 and LEGACY_RUNNERS.get(int(major[1])) != request.runner):
        raise SystemExit("Unexpected Xcode version for the selected runner")
    subprocess.run(["xcrun", "--sdk", "iphoneos", "--show-sdk-version"], env=env, check=True)
    output("missing", "false")


if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        raise SystemExit(str(error)) from None
