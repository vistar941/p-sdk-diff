import json
import os
import re
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import extract
import private
import report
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
        self.assertIn("<th>ios-changes-###</th>", html)
        for page, label in enumerate(
            ["UIKit / swift", "UIKit / objective-c", "SwiftUI / swift"], 1
        ):
            self.assertIn(f"<td>{page:03d}</td>", html.split(label + "</td>")[1].split("</tr>")[0])
        self.assertNotIn("Unchanged", html)
        self.assertIn('<label for="module">', html)
        for i, module in enumerate(["UIKit", "UIKit", "SwiftUI"], 1):
            page = (folder / f"ios-changes-{i:03d}.html").read_text()
            self.assertEqual(page.count("<option "), 2)
            self.assertIn(f'value="{module}"', page)
            self.assertIn("All modules", page)
            self.assertIn("><summary>", page)
            self.assertNotIn("<script", page)

    def test_detail_file_ranges_and_utf8_budget(self):
        folder = self.root / "reports"
        info = {"version": "27.3", "build": "sample", "exclude_objc_sendable": True}
        report = snapshot.Report(folder, info, info)
        row = {"symbols": [symbol("a", "View", "あ" * 166_400)], "relationships": []}
        report.compare("Kit", "swift", {}, {"a": row, "b": row, "d": row})
        small = {"symbols": [symbol("c", "Bar", "class Bar")], "relationships": []}
        report.compare("Other", "swift", {}, {"c": small})
        report.finish()
        html = (folder / "ios-summary.html").read_text()
        self.assertIn("<td>001–002</td>", html)
        self.assertIn("<td>002</td>", html)
        pages = sorted(folder.glob("ios-changes-*.html"))
        self.assertEqual(len(pages), 2)
        # Two entries fit together even though the page wrapper takes the file over 1 MB.
        self.assertGreater(pages[0].stat().st_size, 1_000_000)
        self.assertEqual(pages[0].read_text().count("<details "), 2)
        self.assertLess(pages[1].stat().st_size, 1_000_000)
        self.assertNotIn('value="Other"', pages[0].read_text())
        self.assertIn('value="Other"', pages[1].read_text())
        initial = snapshot.Report(self.root / "first", {}, info)
        initial.compare("Kit", "swift", {}, {"a": row})
        initial.finish()
        self.assertIn("<td>—</td>", (self.root / "first/ios-summary.html").read_text())

    def test_clang_formatting_only(self):
        def text(value):
            return {"kind": "text", "spelling": value}

        for kind, prefix in (("objective-c.method", "- "), ("objective-c.type.method", "+ ")):
            method = symbol("id", "foo", "foo")
            method["kind"]["identifier"] = kind
            method["identifier"]["interfaceLanguage"] = "objective-c"
            method["names"] = {"navigator": [{"kind": "identifier", "spelling": "foo"}]}
            method["declarationFragments"] = [text(" * "), text(" "), *method["names"]["navigator"]]
            method["functionSignature"] = {"returns": [text(" * * ")]}
            old = {"symbols": [method], "relationships": []}
            new = deepcopy(old)
            updated = new["symbols"][0]
            updated["names"]["navigator"].insert(0, text(prefix))
            updated["declarationFragments"][:2] = [text(" *")]
            updated["functionSignature"]["returns"] = [text(" **")]
            saved = deepcopy((old, new))
            self.assertTrue(report.same_record("objective-c", old, new))
            self.assertEqual((old, new), saved)
            self.assertFalse(report.same_record("swift", old, new))
            self.assertFalse(report.same_record("objective-c", None, new))
            updated["names"]["navigator"][0] = text("+ " if prefix == "- " else "- ")
            self.assertFalse(report.same_record("objective-c", old, new))

    def test_c_semantic_changes_survive_formatting(self):
        def row(pointer):
            return {
                "symbols": [
                    {
                        "kind": {"identifier": "c.func"},
                        "declarationFragments": [
                            {"kind": "typeIdentifier", "spelling": "T", "preciseIdentifier": "t"},
                            {"kind": "text", "spelling": pointer},
                            {"kind": "identifier", "spelling": "foo"},
                        ],
                    }
                ],
                "relationships": [],
            }

        old = row(" * * ")
        self.assertTrue(report.same_record("c", old, row(" **")))
        self.assertFalse(report.same_record("c", old, row(" *")))
        self.assertFalse(report.same_record("c", row('"A * B"'), row('"A*B"')))
        for index, key in ((0, "preciseIdentifier"), (0, "spelling"), (2, "spelling")):
            new = row(" **")
            new["symbols"][0]["declarationFragments"][index][key] = "changed"
            self.assertFalse(report.same_record("c", old, new))
        new = row(" **")
        new["relationships"].append({"kind": "conformsTo", "target": "id"})
        self.assertFalse(report.same_record("c", old, new))

    def test_inline_spelling_and_unchanged_declaration(self):
        a = symbol("a", "foo", "func foo()")
        a["docComment"] = {"lines": [{"text": "The visiblity of X"}]}
        self.compare("one", [a])
        a["docComment"]["lines"][0]["text"] = "The visibility of X"
        page = (self.compare("two", [a]) / "ios-changes-001.html").read_text()
        self.assertIn("/// The visib<ins>i</ins>lity of X\nfunc foo()", page)
        self.assertNotIn("<del>", page)
        self.assertEqual(page.count("<ins>"), 1)

    def test_inline_markup_and_html_escaping(self):
        self.assertEqual(
            report.highlight("A<B>", "A<C>"), ("A&lt;<del>B</del>&gt;", "A&lt;<ins>C</ins>&gt;")
        )
        self.assertEqual(
            report.highlight("a\n<script>\nb", "a\nb"), ("a\n<del>&lt;script&gt;\n</del>b", "a\nb")
        )
        self.assertEqual(report.highlight("27.2", "27.3"), ("27.<del>2</del>", "27.<ins>3</ins>"))

    def test_availability_only_shows_changed_platforms(self):
        a = symbol("a", "Activity", "class Activity", "class")
        ios = {"domain": "iOS", "introduced": {"major": 16, "minor": 1}}
        platforms = ["macOS", "macCatalyst"]
        a["availability"] = [ios] + [
            {"domain": domain, "isUnconditionallyUnavailable": True} for domain in platforms
        ]
        self.compare("one", [a])
        a["availability"] = [ios] + [
            {"domain": domain, "introduced": {"major": 27, "minor": 3}} for domain in platforms
        ]
        page = (self.compare("two", [a]) / "ios-changes-001.html").read_text()
        page = re.sub(r"</?(?:ins|del)>", "", page)
        for domain in platforms:
            self.assertIn(f"- @available({domain}, unavailable)", page)
            self.assertIn(f"+ @available({domain} 27.3, *)", page)
        self.assertNotIn("@available(iOS", page)
        self.assertNotIn("declarationFragments", page)
        self.assertNotIn("class Activity", page)

    def test_availability_and_documentation(self):
        a = symbol("a", "foo", "func foo()")
        a["docComment"] = {"lines": [{"text": "Before"}]}
        self.compare("one", [a])
        a["availability"] = [
            {"domain": "tvOS", "deprecated": {"major": 27, "patch": 1}, "message": "<script>"}
        ]
        a["docComment"] = {"lines": [{"text": "After"}]}
        page = (self.compare("two", [a]) / "ios-changes-001.html").read_text()
        page = re.sub(r"</?(?:ins|del)>", "", page)
        self.assertIn("+ @available(tvOS, deprecated: 27.0.1, message:", page)
        self.assertIn("&lt;script&gt;", page)
        for doc in ("Before", "After"):
            self.assertIn(f"/// {doc}\nfunc foo()", page)
        del a["availability"]
        page = (self.compare("three", [a]) / "ios-changes-001.html").read_text()
        page = re.sub(r"</?(?:ins|del)>", "", page)
        self.assertIn("- @available(tvOS, deprecated:", page)
        self.assertNotIn("/// After", page)

    def test_variant_availability_stays_with_declaration(self):
        a = symbol("a", "foo", "func foo()")
        b = symbol("a", "foo", "func foo() async")
        self.compare("one", [a, b])
        b["availability"] = [{"domain": "watchOS", "isUnconditionallyUnavailable": True}]
        b["docComment"] = {"lines": [{"text": "Async"}]}
        page = (self.compare("two", [a, b]) / "ios-changes-001.html").read_text()
        page = re.sub(r"</?(?:ins|del)>", "", page)
        self.assertIn("/// Async\n@available(watchOS, unavailable)\nfunc foo() async", page)
        self.assertEqual(page.count("@available(watchOS"), 1)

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

    @patch("extract.subprocess.run")
    def test_clang_umbrella_retry(self, run):
        headers = [self.root / name for name in ("A.h", "B.h", "Kit.h")]
        for header in headers:
            header.write_text("@interface Example")

        def invoke(command, **kwargs):
            graph = command[command.index("-o") + 1]
            self.assertFalse(graph.exists())
            graph.write_text("{}")
            return subprocess.CompletedProcess(
                command, int(command[command.index("-fobjc-arc") + 1].name != "Kit.h")
            )

        run.side_effect = invoke

        def check(folder, inputs, expected, calls):
            run.reset_mock()
            task = ("Kit", "clang", inputs)
            result = extract.run_task(task, self.root, "arm64-apple-ios18.5", self.root / folder)
            self.assertEqual(result, ("Kit/clang", expected))
            self.assertEqual(run.call_count, calls)

        check("retry", headers, "ok", 2)
        self.assertEqual(run.call_args_list[0].args[0][-3:], headers)
        self.assertEqual(run.call_args.args[0][-3:], [headers[2], *headers[:2]])
        check("first", [headers[2], *headers[:2]], "ok", 1)
        check("absent", headers[:2], "failed", 1)
        run.side_effect = None
        run.return_value = subprocess.CompletedProcess([], 1)
        check("already-first", [headers[2], *headers[:2]], "failed", 1)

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
            json.dumps({"partial": False, "version": "18.5", "build": "22F76", "xcode": "3"})
        )
        (self.root / "reports").mkdir()
        (self.root / "reports/ios-summary.html").write_text("report")
        with (
            patch.object(private.Destination, "api") as api,
            patch.object(private.Destination, "git") as git,
        ):
            api.side_effect = [
                {"private": True, "full_name": "example/destination", "default_branch": "main"},
                {"object": {"sha": "base"}},
                {"tree": {"sha": "tree"}, "parents": [{"sha": "base"}]},
                [
                    {
                        "number": 3,
                        "state": "open",
                        "base": {"ref": "ios/18.4-22E20"},
                        "head": {"sha": "head"},
                    }
                ],
                {},
                {"state": "closed"},
            ]
            dest = private.Destination(self.root)
            git.side_effect = [
                dest.url,
                "ios/18.4-22E20",
                "",
                "tree",
                "old",
                "base",
                "head refs/heads/example",
            ]
            dest.publish()
            api.assert_called_with("/pulls/3", "PATCH", state="closed")
            api.assert_any_call(
                "/pulls/3/artifacts/ios-summary",
                "PUT",
                type="embedded_html",
                body="report",
                commit_oid="head",
            )

    @patch.dict("os.environ", REPORTS_REPOSITORY="example/destination", GH_TOKEN="fake")
    @patch(
        "extract.environment",
        return_value=(None, {"version": "18.5", "build": "22F76", "xcode": "3"}),
    )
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
            refs = "base refs/heads/main"
            pushed = refs + "\nhead refs/heads/ios/18.5-22F76"
            git.side_effect = [refs, "base", pushed, "base", pushed, pushed]
            self.assertEqual(dest.checkout(), "extract")
            pull = {"number": 1, "head": {"sha": "head"}, "state": "open"}
            summary = {"name": "ios-summary", "commit_oid": "head"}
            api.side_effect = [
                [],
                {"parents": [{"sha": "base"}]},
                [pull],
                [summary],
                {"state": "closed"},
                [{**pull, "state": "closed"}],
                [summary],
            ]
            self.assertEqual(dest.checkout(), "retry")
            self.assertEqual(dest.checkout(), "skip")
            api.assert_called_with("/pulls/1", "PATCH", state="closed")
            self.assertEqual(dest.checkout(), "skip")
            self.assertIn("state=all", api.call_args_list[-2].args[0])

    def test_predecessor(self):
        heads = [
            "main",
            "feature",
            "ios/27.2-24B90",
            "ios/27.10-24J1",
            "ios/27.3-24C60",
            "ios/27.3-24C5010a",
            "ios/27.3-24C5009b",
            "ios/18.5-22F76",
            "ios/27.2.1-24B110",
        ]
        for branch, expected in [
            ("ios/18.4-22E10", "main"),
            ("ios/26.0-23A10", "ios/18.5-22F76"),
            ("ios/27.2.1-24B100", "ios/27.2-24B90"),
            ("ios/27.3-24C5009b", "ios/27.2.1-24B110"),
            ("ios/27.3-24C5010a", "ios/27.3-24C5009b"),
            ("ios/27.3-24C60", "ios/27.3-24C5010a"),
            ("ios/27.11-24K1", "ios/27.10-24J1"),
        ]:
            self.assertEqual(private.predecessor(branch, heads, "main"), expected)
        with self.assertRaises(ValueError):
            private.branch_for({"version": "18.5", "build": "../bad"})

    @patch.dict("os.environ", REPORTS_REPOSITORY="example/destination", GH_TOKEN="fake")
    def test_first_publish(self):
        reports = self.root / "reports"
        reports.mkdir()
        (reports / "body.md").write_text("description")
        (reports / "ios-summary.html").write_text("summary")
        (reports / "ios-changes-001.html").write_text("page")
        manifest = self.root / "destination/iphoneos/manifest.json"
        manifest.parent.mkdir(parents=True)
        info = {"partial": False, "version": "18.5", "build": "22F76", "xcode": "3"}
        manifest.write_text(json.dumps(info))
        with (
            patch.object(private.Destination, "api") as api,
            patch.object(private.Destination, "git") as git,
        ):
            api.side_effect = [
                {"private": True, "full_name": "example/destination", "default_branch": "main"},
                {"object": {"sha": "base"}},
                [],
                {"number": 1, "state": "open", "base": {"ref": "main"}, "head": {"sha": "head"}},
                {},
                {},
                {"state": "closed"},
            ]
            dest = private.Destination(self.root)
            git.side_effect = [dest.url, "main", "", "tree", "old", "base", "", "", "head", ""]
            dest.publish()
            branch = private.branch_for(info)
            self.assertEqual(git.call_args.args[-1], "HEAD:refs/heads/" + branch)
            self.assertEqual(api.call_args_list[-4].args, ("/pulls", "POST"))
            self.assertEqual(api.call_args_list[-4].kwargs["head"], branch)
            self.assertEqual(api.call_args_list[-3].kwargs["body"], "page")
            self.assertEqual(api.call_args_list[-2].kwargs["body"], "summary")
        api.assert_called_with("/pulls/1", "PATCH", state="closed")
