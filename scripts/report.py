"""Render a private PR summary and self-contained, escaped HTML pages."""

import json
import re
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from html import escape
from itertools import zip_longest

HEADER = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>iOS SDK changes</title>
<style>
:root{color-scheme:light dark}body{font:15px/1.5 system-ui;margin:2rem auto;max-width:68rem;padding:0 1rem}
h1,h2,h3{letter-spacing:-.025em}small{opacity:.75}pre{white-space:pre-wrap;overflow-wrap:anywhere;
padding:1em;background:#8881;border-left:4px solid #888} .old{border-color:#ea6657}
.new{border-color:#23ad78}table{border-collapse:collapse;width:100%}td,th{padding:.45em;
text-align:right;border-bottom:1px solid #8885}td:first-child,th:first-child{text-align:left}
ins,del{text-decoration:none;border-radius:2px;box-decoration-break:clone}
del{background:#ff53455c}ins{background:#25c87863}
summary{cursor:pointer;padding:.5rem 0}details{overflow-wrap:anywhere}
.picker{display:none;align-items:center;gap:.75rem;margin:1.25rem 0;font-weight:600}
.picker select{font:inherit;font-weight:400;max-width:100%;min-width:0;padding:.4rem .7rem;
background:Canvas;color:CanvasText;border:1px solid #8888;border-radius:.55rem}
select:focus-visible,summary:focus-visible{outline:2px solid #438af3;outline-offset:3px}
.filtered{display:none}
@supports selector(select:has(option:checked)){.picker{display:flex}}
"""
PAGE_START = "</style><body>"
PAGE_SIZE = 1_000_000
PAGE_END = "</main></body></html>"


def page_header(heading, modules):
    # Native controls and CSS keep standalone reports usable without JavaScript.
    # Only generated IDs enter selectors. Module names are escaped display text.
    rules, options = [], []
    for module in sorted(modules, key=str.casefold):
        token = modules[module]
        options.append(
            f'<option class="{token}" value="{escape(module)}">{escape(module)}</option>'
        )
        selected = f".picker:has(option.{token}:checked)"
        rules.append(f"{selected} ~ main [data-module]:not([data-module={token}]){{display:none}}")
        rules.append(f"{selected} ~ main .filtered.{token}{{display:block}}")
    picker = ""
    if options:
        picker = (
            '<div class="picker"><label for="module">Module</label><select id="module">'
            '<option value="">All modules</option>' + "".join(options) + "</select></div>"
        )
    return HEADER + "\n".join(rules) + PAGE_START + heading + picker + "<main>"


def count_summary(counts):
    return (
        f"{counts['total']:,} USRs scanned · {counts['added']:,} added · "
        f"{counts['removed']:,} removed · {counts['changed']:,} changed"
    )


def declaration(symbol):
    text = "".join(f["spelling"] for f in symbol.get("declarationFragments", []))
    return text or symbol.get("names", {}).get("title", "")


def availability_line(symbol, item):
    domain = item.get("domain") or "*"
    values = []
    for key in ("introduced", "deprecated", "obsoleted"):
        if key in item:
            v = item[key]
            number = f"{v['major']}.{v.get('minor', 0)}"
            if v.get("patch"):
                number += "." + str(v["patch"])
            values.append(f"{key}: {number}")
    for flag in ("Deprecated", "Unavailable"):
        if item.get("isUnconditionally" + flag):
            values.append(flag.lower())
    for key in ("renamed", "message"):
        if key in item:
            values.append(f"{key}: " + json.dumps(item[key], ensure_ascii=False))
    if not values:
        return ""
    if symbol["identifier"]["interfaceLanguage"] != "swift":
        return "// " + domain + " " + ", ".join(values)
    if len(values) == 1 and values[0].startswith("introduced: ") and domain != "*":
        return f"@available({domain} {values[0].split()[-1]}, *)"
    return f"@available({domain}, " + ", ".join(values) + ")"


def highlight(old, new):
    """Compare raw text, escaping each fragment before adding HTML markup."""
    left, right = [], []

    def append(a, b, equal):
        if a:
            left.append(escape(a) if equal else f"<del>{escape(a)}</del>")
        if b:
            right.append(escape(b) if equal else f"<ins>{escape(b)}</ins>")

    before, after = old.splitlines(True), new.splitlines(True)
    for kind, i, j, k, end in SequenceMatcher(None, before, after).get_opcodes():
        a, b = "".join(before[i:j]), "".join(after[k:end])
        if kind != "replace":
            append(a, b, kind == "equal")
            continue
        # Bound the cost of comparing large, repetitive JSON blocks.
        matcher = SequenceMatcher(None, a, b, autojunk=max(len(a), len(b)) > 4096)
        for op, x, y, u, v in matcher.get_opcodes():
            append(a[x:y], b[u:v], op == "equal")
    return "".join(left), "".join(right)


def availability_diff(old, new):
    # Keep annotations attached to their declarations for overloaded variants.
    if not all(row and len(row["symbols"]) == 1 for row in (old, new)):
        return ""

    def annotations(row):
        symbol = row["symbols"][0]
        groups = defaultdict(Counter)
        for entry in symbol.get("availability", []):
            line = availability_line(symbol, entry)
            if line:
                groups[entry.get("domain") or "*"][line] += 1
        return groups

    before, after = annotations(old), annotations(new)
    removed, added = [], []
    for domain in sorted(before.keys() | after.keys()):
        a, b = before[domain], after[domain]
        for old_line, new_line in zip_longest(
            sorted((a - b).elements()), sorted((b - a).elements()), fillvalue=""
        ):
            left, right = highlight(old_line, new_line)
            if left:
                removed.append(f'<span class="old">- {left}</span>')
            if right:
                added.append(f'<span class="new">+ {right}</span>')
    lines = removed + added
    if not lines:
        return ""
    return '<small>Availability</small><pre class="availability">' + "\n".join(lines) + "</pre>"


def render(row, index, *, domains="ios"):
    lines = []
    for symbol in row["symbols"]:
        annotations = [
            availability_line(symbol, entry)
            for entry in symbol.get("availability", [])
            if domains == "all" or (domains == "ios" and entry.get("domain", "").lower() == "ios")
        ]
        code = "\n".join([*filter(None, annotations), declaration(symbol)])
        for edge in row["relationships"]:
            parent = index.get(edge["target"])
            if edge["kind"] == "memberOf" and parent and parent["symbols"]:
                ext = parent["symbols"][0]
                if ext["kind"]["identifier"] == "swift.extension":
                    code = declaration(ext) + " {\n    " + code.replace("\n", "\n    ") + "\n}"
                    break
        lines.extend(
            "/// " + line["text"] for line in symbol.get("docComment", {}).get("lines", [])
        )
        lines.append(code)
    for edge in row["relationships"]:
        if edge["kind"] not in ("memberOf", "extensionTo"):
            lines.append("// " + edge["kind"] + " " + edge.get("targetFallback", edge["target"]))
    return "\n".join(lines)


def clang_fragments(value):
    # Keep token boundaries, identifiers and pointer depth intact. Only Clang's
    # text fragments can contribute a separator or padding around a pointer.
    if isinstance(value, list):
        return [clang_fragments(v) for v in value if v != {"kind": "text", "spelling": " "}]
    if isinstance(value, dict):
        if value.get("kind") == "text" and re.fullmatch(
            r" *\*(?: *\*)*\)? *", value.get("spelling", "")
        ):
            return {**value, "spelling": re.sub(r" *\* *", "*", value["spelling"])}
        return {k: clang_fragments(v) for k, v in value.items()}
    return value


def clang_symbol(symbol):
    result = symbol.copy()
    prefix = {"objective-c.method": "- ", "objective-c.type.method": "+ "}.get(
        symbol["kind"]["identifier"]
    )
    names = symbol.get("names", {})
    navigator = names.get("navigator")
    if prefix and navigator and navigator[0] == {"kind": "text", "spelling": prefix}:
        result["names"] = {**names, "navigator": navigator[1:]}
    for field in ("declarationFragments", "functionSignature"):
        if field in symbol:
            result[field] = clang_fragments(symbol[field])
    return result


def same_record(language, old, new):
    if old == new:
        return True
    if language not in ("c", "objective-c") or not old or not new:
        return False

    # Normalize only for equality. Render and persist the original records.
    def comparable(row):
        return {**row, "symbols": [clang_symbol(s) for s in row["symbols"]]}

    return comparable(old) == comparable(new)


class Report:
    def __init__(self, folder, previous, info):
        self.folder = folder
        folder.mkdir(parents=True)
        self.initial = not previous
        self.title = f"iOS {info['version']} ({info['build']})"
        self.subtitle = (
            "Initial snapshot"
            if self.initial
            else f"Compared with iOS {previous['version']} ({previous['build']})"
        )
        if info["exclude_objc_sendable"]:
            self.subtitle += (
                " · Imported Objective-C classes omit Sendable and SendableMetatype conformances."
            )
        elif previous.get("exclude_objc_sendable"):
            self.subtitle += " · Restored Sendable and SendableMetatype conformances on imported Objective-C classes are excluded from this comparison."
        self.heading = f"<h1>{escape(self.title)}</h1><p>{escape(self.subtitle)}</p>"
        self.rows = []
        self.modules = {}
        self.page_modules = {}
        self.module_totals = defaultdict(Counter)
        self.totals = Counter()
        self.errors = []
        self.page = 0
        self.buffer = []
        self.size = 0

    def failure(self, key, reason, retained):
        self.errors.append(
            f"{key} · {reason} · {'previous data retained' if retained else 'no data'}"
        )

    def flush(self):
        if self.buffer:
            self.page += 1
            path = self.folder / f"ios-changes-{self.page:03d}.html"
            header = page_header(self.heading, self.page_modules)
            path.write_text(header + "".join(self.buffer) + PAGE_END, encoding="utf-8")
            self.page_modules.clear()
            self.buffer.clear()
            self.size = 0

    def append_detail(self, module, token, item):
        size = len(item.encode("utf-8"))
        if self.size + size > PAGE_SIZE:
            self.flush()
        self.page_modules[module] = token
        self.buffer.append(item)
        self.size += size
        return self.page + 1

    def compare(self, module, language, before, after):
        label = escape(module + " / " + language)
        token = self.modules.get(module, f"m{len(self.modules)}")
        counts = Counter(total=len(after))
        first_page = None
        if not self.initial:
            for usr in sorted(before.keys() | after.keys()):
                old, new = before.get(usr), after.get(usr)
                if same_record(language, old, new):
                    continue
                kind = "added" if not old else "removed" if not new else "changed"
                counts[kind] += 1
                delta = availability_diff(old, new)
                domains = "none" if delta else "ios"
                if old and new and not delta:
                    previous = [s.get("availability", []) for s in old["symbols"]]
                    current = [s.get("availability", []) for s in new["symbols"]]
                    if previous != current:
                        domains = "all"
                a = render(old, before, domains=domains) if old else ""
                b = render(new, after, domains=domains) if new else ""
                if delta and a == b:
                    a = b = ""
                elif a == b:
                    a, b = (
                        json.dumps(r, ensure_ascii=False, indent=2, sort_keys=True)
                        for r in (old, new)
                    )
                symbols = (new or old)["symbols"]
                name = ".".join(symbols[0].get("pathComponents", [])) if symbols else usr
                item = f'<details data-module="{token}"><summary>{label} · <b>{kind}</b> · {escape(name)}</summary>'
                item += delta
                a, b = highlight(a, b)
                for side, text in (("old", a), ("new", b)):
                    if text:
                        item += f'<small>{side}</small><pre class="{side}">{text}</pre>'
                item += f"<small>{escape(usr)}</small></details>"
                last_page = self.append_detail(module, token, item)
                if first_page is None:
                    first_page = last_page
        self.totals.update(counts)
        self.module_totals[module].update(counts)
        if self.initial or len(counts) > 1:
            self.modules[module] = token
            pages = "—"
            if first_page is not None:
                pages = f"{first_page:03d}"
                if last_page != first_page:
                    pages += f"–{last_page:03d}"
            self.rows.append(
                f'<tr data-module="{token}"><td>{label}</td>'
                + "".join(
                    f"<td>{counts[k]:,}</td>" for k in ("total", "added", "removed", "changed")
                )
                + f"<td>{pages}</td></tr>"
            )

    def finish(self):
        self.flush()
        summary = count_summary(self.totals)
        notes = "\n".join("- " + item for item in self.errors)
        body = f"{self.subtitle}\n\n{summary}\n\nSee ios-summary and {self.page} detail page(s) in PR artifacts."
        if notes:
            body += "\n\n### Incomplete extraction\n" + notes
        (self.folder / "body.md").write_text(body)
        table = "<table><tr><th>Module / language</th><th>USRs</th><th>+</th><th>−</th><th>Δ</th><th>ios-changes-###</th></tr>"
        html = page_header(self.heading, self.modules)
        html += f'<p data-module="all">{summary}</p>'
        for module, token in self.modules.items():
            html += f'<p class="filtered {token}">{count_summary(self.module_totals[module])}</p>'
        if notes:
            html += "<h2>Incomplete extraction</h2><pre>" + escape(notes) + "</pre>"
        html += table + "".join(self.rows) + "</table></main></body></html>"
        (self.folder / "ios-summary.html").write_text(html)
