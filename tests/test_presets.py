import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import gb10
import presets
import registration
from runtime import Problem


class ReasoningTests(unittest.TestCase):
    def setUp(self):
        self.model = SimpleNamespace(
            id="container",
            repo=gb10.CHECKPOINT,
            alias="nemo",
            internal_urls=("http://local:8000/v1",),
            key="provider-key",
        )
        self.client = registration.OpenWebUI("127.0.0.1", "admin-key")
        self.record = {
            "id": "nemo",
            "name": "My model",
            "is_active": True,
            "version_id": "v1",
            "base_model_id": None,
            "params": {
                "compact_token_threshold": 120000,
                "system": "confidential",
                "model_controls": {"topic": {"options": {"one": {"params": {"temperature": 0.8}}}}},
            },
            "meta": {"tags": ["custom"]},
            "write_access": True,
            "access_grants": [{"principal_id": "x"}],
        }
        self.item = {
            "id": "nemo",
            "name": "My model",
            "info": {"id": "nemo", "version_id": "v1"},
            "owned_by": "openai",
            "urlIdx": 0,
        }
        self.client.config = Mock(
            return_value={
                registration.URLS: ["http://local:8000/v1"],
                registration.KEYS: ["provider-key"],
                registration.CONFIGS: {"0": {"enable": True}},
            }
        )
        self.client.refresh_models = Mock(return_value=[self.item])
        self.client.request = Mock(side_effect=self.request)

    def request(self, path, body=None):
        if body is None:
            self.assertEqual(path, "/api/v1/models/model?id=nemo")
        else:
            self.assertEqual(path, "/api/v1/models/model/update")
            self.record.update(body)
            self.item["info"]["version_id"] = self.record["version_id"] = "v2"
        return copy.deepcopy(self.record)

    def data(self):
        preview = self.client.reasoning(self.model)
        self.assertNotIn("confidential", json.dumps(preview))
        self.assertNotIn("principal", json.dumps(preview))
        return {
            "default": "standard",
            "labels": presets.DEFAULT_LABELS,
            "revision": preview["revision"],
        }

    def test_publish_then_update_without_touching_unrelated_fields(self):
        data = self.data()
        before = copy.deepcopy(self.record)
        self.client.reasoning(self.model, data)
        self.assertEqual(
            self.record["params"]["model_controls"]["reasoning"]["default"], "standard"
        )
        old = copy.deepcopy(self.record["params"])
        old["model_controls"].pop("reasoning")
        self.assertEqual(old, before["params"])
        for key in ("access_grants", "name", "meta"):
            self.assertEqual(self.record[key], before[key])
        self.assertTrue(self.client.reasoning(self.model)["installed"])
        data = self.data()
        self.assertIn("already", self.client.reasoning(self.model, data))
        self.client.reasoning(self.model, {**data, "default": "fast"})
        self.assertEqual(self.record["params"]["model_controls"]["reasoning"]["default"], "fast")

    def test_concurrent_manual_edit_and_provider_substitution_blocked(self):
        data = self.data()
        self.record["params"]["system"] = "edited"
        with self.assertRaisesRegex(Problem, "changed"):
            self.client.reasoning(self.model, data)
        self.item["urlIdx"] = 1
        with self.assertRaises(Problem):
            self.client.reasoning(self.model, data)
        self.assertFalse(any(len(call.args) > 1 for call in self.client.request.call_args_list))

    def test_preserve_manual_controls_and_block_invalid_input(self):
        for bad in (
            {"default": "unbounded"},
            {"labels": {"fast": "custom"}},
            {"labels": {**presets.DEFAULT_LABELS, "deep": "Fast"}},
        ):
            with self.assertRaises(Problem):
                self.client.reasoning(self.model, {**self.data(), **bad})
        self.record["params"]["model_controls"]["reasoning"] = {"label": "my custom control"}
        with self.assertRaises(Problem):
            self.client.reasoning(self.model)
        self.assertFalse(any(len(call.args) > 1 for call in self.client.request.call_args_list))

    def test_family_effort_mapping(self):
        for repo, effort in (
            (gb10.CHECKPOINT, "max"),
            ("meta-models/Muse-Glimmer-1.5-30B-NVFP4", "xhigh"),
            ("RadixArk/Qwen4-35B-A3B-NVFP4", "xhigh"),
            ("thinkingmachines/Inkling-2-Mini", "max"),
        ):
            menu = presets.build(repo, "standard", presets.DEFAULT_LABELS)
            self.assertEqual(menu["options"]["deep"]["params"], {"reasoning_effort": effort})
        with self.assertRaises(Problem):
            presets.build("unknown/model", "deep", presets.DEFAULT_LABELS)

    def test_qwen35_binary_menu_and_conflicts(self):
        self.model.repo = "Qwen/Qwen3.5-4B"
        repo = self.model.repo
        labels = presets.defaults(repo)
        preview = self.client.reasoning(self.model)
        self.assertEqual(preview["menu"]["label"], "Thinking")
        for key in ("fast", "standard"):
            option = preview["menu"]["options"][key]
            self.assertEqual(
                option["params"], {"chat_template_kwargs": {"enable_thinking": key == "standard"}}
            )
        with self.assertRaises(Problem):
            presets.build(repo, "deep", labels)
        with self.assertRaises(Problem):
            presets.build(repo, "standard", presets.DEFAULT_LABELS)
        self.record["params"]["custom_params"] = {
            "chat_template_kwargs": {"enable_thinking": False}
        }
        with self.assertRaises(Problem):
            self.client.reasoning(self.model)
        self.assertFalse(any(len(call.args) > 1 for call in self.client.request.call_args_list))
