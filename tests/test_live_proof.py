"""Verify the read-only receipt protocol through the actual remote shell command."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import live_smoke


class RemoteContinuationProof(unittest.TestCase):
    def test_missing_valid_swapped_and_symlink_receipts(self):
        nonce = "a" * 32
        shell_run = subprocess.run

        def transport(argv, **kwargs):
            self.assertEqual(argv[0], "ssh")
            self.assertIn("StrictHostKeyChecking=yes", argv)
            return shell_run(["sh", "-c", argv[-1]], **kwargs)

        with tempfile.TemporaryDirectory(prefix="proof's space ") as directory:
            receipt = Path(directory) / live_smoke.RECEIPT
            with patch.object(live_smoke.subprocess, "run", side_effect=transport):
                self.assertFalse(live_smoke.verify_receipt("fixture", directory, nonce, 5))
                receipt.write_text(nonce + "\n")
                self.assertTrue(live_smoke.verify_receipt("fixture", directory, nonce, 5))
                with self.assertRaisesRegex(ValueError, "Wrong"):
                    live_smoke.verify_receipt("fixture", directory, "b" * 32, 5)
                receipt.write_text(nonce + "\ntrailer")
                with self.assertRaisesRegex(ValueError, "Wrong"):
                    live_smoke.verify_receipt("fixture", directory, nonce, 5)
                receipt.unlink()
                receipt.symlink_to(Path(directory) / "absent")
                with self.assertRaisesRegex(ValueError, "exit 4"):
                    live_smoke.verify_receipt("fixture", directory, nonce, 5)
