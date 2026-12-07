import contextlib
import io
import logging
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import incbackup  # noqa: E402
from incbackup import (  # noqa: E402
    BackupError,
    backup_mirror,
    backup_snapshot,
    is_excluded,
    list_snapshots,
    main,
    prune_snapshots,
)

logging.getLogger("incbackup").setLevel(logging.CRITICAL)


def write(path: Path, content: str, mtime: float = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class BaseTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.src = self.root / "src"
        self.dst = self.root / "dst"
        self.src.mkdir()
        write(self.src / "a.txt", "alpha")
        write(self.src / "sub" / "b.txt", "beta")
        write(self.src / "sub" / "deep" / "c.log", "gamma")

    def tearDown(self):
        self._tmp.cleanup()


class TestExcludes(unittest.TestCase):
    def test_patterns(self):
        self.assertTrue(is_excluded("x/y/file.tmp", ["*.tmp"]))
        self.assertTrue(is_excluded("proj/node_modules/pkg/i.js", ["node_modules"]))
        self.assertTrue(is_excluded("build/out.bin", ["build/*"]))
        self.assertFalse(is_excluded("src/main.py", ["*.tmp", "node_modules"]))
        self.assertFalse(is_excluded("a.txt", []))


class TestMirror(BaseTest):
    def test_first_run_copies_everything(self):
        stats = backup_mirror(self.src, self.dst)
        self.assertEqual(stats.new, 3)
        self.assertEqual((self.dst / "sub" / "deep" / "c.log").read_text(encoding="utf-8"), "gamma")
        self.assertEqual(stats.errors, [])

    def test_second_run_copies_only_changes(self):
        backup_mirror(self.src, self.dst)
        future = time.time() + 100
        write(self.src / "a.txt", "alpha v2", mtime=future)
        write(self.src / "new.txt", "nuevo")
        stats = backup_mirror(self.src, self.dst)
        self.assertEqual(stats.updated, 1)
        self.assertEqual(stats.new, 1)
        self.assertEqual(stats.unchanged, 2)
        self.assertEqual((self.dst / "a.txt").read_text(encoding="utf-8"), "alpha v2")

    def test_checksum_detects_same_size_change(self):
        backup_mirror(self.src, self.dst)
        st = (self.dst / "a.txt").stat()
        # Mismo tamano y misma fecha, distinto contenido.
        write(self.src / "a.txt", "ALPHA", mtime=st.st_mtime)
        self.assertEqual(backup_mirror(self.src, self.dst).updated, 0)
        stats = backup_mirror(self.src, self.dst, checksum=True)
        self.assertEqual(stats.updated, 1)
        self.assertEqual((self.dst / "a.txt").read_text(encoding="utf-8"), "ALPHA")

    def test_excludes(self):
        stats = backup_mirror(self.src, self.dst, excludes=["*.log"])
        self.assertEqual(stats.new, 2)
        self.assertFalse((self.dst / "sub" / "deep" / "c.log").exists())

    def test_delete_extraneous(self):
        backup_mirror(self.src, self.dst)
        (self.src / "sub" / "deep" / "c.log").unlink()
        (self.src / "sub" / "deep").rmdir()
        stats = backup_mirror(self.src, self.dst)
        self.assertEqual(stats.deleted, 0)
        self.assertTrue((self.dst / "sub" / "deep" / "c.log").exists())
        stats = backup_mirror(self.src, self.dst, delete=True)
        self.assertEqual(stats.deleted, 1)
        self.assertFalse((self.dst / "sub" / "deep").exists())
        self.assertTrue(self.dst.exists())

    def test_delete_keeps_excluded_files_in_dest(self):
        backup_mirror(self.src, self.dst)
        write(self.dst / "notes.keep", "local")
        backup_mirror(self.src, self.dst, excludes=["*.keep"], delete=True)
        self.assertTrue((self.dst / "notes.keep").exists())

    def test_dry_run_writes_nothing(self):
        stats = backup_mirror(self.src, self.dst, dry_run=True)
        self.assertEqual(stats.new, 3)
        self.assertGreater(stats.bytes_copied, 0)
        self.assertFalse(self.dst.exists())

    def test_invalid_paths(self):
        with self.assertRaises(BackupError):
            backup_mirror(self.root / "missing", self.dst)
        with self.assertRaises(BackupError):
            backup_mirror(self.src, self.src)
        with self.assertRaises(BackupError):
            backup_mirror(self.src, self.src / "backup")
        with self.assertRaises(BackupError):
            backup_mirror(self.src / "sub", self.src)
        write(self.root / "file.txt", "x")
        with self.assertRaises(BackupError):
            backup_mirror(self.src, self.root / "file.txt")


class TestSnapshot(BaseTest):
    def test_snapshots_link_unchanged_files(self):
        _, first = backup_snapshot(self.src, self.dst, now=datetime(2026, 1, 1, 10, 0, 0))
        self.assertEqual(first.name, "2026-01-01_100000")
        write(self.src / "a.txt", "alpha v2", mtime=time.time() + 100)
        stats, second = backup_snapshot(self.src, self.dst, now=datetime(2026, 1, 2, 10, 0, 0))
        self.assertEqual(stats.updated, 1)
        self.assertEqual(stats.unchanged, 2)
        self.assertEqual((first / "a.txt").read_text(encoding="utf-8"), "alpha")
        self.assertEqual((second / "a.txt").read_text(encoding="utf-8"), "alpha v2")
        self.assertEqual((second / "sub" / "b.txt").read_text(encoding="utf-8"), "beta")
        if stats.linked:
            self.assertTrue(os.path.samefile(first / "sub" / "b.txt", second / "sub" / "b.txt"))

    def test_same_second_gets_unique_name(self):
        now = datetime(2026, 1, 1, 10, 0, 0)
        _, a = backup_snapshot(self.src, self.dst, now=now)
        _, b = backup_snapshot(self.src, self.dst, now=now)
        self.assertNotEqual(a, b)
        self.assertEqual(len(list_snapshots(self.dst)), 2)

    def test_partial_snapshot_is_ignored(self):
        (self.dst / "2026-01-05_000000.partial").mkdir(parents=True)
        (self.dst / "otra-carpeta").mkdir()
        self.assertEqual(list_snapshots(self.dst), [])

    def test_keep_prunes_old_snapshots(self):
        for day in range(1, 5):
            stats, _ = backup_snapshot(
                self.src, self.dst, keep=2, now=datetime(2026, 1, day, 9, 0, 0)
            )
        names = [p.name for p in list_snapshots(self.dst)]
        self.assertEqual(names, ["2026-01-03_090000", "2026-01-04_090000"])
        self.assertEqual(stats.pruned, 1)
        with self.assertRaises(BackupError):
            prune_snapshots(self.dst, 0)

    def test_dry_run_snapshot(self):
        stats, snap = backup_snapshot(self.src, self.dst, dry_run=True)
        self.assertIsNone(snap)
        self.assertEqual(stats.new, 3)
        self.assertFalse(self.dst.exists())


class TestCli(BaseTest):
    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main([str(a) for a in args])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_cli_mirror(self):
        code, out, _ = self.run_main(self.src, self.dst, "-q")
        self.assertEqual(code, 0)
        self.assertTrue((self.dst / "a.txt").exists())

    def test_cli_summary(self):
        code, out, _ = self.run_main(self.src, self.dst, "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("nuevos: 3", out)
        self.assertIn("simulacion", out)

    def test_cli_error_exit_code(self):
        code, _, err = self.run_main(self.root / "missing", self.dst)
        self.assertEqual(code, 2)
        self.assertIn("Error", err)

    def test_cli_invalid_combinations(self):
        code, _, _ = self.run_main(self.src, self.dst, "--keep", "3")
        self.assertEqual(code, 2)
        code, _, _ = self.run_main(self.src, self.dst, "--snapshot", "--delete")
        self.assertEqual(code, 2)

    def test_cli_snapshot(self):
        code, _, _ = self.run_main(self.src, self.dst, "--snapshot", "--keep", "1", "-q")
        self.assertEqual(code, 0)
        self.assertEqual(len(list_snapshots(self.dst)), 1)

    def test_version(self):
        code, out, _ = self.run_main("--version")
        self.assertEqual(code, 0)
        self.assertIn(incbackup.__version__, out)


if __name__ == "__main__":
    unittest.main()
