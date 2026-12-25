"""Handle authenticated operations. Never forward child output to Actions."""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

from conformances import exclude_objc_sendable


def branch_for(base, info):
    identity = f"{info['xcode']}|{info['build']}|{info['version']}"
    if info.get("exclude_objc_sendable", False):
        identity += "|exclude-objc-sendable"
    return f"sdk/iphoneos-{base[:12]}-{hashlib.sha256(identity.encode()).hexdigest()[:16]}"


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
        self.clone(self.base, self.path)
        _, info = environment()
        info = {**info, "exclude_objc_sendable": exclude_objc_sendable()}
        manifest = self.path / "iphoneos/manifest.json"
        if manifest.exists():
            previous = json.loads(manifest.read_text())
            if (
                all(previous.get(k) == v for k, v in info.items())
                and previous.get("schema") == 1
                and set(previous["tasks"].values()) <= {"ok", "empty"}
            ):
                return "skip"
        base = self.git("-C", str(self.path), "rev-parse", "HEAD")
        branch = branch_for(base, info)
        remote = self.git(
            "-C", str(self.path), "ls-remote", "--heads", "origin", "refs/heads/" + branch
        )
        if not remote:
            return "extract"
        # Compiler-generated conformances can vary between two runs of the same build.
        # Recover an interrupted publication from the exact snapshot already pushed.
        sha = remote.split()[0]
        pulls = self.pulls(branch)
        if pulls and pulls[0]["head"]["sha"] == sha:
            route = f"/pulls/{pulls[0]['number']}/artifacts"
            if any(a["name"] == "ios-summary" and a["commit_oid"] == sha for a in self.api(route)):
                return "skip"
        self.clone(branch, self.work / "retry")
        return "retry"

    def pulls(self, branch):
        query = urlencode(
            {"state": "open", "base": self.base, "head": self.repo.split("/")[0] + ":" + branch}
        )
        return self.api("/pulls?" + query)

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
        git("add", "-A", "--", "iphoneos")
        tree = git("write-tree")
        if tree == git("rev-parse", "HEAD^{tree}"):
            print("No changes.")
            return
        base = git("rev-parse", "HEAD")
        if self.api("/commits/" + self.base)["sha"] != base:
            raise ValueError("Baseline advanced during extraction")
        # Reuse the same head on a retry, including after a partial artifact upload.
        branch = branch_for(base, info)
        self.stage = "pushing snapshot"
        remote = git("ls-remote", "--heads", "origin", "refs/heads/" + branch)
        if remote:
            sha = remote.split()[0]
            commit = self.api("/git/commits/" + sha)
            if commit["tree"]["sha"] != tree:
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
        pulls = self.pulls(branch)
        reports = self.work / "reports"
        pull = (
            pulls[0]
            if pulls
            else self.api(
                "/pulls",
                "POST",
                title=title,
                head=branch,
                base=self.base,
                body=(reports / "body.md").read_text(),
            )
        )
        if pull["head"]["sha"] != sha:
            raise ValueError("Pull request head changed")
        self.stage = "uploading HTML artifacts"
        # The summary is the completion marker and must be uploaded last.
        for file in [*sorted(reports.glob("ios-changes-*.html")), reports / "ios-summary.html"]:
            route = f"/pulls/{pull['number']}/artifacts/{file.stem}"
            self.api(route, "PUT", type="embedded_html", body=file.read_text(), commit_oid=sha)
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
