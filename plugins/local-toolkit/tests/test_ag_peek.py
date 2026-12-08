import base64
import csv
import errno
import io
import json
import os
import runpy
import subprocess
import tempfile
import time
import unittest
import zipfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


PYTHON = "/usr/bin/python3"
PLUGIN = Path(__file__).resolve().parents[1]
CLI = PLUGIN / "bin" / "ag-peek"
DUPLICATE_METHODS = '''class First:
    def identify(self):
        return "first"

class Second:
    def identify(self):
        return "second"

def unrelated():
    return "outside"
'''


def write_pdf(path, page_texts):
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Title (Preview fixture) >>",
    ]
    children = []
    for text in page_texts:
        page = len(objects) + 1
        children.append(f"{page} 0 R")
        objects.append(
            (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
             f"/Resources << /Font << /F1 3 0 R >> >> /Contents {page + 1} 0 R >>").encode()
        )
        stream = f"BT /F1 12 Tf 25 150 Td ({text}) Tj ET".encode() if text else b""
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(children)}] /Count {len(children)} >>".encode()
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R /Info 4 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    path.write_bytes(pdf)


class PeekTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, HOME=home.name)
        environment.start()
        self.addCleanup(environment.stop)

    def check_output(self, code, stdout, expected, *, max_lines=160):
        self.assertLessEqual(len(stdout), 9_000)
        output = stdout.decode("utf-8", errors="strict")
        self.assertEqual(code, expected, output)
        lines = output.splitlines()
        self.assertLessEqual(len(lines), max_lines, output)
        self.assertTrue(all(len(line) <= 240 for line in lines), output)
        statuses = {0: r"(ok|truncated)", 1: "error", 2: "error", 124: "timeout"}
        self.assertRegex(lines[-1], rf"^\[ag-peek status={statuses[expected]}(?: |\])")
        return output

    def invoke(self, *args, code=0, wall_timeout=5, max_lines=160, env=None):
        result = subprocess.run(
            [PYTHON, str(CLI), *map(str, args)], cwd=self.directory, env=env,
            capture_output=True, timeout=wall_timeout, check=False,
        )
        self.assertEqual(result.stderr, b"")
        return self.check_output(result.returncode, result.stdout, code, max_lines=max_lines)

    def load_cli(self):
        return runpy.run_path(str(CLI), run_name="ag_peek_test")["main"].__globals__

    def invoke_main(self, namespace, *args, code=0, max_lines=160):
        stdout = Mock(buffer=io.BytesIO())
        with patch("sys.stdout", stdout), patch("sys.argv", [str(CLI), *map(str, args)]):
            result = namespace["main"]()
        return self.check_output(result, stdout.buffer.getvalue(), code, max_lines=max_lines)

    def invoke_with_tools(self, names, *args, code=0, max_lines=160):
        namespace = self.load_cli()
        resolver = Mock(side_effect=names.get)
        with patch.dict(namespace, resolve_tool=resolver):
            output = self.invoke_main(namespace, *args, code=code, max_lines=max_lines)
        return output, resolver

    def write(self, name, content):
        path = self.directory / name
        path.write_text(content, encoding="utf-8")
        return path

    def fake_tool(self, name, script):
        path = self.write(name, "#!/usr/bin/python3\n" + script)
        path.chmod(0o755)
        return str(path.resolve())

    def csv_fixture(self, name="data.csv"):
        path = self.directory / name
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("col1", "col2", 'col"name'))
            writer.writerow(("line one\nline two", "A" * 2000, "quoted identifier"))
            writer.writerow(("second record", "short", "another value"))
        return path

    def snapshot(self):
        return {
            path.name: (path.stat().st_mtime_ns, path.read_bytes())
            for path in self.directory.iterdir()
        }

    def test_plugin_metadata_and_file_layout(self):
        manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual((manifest["name"], manifest["displayName"], manifest["version"]),
                         ("local-toolkit", "Local Toolkit", "0.2.0"))
        self.assertTrue(os.access(CLI, os.X_OK))
        self.assertTrue(CLI.read_bytes().startswith(b"#!/usr/bin/env python3\n"))
        rules = (PLUGIN / "rules" / "AGENTS.md").read_bytes()
        self.assertLessEqual(len(rules.splitlines()), 18)
        self.assertLessEqual(len(rules), 1_350)
        skill = (PLUGIN / "skills" / "local-reader" / "SKILL.md").read_bytes()
        self.assertLessEqual(len(skill), 2_800)
        self.assertRegex(skill, rb"\A---\nname: local-reader\ndescription: [^\n]+\n---\n")
        for document in (rules, skill):
            self.assertNotRegex(document, rb"\bs[g]\b")
        self.assertFalse(os.path.lexists(PLUGIN / "hooks.json"))

    def test_search_exact_rows_and_no_matches(self):
        path = self.write("a.txt", "needle needle\nno\nneedle\n")
        second = self.write("b.txt", "needle\n")
        exact = self.invoke("search", "needle", path.name, second.name).splitlines()
        self.assertEqual(exact[0], "mode=search backend=rg")
        self.assertCountEqual(exact[1:-1], ["a.txt | 1 | needle needle", "a.txt | 3 | needle", "b.txt | 1 | needle"])
        self.assertEqual(exact[-1], "[ag-peek status=ok matches=3 files=2]")
        self.assertEqual(self.invoke("search", "absent").splitlines(), [
            "mode=search backend=rg", "(no matches)", "[ag-peek status=ok matches=0 files=0]",
        ])

    def test_search_line_overflow_uses_sorted_counts_and_bounded_sample(self):
        first = self.write("z.txt", "hit\n" * 80)
        second = self.write("a.txt", "hit\n" * 81)
        for match_count in (158, 161):
            with self.subTest(match_count=match_count):
                second.write_text("hit\n" * (match_count - 80), encoding="utf-8")
                rows = self.invoke("search", "hit", first.name, second.name).splitlines()
                if match_count == 158:
                    self.assertEqual(len(rows), 160)
                    self.assertEqual(rows[-1], "[ag-peek status=ok matches=158 files=2]")
                else:
                    self.assertEqual(rows[0], "mode=search backend=rg view=summary")
                    divider = rows.index("--- per-file match counts ---")
                    self.assertEqual(divider, 11)
                    self.assertTrue(all(row.endswith(" | hit") for row in rows[1:divider]))
                    self.assertEqual(rows[divider + 1:-1], ["81 | a.txt", "80 | z.txt"])
                    self.assertEqual(rows[-1], "[ag-peek status=truncated reason=display_limit matches=161 files=2 "
                                               "shown_files=2 omitted_files=0 counts=complete]")

    def test_search_byte_overflow_limits_unicode_sample(self):
        path = self.write("wide.txt", ("界" * 300 + "needle" + "字" * 300 + "\n") * 20)
        rows = self.invoke("search", "needle", path.name).splitlines()
        divider = rows.index("--- per-file match counts ---")
        sample = rows[1:divider]
        self.assertGreater(len(sample), 0)
        self.assertLess(len(sample), 10)
        self.assertLessEqual(sum(len(row.encode("utf-8")) + 1 for row in sample), 2_400)
        self.assertTrue(all("needle" in row for row in sample))
        self.assertEqual(rows[divider + 1:-1], ["20 | wide.txt"])
        self.assertIn("reason=display_limit matches=20 files=1", rows[-1])

    def test_search_late_matches_window_using_original_byte_offsets(self):
        path = self.write("long.txt", "x" * 300 + "LATE_TOKEN\n"
                         + "界" * 260 + "\x01" * 10 + "LATE_TOKEN" + "字" * 250 + "\r\n")
        header, tail, center, footer = self.invoke("search", "LATE_TOKEN", path.name).splitlines()
        self.assertEqual(header, "mode=search backend=rg")
        self.assertTrue(tail.startswith("long.txt | 1 | ... "))
        self.assertTrue(tail.endswith("LATE_TOKEN"))
        self.assertTrue(center.startswith("long.txt | 2 | ... "))
        self.assertIn("LATE_TOKEN", center)
        self.assertTrue(center.endswith(" ... [truncated]"))
        self.assertEqual(footer, "[ag-peek status=truncated reason=line_limit matches=2 files=1]")
        long_path = self.write("x" * 235, "LATE_TOKEN\n")
        fallback = self.invoke("search", "LATE_TOKEN", long_path.name).splitlines()
        self.assertTrue(fallback[1].endswith(" ... [truncated] | 1 | LATE_TOKEN"))
        self.assertIn("reason=line_limit matches=1 files=1", fallback[-1])

    def test_search_reserves_excerpt_space_for_long_paths(self):
        path = self.write("p" * 225, "x" * 310 + "NEEDLE\n" + "界" * 310 + "NEEDLE雪" + "字" * 200 + "\n")
        header, ascii_row, unicode_row, footer = self.invoke("search", "NEEDLE雪?", path.name).splitlines()
        self.assertEqual(header, "mode=search backend=rg")
        self.assertIn(" ... [truncated] | 1 | ... ", ascii_row)
        self.assertTrue(ascii_row.endswith("NEEDLE"))
        self.assertIn(" ... [truncated] | 2 | ... ", unicode_row)
        self.assertIn("NEEDLE雪", unicode_row)
        self.assertIn("reason=line_limit matches=2 files=1", footer)

    def test_search_delimiter_and_leading_dash_inputs(self):
        path = self.write("-colon:\n雪.txt", "-needle: alpha\n")
        single_dash = self.write("-", "-needle: beta\n")
        rows = self.invoke("search", "--fixed", "--", "-needle", path.name, single_dash.name).splitlines()
        self.assertCountEqual(rows[1:-1], [r"-colon:\x0a雪.txt | 1 | -needle: alpha", "./- | 1 | -needle: beta"])
        self.assertIn("matches=2 files=2", rows[-1])
        self.assertIn(path.name.replace("\n", r"\x0a"), self.invoke("search", "alpha", "--", path.name))

    def test_search_native_ignores_and_filtered_non_utf8_matches(self):
        (self.directory / ".git").mkdir()
        self.write(".gitignore", "ignored.py\n")
        self.write("ignored.py", "NEEDLE\n")
        self.write(".hidden.py", "NEEDLE\n")
        self.write("other.js", "NEEDLE\n")
        (self.directory / "pkg" / "tests").mkdir(parents=True)
        self.write("pkg/tests/excluded.py", "NEEDLE\n")
        (self.directory / "binary.py").write_bytes(b"NEEDLE\n\0\n")
        (self.directory / "plain.py").write_bytes(b"\xff" * 260 + b"NEEDLE\r\n")
        filtered = self.invoke("search", "needle", ".", "-i", "-t", "py", "-g", "*.py", "-g", "!**/tests/**")
        self.assertIn("./plain.py | 1 | ... ", filtered)
        self.assertIn("\ufffdNEEDLE", filtered)
        for excluded in ("pkg/tests", "binary.py", "other.js"):
            self.assertNotIn(excluded, filtered)
        native = self.invoke("search", "needle", "-i")
        self.assertNotIn("ignored.py", native)
        self.assertNotIn(".hidden.py", native)
        self.assertIn("./.hidden.py | 1 | NEEDLE", self.invoke("search", "needle", "-i", "--hidden"))

    def test_search_byte_encoded_paths_remain_distinct(self):
        records = [
            {
                "type": "match",
                "data": {"path": {"bytes": path}, "lines": {"bytes": "/25lZWRsZQo="},
                         "line_number": 1, "submatches": [{"start": 1, "end": 7}]},
            }
            for path in ("Yf8=", "Yf4=")
        ]
        backend = self.fake_tool("fake-rg", "".join(f"print({json.dumps(record)!r})\n" for record in records))
        output, _ = self.invoke_with_tools({"rg": backend}, "search", "needle")
        self.assertCountEqual(output.splitlines()[1:-1], [r"a\xff | 1 | " + "\ufffdneedle",
                                                         r"a\xfe | 1 | " + "\ufffdneedle"])
        self.assertIn("status=ok matches=2 files=2", output)

    def test_search_escapes_paths_in_matches_and_summary(self):
        paths = (b"dir/\xff", b"dir/\xfe", b"dir/\\xff", "dir/雪\t\n\r\x7f".encode("utf-8"))
        rendered = (r"dir/\xff", r"dir/\xfe", r"dir/\\xff", r"dir/雪\x09\x0a\x0d\x7f")
        records = [
            {"type": "match", "data": {"path": {"bytes": base64.b64encode(path).decode("ascii")},
                                      "lines": {"text": "needle\n"}, "line_number": 1,
                                      "submatches": [{"start": 0, "end": 6}]}}
            for path in paths
        ]
        backend = self.fake_tool("fake-rg", f"""
import sys
records = {[json.dumps(record) for record in records]!r}
for _ in range(41 if sys.argv[-2] == 'needle.*' else 1):
    for record in records:
        print(record)
""")
        tools = {"rg": backend}
        exact, _ = self.invoke_with_tools(tools, "search", "needle")
        self.assertCountEqual(exact.splitlines()[1:-1], [f"{path} | 1 | needle" for path in rendered])
        summary, _ = self.invoke_with_tools(tools, "search", "needle.*")
        rows = summary.splitlines()
        self.assertEqual(rows[0], "mode=search backend=rg view=summary")
        divider = rows.index("--- per-file match counts ---")
        self.assertCountEqual(rows[divider + 1:-1], [f"41 | {path}" for path in rendered])
        self.assertIn("matches=164 files=4", rows[-1])

    def test_search_summary_reports_every_omitted_file(self):
        for index in reversed(range(180)):
            self.write(f"{index:03}.txt", "hit\n")
        rows = self.invoke("search", "hit").splitlines()
        divider = rows.index("--- per-file match counts ---")
        shown = rows[divider + 1:-1]
        self.assertEqual(len(rows), 160)
        self.assertEqual(shown, [f"1 | ./{index:03}.txt" for index in range(len(shown))])
        self.assertIn(f"matches=180 files=180 shown_files={len(shown)} omitted_files={180 - len(shown)} counts=complete",
                      rows[-1])

    def test_search_reports_unknown_totals_at_each_streaming_limit(self):
        namespace = self.load_cli()
        path = self.write("large.txt", "needle\n" * 200)
        limited_cases = (
            ("total stdout", {"BACKEND_STDOUT_BYTES": 1_500}),
            ("distinct paths", {"MAX_SEARCH_FILES": 1}),
            ("single JSON record", {}),
        )
        for label, limits in limited_cases:
            with self.subTest(label=label), patch.dict(namespace, limits):
                roots = [path]
                if label == "distinct paths":
                    roots.append(self.write("other.txt", "needle\n"))
                if label == "single JSON record":
                    path.write_text("needle\n" + "x" * (64 * 1024) + "needle\n", encoding="utf-8")
                rows = self.invoke_main(namespace, "search", "needle", *roots).splitlines()
                self.assertIn("mode=search backend=rg view=summary", rows[0])
                self.assertIn(f"{path} | 1 | needle", rows[1:-1])
                self.assertIn("reason=backend_output_limit matches=unknown files=unknown", rows[-1])
                self.assertIn("shown_files=1 counts=partial", rows[-1])
                self.assertNotIn("omitted_files=", rows[-1])

    def test_search_mixed_permission_errors_in_exact_and_summary_views(self):
        readable = self.write("readable.txt", "needle\n")
        unreadable = self.write("unreadable.txt", "needle\n")
        mode = unreadable.stat().st_mode
        unreadable.chmod(0)
        try:
            self.assertIn("Permission denied", self.invoke("search", "needle", unreadable.name, code=1))
            for count in (1, 161):
                with self.subTest(count=count):
                    readable.write_text("needle\n" * count, encoding="utf-8")
                    rows = self.invoke("search", "needle", readable.name, unreadable.name, code=1).splitlines()
                    self.assertIn("readable.txt | 1 | needle", rows)
                    self.assertTrue(any(row.startswith("warning: ") and "Permission denied" in row for row in rows))
                    self.assertIn("partial_errors=true", rows[-1])
                    self.assertNotIn("counts=complete", rows[-1])
                    if count == 161:
                        self.assertIn("161 | readable.txt", rows)
                        self.assertIn("matches=unknown files=unknown shown_files=1 counts=partial", rows[-1])
                    else:
                        self.assertIn("matches=1 files=1", rows[-1])
        finally:
            unreadable.chmod(mode)

    def test_search_invalid_input_and_backend_errors(self):
        self.assertIn("regex parse error", self.invoke("search", "[", code=1))
        self.assertIn("unrecognized file type", self.invoke("search", "needle", "-t", "not-a-real-type", code=1))
        self.assertIn("error parsing glob", self.invoke("search", "needle", "-g", "[", code=1))
        self.assertIn("must not be empty", self.invoke("search", "", code=2))
        self.assertIn("missing: No such file", self.invoke("search", "needle", "missing", code=2))
        self.assertIn("unrecognized arguments", self.invoke("search", "needle", "--files", code=2))
        backend = self.fake_tool("fake-rg", "import sys\nprint('unexpected status', file=sys.stderr)\nsys.exit(3)\n")
        output, _ = self.invoke_with_tools({"rg": backend}, "search", "needle", code=1)
        self.assertIn("error: unexpected status", output)

    def test_search_preserves_matches_when_an_explicit_root_cannot_be_statted(self):
        namespace = self.load_cli()
        readable = self.write("readable.txt", "needle\n")
        blocked = self.directory / "blocked" / "root"
        backend = self.fake_tool("fake-rg", f"""
import json
import sys

blocked, readable = sys.argv[-2:]
assert blocked == {str(blocked)!r} and readable == {str(readable)!r}
with open(readable) as source:
    for number, line in enumerate(source, 1):
        print(json.dumps({{"type": "match", "data": {{"path": {{"text": readable}},
                         "lines": {{"text": line}}, "line_number": number,
                         "submatches": [{{"start": 0, "end": 6}}]}}}}))
print(f"rg: {{blocked}}: Permission denied", file=sys.stderr)
sys.exit(2)
""")
        real_lstat = os.lstat

        def lstat(path, *args, **kwargs):
            if os.fspath(path) == str(blocked):
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
            return real_lstat(path, *args, **kwargs)

        with patch.dict(namespace, require_tool=Mock(return_value=backend)), patch("os.lstat", side_effect=lstat):
            for count in (1, 161):
                with self.subTest(count=count):
                    readable.write_text("needle\n" * count, encoding="utf-8")
                    rows = self.invoke_main(namespace, "search", "needle", blocked, readable, code=1).splitlines()
                    self.assertIn(f"{readable} | 1 | needle", rows)
                    self.assertIn(f"warning: rg: {blocked}: Permission denied", rows)
                    self.assertIn("partial_errors=true", rows[-1])
                    if count == 161:
                        self.assertIn(f"161 | {readable}", rows)
                        self.assertIn("counts=partial", rows[-1])

    def test_search_rejects_invalid_backend_line_numbers(self):
        for line_number in (None, 1.5, True, False, 0, -1, "1\r\ninjected row"):
            with self.subTest(line_number=line_number):
                record = {"type": "match", "data": {"path": {"text": "a.txt"}, "lines": {"text": "needle\n"},
                          "line_number": line_number, "submatches": [{"start": 0, "end": 6}]}}
                backend = self.fake_tool("fake-rg", f"print({json.dumps(record)!r})\n")
                output, _ = self.invoke_with_tools({"rg": backend}, "search", "needle", code=1)
                self.assertEqual(output, "error: rg returned an invalid JSON record\n[ag-peek status=error]\n")

    def test_search_drains_stderr_and_spawns_once_with_narrow_argv(self):
        namespace = self.load_cli()
        path = self.write("literal path.txt", "needle\n")
        backend = self.fake_tool("fake-rg", '''
import os, sys
assert "RIPGREP_CONFIG_PATH" not in os.environ
sys.stderr.write("rg: first diagnostic\\n" + "x" * (256 * 1024))
print('{"type":"match","data":{"path":{"text":"literal path.txt"},"lines":{"text":"needle"},'
      '"line_number":1,"submatches":[{"start":0,"end":6}]}}')
sys.exit(2)
''')
        stream_search = namespace["stream_search"]

        def check_capture(*args):
            result = stream_search(*args)
            self.assertEqual(len(result[1]), 16 * 1024)
            return result

        with patch.dict(namespace, require_tool=Mock(return_value=backend), stream_search=check_capture), \
                patch.dict(os.environ, RIPGREP_CONFIG_PATH="ignored-config"), \
                patch("subprocess.Popen", wraps=subprocess.Popen) as spawn:
            output = self.invoke_main(namespace, "search", "needle", path, "-t", "py", "-g", "*.txt",
                                      "--type", "js", "--glob", "!tests/**", "-i", "-F", "--hidden", code=1)
        spawn.assert_called_once()
        argv = spawn.call_args.args[0]
        self.assertEqual(argv[:6], [backend, "--json", "--color", "never", "--with-filename", "--line-number"])
        self.assertEqual(argv[6:14], ["-t", "py", "-g", "*.txt", "-t", "js", "-g", "!tests/**"])
        self.assertEqual(argv[-3:], ["--", "needle", str(path)])
        self.assertTrue({"-i", "-F", "--hidden"}.issubset(argv))
        self.assertIs(spawn.call_args.kwargs["shell"], False)
        self.assertIs(spawn.call_args.kwargs["start_new_session"], True)
        self.assertIn("literal path.txt | 1 | needle", output)
        self.assertIn("warning: rg: first diagnostic", output)
        self.assertLessEqual(len(output.splitlines()[-1].encode("utf-8")) + 1, 241)

    def test_search_timeout_stops_and_reaps_backend(self):
        namespace = self.load_cli()
        backend = self.fake_tool("fake-rg", "import time\ntime.sleep(10)\n")
        with patch.dict(namespace, require_tool=Mock(return_value=backend),
                        stop_child=Mock(wraps=namespace["stop_child"])):
            output = self.invoke_main(namespace, "--timeout", "0.2", "search", "needle", code=124)
            stop = namespace["stop_child"]
            stop.assert_called_once()
            process = stop.call_args.args[0]
            self.assertIsNotNone(process.returncode)
            with self.assertRaises(ProcessLookupError):
                os.kill(process.pid, 0)
        self.assertIn("command timed out: rg", output)

    def test_tricky_filenames_and_duplicate_method_spans(self):
        path = self.write("-weird 'file' name.py", DUPLICATE_METHODS)
        sliced = self.invoke("slice", "--", path.name, "2:3")
        self.assertIn('3:         return "first"', sliced)
        outline = self.invoke("outline", "--", path.name)
        self.assertIn("mode=universal-ctags", outline)
        self.assertRegex(outline, r"2-3 \| \w+ \| First\.identify")
        self.assertRegex(outline, r"6-7 \| \w+ \| Second\.identify")

        symbol = self.invoke("symbol", "--", path.name, "identify")
        self.assertIn("matches=2", symbol)
        self.assertRegex(symbol, r"2-3 \| \w+ \| First \| identify")
        self.assertRegex(symbol, r"6-7 \| \w+ \| Second \| identify")
        self.assertIn('3:         return "first"', symbol)
        self.assertIn('7:         return "second"', symbol)
        self.assertNotIn("unrelated", symbol)

        qualified = self.invoke("symbol", path, "SECOND.IDENTIFY")
        self.assertIn("matches=1", qualified)
        self.assertNotIn('return "first"', qualified)
        self.assertIn('7:         return "second"', qualified)
        quoted = self.write('both "double" and \'single\'.py', "def example():\n    pass\n")
        self.assertIn("example", self.invoke("outline", quoted))
        data = self.csv_fixture("-quoted 'data'.csv")
        self.assertIn("record_count=2", self.invoke("data", "--", data.name, "count"))

    def test_missing_end_gives_labelled_symbol_context(self):
        path = self.write("context.py", "\n".join(f"line {index}" for index in range(1, 41)))
        namespace = self.load_cli()
        tag = namespace["Tag"]("example", 5, None, "function", "", "()")
        display = namespace["Display"]()
        args = namespace["parser"]().parse_args(["symbol", str(path), "example"])
        with patch.dict(namespace, code_tags=Mock(return_value=([tag], False))):
            args.run(args, display)
        output = self.check_output(0, display.finish(0), 0)
        self.assertIn("context_fallback (parser did not supply end line) example lines=3:35", output)
        self.assertIn("35: line 35", output)
        self.assertNotIn("36: line 36", output)

    def test_huge_unterminated_unicode_line(self):
        path = self.write("long.txt", "界" * 450_000)
        output = self.invoke("slice", path, "1:5", wall_timeout=3)
        self.assertEqual(len(output.splitlines()[0]), 240)
        self.assertTrue(output.splitlines()[0].endswith(" ... [truncated]"))
        self.assertIn("status=truncated", output)
        self.assertIn("total_lines=1", output)

    def test_slice_stops_reading_when_final_line_is_known_to_be_clipped(self):
        namespace = self.load_cli()
        raw = b"first\n" + "界".encode() * 2_000_000
        stream = Mock(wraps=io.BytesIO(raw))
        display = namespace["Display"]()
        with patch.dict(namespace, open_regular=Mock(return_value=nullcontext(stream))):
            total = namespace["write_slice"]("unused", 1, 2, display)
        self.assertIsNone(total)
        self.assertLessEqual(sum(call.args[0] for call in stream.read.call_args_list), 8192 + namespace["CHUNK_BYTES"])
        output = self.check_output(0, display.finish(0), 0)
        self.assertIn("1: first\n2: 界", output)
        self.assertIn("reason=line_limit", output)

    def test_slice_ranges_and_physical_line_endings(self):
        path = self.directory / "endings.txt"
        path.write_bytes(b"one\r\ntwo\rthree\nfour")
        self.assertEqual(self.invoke("slice", path, ":2").splitlines()[:-1], ["1: one", "2: two"])
        self.assertEqual(self.invoke("slice", path, "2-3").splitlines()[:-1], ["2: two", "3: three"])
        self.assertEqual(self.invoke("slice", path, "--lines", "1-2").splitlines()[:-1], ["1: one", "2: two"])
        output = self.invoke("slice", path, "--lines", "3:")
        self.assertEqual(output.splitlines()[:-1], ["3: three", "4: four"])
        self.assertIn("total_lines=4", output)
        self.assertIn("total_lines=4", self.invoke("slice", path, "100:101"))

        path.write_bytes(b"X" * (64 * 1024 - 1) + b"\r\nsecond\rthird")
        output = self.invoke("slice", path, "2:3")
        self.assertEqual(output.splitlines()[:-1], ["2: second", "3: third"])
        self.assertIn("total_lines=3", output)

    def test_large_short_slice_does_not_scan_to_eof(self):
        path = self.directory / "sparse.txt"
        with path.open("wb") as stream:
            stream.write(b"first\nsecond\n" + b"x" * 8192)
            stream.truncate(2 * 1024 ** 3)
        output = self.invoke("slice", path, "1:1", wall_timeout=2)
        self.assertEqual(output.splitlines()[0], "1: first")
        self.assertIn("total=unknown size_bytes=2147483648", output)

    def test_rejects_binary_fifo_directories_and_broken_symlinks(self):
        binary = self.directory / "binary.txt"
        binary.write_bytes(b"prefix\0binary")
        self.assertIn("binary file", self.invoke("slice", binary, code=2))
        self.assertIn("binary file", self.invoke("outline", binary, code=2))
        fifo = self.directory / "pipe.py"
        os.mkfifo(fifo)
        for args in (("slice", fifo), ("outline", fifo), ("symbol", fifo, "x"), ("data", fifo)):
            self.assertIn("expected a regular file", self.invoke(*args, code=2, wall_timeout=2))
        self.assertIn("expected a regular file", self.invoke("slice", self.directory, code=2))

        path = self.write("real.txt", "text")
        link = self.directory / "link.txt"
        link.symlink_to(path)
        self.assertIn("1: text", self.invoke("slice", link))
        path.unlink()
        self.assertIn("No such file", self.invoke("slice", link, code=2))
        fifo_link = self.directory / "fifo-link.txt"
        fifo_link.symlink_to(fifo)
        self.assertIn("expected a regular file", self.invoke("slice", fifo_link, code=2))

    def test_outline_and_symbol_leave_code_and_pdf_untouched(self):
        path = self.write("example.py", DUPLICATE_METHODS)
        pdf = self.directory / "-example's report.pdf"
        write_pdf(pdf, ["First page", "Second page", "Third page must stay out"])
        self.write("tags", "existing tags")
        self.write("-example's report.txt", "existing text")
        before = self.snapshot()

        self.assertIn("First.identify", self.invoke("outline", path))
        self.assertIn("definition", self.invoke("symbol", path, "identify"))
        output = self.invoke("outline", "--", pdf.name)
        self.assertIn("Pages: 3", output)
        self.assertIn("Title: Preview fixture", output)
        self.assertIn("page=1\nFirst page", output)
        self.assertIn("page=2\nSecond page", output)
        self.assertNotIn("Third page", output)
        self.assertEqual(self.snapshot(), before)

        (self.directory / "tags").unlink()
        (self.directory / "-example's report.txt").unlink()
        before = self.snapshot()
        self.invoke("outline", path)
        self.invoke("symbol", path, "identify")
        self.invoke("outline", pdf)
        self.assertEqual(self.snapshot(), before)

    def test_empty_pdf_and_office_text_preview(self):
        path = self.directory / "empty.pdf"
        write_pdf(path, [""])
        self.assertIn("warning: empty text extraction (possibly scanned/image PDF)", self.invoke("outline", path))
        rtf = self.write("example.rtf", r"{\rtf1\ansi Extracted preview.}")
        output = self.invoke("outline", rtf)
        self.assertIn("mode=extracted-text", output)
        self.assertIn("Extracted preview.", output)
        self.assertFalse((self.directory / "example.txt").exists())
        docx = self.directory / "sample.docx"
        with zipfile.ZipFile(docx, "w") as archive:
            archive.writestr(
                "[Content_Types].xml",
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Override PartName="/word/document.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                '</Types>',
            )
            archive.writestr(
                "_rels/.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Target="word/document.xml" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>'
                '</Relationships>',
            )
            archive.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body><w:p><w:r><w:t>DOCX preview.</w:t></w:r></w:p></w:body></w:document>',
            )
        before = self.snapshot()
        self.assertIn("DOCX preview.", self.invoke("outline", docx))
        self.assertEqual(self.snapshot(), before)

    def test_markdown_fences_and_plain_preview(self):
        text = "# First\n````python\n# hidden\n```\n## still hidden\n````\n~~~\n# hidden again\n~~~\n## Second"
        markdown = self.write("README.md", text)
        output = self.invoke("outline", markdown)
        self.assertIn("mode=markdown-atx-heuristic", output)
        self.assertIn("1: # First", output)
        self.assertIn("10: ## Second", output)
        self.assertNotIn("hidden", output)
        plain = self.write("plain.txt", "".join(f"plain {index}\n" for index in range(1, 25)))
        output = self.invoke("outline", plain)
        self.assertIn("mode=plain-text size_bytes=", output)
        self.assertIn("20: plain 20", output)
        self.assertNotIn("21: plain 21", output)

    def test_json_schema_first_record_and_parser_limits(self):
        path = self.write("sample.json", '[{"key":[1,2],"enabled":true},{"key":[]}]')
        output = self.invoke("outline", path)
        self.assertIn("type=array len=2", output)
        self.assertIn('first_element type=object len=2\n"key" | type=array len=2', output)
        self.assertIn('"enabled" | type=boolean', output)
        self.assertIn("record_count=2", self.invoke("data", path, "count"))
        self.assertIn("records_shown=1", self.invoke("data", path, "head", "--limit", "0"))
        path.write_text('"a scalar"', encoding="utf-8")
        self.assertEqual(self.invoke("outline", path), "mode=json-schema type=string len=8\n[ag-peek status=ok]\n")
        self.assertIn("record_count=1", self.invoke("data", path, "count"))

        with path.open("wb") as stream:
            stream.truncate(2 * 1024 ** 2 + 1)
        output = self.invoke("outline", path)
        self.assertIn("status=truncated reason=file_size_limit", output)
        self.assertIn("ag-peek data <file> schema", output)
        with path.open("wb") as stream:
            stream.truncate(5 * 1024 ** 2 + 1)
        self.assertIn("jq --stream", self.invoke("data", path, code=1))

    def test_json_rejects_oversized_integers_before_conversion(self):
        digits = "9" * 5_000
        path = self.write("large-integer.json", f'{{"integer":-{digits}}}')
        diagnostic = "error: JSON integer exceeds 4300 digits\n[ag-peek status=error]\n"
        self.assertEqual(self.invoke("outline", path, code=1), diagnostic)
        self.assertEqual(self.invoke("data", path, "schema", code=1), diagnostic)

        namespace = self.load_cli()
        convert = Mock(side_effect=AssertionError("oversized integer reached int()"))
        with patch.dict(namespace, int=convert):
            for token in (digits, "-" + digits):
                with self.assertRaisesRegex(namespace["PeekError"], "JSON integer exceeds 4300 digits"):
                    namespace["parse_bounded_int"](token)
        convert.assert_not_called()

        path.write_text("-" + digits[:4300], encoding="utf-8")
        self.assertEqual(self.invoke("outline", path), "mode=json-schema type=number\n[ag-peek status=ok]\n")

    def test_json_schema_depth_two_lists_properties_and_declarations(self):
        properties = {f"field{number}": {"type": "string"} for number in range(7)}
        properties["record"] = {"$ref": "#/$defs/record"}
        properties["nullable"] = {"type": ["string", "null"]}
        schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
                  "properties": properties, "required": ["field0", "record"]}
        path = self.write("schema.json", json.dumps(schema))
        baseline = ('mode=json-schema type=object len=4\n"$schema" | type=string len=44\n'
                    '"type" | type=string len=6\n"properties" | type=object len=9\n'
                    '"required" | type=array len=2\n[ag-peek status=ok]\n')
        for command in (("outline", path), ("data", path, "schema")):
            with self.subTest(command=command[0]):
                self.assertEqual(self.invoke(*command), baseline)
                self.assertEqual(self.invoke(*command, "--depth", "1"), baseline)
                output = self.invoke(*command, "--depth", "2")
                self.assertIn('required=["field0","record"]', output)
                for number in range(7):
                    self.assertIn(f'"properties"."field{number}" | type=object len=1 declared_type="string"', output)
                self.assertIn('"properties"."record" | type=object len=1 $ref="#/$defs/record"', output)
                self.assertIn('"properties"."nullable" | type=object len=1 declared_type=["string","null"]', output)

    def test_json_nested_paths_are_escaped_and_arrays_sample_first_element(self):
        path = self.write("paths.json", json.dumps({
            "a.b": {'q"\\\n': [{"内": 7}, {"unsampled": False}]},
            "a": {"b": 3}, "array[0]": {"": True},
        }, ensure_ascii=False))
        output = self.invoke("outline", path, "--depth", "4")
        escaped = json.dumps('q"\\\n')
        self.assertIn(f'"a.b".{escaped}[0]."内" | type=number', output)
        self.assertIn('"a"."b" | type=number', output)
        self.assertIn('"array[0]"."" | type=boolean', output)
        self.assertNotIn("unsampled", output)
        shallow = self.invoke("outline", path, "--depth", "3")
        self.assertIn(f'"a.b".{escaped}[0] | type=object', shallow)
        self.assertNotIn("内", shallow)

    def test_json_traversal_and_multibyte_output_budgets(self):
        path = self.write("wide.json", json.dumps({"obj": {f"k{i}": i for i in range(900)}}))
        output = self.invoke("data", path, "schema", "--depth", "2")
        self.assertIn('"obj"."k0" | type=number', output)
        self.assertIn("status=truncated reason=json_node_limit", output)
        path.write_text(json.dumps({"属性": {str(i) + "界" * 170: "字" * 500 for i in range(90)}},
                                   ensure_ascii=False), encoding="utf-8")
        output = self.invoke("outline", path, "--depth", "2")
        self.assertIn("界" * 170, output)
        self.assertIn("type=string len=500", output)
        self.assertIn("reason=display_limit", output)
        self.assertGreater(len(output.encode("utf-8")), 8_000)

    def test_json_outline_values_are_opt_in_bounded_ascii_literals(self):
        visible = {
            "empty": None, "enabled": True, "decimal": 1.25, "text": "short",
            "ascii_limit": "a" * 62, "integer_limit": 10**63, "escaped": '界"\n',
        }
        hidden = {
            "long": "a" * 63, "multibyte": "界" * 11, "quotes": '"' * 32,
            "long_integer": 10**64, "giant_integer": 10**800, "infinity": float("inf"),
            "nan": float("nan"), "array": [False], "object": {},
        }
        fixture = {**visible, **hidden}
        path = self.write("values.json", json.dumps(fixture))
        for depth in (1, 2):
            with self.subTest(depth=depth):
                self.assertNotIn(" value=", self.invoke("outline", path, "--depth", depth))
                output = self.invoke("outline", path, "--depth", depth, "--values")
                rows = dict(line.split(" | ", 1) for line in output.splitlines() if " | " in line)
                for key, item in visible.items():
                    self.assertTrue(rows[json.dumps(key)].endswith(" value=" + json.dumps(item)), rows)
                for key in hidden:
                    self.assertNotIn(" value=", rows[json.dumps(key)])
                self.assertEqual(rows.get('"array"[0]'), "type=boolean value=false" if depth == 2 else None)
        self.assertNotIn(" value=", self.invoke("data", path, "schema", "--depth", 2))
        self.invoke("data", path, "schema", "--values", code=2)

        path.write_text('[{"enabled":true},{"unsampled":false}]', encoding="utf-8")
        output = self.invoke("outline", path, "--values")
        self.assertIn('first_element type=object len=1\n"enabled" | type=boolean value=true\n', output)
        self.assertNotIn("unsampled", output)
        path.write_text('["sample", "unsampled"]', encoding="utf-8")
        self.assertIn('first_element type=string len=6 value="sample"\n',
                      self.invoke("outline", path, "--values"))
        self.assertIn('[0] | type=string len=6 value="sample"\n',
                      self.invoke("outline", path, "--depth", 2, "--values"))
        path.write_text('"scalar root"', encoding="utf-8")
        for depth in (1, 2):
            with self.subTest(root_depth=depth):
                output = self.invoke("outline", path, "--depth", depth, "--values")
                self.assertEqual(output, 'mode=json-schema type=string len=11 value="scalar root"\n'
                                         '[ag-peek status=ok]\n')

    def test_json_scalar_roots_follow_opt_in_and_length_limits(self):
        footer = "[ag-peek status=ok]\n"
        for item in ("a" * 72, "short"):
            path = self.write("scalar.json", json.dumps(item))
            mode = f"mode=json-schema type=string len={len(item)}"
            for depth in (1, 2):
                with self.subTest(length=len(item), depth=depth):
                    outline = ("outline", path, "--depth", depth)
                    self.assertEqual(self.invoke(*outline), mode + "\n" + footer)
                    self.assertEqual(self.invoke("data", path, "schema", "--depth", depth), mode + "\n" + footer)
                    suffix = ' value="short"' if item == "short" else ""
                    self.assertEqual(self.invoke(*outline, "--values"), mode + suffix + "\n" + footer)

        namespace = self.load_cli()
        mode = "mode=json-schema type=string len=5\n"
        for depth in (1, 2):
            with self.subTest(depth=depth):
                display = namespace["Display"](max_bytes=namespace["MAX_FOOTER_BYTES"] + len(mode))
                namespace["json_schema"]("short", display, depth, values=True)
                self.assertEqual(display.finish(0).decode("utf-8"), mode + footer)

    def test_json_outline_values_fall_back_when_shape_alone_fits(self):
        namespace = self.load_cli()
        for depth in (1, 2):
            for key in ("k" * 218, "界" * 30):
                with self.subTest(depth=depth, key=key[:1]):
                    mode = "mode=json-schema type=object len=1\n"
                    row = f'"{key}" | type=string len=5\n'
                    payload = len((mode + row).encode("utf-8"))
                    capacity = 1_000 if key.startswith("k") else payload
                    display = namespace["Display"](max_bytes=namespace["MAX_FOOTER_BYTES"] + capacity)
                    namespace["json_schema"]({key: "short"}, display, depth, values=True)
                    self.assertEqual(display.finish(0).decode("utf-8"), mode + row + "[ag-peek status=ok]\n")

    def test_outline_prunes_schema_required_sample_before_node_limit(self):
        properties = {name: {"type": "string"} for name in ("id", "name", "required")}
        schema = {"type": "object", "required": ["id", "name"], "properties": properties}
        path = self.write("required.json", json.dumps(schema))
        output = self.invoke("outline", path, "--depth", 2, "--values")
        self.assertIn('required=["id","name"]\n', output)
        self.assertIn('"required" | type=array len=2\n', output)
        self.assertNotIn('"required"[0]', output)
        self.assertIn('"properties"."required" | type=object len=1 declared_type="string"\n', output)
        self.assertIn('"required"[0] | type=string len=2\n', self.invoke("data", path, "schema", "--depth", 2))

        properties.update({f"field{i}": {"type": "string"} for i in range(494)})
        path.write_text(json.dumps(schema), encoding="utf-8")
        output = self.invoke("outline", path, "--depth", 2)
        self.assertIn('"required" | type=array len=2\n', output)
        self.assertNotIn('"required"[0]', output)
        self.assertIn("reason=display_limit", output)
        self.assertIn("reason=json_node_limit", self.invoke("data", path, "schema", "--depth", 2))

    def test_outline_retains_required_sample_outside_unclipped_schema_summary(self):
        cases = (
            ({"required": ["ordinary"]}, '"required"[0] | type=string len=8 value="ordinary"', None),
            ({"type": "object", "properties": {}, "required": [123]}, '"required"[0] | type=number value=123', None),
            ({"type": "object", "properties": {}, "required": ["id", "x" * 240]},
             '"required"[0] | type=string len=2 value="id"', "line_limit"),
            ({"outer": {"type": "object", "properties": {}, "required": ["id", "x" * 220]}},
             '"outer"."required"[0] | type=string len=2 value="id"', "line_limit"),
            ({"type": "object", "properties": {"required": ["ordinary"]}, "required": ["required"]},
             '"properties"."required"[0] | type=string len=8 value="ordinary"', None),
        )
        for index, (value, sample, reason) in enumerate(cases):
            with self.subTest(case=index):
                path = self.write("required.json", json.dumps(value))
                output = self.invoke("outline", path, "--depth", 3, "--values")
                self.assertIn(sample + "\n", output)
                if reason:
                    self.assertIn(f"reason={reason}", output)
                else:
                    self.assertIn("[ag-peek status=ok]", output)

    def test_outline_recognizes_shebangs_and_symbols_in_the_cli(self):
        output = self.invoke("outline", CLI)
        self.assertIn("mode=universal-ctags", output)
        self.assertIn("| Display", output)
        output = self.invoke("symbol", CLI, "main")
        self.assertIn("matches=1", output)
        self.assertIn("def main()", output)
        unknown = self.write("unknown", "#!/usr/bin/env python3 -I\ndef hidden():\n    pass\n")
        self.assertIn("mode=plain-text", self.invoke("outline", unknown))
        self.assertIn("mode=plain-text", self.invoke("symbol", unknown, "hidden"))
        known_text = self.write("known.txt", "#!/usr/bin/env python3\ndef still_text():\n    pass\n")
        self.assertIn("mode=plain-text", self.invoke("outline", known_text))
        for name, shebang, body in (
            ("direct-python", "#!/opt/custom/python", "def visible():\n    pass\n"),
            ("env-split", "#!/usr/bin/env -S python3", "def visible():\n    pass\n"),
            ("shell", "#!/bin/zsh", "visible() { echo yes; }\n"),
            ("javascript", "#!/usr/local/bin/node", "function visible() {}\n"),
        ):
            with self.subTest(shebang=shebang):
                script = self.write(name, shebang + "\n" + body)
                self.assertIn("| visible", self.invoke("outline", script))

    def test_small_code_outline_emits_all_tags_in_encounter_order(self):
        path = self.write("small.py", """VALUE = 1
def _helper():
    def nested(): pass
    return nested
class Public:
    field = 2
def main(): pass
""")
        for flags in ((), ("--all",)):
            with self.subTest(flags=flags):
                lines = self.invoke("outline", *flags, path).splitlines()
                self.assertEqual(lines[0], "mode=universal-ctags")
                self.assertEqual([line.split(" | ", 1)[1] for line in lines[1:-1]], [
                    "variable | VALUE", "function | _helper ()", "function | _helper.nested ()",
                    "class | Public", "variable | Public.field", "function | main ()",
                ])
                self.assertEqual(lines[-1], "[ag-peek status=ok]")

    def overflowing_python_outline(self):
        early = "FLOOD_000 = 0\ndef _early_helper():\n    def early_nested(): pass\n    return early_nested\n"
        constants = "".join(f"FLOOD_{index:03} = 0\n" for index in range(1, 200))
        fields = "".join(f"    field_{index}: int = 0\n" for index in range(70))
        helpers = "".join(
            f"def _private_{index}():\n    def nested_{index}(): pass\n    return nested_{index}\n"
            for index in range(160)
        )
        return self.write("large.py", "from dataclasses import dataclass\n" + early + constants +
                          "@dataclass\nclass EarlyConfig:\n" + fields + helpers + """def resolve_cluster_path(): pass
class LateController:
    def run(self): pass
def main(): pass
""")

    def assert_outline_omissions(self, lines, total, label, *, high_priority):
        self.assertEqual(lines[0], "mode=universal-ctags")
        rows = lines[1:-1]
        self.assertTrue(rows)
        self.assertEqual(lines[-1], f"[{label} status=truncated reason=display_limit "
                         f"shown_tags={len(rows)} omitted_tags={total - len(rows)} "
                         f"omitted_high_priority={high_priority}]")
        self.assertLess(len(lines[-1].encode("utf-8")) + 1, 241)
        return rows

    def test_overflowing_python_outline_surfaces_structure_in_single_and_batch(self):
        path = self.overflowing_python_outline()
        other = self.write("after.py", "def other_public(): pass\n")
        for extra in ((), (other.name,)):
            with self.subTest(batch=bool(extra)):
                output = self.invoke("outline", path.name, *extra)
                if extra:
                    section, later = output.split(f"=== {other.name} ===\n")
                    self.assertIn("| other_public ()", later)
                    rows = self.assert_outline_omissions(section.splitlines()[1:], 597, "file", high_priority="no")
                else:
                    rows = self.assert_outline_omissions(output.splitlines(), 597, "ag-peek", high_priority="no")
                line_numbers = [int(row.split(" | ", 1)[0].split("-", 1)[0]) for row in rows]
                self.assertEqual(line_numbers, sorted(line_numbers))
                for expected in ("class | EarlyConfig", "function | resolve_cluster_path ()",
                                 "class | LateController", "member | LateController.run (self)", "function | main ()"):
                    self.assertTrue(any(expected in row for row in rows), expected)
                for omitted in ("FLOOD_", "field_", "nested_"):
                    self.assertFalse(any(omitted in row for row in rows), omitted)

    def test_outline_all_retains_the_raw_prefix_and_counts_omissions(self):
        path = self.overflowing_python_outline()
        rows = self.assert_outline_omissions(self.invoke("outline", "--all", path).splitlines(),
                                             597, "ag-peek", high_priority="yes")
        expected = ["variable | FLOOD_000", "function | _early_helper ()", "function | _early_helper.early_nested ()"]
        expected.extend(f"variable | FLOOD_{index:03}" for index in range(1, 200))
        self.assertEqual(len(rows), 158)
        self.assertEqual([line.split(" | ", 1)[1] for line in rows], expected[:len(rows)])

    def test_outline_all_reports_only_low_priority_omissions(self):
        private_helpers = "".join(f"def _helper_{index}(): pass\n" for index in range(160))
        path = self.write("raw.py", "class Public: pass\ndef main(): pass\n" + private_helpers)
        output = self.invoke("outline", "--all", path)
        rows = self.assert_outline_omissions(output.splitlines(), 162, "ag-peek", high_priority="no")
        self.assertEqual([row.split(" | ", 1)[1] for row in rows[:3]],
                         ["class | Public", "function | main ()", "function | _helper_0 ()"])
        self.assertNotIn("| _helper_159 ()", output)

    def test_outline_with_clipped_high_priority_row_reports_no_tag_omissions(self):
        namespace = self.load_cli()
        path = self.write("clipped.py", "# mocked tags\n")
        tag = namespace["Tag"]("public", 1, None, "function", "", "(" + "x" * 240 + ")")
        with patch.dict(namespace, code_tags=Mock(return_value=([tag], False))):
            for flags in ((), ("--all",)):
                with self.subTest(flags=flags):
                    lines = self.invoke_main(namespace, "outline", *flags, path).splitlines()
                    self.assertEqual(len(lines), 3)
                    self.assertTrue(lines[1].endswith(" ... [truncated]"))
                    self.assertEqual(lines[-1], "[ag-peek status=truncated reason=line_limit]")

    def test_real_ctags_prioritizes_structure_across_languages(self):
        fixtures = (
            ("py", "", "NOISE_{i} = 0\ndef _helper_{i}(): pass\n", """
class Engine:
    noise_field = 0
    def __init__(self): pass
def public_api(): pass
def main(): pass
""", ("class | Engine", "member | Engine.__init__", "function | public_api", "function | main")),
            ("go", "package demo\n", "const NOISE_{i} = 0\nfunc helper{i}() {{}}\n", """
type Engine struct { NoiseField int }
type Runner interface { Start() }
func (Engine) Start() {}
func PublicAPI() {}
func init() {}
""", ("struct | demo.Engine", "interface | demo.Runner", "func | demo.Engine.Start", "func | demo.PublicAPI",
      "func | demo.init")),
            ("rs", "", "const NOISE_{i}: i32 = 0;\nfn _helper_{i}() {{}}\n", """
struct Engine { noise_field: i32 }
trait Runner { fn start(&self); }
impl Engine { pub fn start(&self) {} }
fn public_api() {}
""", ("struct | Engine", "interface | Runner", "method | Engine.start", "function | public_api")),
            ("ts", "", "const NOISE_{i} = 0;\nfunction _helper_{i}() {{}}\n", """
interface Runner { start(): void; }
class Engine { public noise_field: number; public start() {} }
export function public_api() {}
""", ("interface | Runner", "class | Engine", "method | Engine.start", "function | public_api")),
            ("cpp", "", "const int NOISE_{i} = 0;\nvoid _helper_{i}() {{}}\n", """
class Engine {
private:
    int noise_field;
    void noise_method() {}
public:
    void start() {}
};
void public_api() {}
""", ("class | Engine", "function | Engine.start", "function | public_api")),
        )
        paths = [self.write(f"overflow.{ext}", prefix + "".join(filler.format(i=i) for i in range(200)) + tail)
                 for ext, prefix, filler, tail, _ in fixtures]
        sections = self.invoke("outline", *(path.name for path in paths)).split("=== ")[1:]
        self.assertEqual(len(sections), len(fixtures))
        for section, (ext, _, _, _, expected) in zip(sections, fixtures):
            with self.subTest(language=ext):
                self.assertTrue(section.startswith(f"overflow.{ext} ===\n"))
                for declaration in expected:
                    self.assertIn(declaration, section)
                self.assertNotRegex(section, r"NOISE_|NoiseField|noise_field|noise_method")
                self.assertIn("[file status=truncated reason=display_limit shown_tags=", section)

    def test_outline_byte_budget_counts_clipped_tags_and_can_skip_costly_rows(self):
        namespace = self.load_cli()
        tag = namespace["Tag"]
        path = self.write("wide.py", "# mocked tags\n")
        tags = [tag("wide" + str(i), i + 1, None, "function", "", "(" + "界" * 240 + ")") for i in range(2)]
        tags.append(tag("later", 3, None, "function", "", "()"))
        for all_tags in (False, True):
            with self.subTest(all_tags=all_tags):
                display = namespace["Display"](max_bytes=namespace["MAX_FOOTER_BYTES"] + 1_000)
                with patch.dict(namespace, code_tags=Mock(return_value=(tags, False))):
                    namespace["code_outline"](str(path), 10, display, language=None, all_tags=all_tags)
                output = self.check_output(0, display.finish(0), 0)
                self.assertLessEqual(len(output.encode("utf-8")), display.max_bytes)
                rows = self.assert_outline_omissions(output.splitlines(), 3, "ag-peek", high_priority="yes")
                self.assertTrue(rows[0].endswith(" ... [truncated]"))
                self.assertEqual(len(rows), 1 if all_tags else 2)
                if not all_tags:
                    self.assertIn("| later ()", rows[1])

    def test_outline_byte_rejected_declaration_blocks_tier_five_tags(self):
        namespace = self.load_cli()
        tag = namespace["Tag"]
        path = self.write("declarations.py", "# mocked tags\n")
        constant = tag("_STATE_FILES", 1, None, "variable", "", "", "Python")
        long_method = tag("wide", 2, None, "member", "Owner", "(" + "x" * 150 + ")", "Python", "class")
        short_method = tag("short", 3, None, "member", "Owner", "()", "Python", "class")
        wide_variable = tag("variable_" + "界" * 150, 4, None, "variable", "", "", "Python")
        tags = [constant, long_method, short_method, wide_variable]
        self.assertEqual([namespace["outline_priority"](item) for item in tags], [5, 2, 2, 5])

        for fitting, expected, high_priority in (
            ([constant, short_method], [short_method], "yes"),
            ([constant, long_method, short_method], [constant, long_method, short_method], "no"),
        ):
            with self.subTest(expected=len(expected)):
                payload = len("mode=universal-ctags\n") + sum(len(item.format()) + 1 for item in fitting)
                display = namespace["Display"](max_bytes=namespace["MAX_FOOTER_BYTES"] + payload)
                with patch.dict(namespace, code_tags=Mock(return_value=(tags, False))):
                    namespace["code_outline"](str(path), 10, display, language=None, all_tags=False)
                output = self.check_output(0, display.finish(0), 0)
                rows = self.assert_outline_omissions(output.splitlines(), len(tags), "ag-peek",
                                                     high_priority=high_priority)
                self.assertEqual(rows, [item.format() for item in expected])

    def test_interrupted_ctags_capture_reports_unknown_total(self):
        namespace = self.load_cli()
        path = self.write("interrupted.py", "def captured(): pass\n")
        payload = (b'{"_type":"tag","name":"captured","line":1,"kind":"function"}\n'
                   b'{"_type":"tag","name":"malformed","line":false}\n'
                   b'{"_type":"ptag","name":"ignored","line":2}\n'
                   b'{"_type":"tag","name":"partial"')
        for stopped in (True, "backend_byte_limit"):
            with self.subTest(stopped=stopped):
                capture = Mock(return_value=namespace["Captured"](payload, b"", -15, stopped))
                with patch.dict(namespace, universal_ctags=Mock(return_value="ctags"), capture=capture):
                    output = self.invoke_main(namespace, "outline", path)
                self.assertIn("--fields=+nKSneal", capture.call_args.args[0])
                self.assertEqual(output.splitlines(), [
                    "mode=universal-ctags", "1 | function | captured",
                    "[ag-peek status=truncated reason=backend_output_limit shown_tags=1 total_tags=unknown "
                    "omitted_high_priority=unknown]",
                ])

    def test_interrupted_ctags_capture_checks_priority_of_dropped_tags(self):
        namespace = self.load_cli()
        path = self.write("interrupted.py", "# mocked tags\n")
        for prefix, high_priority in (("public", "yes"), ("_private", "unknown")):
            names = ["main"] + [f"{prefix}_{line}" for line in range(2, 161)]
            payload = "".join(
                json.dumps(dict(_type="tag", name=name, line=line, kind="function")) + "\n"
                for line, name in enumerate(names, 1)
            ).encode("ascii")
            capture = Mock(return_value=namespace["Captured"](payload, b"", -15, "backend_byte_limit"))
            with patch.dict(namespace, universal_ctags=Mock(return_value="ctags"), capture=capture):
                for flags in ((), ("--all",)):
                    with self.subTest(prefix=prefix, flags=flags):
                        lines = self.invoke_main(namespace, "outline", *flags, path).splitlines()
                        self.assertEqual(len(lines[1:-1]), 158)
                        self.assertIn("| main", lines[1])
                        self.assertEqual(lines[-1], "[ag-peek status=truncated reason=backend_output_limit "
                                         "shown_tags=158 total_tags=unknown "
                                         f"omitted_high_priority={high_priority}]")

    def test_binary_code_prefix_is_rejected_before_ctags_in_all_routes(self):
        namespace = self.load_cli()
        path = self.directory / "binary.py"
        path.write_bytes(b"print(1)\n\0\n")
        other = self.write("other.txt", "still available\n")
        ctags = Mock()
        for args in (("outline", path), ("outline", path, other), ("symbol", path, "print")):
            with self.subTest(args=args), patch.dict(namespace, universal_ctags=ctags):
                self.assertIn("binary file", self.invoke_main(namespace, *args, code=2))
        ctags.assert_not_called()

    def test_symbol_reserves_definition_space_when_candidates_overflow(self):
        for wide in (False, True):
            with self.subTest(wide=wide):
                prefix = "界" * 220 if wide else ""
                path = self.write("ambiguous.py", "".join(
                    f"class Example{index}{prefix}:\n    def repeat(self):\n        return {index}\n"
                    for index in range(160)
                ))
                lines = self.invoke("symbol", path, "repeat").splitlines()
                self.assertEqual(lines[0], "mode=ctags-symbol matches=160")
                shown = sum(" | member | " in line for line in lines)
                self.assertGreater(shown, 0)
                if wide:
                    self.assertLess(shown, 20)
                else:
                    self.assertEqual(shown, 20)
                self.assertEqual(lines[shown + 1], f"... ({160 - shown} more matching candidates omitted)")
                self.assertTrue(lines[shown + 2].startswith("definition Example0"))
                self.assertIn("2:     def repeat(self):", lines)
                self.assertIn("3:         return 0", lines)

    def test_symbol_explains_unrecognized_shebang_before_plain_preview(self):
        path = self.write("script", "#!/custom/unknown\ndef example(): pass\n")
        lines = self.invoke("symbol", path, "example").splitlines()
        self.assertEqual(lines[0], "note=unrecognized shebang; symbol lookup unavailable, showing plain preview")
        self.assertTrue(lines[1].startswith("mode=plain-text"))
        self.assertIn("2: def example(): pass", lines)

    def test_outline_batch_preserves_order_status_and_later_tags(self):
        verbose = self.write("先頭.py", "".join(f"def verbose_{i}(): pass\n" for i in range(500)))
        binary = self.directory / "binary.py"
        binary.write_bytes(b"a\0b")
        later = self.write("結果.py", "def useful_tag():\n    pass\n")
        missing = self.directory / "不存在.py"
        output = self.invoke("outline", verbose.name, missing.name, binary.name, later.name, code=2)
        headers = [line for line in output.splitlines() if line.startswith("=== ")]
        self.assertEqual(headers, [f"=== {path.name} ===" for path in (verbose, missing, binary, later)])
        shown = sum(" | function | verbose_" in line for line in output.splitlines())
        self.assertIn(f"[file status=truncated reason=display_limit shown_tags={shown} omitted_tags={500 - shown} "
                      "omitted_high_priority=yes]", output)
        self.assertIn("No such file", output)
        self.assertIn("binary file", output)
        self.assertIn("| useful_tag", output)
        self.assertEqual(output.count("[file status=error]"), 2)
        self.assertEqual(output.count("[ag-peek "), 1)
        output = self.invoke("outline", *([verbose] * 17), code=2)
        self.assertIn("outline accepts at most 16 files", output)

    def test_outline_batch_reserves_space_for_multibyte_headers_and_errors(self):
        names = [f"{i:02d}-" + "界" * 82 + ".txt" for i in range(16)]
        missing = [self.directory / name for name in names]
        output = self.invoke("outline", *missing, code=2)
        self.assertEqual(output.count("\nerror: "), 16)
        self.assertEqual(output.count("[file status=error"), 16)
        self.assertEqual(output.count("No such file"), 16)
        for name in names:
            self.assertIn(name[:18], output)

    def test_outline_batch_bounds_every_four_byte_unicode_header(self):
        paths = []
        for index in range(16):
            parent = self.directory / (f"{index:02d}-" + "😀" * 55)
            parent.mkdir()
            path = parent / ("😀" * 50 + ".json")
            path.write_text("{}", encoding="utf-8")
            paths.append(path.relative_to(self.directory))

        for count in (2, 15, 16):
            with self.subTest(count=count):
                output = self.invoke("outline", *paths[:count])
                headers = [line for line in output.splitlines(keepends=True) if line.startswith("=== ")]
                self.assertEqual(len(headers), count)
                for header in headers:
                    self.assertTrue(header.endswith(" ===\n"))
                    self.assertLessEqual(len(header.encode("utf-8")), 256)
                    self.assertLessEqual(len(header[:-1]), 240)

    def test_outline_batch_header_keeps_column_limit_after_byte_clipping(self):
        mixed = self.write("a" * 113 + "😀" * 6 + "b" * 113, "")
        other = self.write("short.json", "{}")
        output = self.invoke("outline", mixed.name, other.name)
        header = output.splitlines(keepends=True)[0]
        self.assertTrue(header.startswith("=== "))
        self.assertTrue(header.endswith(" ===\n"))
        self.assertIn(" ... [truncated] ", header)
        self.assertLessEqual(len(header.encode("utf-8")), 256)
        self.assertLessEqual(len(header[:-1]), 240)
        self.assertIn("[ag-peek status=truncated reason=line_limit]\n", output)

    def test_outline_batch_keeps_first_payload_with_sixteen_maximum_headers(self):
        paths = []
        prefixes = [f"{index:02d}-" + "界" * 35 + "a" * 7 for index in range(16)]
        suffix = "b" * 5 + "界" * 35 + ".json"
        for prefix in prefixes:
            parent = self.directory / (prefix + "parent" * 6)
            parent.mkdir()
            path = parent / ("child" * 6 + suffix)
            path.write_text("{}", encoding="utf-8")
            paths.append(path.relative_to(self.directory))

        output = self.invoke("outline", *paths)
        lines = output.splitlines()
        self.assertEqual(len(lines), 16 * 3 + 1)
        for index, prefix in enumerate(prefixes):
            header, mode, footer = lines[3 * index:3 * index + 3]
            self.assertEqual(header, f"=== {prefix} ... [truncated] {suffix} ===")
            self.assertEqual(len(header.encode("utf-8")) + 1, 256)
            self.assertEqual(mode, "mode=json-schema type=object len=0")
            self.assertEqual(footer, "[file status=ok]")
        self.assertEqual(lines[-1], "[ag-peek status=truncated reason=line_limit]")

    def test_outline_batch_footers_preserve_omission_metadata_with_large_counts(self):
        namespace = self.load_cli()
        huge_count = str(10**9)
        paths = [f"{index:02d}-" + "界" * 100 + ".py" for index in range(16)]

        def outline_file(path, depth, timeout, display, *, all_tags, values):
            display.add("mode=universal-ctags")
            if int(path[:2]) % 2:
                display.reason = "display_limit"
                display.metadata.update(shown_tags=huge_count, omitted_tags=huge_count, omitted_high_priority="no")
            else:
                display.reason = "backend_output_limit"
                display.metadata.update(shown_tags=huge_count, total_tags="unknown", omitted_high_priority="unknown")

        with patch.dict(namespace, outline_file=outline_file):
            output = self.invoke_main(namespace, "outline", *paths)
        footers = [line for line in output.splitlines(keepends=True) if line.startswith(("[file ", "[ag-peek "))]
        self.assertEqual(len(footers), 17)
        self.assertEqual(namespace["MAX_FOOTER_BYTES"], 241)
        for index, footer in enumerate(footers):
            self.assertLessEqual(len(footer.encode("ascii")), namespace["MAX_FOOTER_BYTES"])
            if index == 16:
                self.assertEqual(footer, "[ag-peek status=truncated reason=line_limit]\n")
            elif index % 2:
                self.assertEqual(footer, "[file status=truncated reason=display_limit "
                                 f"shown_tags={huge_count} omitted_tags={huge_count} omitted_high_priority=no]\n")
            else:
                self.assertEqual(footer, "[file status=truncated reason=backend_output_limit "
                                 f"shown_tags={huge_count} total_tags=unknown omitted_high_priority=unknown]\n")

    def test_outline_batch_reuses_ctags_probe_and_scopes_forced_language(self):
        namespace = self.load_cli()
        tool = self.fake_tool("ctags", "")
        script = self.write("script", "#!/usr/bin/env python\ndef a(): pass\n")
        code_file = self.write("known.py", "#!/usr/bin/env node\ndef b(): pass\n")
        clock = [0.0]
        calls = []

        def capture(argv, timeout):
            calls.append((argv, timeout))
            clock[0] += 0.1
            tags = b'{"_type":"tag","name":"mock_tag","line":2,"kind":"function"}\n' * 200
            stdout = b"Universal Ctags" if "--version" in argv else tags
            return namespace["Captured"](stdout, b"", 0, None)

        with patch("shutil.which", return_value=tool), patch("os.path.isfile", side_effect=lambda path: path == tool), \
                patch("time.monotonic", side_effect=lambda: clock[0]), patch.dict(namespace, capture=capture):
            output = self.invoke_main(namespace, "outline", script, code_file)
        self.assertEqual(len(calls), 3)
        self.assertIn("--version", calls[0][0])
        self.assertIn("--language-force=Python", calls[1][0])
        self.assertFalse(any(option.startswith("--language-force=") for option in calls[2][0]))
        self.assertLess(calls[2][1], calls[1][1])
        self.assertEqual(output.count("mock_tag"), 153)

    def test_outline_batch_carries_unused_capacity_to_later_sections(self):
        quiet = self.write("quiet.txt", "first\n")
        verbose = self.write("verbose.py", "".join(f"def f_{i}(): pass\n" for i in range(200)))
        output = self.invoke("outline", quiet, verbose)
        self.assertGreater(output.count("| f_"), 125)

    def test_outline_batch_deadline_spans_backends_and_keeps_first_error(self):
        namespace = self.load_cli()
        pdf = self.write("document.pdf", "backend fixture")
        after = self.write("after.txt", "past deadline")
        clock = [0.0]
        calls = []

        def capture(argv, timeout):
            calls.append((argv[0], timeout))
            if argv[0] == "pdfinfo":
                clock[0] += 0.75
                return namespace["Captured"](b"Pages: 1\n", b"", 0, None)
            clock[0] += timeout
            return namespace["Captured"](b"", b"", -15, "timeout")

        with patch("time.monotonic", side_effect=lambda: clock[0]), patch.dict(
            namespace, capture=capture, resolve_tool=lambda name: name,
        ):
            output = self.invoke_main(namespace, "outline", self.directory / "missing", pdf, after,
                                      "--timeout", "1", code=2)
        self.assertEqual(calls, [("pdfinfo", 1.0), ("pdftotext", 0.25)])
        self.assertIn("No such file", output)
        self.assertEqual(output.count("[file status=timeout]"), 2)
        self.assertIn(f"=== {after} ===", output)
        self.assertNotIn("past deadline", output)

    def test_outline_batch_continues_after_malformed_backend_response(self):
        yaml = self.write("document.yaml", "backend fixture")
        after = self.write("after.txt", "still available\n")
        tool = self.fake_tool("invalid-yq", "print('{}')\n")
        output, _ = self.invoke_with_tools({"yq": tool}, "outline", yaml, self.directory / "missing", after, code=1)
        self.assertIn("yq returned invalid schema metadata", output)
        self.assertIn("No such file", output)
        self.assertIn("1: still available", output)

    def test_yaml_schema_head_and_no_yq_fallback(self):
        path = self.write("sample.yaml", "---\nkey: value\n---\n- first\n- second\n")
        schema = self.invoke("data", path)
        self.assertIn('document=1 type=!!map len=1\nkey="key"', schema)
        self.assertIn("document=2 type=!!seq len=2", schema)
        self.assertIn("mode=yaml-schema", self.invoke("outline", path))
        output = self.invoke("data", path, "head", "--limit", "2")
        self.assertEqual(output.splitlines()[1:3], ['{"key":"value"}', '"first"'])
        self.assertIn("records_shown=2", output)
        self.assertIn("YAML supports", self.invoke("data", path, "count", code=2))
        output, _ = self.invoke_with_tools({}, "outline", path)
        self.assertIn("mode=yaml-text-fallback (yq unavailable)", output)

    def test_csv_schema_count_projection_and_cell_truncation(self):
        path = self.csv_fixture()
        before = self.snapshot()
        schema = self.invoke("data", path)
        self.assertIn("inferred_schema", schema)
        self.assertIn('"col1" | VARCHAR', schema)
        self.assertIn("inferred_schema", self.invoke("outline", path))
        self.assertIn("record_count=2", self.invoke("data", path, "count"))
        head = self.invoke("data", path, "head", "--limit", "1")
        self.assertIn("sample_records (order not guaranteed)", head)
        self.assertIn("cells_truncated=1", head)
        row = json.loads(head.splitlines()[1])
        self.assertEqual(row["col1"], "line one\nline two")
        self.assertLessEqual(len(row["col2"]), 200)
        self.assertTrue(row["col2"].endswith(" ... [truncated]"))

        columns = self.invoke("data", path, "head", "--limit", "1", "--cols", 'col"name,col1')
        self.assertEqual(json.loads(columns.splitlines()[1]),
                         {'col"name': "quoted identifier", "col1": "line one\nline two"})
        injected = self.invoke("data", path, "head", "--cols", "col1; DROP TABLE x", code=2)
        self.assertIn("unknown column", injected)
        self.assertIn("record_count=2", self.invoke("data", path, "count"))
        self.assertEqual(self.snapshot(), before)

    def test_duckdb_init_and_path_globbing_do_not_expand_access(self):
        fake_home_dir = tempfile.TemporaryDirectory()
        self.addCleanup(fake_home_dir.cleanup)
        fake_home = Path(fake_home_dir.name)
        (fake_home / ".duckdbrc").write_text("SELECT 'fixture init should never execute';\n", encoding="utf-8")
        path = self.write("a[bc].csv", "id,label\n1,chosen\n")
        self.write("ab.csv", "id,label\n99,neighbor\n")
        before = self.snapshot()
        output = self.invoke("data", path, "head", env=dict(os.environ, HOME=str(fake_home)))
        self.assertEqual(json.loads(output.splitlines()[1]), {"id": 1, "label": "chosen"})
        self.assertNotIn("neighbor", output)
        self.assertNotIn("fixture init", output)
        self.assertEqual(self.snapshot(), before)

    def test_jsonl_ndjson_and_tsv(self):
        for extension in ("jsonl", "ndjson", "tsv"):
            with self.subTest(extension=extension):
                data = "id\tlabel\n1\ta\n2\tb\n" if extension == "tsv" else (
                    '{"id":1,"label":"a"}\n{"id":2,"label":"b"}\n'
                )
                path = self.write("sample." + extension, data)
                self.assertIn('"id" | BIGINT', self.invoke("data", path, "schema"))
                records = self.invoke("data", path, "head", "--cols", "id").splitlines()[1:-1]
                self.assertEqual([json.loads(row) for row in records], [{"id": 1}, {"id": 2}])
                self.assertIn("record_count=2", self.invoke("data", path, "count"))

    def test_parquet_schema_head_and_count(self):
        tool = self.load_cli()["require_tool"]("duckdb")
        path = self.directory / "sample.parquet"
        sql = f"COPY (SELECT 1::BIGINT AS id, 'alpha' AS label) TO '{path}' (FORMAT PARQUET);"
        subprocess.run([tool, ":memory:", "-init", "/dev/null", "-c", sql],
                       capture_output=True, timeout=5, check=True)
        before = self.snapshot()
        self.assertIn('"id" | BIGINT', self.invoke("data", path))
        self.assertEqual(json.loads(self.invoke("data", path, "head").splitlines()[1]), {"id": 1, "label": "alpha"})
        self.assertIn("record_count=1", self.invoke("data", path, "count"))
        self.assertEqual(self.snapshot(), before)

    def test_map_caps_and_only_invokes_scc_on_request(self):
        for index in reversed(range(115)):
            self.write(f"entry{index:03}.py", "print(1)\n")
        output = self.invoke("map", max_lines=80)
        self.assertIn("partial=true", output)
        self.assertIn("status=truncated", output)
        entries = [line for line in output.splitlines() if line.startswith("entry")]
        self.assertGreater(len(entries), 70)
        self.assertEqual(entries, sorted(entries))
        self.assertEqual(entries[0], "entry000.py")
        self.assertNotIn("stats=scc", output)

        _, resolver = self.invoke_with_tools({}, "map", self.directory, max_lines=80)
        resolver.assert_called_once_with("fd")
        stats = self.invoke("map", ".", "--stats", max_lines=80)
        self.assertIn("stats=scc", stats)
        self.assertIn("Python", stats)
        self.assertIn("partial=true", stats)

    def test_map_depth_ignore_hidden_and_no_symlink_traversal(self):
        for name in ("src", ".private", ".git", "node_modules", "build"):
            directory = self.directory / name
            directory.mkdir()
            (directory / "nested.py").write_text("pass\n", encoding="utf-8")
        (self.directory / "link").symlink_to(self.directory / "src", target_is_directory=True)

        def check_listing(output):
            self.assertIn("\n.private/\n", output)
            self.assertIn("\nlink@\n", output)
            self.assertIn("\nsrc/\n", output)
            self.assertNotIn("nested.py", output)
            self.assertNotIn("\n.git/", output)
            self.assertNotIn("\nbuild/", output)
            self.assertNotIn("\nnode_modules/", output)
            self.assertIn("partial=false", output)

        check_listing(self.invoke("map", ".", "--depth", "0", "--hidden", max_lines=80))
        fallback, _ = self.invoke_with_tools({}, "map", self.directory, "--depth", "1", "--hidden", max_lines=80)
        check_listing(fallback)
        default = self.invoke("map", ".", "--depth", "20", max_lines=80)
        self.assertIn("depth=8", default)
        self.assertIn("src/nested.py", default)
        self.assertNotIn(".private/", default)
        self.assertNotIn("link/nested.py", default)

    def test_map_fallback_counts_hidden_entries_and_stops_at_scan_cap(self):
        namespace = self.load_cli()
        visible = self.write("visible.py", "pass\n").resolve()
        visited = []

        def entries():
            for number in range(namespace["MAX_WALK_ENTRIES"]):
                visited.append(number)
                name = visible.name if number == 0 else f".hidden-{number}"
                yield SimpleNamespace(name=name, path=visible.parent / name)
            self.fail("fallback read beyond its scan budget")

        with patch.dict(namespace, resolve_tool=lambda name: None), patch("os.scandir", return_value=nullcontext(entries())):
            output = self.invoke_main(namespace, "map", self.directory, "--depth", "1", max_lines=80)
        self.assertEqual(len(visited), 20_000)
        self.assertIn("\nvisible.py\n", output)
        self.assertIn("reason=scan_limit partial=true", output)

    def test_stdout_byte_line_and_record_limits(self):
        path = self.write("wide.txt", ("界" * 215 + "\n") * 200)
        output = self.invoke("slice", path, "1:200")
        self.assertIn("status=truncated reason=display_limit", output)
        self.assertGreater(len(output.encode("utf-8")), 8_000)
        path.write_text("a\n" * 250, encoding="utf-8")
        output = self.invoke("slice", path)
        self.assertEqual(len(output.splitlines()), 160)
        self.assertIn("reason=display_limit", output)
        records = self.write("many.json", json.dumps([{"wide": "界" * 1500} for _ in range(50)]))
        output = self.invoke("data", records, "head", "--limit", "250")
        self.assertLessEqual(len(output.splitlines()[1:-1]), 30)
        self.assertIn("status=truncated", output)
        for row in output.splitlines()[1:-1]:
            self.assertLessEqual(len(json.loads(row)["wide"]), 200)
        records.write_text(json.dumps(list(range(50))), encoding="utf-8")
        self.assertIn("records_shown=30", self.invoke("data", records, "head", "--limit", "250"))

    def test_invalid_arguments(self):
        path = self.write("plain.txt", "text")
        for args in (
            (), ("bad-command",), ("slice", path, "0:10"), ("slice", path, "9:3"), ("slice", path, ":"),
            ("slice", path, "1:3", "--lines", "3:4"), ("slice", path, "--hash"),
            ("data", path, "SELECT * FROM x"), ("map", ".", "--depth", "lots"),
            ("--timeout", "inf", "outline", path), ("outline", path, "--timeout", "0"),
        ):
            with self.subTest(args=args):
                self.invoke(*args, code=2)
        self.assertIn("No such file", self.invoke("slice", "missing.txt", code=2))
        self.assertIn("usage: ag-peek", self.invoke("--help"))
        json_file = self.write("valid.json", "{}")
        for depth in ("0", "5", "abc"):
            with self.subTest(depth=depth):
                self.invoke("outline", json_file, "--depth", depth, code=2)
                self.invoke("data", json_file, "schema", "--depth", depth, code=2)

    def test_diagnostic_evicts_output_once_under_full_line_and_byte_budgets(self):
        script = '''
import runpy, sys
from types import SimpleNamespace

namespace = runpy.run_path(sys.argv[1], run_name="ag_peek_test")["main"].__globals__
budget = sys.argv[2]
code = int(sys.argv[3])

def fail(args, display):
    if budget == "lines":
        for _ in range(display.max_lines - 1):
            assert display.add("filler")
    else:
        left = namespace["MAX_BYTES"] - namespace["MAX_FOOTER_BYTES"]
        while left:
            size = min(left, namespace["MAX_COLUMNS"] + 1)
            assert display.add("x" * (size - 1))
            left -= size
    raise namespace["PeekError"]("original failure", code)

namespace["parser"] = lambda: SimpleNamespace(parse_args=lambda: SimpleNamespace(run=fail))
sys.exit(namespace["main"]())
'''
        for budget, code in (("lines", 124), ("bytes", 1)):
            with self.subTest(budget=budget):
                result = subprocess.run([PYTHON, "-c", script, str(CLI), budget, str(code)],
                                        capture_output=True, timeout=2, check=False)
                self.assertEqual(result.stderr, b"")
                output = self.check_output(result.returncode, result.stdout, code)
                self.assertEqual(output.count("\nerror: "), 1)
                self.assertIn("error: original failure\n[ag-peek ", output)
                self.assertEqual(output.count("[ag-peek "), 1)
        tiny = self.load_cli()["Display"](max_lines=1)
        tiny.diagnostic("no room")
        self.assertEqual(len(tiny.finish(2).splitlines()), 1)

    def test_backend_floods_are_bounded_and_child_reaped(self):
        namespace = self.load_cli()
        for fd, stream_name, cap_name in (
            (1, "stdout", "BACKEND_STDOUT_BYTES"), (2, "stderr", "BACKEND_STDERR_BYTES")
        ):
            with self.subTest(stream=stream_name):
                fake = self.fake_tool("flood", (
                    "import os, signal\n"
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    "print(os.getpid(), flush=True)\n"
                    f"while True:\n    os.write({fd}, b'x' * 65536)\n"
                ))
                began = time.monotonic()
                result = namespace["capture"]([fake], 3)
                self.assertLess(time.monotonic() - began, 2)
                self.assertEqual(result.stopped, "backend_byte_limit")
                self.assertEqual(len(getattr(result, stream_name)), namespace[cap_name])
                pid = int(result.stdout.split(b"\n", 1)[0])
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    @unittest.skipUnless(os.name == "posix", "process group cancellation requires POSIX")
    def test_backend_cancellation_terminates_helper_after_parent_exit_or_block(self):
        namespace = self.load_cli()
        helper = '''
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(os.getpid(), flush=True)
os.write(int(sys.argv[1]), b"1")
if sys.argv[3] == "exit":
    while os.getppid() == int(sys.argv[4]):
        time.sleep(0.005)
if sys.argv[2] == "backend_byte_limit":
    while True:
        os.write(1, b"x" * 65536)
else:
    time.sleep(8)
'''
        backend = self.fake_tool("with-helper", f'''
import os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(os.getpid(), flush=True)
read_fd, write_fd = os.pipe()
subprocess.Popen([{PYTHON!r}, "-c", {helper!r}, str(write_fd), *sys.argv[1:], str(os.getpid())], pass_fds=(write_fd,))
os.close(write_fd)
os.read(read_fd, 1)
if sys.argv[2] == "block":
    time.sleep(8)
os._exit(0)
''')
        for reason in ("timeout", "backend_byte_limit"):
            for parent in ("exit", "block"):
                with self.subTest(reason=reason, parent=parent):
                    timeout = 2 if reason == "timeout" else 3
                    result = namespace["capture"]([backend, reason, parent], timeout)
                    self.assertRegex(result.stdout, rb"^\d+\n\d+\n", result.stderr)
                    direct, grandchild = map(int, result.stdout.split(b"\n", 2)[:2])
                    try:
                        self.assertEqual(result.stopped, reason)
                        self.assertEqual(result.returncode, 0 if parent == "exit" else -9)
                        with self.assertRaises(ProcessLookupError):
                            os.kill(direct, 0)
                        for _ in range(50):
                            try:
                                os.kill(grandchild, 0)
                            except ProcessLookupError:
                                break
                            time.sleep(0.01)
                        else:
                            self.fail(f"helper {grandchild} is still running")
                    finally:
                        try:
                            os.kill(grandchild, 9)
                        except ProcessLookupError:
                            pass

    def test_backend_timeout_and_clean_failure_output(self):
        path = self.write("example.pdf", "backend fixture")
        sleeper = self.fake_tool("slow-pdfinfo", "import time\ntime.sleep(5)\n")
        output, _ = self.invoke_with_tools({"pdfinfo": sleeper}, "outline", path, "--timeout", "0.1", code=124)
        self.assertIn("exceeded the 0.1s timeout", output)
        failing = self.fake_tool("failing-pdfinfo", "import os\nos.write(2, b'\\x1b[31mtool error\\n')\nraise SystemExit(4)\n")
        output, _ = self.invoke_with_tools({"pdfinfo": failing}, "outline", path, code=1)
        self.assertIn("exited with code 4", output)
        self.assertIn(r"\u001b[31mtool error", output)
        self.assertNotIn("\x1b", output)

        output, _ = self.invoke_with_tools({}, "outline", path, code=1)
        self.assertIn("required backend pdfinfo was not found", output)


if __name__ == "__main__":
    unittest.main()
