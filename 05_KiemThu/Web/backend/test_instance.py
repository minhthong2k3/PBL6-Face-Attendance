"""Real Windows byte-lock tests; no camera or project runtime is accessed."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from attendance_app.instance import RuntimeOwner


@unittest.skipUnless(os.name == "nt", "Windows runtime lock")
class RuntimeOwnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="runtime_owner_unit_")
        self.runtime = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def child(self):
        code = ("import sys; from attendance_app.instance import RuntimeOwner; "
                "owner=RuntimeOwner(sys.argv[1]); owner.__enter__(); owner.__exit__()")
        return subprocess.run([sys.executable, "-B", "-c", code, str(self.runtime)],
                              capture_output=True, text=True, timeout=15)

    def test_second_process_refused_then_allowed_after_release(self):
        with RuntimeOwner(self.runtime):
            blocked = self.child()
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("Runtime is in use", blocked.stderr)
        available = self.child()
        self.assertEqual(available.returncode, 0, available.stderr)

    def test_exception_releases_lock_but_does_not_delete_lock_file(self):
        owner = RuntimeOwner(self.runtime)
        with self.assertRaisesRegex(ValueError, "fixture"):
            with owner:
                raise ValueError("fixture")
        self.assertIsNone(owner.handle)
        self.assertTrue((self.runtime / "server.lock").is_file())
        with RuntimeOwner(self.runtime):
            pass

    def test_distinct_runtime_directories_can_be_owned_independently(self):
        other = self.runtime / "independent"
        other.mkdir()
        with RuntimeOwner(self.runtime), RuntimeOwner(other):
            self.assertTrue((other / "server.lock").is_file())


if __name__ == "__main__":
    unittest.main()
