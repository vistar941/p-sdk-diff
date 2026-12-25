import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import extract
import private
import snapshot


def symbol(usr, name, code, kind="method"):
    return {
        "identifier": {"precise": usr, "interfaceLanguage": "swift"},
        "kind": {"identifier": "swift." + kind},
        "pathComponents": name.split("."),
        "declarationFragments": [{"spelling": code}],
    }


class PipelineTests(unittest.TestCase):
    def setUp(self):
        flag = patch.dict(os.environ, EXCLUDE_OBJC_SENDABLE="true")
        flag.start()
        self.addCleanup(flag.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.snapshot = self.root / "iphoneos"

    def compare(self, run, symbols, edges=(), status="ok"):
        work = self.root / run
        raw = work / "raw/Kit/swift"
        raw.mkdir(parents=True)
        info = {"partial": True, "version": run, "build": "B", "tasks": {"Kit/swift": status}}
        (work / "extraction.json").write_text(json.dumps(info))
        graph = {"symbols": symbols, "relationships": edges}
        (raw / "Kit.symbols.json").write_text(json.dumps(graph))
        snapshot.process(work, self.snapshot)
        return work / "reports"

    def test_only_objc_class_sendable_edges_are_removed(self):
        cls = "c:objc(cs)Example"
        native = "s:Kit.Native"
        proto = "c:objc(pl)Example"
        declaration = "class Example<T: Sendable> { var f: @Sendable () -> Void }"
        symbols = [
            symbol(cls, "Example", declaration, "class"),
            symbol(native, "Native", "class Native", "class"),
            symbol(proto, "P", "protocol P", "protocol"),
        ]
        targets = ["s:s8SendableP", "s:s16SendableMetatypeP"]
        edges = [
            {"source": source, "target": target, "kind": "conformsTo"}
            for target in targets
            for source in (cls, native, proto)
        ]
        keep = [
            {"source": cls, "kind": "conformsTo", "target": "s:Other"},
            {"source": cls, "kind": "inheritsFrom", "target": targets[0]},
        ]
        self.compare("one", symbols, edges + keep)
        data = snapshot.load(self.snapshot / "Kit/swift")
        self.assertCountEqual(data[cls]["relationships"], keep)
        self.assertEqual(data[cls]["symbols"], symbols[:1])
        for usr in (native, proto):
            self.assertCountEqual(
                data[usr]["relationships"], [e for e in edges if e["source"] == usr]
            )
        report = self.compare("two", symbols, keep + [e for e in edges if e["source"] != cls])
        self.assertFalse(list(report.glob("ios-changes*")))

    def test_flag_changes_storage_without_reporting_fake_changes(self):
        cls = "c:objc(cs)Example"
        symbols = [symbol(cls, "Example", "class Example", "class")]
        edge = {"source": cls, "target": "s:s8SendableP", "kind": "conformsTo"}
        for n, enabled in enumerate([False, True, False]):
            with patch.dict(os.environ, EXCLUDE_OBJC_SENDABLE=str(enabled).lower()):
                report = self.compare(str(n), symbols, [edge])
            self.assertFalse(list(report.glob("ios-changes*")))
            data = snapshot.load(self.snapshot / "Kit/swift")
            self.assertEqual(data[cls]["relationships"], [] if enabled else [edge])
            info = json.loads((self.snapshot / "manifest.json").read_text())
            self.assertIs(info["exclude_objc_sendable"], enabled)

    def test_default_enabled_and_invalid_flag_rejected(self):
        os.environ.pop("EXCLUDE_OBJC_SENDABLE")
        self.assertTrue(snapshot.exclude_objc_sendable())
        os.environ["EXCLUDE_OBJC_SENDABLE"] = "invalid"
        with self.assertRaisesRegex(ValueError, "EXCLUDE_OBJC_SENDABLE"):
            snapshot.exclude_objc_sendable()

    def test_retained_baseline_keeps_its_policy(self):
        cls = "c:objc(cs)Example"
        symbols = [symbol(cls, "Example", "class Example", "class")]
        edge = {"source": cls, "target": "s:s8SendableP", "kind": "conformsTo"}
        with patch.dict(os.environ, EXCLUDE_OBJC_SENDABLE="false"):
            self.compare("original", symbols, [edge])
        self.compare("failed", [], status="failed")
        self.assertEqual(snapshot.load(self.snapshot / "Kit/swift")[cls]["relationships"], [edge])
        report = self.compare("recovered", symbols, [edge])
        self.assertFalse(list(report.glob("ios-changes*")))
        self.assertEqual(snapshot.load(self.snapshot / "Kit/swift")[cls]["relationships"], [])

    def test_clang_records_are_untouched(self):
        work = self.root / "clang"
        raw = work / "raw/Kit/clang"
        raw.mkdir(parents=True)
        info = {"partial": True, "version": "1", "build": "B", "tasks": {"Kit/clang": "ok"}}
        (work / "extraction.json").write_text(json.dumps(info))
        cls = "c:objc(cs)Example"
        item = symbol(cls, "Example", "@interface Example", "class")
        item["identifier"]["interfaceLanguage"] = "objective-c"
        edge = {"source": cls, "target": "s:s8SendableP", "kind": "conformsTo"}
        (raw / "api.symbols.json").write_text(
            json.dumps({"symbols": [item], "relationships": [edge]})
        )
        snapshot.process(work, self.snapshot)
        self.assertEqual(
            snapshot.load(self.snapshot / "Kit/objective-c")[cls]["relationships"], [edge]
        )

    def test_module_picker_groups_languages_and_limits_each_page(self):
        folder = self.root / "reports"
        info = {"version": "27.3", "build": "sample", "exclude_objc_sendable": True}
        report = snapshot.Report(folder, info, info)
        row = {"symbols": [symbol("id", "View.foo", "func foo()")], "relationships": []}
        with patch("report.PAGE_SIZE", 1):
            report.compare("UIKit", "swift", {}, {"id": row})
            report.compare("UIKit", "objective-c", {}, {"id": row})
            report.compare("SwiftUI", "swift", {}, {"id": row})
            report.compare("Unchanged", "swift", {"id": row}, {"id": row})
        report.finish()
        html = (folder / "ios-summary.html").read_text()
        self.assertEqual(html.count('value="UIKit"'), 1)
        self.assertIn("2 USRs scanned · 2 added", html)
        self.assertNotIn("Unchanged", html)
        self.assertIn('<label for="module">', html)
        for i, module in enumerate(["UIKit", "UIKit", "SwiftUI"], 1):
            page = (folder / f"ios-changes-{i:03d}.html").read_text()
            self.assertEqual(page.count("<option "), 2)
            self.assertIn(f'value="{module}"', page)
            self.assertIn("All modules", page)
            self.assertIn("><summary>", page)
            self.assertNotIn("<script", page)

    def test_changes_and_extension(self):
        ext = symbol("s:e:type", "View", "extension View where Self: P", "extension")
        a = symbol("a", "View.foo", "func foo()")
        edges = [
            {
                "source": "a",
                "kind": "memberOf",
                "target": "s:e:type",
                "targetFallback": "Base.View",
            },
            {
                "source": "s:e:type",
                "kind": "extensionTo",
                "target": "t",
                "targetFallback": "Base.View",
            },
        ]
        self.compare("one", [a, ext, symbol("b", "Bar", "struct Bar", "struct")], edges)
        self.assertEqual(len(snapshot.load(self.snapshot / "Kit/swift")), 3)
        self.assertTrue((self.snapshot / "Kit/swift/Base.View.json").exists())
        a["availability"] = [{"domain": "iOS", "introduced": {"major": 27, "minor": 3}}]
        a["docComment"] = {"lines": [{"text": "<script>"}]}
        result = self.compare("two", [ext, a, symbol("c", "A.B", "struct B", "struct")], edges)
        self.assertTrue((self.snapshot / "Kit/swift/A.B.json").exists())
        page = (result / "ios-changes-001.html").read_text()
        for value in (
            "added",
            "removed",
            "changed",
            "@available(iOS 27.3, *)",
            "extension View where Self: P",
            "&lt;script&gt;",
        ):
            self.assertIn(value, page)
        self.assertNotIn("<script>", page)

    def test_variants_order_locations_and_failure(self):
        a = symbol("a", "A.foo", "func foo()")
        b = symbol("a", "A.foo", "func foo() async")
        self.compare("one", [a, b])
        folder = self.snapshot / "Kit/swift"
        self.assertEqual(len(snapshot.load(folder)["a"]["symbols"]), 2)
        original = (folder / "A.json").read_bytes()
        a["location"] = {"uri": "file:///tmp/foo"}
        report = self.compare("two", [b, a])
        self.assertFalse(list(report.glob("ios-changes*")))
        for status in ("failed", "timeout", "ok"):
            report = self.compare(status, [], status=status)
            self.assertIn("previous data retained", (report / "body.md").read_text())
            self.assertEqual(original, (folder / "A.json").read_bytes())

    def test_stable_shards_and_large_symbol(self):
        data = {
            str(n): {"symbols": [symbol(str(n), "View.x", "x" * 5000)], "relationships": []}
            for n in range(90)
        }
        data["big"] = {"symbols": [symbol("big", "View.y", "🪐" * 80000)], "relationships": []}
        layout = {}
        snapshot.save(self.root / "large", data, layout)
        self.assertEqual(snapshot.load(self.root / "large"), data)
        for file in (self.root / "large").rglob("*.json"):
            self.assertLessEqual(file.stat().st_size, snapshot.LIMIT)
        snapshot.save(self.root / "small", {"1": data["1"]}, layout)
        self.assertTrue((self.root / "small/View").is_dir())

    def test_nested_framework_and_modulemap(self):
        headers = self.root / "System/Library/Frameworks/A.framework/Frameworks/B.framework/Headers"
        headers.mkdir(parents=True)
        (headers / "B.h").touch()
        include = self.root / "usr/include"
        include.mkdir(parents=True)
        (include / "test.modulemap").write_text('module Test {\n header "test.h"\n}')
        (include / "test.h").touch()
        self.assertEqual(
            [(n, t) for n, t, _ in extract.discover(self.root)],
            [("B", "clang"), ("Test", "clang"), ("Test", "swift")],
        )

    @patch.dict("os.environ", REPORTS_REPOSITORY="example/destination", GH_TOKEN="fake")
    def test_refuse_public_destination(self):
        with (
            patch.object(private.Destination, "api", return_value={"private": False}),
            self.assertRaisesRegex(SystemExit, "validating destination"),
        ):
            private.main("checkout", self.root)

    @patch.dict("os.environ", REPORTS_REPOSITORY="example/destination", GH_TOKEN="fake")
    def test_retry_reuses_existing_pull(self):
        path = self.root / "destination/iphoneos"
        path.mkdir(parents=True)
        (path / "manifest.json").write_text(
            json.dumps({"partial": False, "version": "1", "build": "2", "xcode": "3"})
        )
        (self.root / "reports").mkdir()
        (self.root / "reports/ios-summary.html").write_text("report")
        with (
            patch.object(private.Destination, "api") as api,
            patch.object(private.Destination, "git") as git,
        ):
            api.side_effect = [
                {"private": True, "full_name": "example/destination", "default_branch": "main"},
                {"sha": "base"},
                {"tree": {"sha": "tree"}},
                [{"number": 3, "head": {"sha": "head"}}],
                {},
            ]
            dest = private.Destination(self.root)
            git.side_effect = [dest.url, "", "tree", "old", "base", "head refs/heads/example"]
            dest.publish()
            api.assert_called_with(
                "/pulls/3/artifacts/ios-summary",
                "PUT",
                type="embedded_html",
                body="report",
                commit_oid="head",
            )

    @patch.dict("os.environ", REPORTS_REPOSITORY="example/destination", GH_TOKEN="fake")
    @patch("extract.environment", return_value=(None, {"version": "1", "build": "2", "xcode": "3"}))
    def test_skip_and_resume(self, environment):
        with (
            patch.object(private.Destination, "api") as api,
            patch.object(private.Destination, "git") as git,
            patch.object(private.Destination, "clone"),
        ):
            api.return_value = {
                "private": True,
                "full_name": "example/destination",
                "default_branch": "main",
            }
            dest = private.Destination(self.root)
            git.side_effect = ["base", "", "base", "head ref", "base", "head ref"]
            self.assertEqual(dest.checkout(), "extract")
            api.side_effect = [
                [],
                [{"number": 1, "head": {"sha": "head"}}],
                [{"name": "ios-summary", "commit_oid": "head"}],
            ]
            self.assertEqual(dest.checkout(), "retry")
            self.assertEqual(dest.checkout(), "skip")
            manifest = dest.path / "iphoneos/manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest_data = {
                **environment.return_value[1],
                "schema": 1,
                "tasks": {"Kit/swift": "ok"},
                "exclude_objc_sendable": True,
            }
            manifest.write_text(json.dumps(manifest_data))
            self.assertEqual(dest.checkout(), "skip")
            with patch.dict(os.environ, EXCLUDE_OBJC_SENDABLE="false"):
                git.side_effect = ["base", ""]
                self.assertEqual(dest.checkout(), "extract")
            self.assertNotEqual(
                private.branch_for("base", manifest_data),
                private.branch_for("base", environment.return_value[1]),
            )

    @patch.dict("os.environ", REPORTS_REPOSITORY="example/destination", GH_TOKEN="fake")
    def test_first_publish(self):
        reports = self.root / "reports"
        reports.mkdir()
        (reports / "body.md").write_text("description")
        (reports / "ios-summary.html").write_text("summary")
        (reports / "ios-changes-001.html").write_text("page")
        manifest = self.root / "destination/iphoneos/manifest.json"
        manifest.parent.mkdir(parents=True)
        info = {"partial": False, "version": "1", "build": "2", "xcode": "3"}
        manifest.write_text(json.dumps(info))
        with (
            patch.object(private.Destination, "api") as api,
            patch.object(private.Destination, "git") as git,
        ):
            api.side_effect = [
                {"private": True, "full_name": "example/destination", "default_branch": "main"},
                {"sha": "base"},
                [],
                {"number": 1, "head": {"sha": "head"}},
                {},
                {},
            ]
            dest = private.Destination(self.root)
            git.side_effect = [dest.url, "", "tree", "old", "base", "", "", "head", ""]
            dest.publish()
            branch = private.branch_for("base", info)
            self.assertEqual(git.call_args.args[-1], "HEAD:refs/heads/" + branch)
            self.assertEqual(api.call_args_list[-3].args, ("/pulls", "POST"))
            self.assertEqual(api.call_args_list[-3].kwargs["head"], branch)
            self.assertEqual(api.call_args_list[-2].kwargs["body"], "page")
            self.assertEqual(api.call_args.kwargs["body"], "summary")
