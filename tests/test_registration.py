"""Registration behavior without a Docker daemon or an Open WebUI installation."""

import copy
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import registration
import runtime
from operations import Operations
from registration import CONFIGS, ENABLED, KEYS, URLS, OpenWebUI, Registration
from runtime import Problem


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.model = Mock(
            id="new",
            alias="new",
            internal_url="http://new:8000/v1",
            internal_urls=("http://new:8000/v1", "http://alias:8000/v1"),
            webui_network="stack",
            key="model-key",
            status="serving",
            title="New",
            managed=True,
            unverified=False,
        )
        self.old = {
            URLS: ["http://other:8000/v1"],
            KEYS: ["existing"],
            CONFIGS: {"0": {"tags": ["custom"], "enable": False}},
            ENABLED: True,
        }
        self.client = OpenWebUI("127.0.0.1", "admin")
        self.request = self.client.request = Mock()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "link.json"

    def test_conflict_never_overwrites(self):
        edit = {**self.old, KEYS: ["edited"]}
        self.request.side_effect = [self.old, {"data": [{"id": "new"}]}, edit]
        with self.assertRaisesRegex(Problem, "changed"):
            self.client.register(self.model)
        self.assertEqual(self.request.call_count, 3)
        self.assertNotIn("/openai/config/update", [c.args[0] for c in self.request.call_args_list])

    def test_existing_alias_refreshes_without_writing_provider_config(self):
        self.old[URLS][0] = "http://alias:8000/v1/"
        self.old[KEYS][0] = self.model.key
        self.old[CONFIGS]["0"]["enable"] = True
        self.request.side_effect = [self.old, {"data": [{"id": "new"}]}]
        self.assertIn("refreshed", self.client.register(self.model, create=False))
        self.assertEqual(
            self.request.call_args_list,
            [call("/openai/config"), call("/api/models?refresh=true")],
        )

    def test_compose_start_skips_unlisted_disabled_or_mismatched_providers(self):
        for url, enabled, key in [
            ("http://other:8000/v1", True, self.model.key),
            (self.model.internal_url, False, self.model.key),
            (self.model.internal_url, True, "other"),
        ]:
            with self.subTest(url=url, enabled=enabled):
                self.old[URLS][0] = url
                self.old[CONFIGS]["0"]["enable"] = enabled
                self.old[KEYS][0] = key
                self.request.reset_mock()
                self.request.return_value = self.old
                self.assertEqual(self.client.register(self.model, create=False), "")
                self.request.assert_called_once_with("/openai/config")

    def test_refresh_rejects_an_invalid_model_list(self):
        self.request.return_value = {"error": "unavailable"}
        with self.assertRaisesRegex(Problem, "unexpected model list"):
            self.client.refresh_models()

    def test_rename_checks_provider_identity_and_preserves_saved_settings(self):
        self.old[URLS][0] = self.model.internal_url
        self.old[KEYS][0] = self.model.key
        self.old[CONFIGS]["0"]["enable"] = True
        item = {"id": "new", "name": "Old", "owned_by": "openai", "urlIdx": 0}
        for change in ({"id": "adapter"}, {"urlIdx": 1}, {"preset": True}, {"owned_by": "other"}):
            self.request.reset_mock()
            self.request.side_effect = [self.old, {"data": [{**item, **change}]}]
            with self.subTest(change=change), self.assertRaises(Problem):
                self.client.rename(self.model, "Friendly")
            self.assertEqual(self.request.call_count, 2)
        item["info"] = {"id": "new", "version_id": "v1"}
        saved = {
            "id": "new",
            "name": "Old",
            "meta": {"hidden": True, "description": "Keep"},
            "params": {"system": "Private"},
            "access_grants": [{"permission": "read"}],
        }
        record = {**saved, "is_active": True, "version_id": "v1", "write_access": True}
        self.request.reset_mock()
        self.request.side_effect = [self.old, {"data": [item]}]
        self.client.rename(self.model, "Friendly", initial=True)
        self.assertEqual(self.request.call_count, 2)
        for change in ({"version_id": "v2"}, {"write_access": False}, {"base_model_id": "other"}):
            self.request.reset_mock()
            self.request.side_effect = [self.old, {"data": [item]}, {**record, **change}]
            with self.subTest(change=change), self.assertRaises(Problem):
                self.client.rename(self.model, "Friendly")
            self.assertEqual(self.request.call_count, 3)
        updated = {**item, "name": "Friendly"}
        self.request.side_effect = [self.old, {"data": [item]}, record, updated, {"data": [updated]}]
        self.client.rename(self.model, "Friendly")
        self.assertEqual(
            self.request.call_args_list[-2],
            call("/api/v1/models/model/update", {**saved, "name": "Friendly"}),
        )

    def test_wrong_service_is_not_added(self):
        self.request.side_effect = [self.old, {"data": [{"id": "someone-else"}]}]
        with self.assertRaisesRegex(Problem, "expected model"):
            self.client.register(self.model)
        self.assertEqual(self.request.call_count, 2)

    def test_manual_connection_is_not_modified(self):
        self.old[URLS][0] = "http://alias:8000/v1/"
        for disabled in (True, False):
            self.old[CONFIGS]["0"]["enable"] = not disabled
            self.request.return_value = self.old
            with self.assertRaisesRegex(Problem, "disabled" if disabled else "different key"):
                self.client.register(self.model)
        self.assertEqual(self.request.call_count, 2)

    def test_unsupported_configs_are_rejected(self):
        for bad in [{KEYS: []}, {CONFIGS: {"legacy": {}}}, {ENABLED: False}, {"unknown": True}]:
            with self.subTest(bad=bad), self.assertRaises(Problem):
                registration.validate({**self.old, **bad})

    def test_credential_stays_on_server_and_is_bound_to_docker_target(self):
        link = Registration(self.path, "target")
        secret = f"sk-{secrets.token_urlsafe(24)}"
        with (
            patch.object(link, "target", return_value=("id", "stack", "172.25.0.4")) as target,
            patch.object(OpenWebUI, "config", return_value=self.old) as config,
        ):
            link.configure({"key": secret})
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(secret, json.dumps(link.status()))
            config.side_effect = Problem("denied")
            with self.assertRaises(Problem):
                link.configure({"key": f"sk-{secrets.token_urlsafe(24)}"})
            self.assertEqual(json.loads(self.path.read_text())["key"], secret)
            target.return_value = ("changed", "stack", "172.25.0.4")
            with self.assertRaisesRegex(Problem, "changed"):
                link.register(self.model)
            link.configure({"disconnect": True})
            self.assertFalse(self.path.exists())

    def test_connection_failure_does_not_stop_a_ready_model(self):
        link = Mock()
        link.status.return_value = {"connected": True}
        link.register.side_effect = Problem("reconnect")
        self.model.status = "stopped"
        ops = Operations(self.path, registration=link)
        ops.job = {"id": 123}
        with (
            patch.object(runtime, "discover", return_value=([self.model], None, None)),
            patch.object(runtime, "docker") as docker,
            patch("operations.read_one", return_value=Mock(status="serving")),
        ):
            ops.worker({"action": "start", "id": "new"})
        docker.assert_called_once_with("start", "new", timeout=60)
        self.assertIn("ready", ops.history[0]["message"])
        self.assertIn("reconnect", ops.history[0]["message"])
        self.assertNotIn(self.model.key, self.path.read_text())

    @patch.dict(os.environ, {"VLLM_CONTAINERS": ""})
    def test_generated_server_key_never_in_command(self):
        data = {
            "repo": "test/model",
            "image": "vllm/vllm-openai:local",
            "name": "new",
            "budget": 30,
            "context": 32768,
            "port": 8002,
            "network": "stack",
        }
        with (
            patch.object(runtime, "discover", return_value=([], None, "stack")),
            patch.object(runtime, "images", return_value=[data["image"]]),
            patch.object(runtime, "docker") as docker,
        ):
            runtime.create(copy.copy(data), registration=True)
            generated = docker.call_args.kwargs["env"]["VLLM_API_KEY"]
            self.assertGreater(len(generated), 32)
            self.assertNotIn(generated, str(docker.call_args.args))
            self.assertIn("VLLM_API_KEY", docker.call_args.args)
            self.assertIn("model-webui.created=true", docker.call_args.args)
