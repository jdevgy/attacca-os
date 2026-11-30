"""The installer must update a plugin directory that cannot be renamed.

Docker image layers (overlayfs) and mount points reject renaming the
directory itself with EXDEV/EBUSY. The installer then swaps the contents in
place, keeps one rollback copy, and restores the previous bundle on failure.
"""

import importlib.util
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


c = _load("attacca_install_exdev_contract", ROOT / "attacca.py")

# Loaded through PYTHONPATH as sitecustomize in the installer's interpreter.
_SITECUSTOMIZE = textwrap.dedent("""
    import errno, os
    _dest = os.environ["ATTACCA_TEST_UNRENAMEABLE"]
    _fail_after = int(os.environ.get("ATTACCA_TEST_FAIL_CHILD_MOVES", "0"))
    _moves = [0]
    _replace, _rename = os.replace, os.rename

    def _check(src, dst):
        if os.path.abspath(src) == _dest:
            raise OSError(errno.EXDEV, "Invalid cross-device link", src)
        if _fail_after and os.path.dirname(os.path.abspath(dst)) == _dest:
            _moves[0] += 1
            if _moves[0] > _fail_after:
                raise RuntimeError("simulated failure")

    def replace(src, dst, *args, **kwargs):
        _check(src, dst)
        return _replace(src, dst, *args, **kwargs)

    def rename(src, dst, *args, **kwargs):
        _check(src, dst)
        return _rename(src, dst, *args, **kwargs)

    os.replace, os.rename = replace, rename
""")


class UnrenameablePluginDirectoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        script = c.INSTALL_SH_TEMPLATE.format(
            base="http://127.0.0.1:1", version=c.VERSION,
            required_files=repr(list(c.PLUGIN_FILES)))
        start = script.index("<<'PYEOF'\n") + len("<<'PYEOF'\n")
        cls.extract = script[start:script.index("\nPYEOF\n", start)]
        snapshot = c._capture_distribution_snapshot()
        cls.archive = c.build_plugin_zip(
            "http://127.0.0.1:1", source_snapshot=snapshot["plugin_sources"],
            plugin_files=snapshot["plugin_files"],
            mcp_config_files=snapshot["plugin_mcp_config_files"],
            zip_date_time=snapshot["plugin_zip_date_time"])

    def _run(self, root, fail_child_moves=0):
        dest = root / ".attacca" / "plugin" / "attacca"
        dest.mkdir(parents=True)
        (dest / "old-only.txt").write_text("old bundle\n", encoding="utf-8")
        (dest / "attacca.py").write_text("VERSION = 'old'\n", encoding="utf-8")
        site = root / "site"
        site.mkdir()
        (site / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")
        payload = root / "plugin.zip"
        payload.write_bytes(self.archive)
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": str(site),
            "ATTACCA_TEST_UNRENAMEABLE": str(dest),
            "ATTACCA_TEST_FAIL_CHILD_MOVES": str(fail_child_moves),
        })
        inode = dest.stat().st_ino
        run = subprocess.run(
            [sys.executable, "-", str(payload), str(dest), c.VERSION],
            input=self.extract, env=env, capture_output=True, text=True,
            cwd=str(root))
        return dest, inode, run

    def test_swaps_contents_in_place_and_keeps_one_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest, inode, run = self._run(root)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(dest.stat().st_ino, inode)
            self.assertFalse((dest / "old-only.txt").exists())
            self.assertIn('VERSION = "%s"' % c.VERSION,
                          (dest / "attacca.py").read_text(encoding="utf-8"))
            for name in c.PLUGIN_FILES:
                self.assertTrue((dest / name).is_file(), name)
            rollback = root / ".attacca" / "plugin-data" / "rollback" / "attacca"
            self.assertEqual((rollback / "old-only.txt").read_text(
                encoding="utf-8"), "old bundle\n")
            leftovers = [p.name for p in dest.parent.iterdir()
                         if p.name.startswith((".attacca-stage-",
                                               ".attacca-backup-"))]
            self.assertEqual(leftovers, [])

    def test_failed_in_place_swap_restores_previous_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest, inode, run = self._run(root, fail_child_moves=2)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("simulated failure", run.stderr)
            self.assertEqual(dest.stat().st_ino, inode)
            self.assertEqual(sorted(p.name for p in dest.iterdir()),
                             ["attacca.py", "old-only.txt"])
            self.assertEqual((dest / "attacca.py").read_text(encoding="utf-8"),
                             "VERSION = 'old'\n")
            leftovers = [p.name for p in dest.parent.iterdir()
                         if p.name.startswith((".attacca-stage-",
                                               ".attacca-backup-"))]
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
