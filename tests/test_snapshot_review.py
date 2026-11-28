"""Exercise a real concurrent index update through a Git CLI shim."""
import os
from pathlib import Path
import shutil
import unittest

import test_offload


@unittest.skipUnless(os.environ.get("OFFLOAD_TEST_BINARY"), "native helper required")
class SnapshotRaceTests(unittest.TestCase):
    setUp = test_offload.OffloadTests.setUp
    command = test_offload.OffloadTests.command
    git = test_offload.OffloadTests.git
    cli = test_offload.OffloadTests.cli
    write_config = test_offload.OffloadTests.write_config

    def test_concurrent_stage_is_detected_by_preview(self):
        git_binary = shutil.which("git")
        shimdir = self.root / "git-bin"
        shimdir.mkdir()
        shim = shimdir / "git"
        shim.write_text("""#!/usr/bin/env python3
import os, subprocess, sys
args = sys.argv[1:]
git = os.environ["REAL_GIT"]
result = subprocess.run([git, *args])
if "--binary" in args and "--cached" in args and result.returncode == 0:
    subprocess.run([git, "-C", os.environ["RACE_SOURCE"], "add", "story"], check=True)
sys.exit(result.returncode)
""")
        shim.chmod(0o755)
        self.env.update(REAL_GIT=git_binary, RACE_SOURCE=str(self.source),
                        PATH=str(shimdir) + os.pathsep + self.env["PATH"])
        result = self.cli("preview", self.config, success=False)
        self.assertIn(b"changed during snapshot", result.stderr)
