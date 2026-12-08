from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from storage_audit import archiver, mapping
from storage_audit.cli import main
from storage_audit.mount_guard import Mount, inspect_mount, parse_macos_mount, parse_proc_mounts
from storage_audit.uid_map import capture_uid_map, load_uid_map
from storage_audit.walker import ScanStats, open_text, pwalk_plan, scan_python

REPO = Path(__file__).resolve().parent.parent
ENTRY = REPO / "bin" / "storage-audit"
LEGACY_ENTRY = REPO / "bin" / "cpfs-audit"
DUCKDB = os.environ.get("CPFS_AUDIT_TEST_DUCKDB") or shutil.which("duckdb")
NOW = int(datetime(2026, 7, 1, tzinfo=timezone.utc).timestamp())
DAY = 86400
SCHEMA = (
    "inode,parent-inode,directory-depth,filename,fileExtension,UID,GID,st_size,st_dev,"
    "st_blocks,st_nlink,st_mode,st_atime,st_mtime,st_ctime,pw_fcount,pw_dirsum"
).split(",")


def load_csv(path):
    with open_text(path) as stream:
        reader = csv.DictReader(stream)
        return reader.fieldnames, list(reader)


def fixture_export():
    return [1, 0, {"progname": "gdu", "progver": "5"}, [
        {"name": "/exports/audit/", "ino": 90, "dev": 41, "gdu_asize": 100000, "gdu_dsize": 200000},
        [{"name": "cold", "ino": 91, "asize": 4096, "gdu_asize": 16000, "gdu_dsize": 32000},
         {"name": "z.BIN", "ino": 92, "uid": 42, "asize": 1025, "dsize": 513, "mtime": NOW - 140 * DAY},
         {"name": "zz.bin", "ino": 92, "uid": 42, "asize": 1025, "dsize": 513, "mtime": NOW - 140 * DAY},
         {"name": "link", "notreg": True, "asize": 3}],
        [{"name": "unreadable", "ino": 99, "read_error": True}],
        {"name": "fresh.txt", "asize": 1040, "mtime": NOW - DAY},
        {"name": ".gitignore", "asize": 0},
    ]]


class LocalFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name).resolve()
        self.root = self.work / "audit's tree"
        self.root.mkdir()

    def cli(self, *args, code=0, env=None, entry=ENTRY):
        # Use the interpreter that runs the suite, including macOS Python 3.9.
        process = subprocess.run(
            [sys.executable, str(entry), *map(str, args)], cwd=REPO,
            text=True, encoding="utf-8", capture_output=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}, shell=False,
        )
        self.assertEqual(process.returncode, code, (process.stdout, process.stderr))
        return process

    def mocked_cli(self, mounts, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch("storage_audit.mount_guard.read_mounts", return_value=mounts), \
                redirect_stdout(out), redirect_stderr(err):
            code = main(list(map(str, args)))
        return code, out.getvalue(), err.getvalue()

    def exported(self, name="scan.json.gz"):
        path = self.work / name
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "wt", encoding="utf-8") as stream:
            json.dump(fixture_export(), stream)
        return path


class MountTests(LocalFixture):
    def test_mount_parsers_and_longest_component_prefix(self):
        proc = (
            r"/dev/root / ext4 defaults 0 0" "\n"
            r"nas:/vol /mnt/share nfs4 rw 0 0" "\n"
            r"OSSFS2:bucket /mnt/share/with\040space fuse rw 0 0" "\n"
            r"server /mnt/share/back\134slash LuStRe rw 0 0" "\n"
        )
        mounts = parse_proc_mounts(proc)
        self.assertEqual(inspect_mount("/mnt/share/with space/x", mounts).mountpoint, "/mnt/share/with space")
        self.assertTrue(inspect_mount("/mnt/share/with space/x", mounts).blocked)
        self.assertTrue(inspect_mount("/mnt/share/back\\slash/x", mounts).network)
        self.assertEqual(inspect_mount("/mnt/sharex", mounts).fstype, "ext4")
        mac = parse_macos_mount(
            "/dev/disk3s1 on / (apfs, local, read-only)\n"
            "bucket on /Volumes/OSS bucket (fuse.ossfs2, mounted by user)\n"
            "server:/path on /Volumes/NFS (nfs, nodev)"
        )
        self.assertEqual(mac[1].mountpoint, "/Volumes/OSS bucket")
        self.assertTrue(mac[1].blocked)
        self.assertTrue(mac[2].network)
        for kind in ("ossfs", "ossfs2", "s3fs", "goofys", "gcsfuse", "cosfs"):
            with self.subTest(kind=kind):
                self.assertTrue(Mount("bucket", "/mnt", f"FuSe.{kind.upper()}").blocked)
                self.assertTrue(Mount(f"{kind}#bucket", "/mnt", "fuse").blocked)
        for kind in (
            "cpfs", "bmcpfs", "fuse.cpfs", "fuse.aliyun-alinas-efc", "aliyun-alinas-efc",
            "alinas", "fuse.alinas", "lustre", "gpfs", "nfs", "nfs4", "ceph", "fuse.ceph", "eflo",
        ):
            self.assertTrue(Mount("server", "/mnt", kind).network)

    def test_block_and_override_both_scan_commands(self):
        (self.root / "file").write_bytes(b"abc")
        for kind in ("fuse.ossfs", "fuse.ossfs2", "fuse.s3fs"):
            mounts = [Mount("device", str(self.root), kind)]
            for args in (
                ["quick", self.root, "--tool", "python"],
                ["walk", self.root, "--engine", "python", "-o", self.work / "guard.csv"],
            ):
                with self.subTest(kind=kind, command=args[0]):
                    code, _, err = self.mocked_cli(mounts, *args)
                    self.assertEqual(code, 3)
                    self.assertIn("rclone ncdu --fast-list", err)
                    self.assertIn("ossutil du", err)
                    self.assertIn("storage-audit inventory-report", err)
                    code, _, err = self.mocked_cli(mounts, *args, "--allow-fuse-oss")
                    self.assertEqual(code, 0, err)

    def test_network_cap_and_nested_guard(self):
        output = self.work / "capped.csv"
        for kind in ("CPFS", "lustre", "nfs4"):
            with self.subTest(kind=kind):
                mount = Mount("server", str(self.root), kind)
                code, _, err = self.mocked_cli(
                    [mount], "walk", self.root, "--engine", "python", "--threads", "64", "-o", output,
                )
                self.assertEqual(code, 0, err)
                self.assertIn("8-16", err)
                self.assertEqual(json.loads(Path(str(output) + ".meta.json").read_text())["threads"], 32)
        inner = self.root / "object"
        inner.mkdir()
        (inner / "ignored").touch()
        mounts = [Mount("server", str(self.root), "cpfs"), Mount("bucket", str(inner), "fuse.ossfs2")]
        args = ("walk", self.root, "--engine", "python", "-o", output)
        self.assertEqual(self.mocked_cli(mounts, *args)[0], 3)
        self.assertEqual(self.mocked_cli(mounts, *args, "-x")[0], 0)
        self.assertEqual(len(load_csv(output)[1]), 1)


class WalkerTests(LocalFixture):
    def test_plain_and_gzip_schema_links_excludes_and_sidecars(self):
        sub = self.root / "child"
        sub.mkdir()
        leaf = sub / 'hello, "quoted" name.PARQUET'
        leaf.write_bytes(b"abcd")
        os.link(leaf, sub / "second")
        (sub / "link").symlink_to(self.root, target_is_directory=True)
        (self.root / ".gitignore").write_bytes(b"a")
        (self.root / "ignored").mkdir()
        (self.root / "ignored" / "skip").touch()
        (sub / "scratch.cache").touch()
        (sub / "remove.tmp").touch()
        exclude_file = self.work / "excludes.txt"
        exclude_file.write_text("child/*.tmp\n", encoding="utf-8")
        for name, flags in (("scan.csv", ()), ("scan.csv.gz", ()), ("forced.csv", ("--gzip",))):
            with self.subTest(name=name):
                output = self.work / name
                self.cli("walk", self.root, "-o", output, "--engine", "python", "--threads", "3",
                         "--exclude", "ignored/", "--exclude", "*.cache", "--exclude-file", exclude_file, *flags)
                columns, records = load_csv(output)
                self.assertEqual(columns, SCHEMA)
                rows = {Path(record["filename"]).name: record for record in records}
                self.assertEqual(len(records), 6)
                self.assertEqual(rows[self.root.name]["directory-depth"], "0")
                self.assertEqual(rows[self.root.name]["pw_fcount"], "1")
                self.assertEqual(rows["child"]["pw_fcount"], "3")
                self.assertEqual(rows["child"]["pw_dirsum"], "8")
                first = rows[leaf.name]
                self.assertEqual(first["fileExtension"], "parquet")
                self.assertEqual(first["directory-depth"], "2")
                self.assertEqual(first["parent-inode"], rows["child"]["inode"])
                self.assertEqual(first["st_nlink"], "2")
                self.assertEqual(first["pw_fcount"], "-1")
                self.assertEqual(first["pw_dirsum"], "0")
                self.assertEqual(first["inode"], rows["second"]["inode"])
                self.assertEqual(first["st_dev"], rows["second"]["st_dev"])
                self.assertRegex(first["st_mode"], r"^010[0-7]{4}$")
                self.assertTrue(rows["link"]["st_mode"].startswith("012"))
                self.assertEqual(rows[".gitignore"]["fileExtension"], "")
                meta = json.loads(Path(f"{output}.meta.json").read_text())
                self.assertEqual((meta["files_seen"], meta["dirs_seen"], meta["symlinks_seen"]), (3, 2, 1))
                self.assertEqual(meta["errors_count"], 0)
                self.assertEqual(meta["output_path"], str(output))
                names = load_uid_map(Path(f"{output}.uid_map.json"))
                self.assertEqual(set(names), {"uids", "gids"})
                self.assertIn(str(os.getuid()), names["uids"])
                self.assertEqual(output.read_bytes()[:2] == b"\x1f\x8b", name != "scan.csv")
        self.cli("walk", self.root, "-o", output, "--engine", "python", "--no-uid-map")
        self.assertFalse(Path(f"{output}.uid_map.json").exists())

    def test_bounded_queue_and_read_errors_and_other_device(self):
        for number in range(160):
            (self.root / f"dir{number}").mkdir()
            (self.root / f"missing{number}").touch()
        (self.root / "foreign").mkdir()
        (self.root / "ok.txt").touch()
        real_scandir = os.scandir
        device = self.root.stat().st_dev

        class Entry:
            def __init__(self, entry):
                self.original = entry
                self.name = entry.name

            def stat(self, *, follow_symlinks):
                if self.name.startswith("missing"):
                    raise FileNotFoundError(self.name)
                real = self.original.stat(follow_symlinks=follow_symlinks)
                if self.name == "foreign":
                    return SimpleNamespace(st_dev=device + 1, st_mode=real.st_mode)
                if self.name == "ok.txt":
                    attrs = {k: getattr(real, k) for k in dir(real) if k.startswith("st_")}
                    attrs["st_dev"] = device + 2
                    return SimpleNamespace(**attrs)
                return real

        class Entries:
            def __init__(self, descriptor):
                self.stream = real_scandir(descriptor)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.stream.close()

            def __next__(self):
                return Entry(next(self.stream))

        rows = []
        stats = ScanStats(str(self.root), "python", 1)
        with patch("storage_audit.walker.os.scandir", Entries):
            scan_python(str(self.root), 1, rows.append, stats, one_file_system=True)
        self.assertEqual(len(rows), 162)
        self.assertEqual(stats.dirs_seen, 161)
        self.assertEqual(stats.files_seen, 1)
        self.assertEqual(stats.errors_count, 160)
        self.assertEqual(len(stats.sample_errors), 50)

    def test_never_write_into_scan_and_sanitize_bad_utf8(self):
        output = self.root / "scan.csv"
        self.cli("walk", self.root, "-o", output, "--engine", "python", code=1)
        self.assertFalse(output.exists())
        if sys.platform == "darwin":
            # APFS rejects filenames with malformed UTF-8 byte sequences.
            from storage_audit.walker import utf8
            self.assertEqual(utf8(os.fsdecode(b"bad\xff")), "bad\ufffd")
        else:
            filename = os.fsencode(self.root) + b"/bad\xff"
            descriptor = os.open(filename, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(descriptor)
            output = self.work / "replacement.csv"
            self.cli("walk", self.root, "-o", output, "--engine", "python")
            self.assertIn("bad\ufffd", output.read_text())

    def test_pwalk_wrapper_and_verified_compile_limit(self):
        source = self.work / "native.csv"
        (self.root / "a.md").write_bytes(b"test")
        self.cli("walk", self.root, "-o", source, "--engine", "python")
        tool = self.work / "pwalk"
        tool.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = --help ]; then printf '\\055\\055threads N\\n'; exit; fi\n"
            "test \"$1\" = --header && test \"$2\" = --threads && test \"$3\" = 5 || exit 5\n"
            "cat \"$PWALK_TEST_SOURCE\"\n"
            "printf 'Permission denied: sample\\n' >&2\n",
            encoding="utf-8",
        )
        tool.chmod(0o755)
        output = self.work / "pwalk.csv.gz"
        self.cli("walk", self.root, "--engine", "pwalk", "--threads", "5", "-o", output, env={
            "PATH": str(self.work) + os.pathsep + os.environ["PATH"],
            "PWALK_TEST_SOURCE": str(source),
        })
        self.assertEqual(load_csv(source), load_csv(output))
        meta = json.loads(Path(f"{output}.meta.json").read_text())
        self.assertEqual((meta["engine"], meta["threads"], meta["errors_count"]), ("pwalk", 5, 1))

        tool.write_text("#!/bin/sh\nexit 0\n")
        self.assertIsNone(pwalk_plan(str(tool), 16))
        manifest = self.work / "pwalk.cpfs-audit-threads"
        manifest.write_text("16 " + hashlib.sha256(tool.read_bytes()).hexdigest())
        self.assertEqual(pwalk_plan(str(tool), 32), ([str(tool), "--header"], 16))
        self.assertIsNone(pwalk_plan(str(tool), 8))

    def test_pwalk_stamp_prefers_current_name_and_falls_back_to_legacy(self):
        tool = self.work / "pwalk"
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
        digest = hashlib.sha256(tool.read_bytes()).hexdigest()
        current = self.work / "pwalk.storage-audit-threads"
        legacy = self.work / "pwalk.cpfs-audit-threads"
        argv = [str(tool), "--header"]

        legacy.write_text(f"8 {digest}\n")
        self.assertEqual(pwalk_plan(str(tool), 32), (argv, 8))
        current.write_text(f"16 {digest}\n")
        self.assertEqual(pwalk_plan(str(tool), 32), (argv, 16))
        self.assertIsNone(pwalk_plan(str(tool), 8))
        legacy.unlink()
        self.assertEqual(pwalk_plan(str(tool), 32), (argv, 16))
        current.write_text("16 invalid-digest\n")
        self.assertIsNone(pwalk_plan(str(tool), 32))

    def test_pwalk_plan_checks_native_one_file_system(self):
        tool = self.work / "pwalk"
        tool.write_text("#!/bin/sh\nexit 0\n")
        binary = str(tool)
        manifest = self.work / "pwalk.storage-audit-threads"
        for stamped in (False, True):
            if stamped:
                manifest.write_text(f"8 {hashlib.sha256(tool.read_bytes()).hexdigest()}\n")
            argv = [binary, "--header"]
            if not stamped:
                argv.extend(("--threads", "16"))
            for flag in ("--one-file-system", "--no-one-file-system"):
                with self.subTest(stamped=stamped, flag=flag), patch(
                    "storage_audit.walker.subprocess.run",
                    return_value=SimpleNamespace(stdout="--threads N", stderr=flag),
                ) as help_run:
                    plan = pwalk_plan(binary, 16, one_file_system=True)
                    if flag == "--one-file-system":
                        self.assertEqual(plan, (argv + [flag], 8 if stamped else 16))
                    else:
                        self.assertIsNone(plan)
                    help_run.assert_called_once_with(
                        [binary, "--help"], capture_output=True, text=True, errors="replace",
                        timeout=5, shell=False,
                    )

    def test_pwalk_plan_handles_help_probe_errors(self):
        binary = str(self.work / "pwalk")
        for error in (OSError("cannot launch pwalk"), subprocess.TimeoutExpired([binary, "--help"], 5)):
            with self.subTest(error=error), patch("storage_audit.walker.subprocess.run", side_effect=error):
                self.assertIsNone(pwalk_plan(binary, 16, one_file_system=True))

    def test_walk_uses_native_pwalk_one_file_system(self):
        source = self.work / "native.csv"
        (self.root / "a.md").touch()
        self.cli("walk", self.root, "--engine", "python", "-o", source)
        tool = self.work / "pwalk"
        tool.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = --help ]; then printf "%s\\n" --one-file-system; exit; fi\n'
            'test "$#" = 3 && test "$1" = --header && test "$2" = --one-file-system || exit 5\n'
            'cat "$PWALK_TEST_SOURCE"\n',
            encoding="utf-8",
        )
        tool.chmod(0o755)
        digest = hashlib.sha256(tool.read_bytes()).hexdigest()
        (self.work / "pwalk.storage-audit-threads").write_text(f"16 {digest}\n")
        output = self.work / "pwalk.csv"
        cpfs = Mount("cpfs:/", str(self.root), "fuse.aliyun-alinas-efc")
        with (
            patch("storage_audit.cli.shutil.which", return_value=str(tool)),
            patch.dict(os.environ, {"PWALK_TEST_SOURCE": str(source)}),
        ):
            code, _, stderr = self.mocked_cli(
                [cpfs], "walk", self.root, "--one-file-system", "--threads", "16", "-o", output,
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(load_csv(source), load_csv(output))
        meta = json.loads(Path(f"{output}.meta.json").read_text())
        self.assertEqual((meta["engine"], meta["threads"]), ("pwalk", 16))

    def test_walk_one_file_system_reports_python_fallback_reasons(self):
        ignored = self.root / "ignored"
        ignored.mkdir()
        blocked = Mount("bucket", str(ignored), "fuse.ossfs2")
        overlay = Mount("overlay", str(self.root), "overlay")
        exclude_file = self.work / "excludes.txt"
        exclude_file.write_text("ignored/\n")
        tool = self.work / "pwalk"
        output = self.work / "scan.csv"
        for flags, mounts, help_text, reason in (
            (("--exclude", "ignored/"), [], "--threads N --one-file-system", "排除模式"),
            (("--exclude-file", exclude_file), [], "--threads N --one-file-system", "排除模式"),
            ((), [blocked], "--threads N --one-file-system", "受阻的嵌套对象 FUSE 挂载点"),
            ((), [overlay], "--threads N --one-file-system", "st_dev 可能不同"),
            ((), [], "--threads N", "无法确认 pwalk 支持 --one-file-system"),
            ((), [], "--one-file-system", "pwalk 的并发上限"),
        ):
            with self.subTest(flags=flags, mounts=mounts, help_text=help_text):
                tool.write_text(
                    '#!/bin/sh\n'
                    'test "$1" = --help || exit 5\n'
                    f"printf '%s\\n' '{help_text}'\n",
                    encoding="utf-8",
                )
                tool.chmod(0o755)
                with patch("storage_audit.cli.shutil.which", return_value=str(tool)):
                    code, _, stderr = self.mocked_cli(
                        mounts, "walk", self.root, "--one-file-system", "--threads", "16", "-o", output, *flags,
                    )
                self.assertEqual(code, 0, stderr)
                self.assertIn(reason, stderr)
                meta = json.loads(Path(f"{output}.meta.json").read_text())
                self.assertEqual(meta["engine"], "python")
                expected_paths = {str(self.root)}
                if not (flags or any(m.blocked for m in mounts)):
                    expected_paths.add(str(ignored))
                self.assertEqual({row["filename"] for row in load_csv(output)[1]}, expected_paths)

    def test_uid_passwd_and_signed_system_ids(self):
        passwd = self.work / "passwd"
        passwd.write_text("owner:x:42:20:Private:/home/owner:/bin/sh\nnobody:*:-2:-2::/:/bin/sh\n")
        self.assertEqual(load_uid_map(passwd), {"uids": {"42": "owner", "4294967294": "nobody"}, "gids": {}})
        self.assertTrue(all(key.isdecimal() for group in capture_uid_map().values() for key in group))


class GduTests(LocalFixture):
    def test_gdu_directory_stats_and_disk_rules(self):
        source = self.exported()
        output = self.work / "converted.csv.gz"
        self.cli("convert-gdu", source, "-o", output)
        header, data = load_csv(output)
        self.assertEqual(header, SCHEMA)
        rows = {row["filename"]: row for row in data}
        root = "/exports/audit"
        self.assertEqual((rows[root]["directory-depth"], rows[root]["st_size"]), ("0", "0"))
        cold = rows[f"{root}/cold"]
        self.assertEqual((cold["st_mode"], cold["st_size"], cold["pw_fcount"], cold["pw_dirsum"]),
                         ("0040755", "4096", "3", "2050"))
        file = rows[f"{root}/cold/z.BIN"]
        self.assertEqual((file["fileExtension"], file["st_mode"], file["st_size"], file["st_blocks"],
                          file["parent-inode"], file["st_dev"]), ("bin", "0100644", "1025", "2", "91", "41"))
        self.assertEqual(rows[f"{root}/fresh.txt"]["st_blocks"], "3")
        self.assertEqual(rows[f"{root}/cold/link"]["st_mode"], "0120777")
        self.assertEqual(rows[f"{root}/.gitignore"]["fileExtension"], "")
        meta = json.loads(Path(f"{output}.meta.json").read_text())
        self.assertEqual((meta["errors_count"], meta["files_seen"], meta["dirs_seen"]), (1, 4, 3))
        self.assertEqual(meta["sample_errors"], [{"path": f"{root}/unreadable", "error": "read_error"}])

    def test_nesting_beyond_python_recursion_limit(self):
        source = self.work / "deep.json"
        levels = 1050
        source.write_text('[1,0,{},[{"name":"."},' + '[{"name":"a"},' * levels
                          + '{"name":"leaf","asize":8}' + ']' * (levels + 2))
        output = self.work / "deep.csv"
        self.cli("convert-gdu", source, "-o", output)
        header, rows = load_csv(output)
        self.assertEqual(header, SCHEMA)
        self.assertEqual(rows[0]["directory-depth"], str(levels + 1))
        self.assertEqual(rows[0]["st_size"], "8")
        self.assertEqual(len(rows), levels + 2)

    def test_invalid_export_does_not_publish_csv(self):
        source = self.work / "bad.json"
        source.write_text('[1,0,{},[{"name":"."},{"name":"leaf","asize":8}], "extra"]')
        output = self.work / "existing.csv"
        output.write_text("keep")
        self.cli("convert-gdu", source, "-o", output, code=1)
        self.assertEqual(output.read_text(), "keep")


@unittest.skipUnless(DUCKDB, "real DuckDB CLI is required")
class ArchiveTests(LocalFixture):
    def setUp(self):
        super().setUp()
        self.stage = self.work / "local stage"
        self.dest = self.work / "archive's destination"
        self.limit = 256 * 1024

    def test_parse_size(self):
        cases = {"4G": 4 * 1024**3, "4GiB": 4 * 1024**3, "512M": 512 * 1024**2,
                 "512MiB": 512 * 1024**2, "1024K": 1024**2, "1048576": 1024**2,
                 "1KiB": 1024, "2tib": 2 * 1024**4, " 1 ": 1}
        for spec, expected in cases.items():
            with self.subTest(spec=spec):
                self.assertEqual(archiver.parse_size(spec), expected)
        for spec in ("", "0", "0K", "-4G", "+1", "1.5G", "1GB", "1P", "1 GiB", "foo"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                archiver.parse_size(spec)

    def make_tree(self):
        nested = self.root / "nested"
        nested.mkdir()
        (nested / "empty").mkdir()
        payload = os.urandom(700 * 1024)
        (nested / "binary").write_bytes(payload)
        (self.root / "text").write_bytes(b"archive fixture\n")
        (self.root / "link").symlink_to("nested/binary")
        return payload

    def archive(self, *args, **kwargs):
        return self.cli("archive", self.root, "-o", self.dest, "--stage-dir", self.stage,
                        "--shard-size", "256KiB", "--json", *args, **kwargs)

    def round_trip(self, compress):
        payload = self.make_tree()
        run = self.archive("--compress", compress, env={"TAR_OPTIONS": "--remove-files"})
        manifest = json.loads(run.stdout)
        self.assertEqual(manifest, json.loads((self.dest / "MANIFEST.json").read_text()))
        self.assertEqual(manifest["source_path"], str(self.root))
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["compress"], compress)
        self.assertEqual(manifest["shard_size_bytes"], self.limit)
        self.assertTrue(manifest["verified"])
        self.assertEqual(list(self.stage.iterdir()), [])
        self.assertGreaterEqual(manifest["shard_count"], 3)
        basename = "archive.tar" if compress == "none" else "archive.tar.gz"
        self.assertEqual(manifest["archive_basename"], basename)
        self.assertEqual(len(manifest["shards"]), manifest["shard_count"])
        sums, total, files = [], 0, []
        for index, shard in enumerate(manifest["shards"]):
            name = f"{basename}.part-{index:04d}"
            path = self.dest / name
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            self.assertEqual(shard, {"name": name, "bytes": len(data), "sha256": digest, "verified": True})
            if index < manifest["shard_count"] - 1:
                self.assertEqual(len(data), self.limit)
            else:
                self.assertTrue(0 < len(data) <= self.limit)
            sums.append(f"{digest}  {name}\n")
            total += len(data)
            files.append(name)
        self.assertEqual((self.dest / "SHA256SUMS").read_text(), "".join(sums))
        self.assertEqual(manifest["total_archive_bytes"], total)
        self.assertEqual(set(path.name for path in self.dest.iterdir()),
                         set(files) | {"MANIFEST.json", "SHA256SUMS"})
        self.assertIn("已写入并校验通过", run.stderr)
        check = json.loads(self.cli("verify-archive", self.dest, "--json").stdout)
        self.assertTrue(check["ok"])
        self.assertEqual(check["shard_count"], manifest["shard_count"])
        self.assertEqual(check["verified_shards"], manifest["shard_count"])
        self.assertEqual(check["total_bytes"], total)
        self.assertEqual(check["errors"], [])
        self.assertEqual(check["manifest_sha256"],
                         hashlib.sha256((self.dest / "MANIFEST.json").read_bytes()).hexdigest())
        self.assertEqual(check["sha256sums_sha256"],
                         hashlib.sha256((self.dest / "SHA256SUMS").read_bytes()).hexdigest())
        self.assertFalse(mapping.default_tombstone_path(self.root).exists())

        restore = self.work / "restore"
        restore.mkdir()
        with ExitStack() as stack:
            cat = stack.enter_context(subprocess.Popen(
                ["cat", *files], cwd=self.dest, stdout=subprocess.PIPE, shell=False,
            ))
            stream = cat.stdout
            if compress != "none":
                decoder = stack.enter_context(subprocess.Popen(
                    ["gzip", "-dc"], stdin=stream, stdout=subprocess.PIPE, shell=False,
                ))
                stream.close()
                stream = decoder.stdout
            untar = subprocess.run(
                ["tar", "-xf", "-", "-C", str(restore)], stdin=stream, capture_output=True, shell=False,
            )
            stream.close()
            self.assertEqual(untar.returncode, 0, untar.stderr)
            if compress != "none":
                self.assertEqual(decoder.wait(), 0)
            self.assertEqual(cat.wait(), 0)
        restored = restore / self.root.name
        self.assertEqual((restored / "nested" / "binary").read_bytes(), payload)
        self.assertEqual((restored / "text").read_bytes(), (self.root / "text").read_bytes())
        self.assertTrue((restored / "nested" / "empty").is_dir())
        self.assertEqual(os.readlink(restored / "link"), os.readlink(self.root / "link"))
        self.assertEqual((self.root / "nested" / "binary").read_bytes(), payload)

    def test_uncompressed_round_trip(self):
        self.round_trip("none")

    @unittest.skipUnless(shutil.which("gzip"), "gzip is required for the command-line restore test")
    def test_gzip_round_trip(self):
        self.round_trip("gzip")

    def test_gzip_fallback_and_manifest_readback(self):
        self.make_tree()
        which = shutil.which

        with patch("storage_audit.archiver.shutil.which",
                   side_effect=lambda name: None if name == "gzip" else which(name)), \
                redirect_stderr(io.StringIO()):
            manifest = archiver.archive_directory(self.root, self.dest, self.limit,
                                                   compress="gzip", stage_dir=self.stage)
        compressed = b"".join((self.dest / shard["name"]).read_bytes()
                              for shard in manifest["shards"])
        self.assertIn(b"archive fixture\n", gzip.decompress(compressed))
        self.assertTrue(archiver.verify_archive(self.dest)["ok"])

        check_digest = archiver._check_digest

        def reject_manifest(path, expected):
            if path.name in ("SHA256SUMS", "MANIFEST.json"):
                self.assertEqual(list(self.stage.glob("archive-*/*")), [])
            if path.name == "MANIFEST.json":
                raise RuntimeError("MANIFEST.json 回读校验失败")
            check_digest(path, expected)

        with patch("storage_audit.archiver._check_digest", side_effect=reject_manifest), \
                redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "MANIFEST.json.*回读校验失败"):
                archiver.archive_directory(self.root, self.dest, 1024**2, stage_dir=self.stage, force=True)
        self.assertFalse((self.dest / "MANIFEST.json").exists())
        self.assertFalse(archiver.verify_archive(self.dest)["ok"])
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_pigz_requires_binary_and_passes_thread_count(self):
        with patch("storage_audit.archiver.shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "找不到 pigz"):
                archiver._compressor("pigz", 3)
        with patch("storage_audit.archiver.shutil.which", return_value="/tools/pigz"):
            self.assertEqual(archiver._compressor("pigz", 3), ["/tools/pigz", "-1", "-p", "3", "-c"])

    def test_tampered_shard_and_checksum_list(self):
        self.make_tree()
        manifest = json.loads(self.archive().stdout)
        name = manifest["shards"][1]["name"]
        shard = self.dest / name
        data = shard.read_bytes()
        shard.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        check = json.loads(self.cli("verify-archive", self.dest, "--json", code=1).stdout)
        self.assertFalse(check["ok"])
        self.assertEqual(check["verified_shards"], manifest["shard_count"] - 1)
        self.assertEqual(len(check["errors"]), 1)
        self.assertIn(name, check["errors"][0])
        shard.write_bytes(data)
        sums = self.dest / "SHA256SUMS"
        lines = sums.read_text().splitlines(keepends=True)
        lines[1] = ("0" if lines[1][0] != "0" else "1") + lines[1][1:]
        sums.write_text("".join(lines))
        check = self.cli("verify-archive", self.dest, code=1)
        self.assertIn(name, check.stderr)
        self.assertIn("SHA256SUMS", check.stderr)

    def test_path_guards_and_dry_run(self):
        self.stage.mkdir()
        mounts = [Mount("ossfs2", str(self.stage), "fuse.ossfs2")]
        args = ("archive", self.root, "-o", self.dest, "--stage-dir", self.stage,
                "--shard-size", "256K", "--dry-run")
        code, _, err = self.mocked_cli(mounts, *args)
        self.assertEqual(code, 1)
        self.assertIn("暂存目录", err)
        self.assertIn("fuse.ossfs2", err)
        self.assertFalse(self.dest.exists())
        alias = self.work / "linked source"
        alias.symlink_to(self.root, target_is_directory=True)
        for unsafe in (alias / "output", self.work, self.root):
            with self.subTest(unsafe=unsafe):
                failed = self.cli("archive", self.root, "-o", unsafe, "--dry-run", code=1)
                self.assertIn("重叠", failed.stderr)
        for unsafe in (self.root / "stage", self.dest / "stage"):
            with self.subTest(unsafe=unsafe), self.assertRaisesRegex(ValueError, "暂存目录.*重叠"):
                archiver.archive_directory(self.root, self.dest, stage_dir=unsafe, dry_run=True)
        plan = json.loads(self.archive("--dry-run").stdout)
        self.assertTrue(plan["source_exists"])
        self.assertEqual(plan["pipeline"], "tar")
        self.assertEqual(plan["stage_dir"], str(self.stage))
        self.assertEqual(plan["shard_size_bytes"], self.limit)
        self.assertGreater(plan["stage_free_bytes"], 0)
        self.assertIn("dest_mount", plan)
        self.assertEqual(list(self.stage.iterdir()), [])
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_insufficient_stage_space(self):
        with patch("storage_audit.archiver.shutil.disk_usage", return_value=SimpleNamespace(free=1)):
            plan = archiver.archive_directory(self.root, self.dest, self.limit,
                                               stage_dir=self.stage, dry_run=True)
            self.assertEqual(plan["stage_free_bytes"], 1)
            self.assertIn("暂存空间不足", plan["warnings"][0])
            with self.assertRaisesRegex(ValueError, "暂存空间不足"):
                archiver.archive_directory(self.root, self.dest, self.limit, stage_dir=self.stage)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_force_replaces_stale_parts_and_no_verify_still_supports_verification(self):
        self.make_tree()
        original = json.loads(self.archive().stdout)
        manifest = self.dest / "MANIFEST.json"
        original_bytes = manifest.read_bytes()
        refused = self.archive(code=1)
        self.assertIn(manifest.name, refused.stderr)
        self.assertEqual(manifest.read_bytes(), original_bytes)
        lock = self.dest / ".cpfs_archive.lock"
        lock.write_text("another writer\n")
        self.assertIn("归档锁", self.archive("--force", code=1).stderr)
        self.assertEqual(manifest.read_bytes(), original_bytes)
        self.assertEqual(lock.read_text(), "another writer\n")
        lock.unlink()
        revised = json.loads(self.archive("--force", "--no-verify", "--shard-size", "1MiB").stdout)
        self.assertFalse(revised["verified"])
        self.assertEqual(revised["shard_count"], 1)
        self.assertFalse(revised["shards"][0]["verified"])
        self.assertFalse((self.dest / original["shards"][-1]["name"]).exists())
        self.cli("verify-archive", self.dest)

    def test_failed_readback_stops_before_next_shard_and_cleans_stage(self):
        self.make_tree()
        digest = archiver._digest

        def corrupt(path):
            if path.parent == self.dest:
                local_parts = list(self.stage.glob("*/*.part-*"))
                self.assertEqual([local.name for local in local_parts], [path.name])
                return 0, "0" * 64
            return digest(path)

        with patch("storage_audit.archiver._digest", side_effect=corrupt):
            with self.assertRaisesRegex(RuntimeError, "archive.tar.part-0000.*回读校验失败"):
                archiver.archive_directory(self.root, self.dest, self.limit, stage_dir=self.stage)
        self.assertEqual(list(self.stage.iterdir()), [])
        self.assertEqual(sorted(path.name for path in self.dest.iterdir()), ["archive.tar.part-0000"])

    def test_failed_producer_captures_bounded_stderr_and_writes_no_manifest(self):
        fake_tar = self.work / "tar"
        fake_tar.write_text("#!/bin/sh\nprintf 'stream bytes'\n"
                            "head -c 32768 /dev/zero | tr '\\000' X >&2\n"
                            "echo 'tar fixture failed' >&2\nexit 7\n")
        fake_tar.chmod(0o755)
        path = str(self.work) + os.pathsep + os.environ["PATH"]
        failed = self.archive(code=1, env={"PATH": path})
        self.assertIn("tar 退出码 7", failed.stderr)
        self.assertIn("tar fixture failed", failed.stderr)
        self.assertLess(len(failed.stderr), 8700)
        self.assertFalse((self.dest / "MANIFEST.json").exists())
        self.assertFalse((self.dest / "SHA256SUMS").exists())
        self.assertEqual(list(self.stage.iterdir()), [])


class MappingTests(LocalFixture):
    def setUp(self):
        super().setUp()
        self.dest = self.work / "archive"
        self.index = self.work / "index"
        self.tombstone = mapping.default_tombstone_path(self.root)
        self.stage = self.work / "stage"
        self.uri = "oss://example-bucket/archive"
        (self.root / "nested").mkdir()
        (self.root / "nested" / "payload").write_bytes(b"archive fixture")
        self.external = self.work / "external"
        self.external.mkdir()
        (self.external / "keep").write_text("outside source", encoding="utf-8")
        (self.root / "external-link").symlink_to(self.external)
        (self.root / "nested" / "external-link").symlink_to(self.external)
        (self.root / "broken-link").symlink_to("missing")

    def archive(self, *args):
        process = self.cli("archive", self.root, "-o", self.dest, "--stage-dir", self.stage,
                           "--shard-size", "64KiB", "--dest-uri", self.uri, "--json", *args)
        return json.loads(process.stdout)

    def tombstone_record(self, path=None):
        text = (path or self.tombstone).read_text(encoding="utf-8")
        return json.loads(text.split("```json\n", 1)[1].split("\n```", 1)[0])

    def index_records(self, index=None):
        text = ((index or self.index) / mapping.INDEX_JSONL).read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]

    def test_record_mapping_cli_and_upsert(self):
        original = self.archive()
        self.assertEqual(original["dest_uri"], self.uri)
        custom = self.work / "markers" / "where.md"
        indexes = (self.index, self.work / "other index")
        args = ("record-mapping", self.dest, "--tombstone", custom,
                "--index-dir", indexes[0], "--index-dir", indexes[1], "--json")
        receipt = json.loads(self.cli(*args).stdout)
        record = receipt["record"]
        self.assertEqual(record["source_path"], str(self.root))
        self.assertEqual(record["archive_dir"], str(self.dest))
        self.assertEqual(record["dest_uri"], self.uri)
        self.assertTrue(record["verify_ok"])
        self.assertEqual(record["source_status"], "retained")
        self.assertEqual(self.tombstone_record(custom), record)
        self.assertEqual(receipt["reverse_manifest_path"], str(self.dest / "MANIFEST.json"))
        self.assertEqual(len(receipt["index_files"]), 4)
        for index in indexes:
            self.assertEqual(self.index_records(index), [record])
            summary = (index / mapping.INDEX_MD).read_text(encoding="utf-8")
            for value in (self.uri, str(self.root), str(self.dest), "retained"):
                self.assertIn(value, summary)

        # Give the existing entry a distinct timestamp and add an unrelated archive.
        unrelated = dict(record, archive_dir="/older/archive", archived_at="2000-01-01T00:00:00+00:00")
        for index in indexes:
            prior = dict(record, recorded_at="2001-01-01T00:00:00+00:00")
            (index / mapping.INDEX_JSONL).write_text(
                json.dumps(prior) + "\n\n" + json.dumps(unrelated) + "\n", encoding="utf-8",
            )
        changed = json.loads(self.cli(*args, "--source-status", "deleted", "--skip-verify",
                                      "--dest-uri", "oss://other/archive").stdout)["record"]
        self.assertEqual(self.tombstone_record(custom), changed)
        self.assertFalse(changed["verify_ok"])
        self.assertEqual(changed["source_status"], "deleted")
        self.assertEqual(changed["dest_uri"], "oss://other/archive")
        for index in indexes:
            self.assertEqual(self.index_records(index), [
                unrelated, dict(changed, recorded_at="2001-01-01T00:00:00+00:00"),
            ])

    def test_object_fuse_uses_sequential_write_and_checks_readback(self):
        self.archive()
        mount = Mount("ossfs2", str(self.work), "fuse.ossfs2")
        with patch.object(mapping, "inspect_mount", return_value=mount), \
                patch.object(mapping.os, "replace", side_effect=AssertionError("FUSE rename")):
            receipt = mapping.record_bidirectional_mapping(self.dest, index_dirs=(self.index,))
            mapping.record_bidirectional_mapping(self.dest, index_dirs=(self.index,), source_status="deleting")
        self.assertTrue(receipt["ok"])
        self.assertEqual(self.tombstone_record()["source_status"], "deleting")
        self.assertEqual(self.index_records()[0]["source_status"], "deleting")
        self.assertFalse((self.index / mapping.INDEX_LOCK).exists())
        path = self.work / "bad-readback"
        with patch.object(mapping, "inspect_mount", return_value=mount), \
                patch.object(Path, "read_bytes", return_value=b"wrong"):
            with self.assertRaisesRegex(RuntimeError, "回读校验失败"):
                mapping._write_verified(path, b"right")
        self.assertEqual(path.read_bytes(), b"right")

    def test_archive_cli_records_mapping_only_when_opted_in_and_verified(self):
        manifest = self.archive("--index-dir", self.index, "--write-tombstone")
        self.assertEqual(manifest["dest_uri"], self.uri)
        record = self.tombstone_record()
        self.assertEqual(record["source_path"], manifest["source_path"])
        self.assertEqual(self.index_records(), [record])
        self.assertTrue(record["verify_ok"])
        self.tombstone.unlink()
        shutil.rmtree(self.index)
        self.archive("--force", "--index-dir", self.index, "--no-verify", "--write-tombstone")
        self.assertFalse(self.tombstone.exists())
        self.assertFalse(self.index.exists())
        self.archive("--force", "--index-dir", self.index)
        self.assertFalse(self.tombstone.exists())
        self.assertIsNone(self.index_records()[0]["tombstone_path"])

    def test_purge_requires_authorization_and_a_forward_target(self):
        self.archive()
        rejected = self.cli("purge-verified", self.dest, code=1)
        self.assertIn("--yes-delete-source", rejected.stderr)
        rejected = self.cli("purge-verified", self.dest, "--yes-delete-source", "--no-tombstone", code=1)
        self.assertIn("双向映射", rejected.stderr)
        self.assertTrue(self.root.is_dir())
        self.assertFalse(self.tombstone.exists())

    def test_purge_rejects_invalid_receipts_and_tampered_shards(self):
        manifest = self.archive()
        receipt = archiver.verify_archive(self.dest)
        saved = self.work / "verify.json"
        args = ("purge-verified", self.dest, "--yes-delete-source", "--verify-json", saved)
        for field, value in (
            ("ok", False), ("errors", ["failure"]), ("archive_dir", str(self.work)),
            ("shard_count", 3), ("verified_shards", 0), ("total_bytes", 0),
            ("manifest_sha256", "0" * 64), ("sha256sums_sha256", "0" * 64),
        ):
            with self.subTest(field=field):
                saved.write_text(json.dumps(dict(receipt, **{field: value})), encoding="utf-8")
                self.cli(*args, code=1)
                self.assertTrue(self.root.is_dir())
                self.assertFalse(self.tombstone.exists())
        saved.write_text(json.dumps(receipt), encoding="utf-8")
        shard = self.dest / manifest["shards"][0]["name"]
        original = shard.read_bytes()
        shard.write_bytes(original + b"x")
        self.assertIn("大小", self.cli(*args, code=1).stderr)
        shard.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        self.cli("purge-verified", self.dest, "--yes-delete-source", code=1)
        self.assertTrue(self.root.is_dir())
        self.assertFalse(self.tombstone.exists())

    def test_purge_rejects_mounts_and_overlapping_paths(self):
        self.archive()
        with patch.object(mapping.os.path, "ismount", side_effect=lambda path: path == str(self.root)):
            with self.assertRaisesRegex(ValueError, "挂载点"):
                mapping.purge_verified_source(self.dest, yes_delete_source=True)
        with patch.object(mapping, "read_mounts", return_value=[
            Mount("mount", str(self.root / "nested"), "ext4"),
        ]):
            with self.assertRaisesRegex(ValueError, "挂载点"):
                mapping.purge_verified_source(self.dest, yes_delete_source=True)
        for path in (self.root / "index", self.root):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "重叠"):
                    mapping.purge_verified_source(self.dest, yes_delete_source=True, index_dirs=(path,))
        ancestor_preview = mapping.purge_verified_source(self.dest, yes_delete_source=True,
                                                         index_dirs=(self.work,), dry_run=True)
        self.assertTrue(ancestor_preview["dry_run"])
        with self.assertRaisesRegex(ValueError, "存根路径"):
            mapping.record_bidirectional_mapping(self.dest, tombstone_path=self.root / "marker.md")
        with self.assertRaisesRegex(ValueError, "存根路径"):
            mapping.purge_verified_source(self.dest, yes_delete_source=True,
                                          tombstone_path=self.dest / "MANIFEST.json")
        inside = self.root / "archive"
        self.dest.rename(inside)
        with self.assertRaisesRegex(ValueError, "重叠"):
            mapping.purge_verified_source(inside, yes_delete_source=True)
        self.assertFalse(self.tombstone.exists())
        self.assertTrue(self.root.is_dir())

    def test_purge_dry_run_does_not_write_or_delete(self):
        self.archive()
        args = ("purge-verified", self.dest, "--index-dir", self.index, "--dry-run", "--json")
        preview = json.loads(self.cli(*args).stdout)
        self.assertTrue(preview["dry_run"])
        self.assertTrue(preview["verify_ok"])
        self.assertEqual(preview["would_delete"], str(self.root))
        self.assertEqual(preview["tombstone_path"], str(self.tombstone))
        self.assertEqual(preview["index_dirs"], [str(self.index)])
        self.assertTrue(self.root.is_dir())
        self.assertFalse(self.tombstone.exists())
        self.assertFalse(self.index.exists())

    def test_purge_rejects_symlink_at_manifest_source_path(self):
        self.archive()
        relocated = self.work / "relocated"
        self.root.rename(relocated)
        self.root.symlink_to(relocated)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            mapping.purge_verified_source(self.dest, yes_delete_source=True)
        self.assertTrue(self.root.is_symlink())
        self.assertTrue((relocated / "nested" / "payload").is_file())
        self.assertFalse(self.tombstone.exists())

    def test_purge_stops_if_mapping_write_fails(self):
        self.archive()
        write_verified = mapping._write_verified

        def fail_index_summary(path, data):
            if path.name == mapping.INDEX_MD:
                raise RuntimeError("readback failed")
            write_verified(path, data)

        with patch.object(mapping, "_write_verified", side_effect=fail_index_summary), \
                patch.object(mapping, "_remove_child") as remove:
            with self.assertRaisesRegex(RuntimeError, "readback failed"):
                mapping.purge_verified_source(self.dest, yes_delete_source=True, index_dirs=(self.index,))
            remove.assert_not_called()
        self.assertTrue(self.root.is_dir())
        self.assertFalse((self.index / mapping.INDEX_LOCK).exists())

    def test_purge_live_checks_mapping_before_removing_children(self):
        self.archive()
        other = self.work / "second index"
        indexes = (self.index, other)
        remove = mapping._remove_child

        def check_before_remove(path):
            self.assertEqual(self.tombstone_record()["source_status"], "deleting")
            for index in indexes:
                self.assertEqual(self.index_records(index)[0]["source_status"], "deleting")
                self.assertIn("deleting", (index / mapping.INDEX_MD).read_text(encoding="utf-8"))
            remove(path)

        with patch.object(mapping, "_remove_child", side_effect=check_before_remove) as removed:
            receipt = mapping.purge_verified_source(self.dest, yes_delete_source=True, index_dirs=indexes)
            self.assertEqual(removed.call_count, 3)
        self.assertEqual(self.tombstone_record()["source_status"], "deleted")
        self.assertEqual(self.tombstone_record()["source_deleted_at"], receipt["source_deleted_at"])
        self.check_deleted(receipt, indexes)

    def check_deleted(self, receipt, indexes):
        self.assertTrue(receipt["ok"])
        self.assertTrue(receipt["deleted"])
        self.assertEqual(receipt["dest_uri"], self.uri)
        self.assertFalse(self.root.exists())
        self.assertEqual((self.external / "keep").read_text(encoding="utf-8"), "outside source")
        for index in indexes:
            record, = self.index_records(index)
            self.assertEqual(record["source_status"], "deleted")
            self.assertEqual(record["source_deleted_at"], receipt["source_deleted_at"])
            self.assertEqual(record["manifest_sha256"], receipt["manifest_sha256"])
            summary = (index / mapping.INDEX_MD).read_text(encoding="utf-8")
            self.assertIn("deleted", summary)
            self.assertIn(receipt["source_deleted_at"], summary)

    def test_purge_receipt_fast_path_through_cli(self):
        self.archive()
        saved = self.work / "verify.json"
        saved.write_text(self.cli("verify-archive", self.dest, "--json").stdout, encoding="utf-8")
        args = list(map(str, ("purge-verified", self.dest, "--yes-delete-source", "--no-tombstone",
                              "--index-dir", self.index, "--verify-json", saved, "--workers", 2, "--json")))
        out = io.StringIO()
        with patch.object(mapping, "verify_archive", side_effect=AssertionError("unexpected live verify")), \
                redirect_stdout(out):
            self.assertEqual(main(args), 0)
        self.assertFalse(self.tombstone.exists())
        self.check_deleted(json.loads(out.getvalue()), (self.index,))

    def test_receipt_without_hashes_and_hashes_for_unreadable_metadata(self):
        self.archive()
        receipt = archiver.verify_archive(self.dest)
        del receipt["manifest_sha256"], receipt["sha256sums_sha256"]
        saved = self.work / "legacy.json"
        saved.write_text(json.dumps(receipt), encoding="utf-8")
        self.assertEqual(mapping.validate_archive_receipt(self.dest, saved)["verify_receipt"], receipt)
        (self.dest / "SHA256SUMS").unlink()
        check = archiver.verify_archive(self.dest)
        self.assertFalse(check["ok"])
        self.assertIsNotNone(check["manifest_sha256"])
        self.assertIsNone(check["sha256sums_sha256"])

    def test_purge_with_receipt_stored_in_source_directory(self):
        self.archive()
        saved = self.root / "verify.json"
        saved.write_text(json.dumps(archiver.verify_archive(self.dest)), encoding="utf-8")
        receipt = mapping.purge_verified_source(self.dest, yes_delete_source=True, verify_json=saved)
        self.assertEqual(self.tombstone_record()["source_deleted_at"], receipt["source_deleted_at"])
        self.check_deleted(receipt, ())


class DuckDBTests(LocalFixture):
    def report(self, command, source, output, *args):
        self.cli(command, source, "-o", output, "--now", NOW, "--duckdb-bin", DUCKDB, *args)
        return json.loads((output / "summary.json").read_text())

    def test_cpfs_full_report_hardlinks_depth_ages_sizes_and_users(self):
        for relative in ("archive/run", "mirror/run", "active/job", "empty"):
            (self.root / relative).mkdir(parents=True, exist_ok=True)
        archive = self.root / "archive/run/weights.SAFETENSORS"
        hot = self.root / "active/job/chunk.Parquet"
        zero = self.root / "active/job/zero"
        root_file = self.root / ".gitignore"
        files = [(archive, 131072, 145, 145), (hot, 4096, 2, 31), (zero, 0, 2, 2), (root_file, 6, 2, 2)]
        for path, size, age, access in files:
            path.write_bytes(b"x" * size)
            os.utime(path, (NOW - access * DAY, NOW - age * DAY))
        os.link(archive, self.root / "archive/run/weights2.safetensors")
        os.link(archive, self.root / "mirror/run/alias.bin")
        (self.root / "link").symlink_to(archive)
        os.mkfifo(self.root / "named-pipe")
        used = {path: path.stat().st_blocks * 512 for path, _, _, _ in files}
        disk = sum(used.values())
        scan = self.work / "scan's input.csv"
        self.cli("walk", self.root, "-o", scan, "--engine", "python", "--gzip")
        Path(f"{scan}.uid_map.json").write_text(json.dumps({"uids": {str(os.getuid()): "owner's name"}, "gids": {}}))

        out = self.work / "report's result"
        summary = self.report("report", scan, out, "--depths", "1,2,3", "--include-atime",
                              "--cold-days", "120", "--cold-min-mb", "0.05", "--root", str(self.root) + "/")
        expected = {
            "scan_root": str(self.root), "now": NOW, "cold_days": 120,
            "total_regular_files": 6, "unique_inodes": 4, "hardlink_duplicate_entries": 2,
            "hardlink_saved_bytes": 2 * used[archive], "hardlink_saved_apparent_bytes": 262144,
            "total_directories": 8, "symlinks": 1, "special_entries": 1,
            "apparent_bytes": 135174, "disk_bytes": disk, "raw_disk_bytes": disk + 2 * used[archive],
            "raw_apparent_bytes": 397318, "small_files_count": 3, "small_file_pct": 75.0,
            "cold_files_count": 1, "cold_bytes": used[archive], "unknown_mtime_files": 0,
        }
        for key, value in expected.items():
            self.assertEqual(summary[key], value, key)
        self.assertAlmostEqual(summary["block_amplification_ratio"], disk / 135174)
        self.assertAlmostEqual(summary["cold_pct"], 100 * used[archive] / disk)
        header, rows = load_csv(out / "by_depth_1.csv")
        self.assertEqual(header, ["dir_path", "file_count", "unique_inodes", "apparent_bytes", "disk_bytes",
                                  "pct_of_disk", "avg_file_bytes", "small_file_pct", "oldest_mtime", "newest_mtime"])
        depths = {Path(row["dir_path"]).name: row for row in rows}
        self.assertEqual(set(depths), {"archive", "mirror", "active"})
        self.assertEqual(depths["archive"]["file_count"], "2")
        self.assertEqual(depths["archive"]["unique_inodes"], "1")
        self.assertEqual(depths["archive"]["disk_bytes"], str(used[archive]))
        self.assertEqual(depths["archive"]["newest_mtime"], str(NOW - 145 * DAY))
        self.assertEqual(depths["mirror"]["disk_bytes"], str(used[archive]))
        self.assertEqual(depths["active"]["avg_file_bytes"], "2048.0")
        self.assertEqual(len(load_csv(out / "by_depth_2.csv")[1]), 3)
        self.assertEqual(load_csv(out / "by_depth_3.csv")[1], [])
        cold = load_csv(out / "cold_heavy_dirs.csv")[1]
        self.assertEqual([row["dir_path"] for row in cold], [str(archive.parent), str(self.root / "mirror/run")])
        users = load_csv(out / "by_user.csv")[1]
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["username"], "owner's name")
        self.assertEqual(users[0]["disk_bytes"], str(disk))
        self.assertEqual(users[0]["file_count"], "4")
        ages = load_csv(out / "by_age.csv")[1]
        self.assertEqual([row["bucket"] for row in ages], ["<7d", "7-30d", "30-90d", "90-180d", "180-365d", ">365d"])
        self.assertEqual([int(row["file_count"]) for row in ages], [3, 0, 0, 1, 0, 0])
        atimes = load_csv(out / "by_atime.csv")[1]
        self.assertEqual([int(row["file_count"]) for row in atimes], [2, 0, 1, 1, 0, 0])
        sizes = load_csv(out / "by_size_bucket.csv")[1]
        self.assertEqual([int(row["file_count"]) for row in sizes], [1, 1, 1, 1, 0, 0, 0])
        extensions = load_csv(out / "by_extension.csv")[1]
        self.assertEqual({row["extension"]: int(row["file_count"]) for row in extensions},
                         {"<no_ext>": 2, "safetensors": 1, "parquet": 1})
        largest = load_csv(out / "top_files.csv")[1]
        self.assertEqual(largest[0]["filename"], str(archive))
        self.assertEqual(largest[0]["uid"], str(os.getuid()))
        self.assertEqual(largest[0]["mtime_iso"], "2026-02-06T00:00:00Z")
        markdown = (out / "report.md").read_text()
        for expected_text in ("# 存储容量审计", "冷数据清理候选目录", "75.00%", "128.00 KiB",
                              archive.name, "`<no_ext>`"):
            self.assertIn(expected_text, markdown)
        self.assert_no_middle_dot(out)

    def test_report_reads_json_and_converted_csv_consistently(self):
        source = self.exported("source.json")
        scan = self.work / "converted.csv"
        self.cli("convert-gdu", source, "-o", scan)
        for number, path in enumerate((source, scan)):
            out = self.work / f"from-{number}"
            summary = self.report("report", path, out, "--cold-depth", "1")
            self.assertEqual(summary["scan_root"], "/exports/audit")
            self.assertEqual(summary["total_regular_files"], 4)
            self.assertEqual(summary["unique_inodes"], 3)
            self.assertEqual(summary["apparent_bytes"], 2065)
            self.assertEqual(summary["disk_bytes"], 2560)
            self.assertEqual(summary["hardlink_saved_bytes"], 1024)
            self.assertEqual(summary["cold_bytes"], 1024)
            self.assertEqual(summary["unknown_mtime_files"], 1)
            self.assertEqual(load_csv(out / "cold_heavy_dirs.csv")[1][0]["dir_path"], "/exports/audit/cold")

    def test_cpfs_empty_scan_and_numeric_validation(self):
        scan = self.work / "scan.csv"
        self.cli("walk", self.root, "-o", scan, "--engine", "python")
        out = self.work / "empty-report"
        summary = self.report("report", scan, out)
        self.assertEqual((summary["total_directories"], summary["total_regular_files"], summary["disk_bytes"]), (1, 0, 0))
        self.assertEqual(load_csv(out / "top_files.csv")[1], [])
        for args in (("--depths", "1,0"), ("--top", "-1"), ("--cold-min-mb", "nan")):
            self.cli("report", scan, "-o", out, *args, code=2)

    def test_oss_inventory_gzip_url_decoding_and_breakdowns(self):
        source = self.work / "inventory.csv.gz"
        with gzip.open(source, "wt", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows([
                ["bk1", "models%2Fcold+run%2Fcheckpoint.ZIP", 4096, "2026-01-15T08:00:00.000Z", "e1", "Archive", False, "None"],
                ["bk1", "models/hot/a.parquet", 128, "2026-06-29T12:05:10.100Z", "e2", "Standard", True, "SSE-OSS"],
                ["bk1", "rootObj", 16, "2026-06-30T21:00:00.000Z", "e3", "Standard", False, "None"],
                ["bk2", "logs%20x/a/a.txt", 512, "2025-01-01T00:00:00Z", "e4", "IA", False, "None"],
            ])
        out = self.work / "oss"
        summary = self.report("inventory-report", source, out, "--url-decode")
        self.assertEqual(summary["total_objects"], 4)
        self.assertEqual(summary["total_buckets"], 2)
        self.assertEqual(summary["total_bytes"], 4752)
        self.assertEqual(summary["cold_objects"], 2)
        self.assertEqual(summary["cold_bytes"], 4608)
        self.assertEqual(summary["unknown_mtime_objects"], 0)
        self.assertAlmostEqual(summary["cold_pct"], 100 * 4608 / 4752)
        depths = load_csv(out / "by_depth_1.csv")[1]
        self.assertEqual([(row["bucket"], row["prefix"], row["total_bytes"]) for row in depths],
                         [("bk1", "models/", "4224"), ("bk2", "logs x/", "512")])
        self.assertEqual([row["prefix"] for row in load_csv(out / "by_depth_2.csv")[1]],
                         ["models/cold+run/", "logs x/a/", "models/hot/"])
        classes = load_csv(out / "by_storage_class.csv")[1]
        self.assertEqual([(row["storage_class"], row["total_bytes"]) for row in classes],
                         [("Archive", "4096"), ("IA", "512"), ("Standard", "144")])
        ages = load_csv(out / "by_age.csv")[1]
        self.assertEqual([int(row["object_count"]) for row in ages], [2, 0, 0, 1, 0, 1])
        self.assertEqual([row["extension"] for row in load_csv(out / "by_extension.csv")[1]],
                         ["zip", "txt", "parquet", "<no_ext>"])
        largest = load_csv(out / "top_objects.csv")[1]
        self.assertEqual(largest[0]["key"], "models/cold+run/checkpoint.ZIP")
        self.assertEqual(largest[0]["last_modified_iso"], "2026-01-15T08:00:00.000Z")
        markdown = (out / "report.md").read_text()
        self.assertTrue(markdown.startswith("# 对象存储清单容量审计\n"))
        self.assertIn("4.00 KiB", markdown)
        self.assert_no_middle_dot(out)

    def test_oss_custom_columns_header_and_empty_input(self):
        source = self.work / "reordered.csv"
        source.write_text("Key,Size,StorageClass,LastModifiedDate,Bucket\nprefix/a,80,IA,invalid,demo\n")
        out = self.work / "header"
        summary = self.report("inventory-report", source, out, "--has-header")
        self.assertEqual(summary["unknown_mtime_objects"], 1)
        self.assertEqual(summary["total_bytes"], 80)
        self.assertEqual(load_csv(out / "by_depth_1.csv")[1][0]["prefix"], "prefix/")
        no_header = self.work / "custom.csv"
        no_header.write_text("demo,a.txt,49,2026-06-01T00:00:00Z,Standard\n")
        summary = self.report("inventory-report", no_header, self.work / "custom",
                              "--columns", "Bucket,Key,Size,LastModifiedDate,StorageClass")
        self.assertEqual(summary["total_bytes"], 49)
        no_header.write_text("")
        summary = self.report("inventory-report", no_header, self.work / "empty-oss")
        self.assertEqual((summary["total_objects"], summary["unknown_mtime_objects"]), (0, 0))

    def test_inventory_commands_and_legacy_entrypoint_write_identical_reports(self):
        source = self.work / "inventory.csv"
        source.write_text(
            "bucket,archive%2Fcheckpoint.zip,42,2026-01-15T08:00:00.000Z,etag,Archive,false,None\n",
            encoding="utf-8",
        )
        expected = self.work / "primary"
        summary = self.report("inventory-report", source, expected, "--url-decode")
        self.assertEqual(summary["total_objects"], 1)
        expected_files = {path.name: path.read_bytes() for path in expected.iterdir()}
        for entry in (ENTRY, LEGACY_ENTRY):
            with self.subTest(entry=entry):
                output = self.work / entry.name
                self.cli("oss-report", source, "-o", output, "--now", NOW,
                         "--duckdb-bin", DUCKDB, "--url-decode", entry=entry)
                self.assertEqual({path.name: path.read_bytes() for path in output.iterdir()},
                                 expected_files)

    def test_standalone_templates_unmodified(self):
        self.cli("walk", self.root, "-o", self.work / "scan.csv.gz", "--engine", "python")
        with gzip.open(self.work / "inventory.csv.gz", "wt", encoding="utf-8") as stream:
            stream.write("bucket,a/b.txt,42,2026-01-15T08:00:00.000Z,etag,Standard,false,None\n")
        for name, field in (("posix_report.sql", "total_regular_files"), ("object_inventory_report.sql", "total_objects")):
            with self.subTest(name=name), (REPO / "sql" / name).open() as sql:
                result = subprocess.run(
                    [DUCKDB, "-init", os.devnull, "-batch", "-bail", "-csv", ":memory:"],
                    stdin=sql, cwd=self.work, capture_output=True, text=True,
                    env={**os.environ, "DUCKDB_AGENT_MODE": "0"}, shell=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(field, result.stdout)

    def assert_no_middle_dot(self, directory):
        for path in directory.iterdir():
            self.assertNotIn(chr(183), path.read_text(encoding="utf-8"), path.name)


class CommandTests(LocalFixture):
    def test_check_python_quick_and_commands_help(self):
        check = self.cli("check", "--json", "--path", self.root)
        status = json.loads(check.stdout)
        self.assertIn("duckdb", status["tools"])
        self.assertIn("ossutil", status["tools"])
        self.assertIn("safe", status)
        for command in ("check", "quick", "walk", "convert-gdu", "report", "inventory-report",
                        "archive", "verify-archive"):
            self.assertIn(f"storage-audit {command}", self.cli(command, "--help").stdout)
        self.assertEqual(self.cli("oss-report", "--help").stdout,
                         self.cli("inventory-report", "--help").stdout)
        for name, size in (("b", 4096), ("a", 65536)):
            path = self.root / name
            path.mkdir()
            (path / "contents").write_bytes(b"x" * size)
        output = self.cli("quick", self.root, "--tool", "python", "--top", 1, "--depth", 1).stdout
        self.assertIn("深度 1", output)
        self.assertIn(f"{self.root}/a", output)
        self.assertNotIn(f"{self.root}/b", output)
        self.assertIn("64.00 KiB", output)

    def test_legacy_entrypoint_version_and_check(self):
        for entry in (ENTRY, LEGACY_ENTRY):
            with self.subTest(entry=entry):
                self.assertEqual(entry.stat().st_mode & 0o777, 0o755)
                self.assertEqual(self.cli("--version", entry=entry).stdout.strip(), "storage-audit 0.3.0")
        options = ("check", "--path", self.root, "--json")
        self.assertEqual(json.loads(self.cli(*options, entry=LEGACY_ENTRY).stdout),
                         json.loads(self.cli(*options).stdout))

    def test_external_quick_wrappers_receive_capped_thread_flags(self):
        for tool in ("dua", "dust", "gdu"):
            tool_path = self.work / tool
            tool_path.write_text(
                "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$TEST_QUICK_ARGS\"\n"
                'while [ "$#" -gt 0 ]; do if [ "$1" = -o ]; then cp "$TEST_EXPORT" "$2"; break; fi; shift; done\n'
            )
            tool_path.chmod(0o755)
        log = self.work / "args"
        source = self.exported("sample.json")
        mount = Mount("server", str(self.root), "nfs4")
        with patch.dict(os.environ, {"PATH": str(self.work) + os.pathsep + os.environ["PATH"],
                                    "TEST_QUICK_ARGS": str(log), "TEST_EXPORT": str(source)}):
            for tool, flag in (("dua", "-t"), ("dust", "-T"), ("gdu", "-m")):
                save = self.work / "saved.json.gz"
                args = ("--save-gdu-json", save) if tool == "gdu" else ()
                code, _, err = self.mocked_cli(
                    [mount], "quick", self.root, "--tool", tool, "--threads", "70", *args,
                )
                self.assertEqual(code, 0, err)
                argv = log.read_text().splitlines()
                self.assertEqual(argv[argv.index(flag) + 1], "32")
            with gzip.open(save, "rt", encoding="utf-8") as stream:
                self.assertEqual(json.load(stream), fixture_export())

    def test_install_scripts(self):
        for name in ("install_tools.sh", "remote_audit_example.sh"):
            process = subprocess.run(
                ["bash", "-n", str(REPO / "scripts" / name)], capture_output=True, text=True, shell=False,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
        installer = str(REPO / "scripts/install_tools.sh")
        for args in ([], ["--only", "pwalk", "--pwalk-threads", "12"]):
            destination = self.work / "unused"
            process = subprocess.run(
                ["bash", installer, "--dry-run", *args], capture_output=True, text=True,
                env={**os.environ, "INSTALL_DIR": str(destination)}, shell=False,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertFalse(destination.exists())
            if args:
                self.assertIn("MAXTHRDS=12", process.stdout)

    def test_plugin_manifest(self):
        manifest = json.loads((REPO / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "storage-audit")
        self.assertLessEqual(
            set(manifest), {"name", "displayName", "version", "description", "logo", "suggestedPrompts"},
        )
        logo = Path(manifest["logo"])
        self.assertFalse(logo.is_absolute())
        self.assertTrue((REPO / logo).resolve().is_relative_to(REPO))
        self.assertTrue((REPO / logo).is_file())

    def test_source_guardrails(self):
        paths = [ENTRY, LEGACY_ENTRY, REPO / "README.md", REPO / "plugin.json"]
        package = list((REPO / "storage_audit").rglob("*.py"))
        paths.extend(package)
        for directory, suffix in (("sql", "*.sql"), ("scripts", "*.sh"), ("tests", "*.py")):
            paths.extend((REPO / directory).rglob(suffix))
        for path in paths:
            self.assertNotIn(chr(183), path.read_text(encoding="utf-8"), str(path.relative_to(REPO)))
        for path in package:
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"\bshell\s*=\s*True\b",
                                str(path.relative_to(REPO)))

    @unittest.skipUnless(shutil.which("cc"), "cc is required for the installer build test")
    def test_installer_builds_pwalk_with_both_definitions_and_all_sources(self):
        sources = self.work / "pwalk fixture"
        sources.mkdir()
        (sources / "pwalk.h").write_text("#define MAXTHRDS 256\n")
        extra = ("version", "exclude", "fileProcess", "changeOwn")
        declarations = "".join(f"int {name}(void);\n" for name in extra)
        calls = " + ".join(f"{name}()" for name in extra)
        (sources / "pwalk.c").write_text(
            '#include "pwalk.h"\n#if MAXTHRDS != 12\n#error Header limit\n#endif\n'
            '#undef MAXTHRDS\n#define MAXTHRDS 512\n'
            '#if MAXTHRDS != 12 || PW_MAXTHRDS != 12 || !defined(PWALK)\n'
            '#error Source or compiler limit\n#endif\n'
            f'{declarations}int main(void) {{ return {calls}; }}\n'
        )
        for name in extra:
            (sources / f"{name}.c").write_text(f"int {name}(void) {{ return 0; }}\n")
        fake_git = self.work / "git"
        fake_git.write_text(
            '#!/bin/sh\ncase "$1" in\n'
            '  clone) cp -R "$PWALK_FIXTURE" "$5" ;;\n'
            '  -C) printf "%s\\000" pwalk.c pwalk.h version.c exclude.c fileProcess.c changeOwn.c ;;\n'
            '  *) exit 2 ;;\nesac\n'
        )
        fake_git.chmod(0o755)
        install = self.work / "installed tools"
        result = subprocess.run(
            ["bash", str(REPO / "scripts" / "install_tools.sh"), "--only", "pwalk", "--pwalk-threads", "12"],
            env={**os.environ, "INSTALL_DIR": str(install), "PWALK_FIXTURE": str(sources),
                 "PATH": str(self.work) + os.pathsep + os.environ["PATH"]},
            capture_output=True, text=True, shell=False,
        )
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        binary = install / "pwalk"
        subprocess.run([str(binary)], check=True, shell=False)
        self.assertEqual((install / "pwalk.storage-audit-threads").read_text().split(),
                         ["12", hashlib.sha256(binary.read_bytes()).hexdigest()])


if __name__ == "__main__":
    unittest.main()
