"""Plan validation without accessing the host's Compose project."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import compose_lora
import runtime
from runtime import Problem


class ComposeAdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "compose.yaml"
        self.labels = {
            "com.docker.compose.project": "local",
            "com.docker.compose.project.config_files": str(self.path),
            "com.docker.compose.project.working_dir": str(self.root),
            "com.docker.compose.service": "chat",
            "com.docker.compose.container-number": "1",
            "com.docker.compose.oneoff": "False",
        }

    def test_only_the_pinned_compose_project_is_eligible(self):
        with patch.dict(os.environ, {"VLLM_COMPOSE_FILE": ""}):
            self.assertIsNone(runtime.compose_service(self.labels))
        with patch.dict(os.environ, {"VLLM_COMPOSE_FILE": str(self.path)}):
            self.assertEqual(runtime.compose_service(self.labels), "chat")
            for key, value in [
                ("project.config_files", "/tmp/other.yaml"),
                ("project.working_dir", "/tmp"),
                ("service", "--other"),
                ("container-number", "2"),
                ("oneoff", "True"),
            ]:
                labels = {**self.labels, "com.docker.compose." + key: value}
                self.assertIsNone(runtime.compose_service(labels))

    def test_only_update_command_preserving_placeholders_and_concurrency(self):
        args = [
            "org/base",
            "--api-key",
            "${MODEL_KEY}",
            "--enable-lora",
            "--max-lora-rank",
            "16",
            "--max-loras",
            "1",
            "--lora-modules",
            "old=/adapters/old",
            "--port",
            "8000",
        ]
        text = "services:\n  chat:\n    command:\n      # comment\n" + "".join(
            "      - " + v + "\n" for v in args
        )
        text = text.replace("- 16\n", '- "16"  # rank limit\n')
        other = "  peer:\n    command:\n      - sleep\n      - infinity\n"
        source = "new=team/code"
        updated, cmd = compose_lora.edit_command(text + other, "chat", args, source, 32, 2)
        self.assertIn("${MODEL_KEY}", updated)
        self.assertIn("# comment", updated)
        self.assertIn('- "32"  # rank limit', updated)
        self.assertTrue(updated.endswith(other))
        self.assertEqual(runtime.option(cmd, "--max-loras"), "1")
        self.assertEqual(runtime.option(cmd, "--max-cpu-loras"), "2")
        self.assertEqual(runtime.option(cmd, "--max-lora-rank"), "32")
        self.assertEqual(cmd[cmd.index("--lora-modules") + 1 :][:2], ["old=/adapters/old", source])
        with self.assertRaisesRegex(Problem, "already configured"):
            compose_lora.edit_command(text, "chat", args, "extra=/adapters/old", 16, 2)
        with self.assertRaises(Problem):
            compose_lora.edit_command(
                "services:\n  chat:\n    command: [foo]\n", "chat", args, source, 16, 2
            )

    def test_write_refuses_intervening_edit(self):
        self.path.write_text("changed")
        with self.assertRaisesRegex(Problem, "changed"):
            compose_lora.replace(self.path, "new", "old")
        self.assertEqual(self.path.read_text(), "changed")
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_recheck_busy_or_unknown_metrics_and_confirmation_before_save(self):
        plan = compose_lora.Plan.__new__(compose_lora.Plan)
        plan.model = Mock(id="one", status="serving", started="a")
        plan.running = True
        plan.preview = {"revision": "7"}
        plan.check_target = Mock()
        plan.recreate = Mock()
        with (
            patch("runtime.inspect", return_value=[{}]),
            patch("runtime.Model.from_docker") as model,
            patch("compose_lora.replace") as write,
        ):
            for count in (1, None):
                model.return_value.probe.return_value = Mock(
                    status="serving", started="a", requests=count
                )
                with self.assertRaisesRegex(Problem, "zero active"):
                    plan.apply(Mock(), plan.preview)
            with self.assertRaisesRegex(Problem, "changed"):
                plan.apply(Mock(), {"revision": "8"})
            write.assert_not_called()
            plan.recreate.assert_not_called()
