"""Handle authenticated operations. Never forward child output to Actions."""

import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

SDK_BRANCH = re.compile(r"ios/(\d+\.\d+(?:\.\d+)?)-(\d+)([A-Z])(\d+)([a-z]?)")


def branch_for(info):
    name = f"ios/{info['version']}-{info['build']}"
    if not SDK_BRANCH.fullmatch(name):
        raise ValueError("Unexpected SDK identifier")
    return name


def sdk_order(name):
    version, train, letter, number, suffix = SDK_BRANCH.fullmatch(name).groups()
    parts = tuple(map(int, version.split(".")))
    # Seed builds usually carry a trailing letter and a larger serial than the RC.
    return parts + (0,) * (3 - len(parts)), not suffix, int(train), letter, int(number), suffix


def predecessor(branch, heads, default):
    target = sdk_order(branch)
    candidates = (name for name in heads if SDK_BRANCH.fullmatch(name) and sdk_order(name) < target)
    return max(candidates, key=sdk_order, default=default)


class Destination:
    def __init__(self, work):
        self.work = work
        self.path = work / "destination"
        if not os.environ.get("GH_TOKEN"):
            raise ValueError("Missing authentication")
        self.repo = os.environ["REPORTS_REPOSITORY"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+", self.repo):
            raise ValueError("Invalid repository")
        self.url = "https://github.com/" + self.repo + ".git"
        self.stage = "validating destination"
        metadata = self.api("")
        if not metadata["private"] or metadata["full_name"].lower() != self.repo.lower():
            raise ValueError("Expected private repository")
        self.base = metadata["default_branch"]

    def api(self, route, method="GET", **fields):
        args = [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "-X",
            method,
            "-H",
            "X-GitHub-Api-Version: 2026-03-10",
            "repos/" + self.repo + route,
        ]
        if fields:
            args.extend(["--input", "-"])
        result = subprocess.run(
            args,
            input=json.dumps(fields) if fields else None,
            text=True,
            capture_output=True,
            check=True,
        )
        return json.loads(result.stdout)

    def git(self, *args):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="0")
        secret = env.pop("GH_TOKEN")
        env.pop("REPORTS_REPOSITORY", None)
        command = args[2] if args[0] == "-C" else args[0]
        if command in {"clone", "ls-remote", "push"}:
            token = base64.b64encode(("x-access-token:" + secret).encode()).decode()
            env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0=f"http.{self.url}.extraheader",
                GIT_CONFIG_VALUE_0="Authorization: Basic " + token,
            )
        return subprocess.run(
            ["git", *args], env=env, cwd=self.work, text=True, capture_output=True, check=True
        ).stdout.strip()

    def clone(self, branch, path):
        self.git(
            "clone",
            "--quiet",
            "--depth=1",
            "--single-branch",
            "--branch",
            branch,
            self.url,
            str(path),
        )
        root = path / "iphoneos"
        if root.is_symlink() or any(p.is_symlink() for p in root.rglob("*")):
            raise ValueError("Unsafe baseline")

    def checkout(self):
        from extract import environment

        self.stage = "reading baseline"
        _, info = environment()
        branch = branch_for(info)
        refs = self.git("ls-remote", "--heads", self.url)
        heads = {}
        for line in refs.splitlines():
            sha, ref = line.split()
            heads[ref.removeprefix("refs/heads/")] = sha

        if branch in heads:
            sha = heads[branch]
            pull = self.find_pull(branch, sha)
            if pull and self.has_summary(pull, sha):
                self.close(pull)
                return "skip"
            # Resume against the original parent even if another SDK arrived later.
            (parent,) = self.api("/git/commits/" + sha)["parents"]
            self.base = next(
                name
                for name, oid in heads.items()
                if oid == parent["sha"] and (name == self.base or SDK_BRANCH.fullmatch(name))
            )
            self.clone(branch, self.work / "retry")
        else:
            self.base = predecessor(branch, heads, self.base)

        self.clone(self.base, self.path)
        if self.git("-C", str(self.path), "rev-parse", "HEAD") != heads[self.base]:
            raise ValueError("Baseline changed")
        root = self.path / "iphoneos"
        if SDK_BRANCH.fullmatch(self.base):
            previous = json.loads((root / "manifest.json").read_text())
            if branch_for(previous) != self.base:
                raise ValueError("Unexpected baseline SDK")
        elif root.exists():
            raise ValueError("Expected an empty baseline")
        return "retry" if branch in heads else "extract"

    def find_pull(self, branch, sha):
        query = urlencode({"state": "all", "head": self.repo.split("/")[0] + ":" + branch})
        return next((p for p in self.api("/pulls?" + query) if p["head"]["sha"] == sha), None)

    def has_summary(self, pull, sha):
        page = 1
        while True:
            items = self.api(f"/pulls/{pull['number']}/artifacts?per_page=100&page={page}")
            if any(a["name"] == "ios-summary" and a["commit_oid"] == sha for a in items):
                return True
            if len(items) < 100:
                return False
            page += 1

    def close(self, pull):
        if pull["state"] == "open":
            self.stage = "closing pull request"
            self.api(f"/pulls/{pull['number']}", "PATCH", state="closed")

    def publish(self):
        self.stage = "checking snapshot"
        info = json.loads((self.path / "iphoneos/manifest.json").read_text())
        if info["partial"]:
            raise ValueError("Refusing to publish a partial run")
        title = f"iOS {info['version']} ({info['build']}) · {info['xcode']}"

        def git(*args):
            return self.git("-C", str(self.path), *args)

        if git("remote", "get-url", "origin") != self.url:
            raise ValueError("Destination changed")
        baseline = git("symbolic-ref", "--short", "HEAD")
        if baseline != self.base and not SDK_BRANCH.fullmatch(baseline):
            raise ValueError("Unexpected base branch")
        self.base = baseline
        git("add", "-A", "--", "iphoneos")
        tree = git("write-tree")
        if tree == git("rev-parse", "HEAD^{tree}"):
            print("No changes.")
            return
        base = git("rev-parse", "HEAD")
        if self.api("/git/ref/heads/" + self.base)["object"]["sha"] != base:
            raise ValueError("Baseline advanced during extraction")
        # Reuse the same head on a retry, including after a partial artifact upload.
        branch = branch_for(info)
        self.stage = "pushing snapshot"
        remote = git("ls-remote", "--heads", "origin", "refs/heads/" + branch)
        if remote:
            sha = remote.split()[0]
            commit = self.api("/git/commits/" + sha)
            if commit["tree"]["sha"] != tree or [p["sha"] for p in commit["parents"]] != [base]:
                raise ValueError("Unexpected remote tree")
        else:
            git(
                "-c",
                "user.name=github-actions[bot]",
                "-c",
                "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                "commit",
                "-m",
                title,
            )
            sha = git("rev-parse", "HEAD")
            git("push", "origin", "HEAD:refs/heads/" + branch)
        self.stage = "opening pull request"
        existing = self.find_pull(branch, sha)
        reports = self.work / "reports"
        pull = (
            existing
            if existing
            else self.api(
                "/pulls",
                "POST",
                title=title,
                head=branch,
                base=self.base,
                body=(reports / "body.md").read_text(),
            )
        )
        if pull["head"]["sha"] != sha or pull["base"]["ref"] != self.base:
            raise ValueError("Pull request head changed")
        self.stage = "uploading HTML artifacts"
        # The summary is the completion marker and must be uploaded last.
        for file in [*sorted(reports.glob("ios-changes-*.html")), reports / "ios-summary.html"]:
            route = f"/pulls/{pull['number']}/artifacts/{file.stem}"
            self.api(route, "PUT", type="embedded_html", body=file.read_text(), commit_oid=sha)
        self.close(pull)
        print("Private report published.")


def main(action, work):
    destination = None
    try:
        destination = Destination(work.resolve())
        if action == "checkout":
            mode = destination.checkout()
            if "GITHUB_OUTPUT" in os.environ:
                with open(os.environ["GITHUB_OUTPUT"], "a") as out:
                    print("mode=" + mode, file=out)
            print("SDK pipeline mode:", mode)
        elif action == "publish":
            destination.publish()
        else:
            raise ValueError("Unknown action")
    except Exception as exc:  # noqa: BLE001 - avoid exposing private URLs in tracebacks
        stage = destination.stage if destination else "validating destination"
        status = ""
        if isinstance(exc, subprocess.CalledProcessError):
            match = re.search(r"HTTP (\d{3})", exc.stderr or "")
            if match:
                status = " HTTP " + match[1]
        raise SystemExit(f"Private operation failed while {stage}.{status}") from None


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
