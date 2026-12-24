#!/usr/bin/env python3
"""Tests for redacting secrets from failure context artifacts.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'

These exist because a failed kagent scenario uploaded `helm get values` with
the OpenAI key the page passes through `--set`, in a public repo's artifacts.
GitHub masks secrets in logs, not in artifacts.
"""
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import logging  # noqa: E402
import os  # noqa: E402
from unittest import mock  # noqa: E402

from doc_test_run import REDACTED, RedactingFilter, redact, run_command, scrub_secrets, secret_env_values  # noqa: E402


class SecretEnvValuesTests(unittest.TestCase):
    def test_picks_secret_looking_names_only(self):
        env = {
            "OPENAI_API_KEY": "sk-abcdefghijkl",
            "ENTERPRISE_AGENTGATEWAY_LICENSE_KEY": "lic-0123456789",
            "GH_TOKEN": "ghs_0123456789",
            "HOME": "/home/runner/workspace",
            "KIND_VERSION": "v0.33.0-long-enough",
        }
        self.assertEqual(
            set(secret_env_values(env)),
            {"sk-abcdefghijkl", "lic-0123456789", "ghs_0123456789"},
        )

    def test_skips_short_values(self):
        self.assertEqual(secret_env_values({"SOME_TOKEN": "true"}), [])

    def test_longest_first(self):
        # A value that contains another must be replaced whole.
        values = secret_env_values({"A_KEY": "abcdefgh", "B_KEY": "abcdefgh-longer"})
        self.assertEqual(values, ["abcdefgh-longer", "abcdefgh"])


class ScrubSecretsTests(unittest.TestCase):
    def test_replaces_in_nested_files_and_leaves_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "helm-values").mkdir()
            leaked = root / "helm-values" / "kagent-kagent.yaml"
            leaked.write_text("providers:\n  openAI:\n    apiKey: sk-abcdefghijkl\n", encoding="utf-8")
            clean = root / "pods.txt"
            clean.write_text("NAME READY\n", encoding="utf-8")
            binary = root / "blob.bin"
            binary.write_bytes(b"\xff\xfe\x00sk-abcdefghijkl")

            changed = scrub_secrets(root, ["sk-abcdefghijkl"])

            self.assertEqual(changed, 1)
            self.assertEqual(leaked.read_text(encoding="utf-8"), f"providers:\n  openAI:\n    apiKey: {REDACTED}\n")
            self.assertEqual(clean.read_text(encoding="utf-8"), "NAME READY\n")
            self.assertEqual(binary.read_bytes(), b"\xff\xfe\x00sk-abcdefghijkl")

    def test_no_values_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(scrub_secrets(pathlib.Path(tmp), []), 0)


class RedactTests(unittest.TestCase):
    def test_redact_text(self):
        self.assertEqual(redact("key=sk-abcdefghijkl end", ["sk-abcdefghijkl"]), f"key={REDACTED} end")

    def test_logging_filter_redacts_args(self):
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "value %s", ("sk-abcdefghijkl",), None)
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-abcdefghijkl"}):
            RedactingFilter().filter(record)
        self.assertEqual(record.getMessage(), f"value {REDACTED}")

    def test_command_output_is_redacted_at_the_source(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-abcdefghijkl"}):
            code, output = run_command(["sh", "-c", 'echo "apiKey: $OPENAI_API_KEY"'], pathlib.Path("."))
        self.assertEqual(code, 0)
        self.assertEqual(output.strip(), f"apiKey: {REDACTED}")


if __name__ == "__main__":
    unittest.main()
