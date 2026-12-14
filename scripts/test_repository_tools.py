"""开发配置读取不应执行 Shell、泄露值或默默接受损坏配置。"""
from pathlib import Path
import tempfile
import unittest
from run import load_env
from unittest.mock import patch
from contextlib import redirect_stdout
import io
import check_repository


class EnvironmentFileTests(unittest.TestCase):
    def parse(self, text):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text(text, encoding="utf-8")
            return load_env(path)

    def test_quoted_unicode_and_equals_are_preserved(self):
        result = self.parse('# comment\nAIOPS_TEST_VALUE="中文=a&b#c"\n')
        self.assertEqual(result["AIOPS_TEST_VALUE"], "中文=a&b#c")

    def test_expressions_stay_literal(self):
        result = self.parse("AIOPS_TEST_VALUE=$(not-a-real-command)\n")
        self.assertEqual(result["AIOPS_TEST_VALUE"], "$(not-a-real-command)")

    def test_missing_file_does_not_create_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            self.assertEqual(load_env(path), {})
            self.assertFalse(path.exists())

    def test_invalid_key_and_incomplete_quotes_report_no_value(self):
        for text in ["PATH=private-value", 'AIOPS_TEST_VALUE="private-value']:
            with self.subTest(text=text):
                with self.assertRaises(ValueError) as raised:
                    self.parse(text)
                self.assertNotIn("private-value", str(raised.exception))


class PublicLinkTests(unittest.TestCase):
    def check_link(self, include_target):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "README.md").write_text("[Guide](notes.md)", encoding="utf-8")
            (root / "notes.md").write_text("local-only-content", encoding="utf-8")
            names = ["README.md", "notes.md"] if include_target else ["README.md"]
            with patch.object(check_repository, "ROOT", root), patch.object(check_repository, "files", return_value=names), redirect_stdout(io.StringIO()):
                return check_repository.check()

    def test_local_only_target_cannot_mask_a_broken_public_link(self):
        self.assertTrue(self.check_link(False))

    def test_tracked_link_target_is_accepted(self):
        self.assertFalse(self.check_link(True))


class UnifiedBackendTests(unittest.TestCase):
    def test_example_config_parses_and_backend_aliases_start_one_api(self):
        import run
        sample = load_env(run.ROOT / ".env.example")
        self.assertIn("AIOPS_DATABASE_URL", sample)
        for command in ("backend", "ai"):
            with patch("run.load_env", return_value={"AIOPS_DATABASE_URL": "configured",
                                                      "AIOPS_JWT_SECRET": "configured"}), \
                 patch("run.sys.argv", ["run.py", command]), \
                 patch("run.subprocess.call", return_value=0) as launch:
                self.assertEqual(run.main(), 0)
                self.assertEqual(launch.call_args.args[0][1:], [
                    "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000"])
                self.assertEqual(launch.call_args.kwargs["cwd"], run.ROOT / "agent/ai-service")

    def test_worker_and_migration_commands(self):
        import run
        for args, expected in [
            (["worker", "alert"], ["app.workers.runner", "alert"]),
            (["migrate"], ["alembic", "upgrade", "head"]),
            (["bootstrap", "example"], ["app.platform.security", "example"]),
        ]:
            with patch("run.load_env", return_value={"AIOPS_DATABASE_URL":"configured"}), \
                 patch("run.sys.argv", ["run.py", *args]), \
                 patch("run.subprocess.call", return_value=0) as launch:
                self.assertEqual(run.main(), 0)
                self.assertEqual(launch.call_args.args[0][1:], ["-m", *expected])
