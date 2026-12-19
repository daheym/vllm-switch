"""Adapter selection stays inside the host library or public Hub repository IDs."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import adapters
import runtime
from operations import Operations
from runtime import Problem


class AdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"VLLM_ADAPTERS_DIR": tmp.name, "VLLM_CONTAINERS": ""})
        env.start()
        self.addCleanup(env.stop)
        self.config = {"base_model_name_or_path": "org/Base", "peft_type": "LORA", "r": 8}
        self.create_adapter("demo/vllm")
        self.item = {"name": "code", "source": "demo"}
        self.hub = {
            "siblings": [
                {"rfilename": f} for f in ("adapter_config.json", "adapter_model.safetensors")
            ]
        }
        self.model = runtime.Model.from_docker(
            {
                "Id": "abc",
                "Name": "/chat",
                "State": {"Status": "running"},
                "Config": {
                    "Cmd": [
                        "org/Base",
                        "--served-model-name",
                        "base",
                        "--enable-lora",
                        "--max-lora-rank",
                        "16",
                        "--lora-modules",
                        "fixed=/test",
                        '{"name":"pinned","path":"/path"}',
                    ],
                    "Image": "vllm/vllm-openai:test",
                    "Env": ["VLLM_ALLOW_RUNTIME_LORA_UPDATING=True"],
                },
                "NetworkSettings": {"Ports": {}},
                "HostConfig": {"NetworkMode": "host", "AutoRemove": False},
                "Mounts": [{"Source": tmp.name, "Destination": "/adapters", "Type": "bind"}],
            }
        )
        self.model.status = "serving"
        self.model.listed = True
        self.model.requests = 0

    def create_adapter(self, subdir, **options):
        folder = self.root / subdir
        folder.mkdir(parents=True)
        (folder / "adapter_config.json").write_text(json.dumps({**self.config, **options}))
        (folder / "adapter_model.safetensors").write_bytes(b"fixture")
        return folder

    def test_catalog_nested_metadata_and_private_paths(self):
        self.create_adapter("other", base_model_name_or_path="/private/dir", rank_pattern={"q": 17})
        self.create_adapter("wrong", peft_type="PREFIX_TUNING")
        self.create_adapter("bad", r=True)
        self.create_adapter("absent").joinpath("adapter_model.safetensors").unlink()
        (self.root / "escape").symlink_to(self.root / "demo", target_is_directory=True)
        weights = self.create_adapter("linked") / "adapter_model.safetensors"
        weights.unlink()
        weights.symlink_to(self.root / "other" / weights.name)
        self.assertEqual(
            adapters.catalog(),
            [
                {"source": "demo", "base": "org/Base", "rank": 8},
                {"source": "other", "base": "", "rank": 17},
            ],
        )
        self.assertNotIn(str(self.root), json.dumps(self.model.public()))
        for s in (
            "escape",
            "linked",
            "absent",
            "bad",
            "../bad",
            "/tmp/file",
            "file:///x",
            "https://x/y",
            "-flag",
            "org/name?x",
            "org/../name",
            [],
            None,
        ):
            with self.subTest(s=s), patch("adapters.hub_json") as fetch, self.assertRaises(Problem):
                adapters.resolve(s)
            fetch.assert_not_called()

    def test_docker_creation_passes_only_validated_mounts_and_flags(self):
        config = {**self.config, "r": 24}
        data = {
            "name": "demo-model",
            "image": self.model.image,
            "port": 8100,
            "context": 4096,
            "budget": 25,
            "repo": "org/Base",
            "adapters": [self.item, {"name": "other", "source": "org/other"}],
        }
        with (
            patch("runtime.images", return_value=[self.model.image]),
            patch("runtime.discover", return_value=([], None, None)),
            patch("runtime.docker") as docker,
            patch("adapters.hub_json", side_effect=[self.hub, config]) as fetch,
        ):
            runtime.create(data)
        args = docker.call_args.args
        self.assertEqual(
            args[args.index("--mount") + 1],
            f"type=bind,src={self.root}/demo/vllm,dst=/adapters/code,readonly",
        )
        self.assertLess(args.index("--mount"), args.index(self.model.image))
        self.assertEqual(
            args[-8:],
            (
                "--enable-lora",
                "--max-lora-rank",
                "32",
                "--max-loras",
                "2",
                "--lora-modules",
                "code=/adapters/code",
                "other=org/other",
            ),
        )
        self.assertNotIn("VLLM_ALLOW_RUNTIME_LORA_UPDATING", str(args))
        self.assertEqual(fetch.call_args_list[0].args[0], "/api/models/org/other")

    def test_reject_invalid_public_repos_and_base_mismatch(self):
        for info in ({"gated": True, **self.hub}, {"siblings": []}, {}):
            with patch("adapters.hub_json", return_value=info), self.assertRaises(Problem):
                adapters.resolve("org/adapter")
        with self.assertRaisesRegex(Problem, "base model"):
            adapters.startup([self.item], "org/Quantized", "test")
        adapters.startup([{**self.item, "confirmBase": True}], "org/Quantized", "test")
        for items in (
            None,
            {},
            [self.item] * 2,
            [None],
            [{**self.item, "name": "base"}],
            [{**self.item, "name": "--flag"}],
            [{**self.item, "name": "a=/b"}],
        ):
            with self.assertRaises(Problem):
                adapters.startup(items, "org/Base", "base")

    def test_live_load_verifies_adapter_and_refreshes_existing_provider(self):
        model = self.model
        model.internal_url = "http://chat:8000/v1"
        model.key = "fixture"
        model.request = Mock(
            side_effect=[
                "OK",
                json.dumps({"data": [{"id": "base"}, {"id": "code", "parent": "base"}]}),
            ]
        )
        registration = Mock()
        registration.status.return_value = {"connected": True}
        registration.register.return_value = "Model list refreshed."
        ops = Operations(self.root / "history.json", registration=registration)
        ops.job = {}
        with patch("runtime.discover", return_value=([model], None, None)):
            msg = ops.run({"action": "load_lora", "id": model.id, "adapter": self.item})
        self.assertIn("Loaded code", msg)
        self.assertEqual(model.removable, ["code"])
        self.assertEqual(
            model.request.call_args_list,
            [
                call(
                    "/v1/load_lora_adapter",
                    post=True,
                    body={"lora_name": "code", "lora_path": "/adapters/demo/vllm"},
                ),
                call("/v1/models"),
            ],
        )
        registration.register.assert_called_once_with(model, create=False)
        model.request.reset_mock()
        model.request.side_effect = ["OK", '{"data":[{"id":"base"}]}']
        adapters.change(model, "code", unload=True)
        self.assertEqual(model.removable, [])
        self.assertEqual(
            model.request.call_args_list[0],
            call("/v1/unload_lora_adapter", post=True, body={"lora_name": "code"}),
        )

    def test_no_live_change_if_unsupported_busy_duplicate_or_rank_too_high(self):
        model = self.model
        model.request = Mock()
        for key, value in (
            ("lora_runtime", False),
            ("lora_local", False),
            ("requests", 1),
            ("status", "sleeping"),
            ("listed", False),
            ("weights", ["base", "code"]),
            ("lora_rank", 4),
        ):
            with self.subTest(key=key), patch.object(model, key, value), self.assertRaises(Problem):
                adapters.change(model, self.item)
        model.request.assert_not_called()
        model.request.side_effect = ["OK", '{"data":[{"id":"base"}]}']
        with self.assertRaisesRegex(Problem, "did not confirm"):
            adapters.change(model, self.item)

    def test_cannot_unload_startup_weights(self):
        model = self.model
        model.request = Mock(
            return_value=json.dumps(
                {
                    "data": [
                        {"id": "base"},
                        {"id": "fixed", "parent": "base"},
                        {"id": "pinned", "parent": "base"},
                    ]
                }
            )
        )
        model.list_weights()
        for name in ("base", "fixed", "pinned", "missing"):
            with self.assertRaises(Problem):
                adapters.change(model, name, unload=True)
        model.request.assert_called_once_with("/v1/models")
