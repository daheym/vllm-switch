"""Model edits must preserve private settings and only affect the intended container."""

import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import call, patch

import adapters
import compose_lora
import model_cache
import runtime
from operations import Operations
from runtime import Model, Problem


class ManagedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, VLLM_CONTAINERS="", VLLM_ADAPTERS_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.ops = Operations(self.root / "history.json")
        self.ops.job = {"id": 1}
        image = "vllm/vllm-openai:local"
        self.info = {
            "Id": "old",
            "Name": "/example",
            "Image": "sha256:local",
            "State": {"Status": "exited", "ExitCode": 1, "StartedAt": "a"},
            "Config": {
                "Image": image,
                "Cmd": runtime.server_command("org/model", "example", 0.3, 128000),
                "Env": ["VLLM_API_KEY=private-key-for-webui"],
                "Labels": {"model-webui.created": "true"},
            },
            "HostConfig": {
                "NetworkMode": "webui",
                "AutoRemove": False,
                "PortBindings": {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8002"}]},
            },
            "NetworkSettings": {"Networks": {"webui": {}}},
        }
        self.model = Model.from_docker(self.info)
        self.edit = {
            "action": "edit",
            "id": "old",
            "repo": "org/model",
            "image": image,
            "port": 8002,
            "budget": 15,
            "context": 128000,
        }
        self.delete = {"action": "delete", "id": "old", "confirmName": "example"}
        self.models = [self.model]
        self.slots = {}
        for name, result in (
            ("discover", (self.models, None, "webui")),
            ("images", [image]),
            (
                "image_parsers",
                {
                    "tools": ["mistral", "qwen3_coder", "gemma4", "muse_glimmer"],
                    "reasoning": ["mistral", "qwen3", "gemma4", "muse_glimmer"],
                    "gemma4_template": True,
                },
            ),
            ("inspect", [self.info]),
            ("docker", None),
        ):
            ctx = patch.object(runtime, name, return_value=result)
            self.slots[name] = ctx.start()
            self.addCleanup(ctx.stop)
        self.docker = self.slots["docker"]

    def test_nemochonk_profile_validates_and_preserves_launch_options(self):
        body = {
            **self.edit,
            "action": "create",
            "repo": runtime.NEMOCHONK_REPO,
            "profile": "nemochonk",
            "name": "nano",
            "budget": 65,
            "context": 262144,
            "port": 8003,
        }
        for change in ({"repo": "other/repo"}, {"profile": "--privileged"}, {"profile": []}):
            with self.subTest(change=change), self.assertRaises(Problem):
                self.ops.run({**body, **change})
        self.docker.assert_not_called()
        self.ops.run(body)
        args = self.docker.call_args.args
        self.assertIn("model-webui.profile=nemochonk", args)
        self.assertIn("HF_HUB_DOWNLOAD_TIMEOUT=120", args)
        self.assertNotIn("--privileged", args)
        self.assertNotIn("--trust-remote-code", args)
        self.assertIn("--enable-auto-tool-choice", args)
        for flag in (
            "tokenizer-mode",
            "config-format",
            "load-format",
            "tool-call-parser",
            "reasoning-parser",
        ):
            self.assertEqual(runtime.option(args, "--" + flag), "mistral")
        self.assertEqual(
            json.loads(runtime.option(args, "--speculative-config")),
            {"method": "mtp", "num_speculative_tokens": 3},
        )
        self.info["Config"]["Cmd"] = runtime.server_command(
            body["repo"], "example", 0.65, 262144, "nemochonk"
        )
        self.info["Config"]["Labels"]["model-webui.profile"] = "nemochonk"
        self.models[:] = [Model.from_docker(self.info)]
        self.assertEqual(self.models[0].public()["profile"], "nemochonk")
        self.docker.reset_mock()
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        self.ops.run({**self.edit, "repo": body["repo"], "budget": 65})
        replacement = self.docker.call_args_list[1].args
        self.assertIn("model-webui.profile=nemochonk", replacement)
        self.assertEqual(runtime.option(replacement, "--max-model-len"), "128000")
        self.assertEqual(runtime.option(replacement, "--load-format"), "mistral")

    def test_muse_glimmer_dflash_and_automatic_context_survive_edits(self):
        body = {
            **self.edit,
            "repo": "meta-models/Muse-Glimmer-1.5-30B-NVFP4",
            "profile": "muse_glimmer",
            "budget": 70,
            "context": "auto",
        }
        for change in (
            {"repo": body["repo"] + "-assistant"},
            {"profile": "standard"},
            {"context": None},
            {"context": "128000"},
            {"context": 0},
            {"budget": True},
            {"draftTokens": 15},
            {"toolParser": "hermes"},
        ):
            with self.subTest(change=change), self.assertRaises(Problem):
                self.ops.run({**body, **change})
        with (
            patch.dict(self.slots["image_parsers"].return_value, tools=["hermes"]),
            self.assertRaisesRegex(Problem, "tool-call-parser muse_glimmer"),
        ):
            self.ops.run(body)
        self.docker.assert_not_called()
        self.ops.run({**body, "action": "create", "port": 8003, "name": "muse"})
        args = self.docker.call_args.args
        self.assertIn("model-webui.profile=muse_glimmer", args)
        self.assertIn("model-webui-cache:/root/.cache/huggingface", args)
        self.assertIn("--enable-auto-tool-choice", args)
        self.assertIn("--skip-mm-profiling", args)
        self.assertFalse({"--privileged", "--ipc=host", "--trust-remote-code"} & set(args))
        for flag, expected in {
            "--served-model-name": "muse",
            "--gpu-memory-utilization": "0.7",
            "--max-model-len": "auto",
            "--generation-config": "auto",
            "--tensor-parallel-size": "1",
            "--max-num-seqs": "64",
            "--tool-call-parser": "muse_glimmer",
            "--reasoning-parser": "muse_glimmer",
        }.items():
            self.assertEqual(runtime.option(args, flag), expected)
        speculative = runtime.option(args, "--speculative-config")
        self.assertEqual(
            json.loads(speculative),
            {
                "method": "dflash",
                "model": body["repo"] + "-assistant",
                "num_speculative_tokens": 15,
            },
        )
        cfg = self.info["Config"]
        cfg["Labels"]["model-webui.profile"] = "muse_glimmer"
        cfg["Cmd"] = runtime.server_command(body["repo"], "example", 0.7, "auto", "muse_glimmer")
        self.models[:] = [Model.from_docker(self.info)]
        self.assertIsNone(self.models[0].context)
        with self.assertRaisesRegex(Problem, "Change a model setting"):
            self.ops.run(body)
        for context in ("auto", 131072):
            self.docker.side_effect = ["sha256:local", "new", "", "", ""]
            self.ops.run({**body, "budget": 55, "context": context})
            saved = self.docker.call_args_list[-4].args
            self.assertEqual(runtime.option(saved, "--max-model-len"), str(context))
            self.assertEqual(runtime.option(saved, "--speculative-config"), speculative)

    def test_gemma4_tools_can_replace_a_standard_launch_and_survive_edits(self):
        repo = "google/gemma-4-E2B-it"
        for invalid in ("other/gemma-4-E2B-it", "google/gemma-4-E2B", "google/gemma-3-4b-it"):
            with self.assertRaises(Problem):
                runtime.server_command(invalid, "example", 0.15, 128000, "gemma4")
        cfg = self.info["Config"]
        cfg["Cmd"] = runtime.server_command(repo, "example", 0.15, 128000)
        self.assertNotIn("--enable-auto-tool-choice", cfg["Cmd"])
        self.models[:] = [Model.from_docker(self.info)]
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        self.ops.run({**self.edit, "repo": repo, "profile": "gemma4"})
        args = self.docker.call_args_list[1].args
        self.assertIn("model-webui.profile=gemma4", args)
        self.assertIn("--enable-auto-tool-choice", args)
        self.assertEqual(runtime.option(args, "--reasoning-parser"), "gemma4")
        self.assertEqual(runtime.option(args, "--tool-call-parser"), "gemma4")
        self.assertEqual(
            runtime.option(args, "--chat-template"), "examples/tool_chat_template_gemma4.jinja"
        )
        self.assertNotIn("--trust-remote-code", args)
        cfg["Cmd"] = list(args[args.index(repo) :])
        cfg["Labels"]["model-webui.profile"] = "gemma4"
        self.models[:] = [Model.from_docker(self.info)]
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        self.ops.run({**self.edit, "repo": repo, "context": 8192})
        updated = self.docker.call_args_list[-4].args
        self.assertIn("model-webui.profile=gemma4", updated)
        self.assertEqual(runtime.option(updated, "--tool-call-parser"), "gemma4")

    def test_missing_image_support_is_detected_before_replacement(self):
        body = {**self.edit, "repo": runtime.GEMMA4_REPOS[0], "profile": "gemma4"}
        inventory = self.slots["image_parsers"]
        for key in ("tools", "reasoning", "gemma4_template"):
            with (
                self.subTest(key=key),
                patch.dict(
                    inventory.return_value,
                    {key: False if key == "gemma4_template" else ["mistral"]},
                ),
                self.assertRaises(Problem),
            ):
                self.ops.run(body)
        self.docker.assert_not_called()
        inventory.side_effect = Problem("No registry.")
        with self.assertRaisesRegex(Problem, "No registry"):
            self.ops.run({**self.edit, "profile": "tools", "toolParser": "mistral"})
        self.docker.assert_not_called()
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        self.ops.run(body)  # Existing built-in profiles remain available on older image layouts.

    def test_manual_tools_use_only_installed_parsers(self):
        body = {**self.edit, "profile": "tools", "toolParser": "qwen3_coder"}
        for invalid in ("", "invented", "--api-key", "qwen3_coder --port", [], None, 123):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                self.ops.run({**body, "toolParser": invalid})
        for invalid in ("qwen3_coder", "--trust-remote-code", {}, None):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                self.ops.run({**body, "reasoningParser": invalid})
        with self.assertRaises(Problem):
            self.ops.run({**body, "profile": "standard"})
        self.docker.assert_not_called()
        self.ops.run({**body, "action": "create", "port": 8003, "name": "new"})
        args = self.docker.call_args.args
        self.assertIn("model-webui.profile=tools", args)
        self.assertIn("--enable-auto-tool-choice", args)
        self.assertEqual(runtime.option(args, "--tool-call-parser"), "qwen3_coder")
        self.assertNotIn("--reasoning-parser", args)

    def test_manual_parser_only_edit_and_return_to_standard(self):
        cfg = self.info["Config"]
        cfg["Labels"]["model-webui.profile"] = "tools"
        cfg["Cmd"] = runtime.server_command(
            "org/model", "example", 0.15, 128000, "tools", tool="qwen3_coder", reasoning="qwen3"
        )
        self.models[:] = [Model.from_docker(self.info)]
        public = self.models[0].public()
        self.assertEqual(public["tool_parser"], "qwen3_coder")
        self.assertEqual(public["reasoning_parser"], "qwen3")
        with self.assertRaisesRegex(Problem, "Change a model setting"):
            self.ops.run(self.edit)
        for changes, parser, reasoning in (
            ({"port": 8042}, "qwen3_coder", "qwen3"),
            ({"reasoningParser": ""}, "qwen3_coder", None),
            ({"toolParser": "gemma4"}, "gemma4", "qwen3"),
            ({"profile": "standard"}, None, None),
        ):
            self.docker.side_effect = ["sha256:local", "new", "", "", ""]
            self.ops.run({**self.edit, **changes})
            updated = self.docker.call_args_list[-4].args
            self.assertEqual(runtime.option(updated, "--tool-call-parser"), parser)
            self.assertEqual(runtime.option(updated, "--reasoning-parser"), reasoning)
            self.assertEqual("--enable-auto-tool-choice" in updated, bool(parser))

    def test_qwen35_uses_native_tool_and_reasoning_parsers(self):
        with self.assertRaises(Problem):
            runtime.server_command("other/model", "example", 0.15, 131072, "qwen35")
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        self.ops.run({**self.edit, "repo": runtime.QWEN35_REPO, "profile": "qwen35"})
        args = self.docker.call_args_list[1].args
        self.assertIn("model-webui.profile=qwen35", args)
        self.assertIn("--enable-auto-tool-choice", args)
        self.assertEqual(runtime.option(args, "--reasoning-parser"), "qwen3")
        self.assertEqual(runtime.option(args, "--tool-call-parser"), "qwen3_coder")
        self.assertNotIn("--trust-remote-code", args)

    def test_offline_edit_is_validated_and_persists(self):
        with self.assertRaises(Problem):
            self.ops.run({**self.edit, "offline": "false"})
        self.docker.assert_not_called()
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        self.ops.run({**self.edit, "budget": 30, "offline": True})
        args = self.docker.call_args_list[1].args
        self.assertIn("HF_HUB_OFFLINE=1", args)
        self.assertIn("HF_HUB_DISABLE_TELEMETRY=1", args)
        self.assertIn("VLLM_NO_USAGE_STATS=1", args)
        self.assertIn("no-new-privileges", args)
        self.info["Config"]["Env"].append("HF_HUB_OFFLINE=1")
        previous = runtime.Model.from_docker(self.info)
        self.assertIs(previous.public()["offline"], True)
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        runtime.create({**self.edit, "name": previous.name}, previous=previous)
        self.assertIn("HF_HUB_OFFLINE=1", self.docker.call_args_list[-4].args)

    def test_edit_preserves_identity_network_key_and_modules(self):
        folder = self.root / "demo" / "vllm"
        folder.mkdir(parents=True)
        (folder / "adapter_config.json").write_text('{"r":8,"peft_type":"LORA"}')
        (folder / "adapter_model.safetensors").write_bytes(b"fixture")
        modules = [
            "--enable-lora",
            "--max-lora-rank",
            "8",
            "--max-loras",
            "2",
            "--lora-modules",
            "demo=/adapters/demo",
            "remote=org/remote",
        ]
        self.info["Config"]["Cmd"].extend(modules)
        self.info["Mounts"] = [
            {
                "Type": "bind",
                "Source": str(folder),
                "Destination": "/adapters/demo",
                "RW": False,
            }
        ]
        self.models[:] = [Model.from_docker(self.info)]
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        with patch("adapters.hub_json") as fetch:
            result = self.ops.run(self.edit)
            fetch.assert_not_called()
        self.assertIn("Updated example", result)
        self.assertNotIn("private-key", result + json.dumps(self.models[0].public()))
        args = self.docker.call_args_list[1].args
        self.assertIn("127.0.0.1:8002:8000", args)
        self.assertIn("model-webui-cache:/root/.cache/huggingface", args)
        self.assertIn(f"type=bind,src={folder},dst=/adapters/demo,readonly", args)
        self.assertEqual(list(args[-len(modules) :]), modules)
        self.assertEqual(runtime.option(args, "--network"), "webui")
        self.assertEqual(runtime.option(args, "--served-model-name"), "example")
        self.assertEqual(runtime.option(args, "--gpu-memory-utilization"), "0.15")
        self.assertEqual(
            self.docker.call_args_list[1].kwargs["env"]["VLLM_API_KEY"],
            "private-key-for-webui",
        )
        self.assertNotIn("private-key", str(args))
        self.assertEqual(
            self.docker.call_args_list[-2:],
            [call("rename", "new", "example"), call("rm", "old", timeout=30)],
        )

    def test_delete_requires_exact_name_id_and_current_preview(self):
        for change in (
            {"confirmName": None},
            {"confirmName": "other"},
            {"id": "missing"},
            {"release": ["old"]},
        ):
            with self.assertRaises(Problem):
                self.ops.run({**self.delete, **change})
        self.docker.assert_not_called()
        with self.assertRaisesRegex(Problem, "Review deletion"):
            self.ops.run(self.delete)
        self.delete["confirmation"] = self.ops.model_preview(self.delete)
        self.assertEqual(self.delete["confirmation"]["cache"]["state"], "unsupported")
        self.ops.run(self.delete)
        self.docker.assert_called_once_with("rm", "old", timeout=30)

    def cache_fixture(self):
        self.info["Mounts"] = [
            {
                "Type": "volume",
                "Name": model_cache.VOLUME,
                "Destination": model_cache.HOME,
                "Source": "/private/cache",
                "RW": True,
            }
        ]
        plan = {"state": "remove", "bytes": 1234, "revisions": 1, "version": "initial"}
        self.docker.side_effect = lambda *a, **kw: json.dumps(plan) if a[0] == "run" else "old"
        return plan

    def test_delete_uses_server_mount_and_read_only_preview_before_cleanup(self):
        self.cache_fixture()
        data = dict(self.delete, repo="someone/else", path="/sensitive", volume="bad")
        data["confirmation"] = self.ops.model_preview(data)
        self.assertNotIn("/private/", json.dumps(data["confirmation"]))
        self.assertIn("Removed cached weights", self.ops.run(data))
        calls = self.docker.call_args_list
        self.assertEqual([c.args[0] for c in calls], ["ps", "run", "ps", "run", "rm", "ps", "run"])
        for i in (1, 3, 6):
            args = calls[i].args
            mount = runtime.option(args, "--mount")
            self.assertEqual("readonly" in mount, i != 6)
            self.assertIn("source=model-webui-cache,", mount)
            self.assertEqual(args[-2], "org/model")
            self.assertIn("--network=none", args)
            self.assertNotIn("private-key", str(args))
        self.assertIn("volume-subpath=hub", mount)

    def test_no_cleanup_on_cache_change_or_docker_failure(self):
        plan = self.cache_fixture()
        self.delete["confirmation"] = self.ops.model_preview(self.delete)
        plan["version"] = "new"
        with self.assertRaisesRegex(Problem, "Review deletion"):
            self.ops.run(self.delete)
        self.assertNotIn("rm", [c.args[0] for c in self.docker.call_args_list])
        self.delete["confirmation"] = self.ops.model_preview(self.delete)
        self.docker.side_effect = ["old", json.dumps(plan), Problem("rm failed")]
        with self.assertRaisesRegex(Problem, "rm failed"):
            self.ops.run(self.delete)
        self.assertEqual(self.docker.call_args.args, ("rm", "old"))

    def test_cache_error_after_delete_reports_partial_success_and_clears_display_name(
        self,
    ):
        plan = self.cache_fixture()
        self.ops.save_name("example", "Old title")
        self.delete["confirmation"] = self.ops.model_preview(self.delete)
        self.docker.side_effect = ["old", json.dumps(plan), "", "", Problem("failed")]
        with self.assertRaisesRegex(Problem, "Deleted example. Cache cleanup incomplete"):
            self.ops.run(self.delete)
        self.assertEqual(self.ops.names, {})

    def test_variant_and_other_users_keep_weights(self):
        self.cache_fixture()
        peer = deepcopy(self.info)
        peer["Id"] = "hidden"
        self.slots["inspect"].return_value = [self.info, peer]
        for args in (
            ["org/model"],
            ["org/other", "--tokenizer", "org/model"],
            ["org/other", "--lora-modules", "code=org/model"],
            ["unknown"],
        ):
            peer["Config"]["Cmd"] = args
            self.assertEqual(self.ops.model_preview(self.delete)["cache"]["state"], "shared")
        self.model.variant_of = "base"
        self.assertEqual(self.ops.model_preview(self.delete)["cache"]["state"], "variant")
        self.assertFalse(any(c.args[0] == "run" for c in self.docker.call_args_list))
        self.model.variant_of = None
        peer["Config"]["Cmd"] = ["org/model-v2"]
        self.assertEqual(self.ops.model_preview(self.delete)["cache"]["state"], "remove")
        peer["Mounts"][0]["Source"] = "/another/cache"
        peer["Config"]["Cmd"] = ["org/model"]
        self.assertEqual(self.ops.model_preview(self.delete)["cache"]["state"], "remove")

    def test_unknown_mounts_overrides_and_local_paths_never_start_worker(self):
        self.cache_fixture()
        mount = self.info["Mounts"][0]
        for changed in ({"Type": "bind"}, {"Name": "other"}, {"RW": False}):
            with patch.dict(mount, changed):
                self.assertEqual(
                    self.ops.model_preview(self.delete)["cache"]["state"], "unsupported"
                )
        for repo in ("../escape", "/models/hub", "org/../../data", "local"):
            self.model.repo = repo
            self.assertEqual(self.ops.model_preview(self.delete)["cache"]["state"], "unsupported")
        self.model.repo = "org/model"
        self.info["Config"]["Env"].append("HF_HUB_CACHE=/custom")
        self.assertEqual(self.ops.model_preview(self.delete)["cache"]["state"], "unsupported")
        self.docker.assert_not_called()

    def test_lan_uses_server_address_and_keeps_key_private(self):
        self.ops.lan_ip = "192.168.10.5"
        data = {
            **self.edit,
            "action": "create",
            "name": "new",
            "port": 8003,
            "access": "lan",
            "apiKey": "unique-test-api-key",
            "lan_ip": "0.0.0.0",
        }
        self.ops.worker(data)
        args = self.docker.call_args.args
        self.assertIn("192.168.10.5:8003:8000", args)
        self.assertNotIn("--network", args)
        self.assertEqual(self.docker.call_args.kwargs["env"]["VLLM_API_KEY"], data["apiKey"])
        self.assertNotIn(data["apiKey"], str(args))
        self.assertNotIn(data["apiKey"], json.dumps(self.ops.state()))
        self.assertNotIn(data["apiKey"], self.ops.path.read_text())

    def test_lan_rejects_missing_or_unsafe_address_and_key_even_with_registration(self):
        body = {**self.edit, "name": "new", "port": 8003, "access": "lan", "network": "webui"}
        for address in (None, "0.0.0.0", "127.0.0.1", "8.8.8.8", "invalid"):
            with self.subTest(address=address), self.assertRaisesRegex(Problem, "LAN"):
                runtime.create({**body, "apiKey": "test-key-over-16-chars"}, lan_ip=address)
        for key in ("", "short", "space in this long key", "x" * 257, True, None):
            with self.subTest(key=key), self.assertRaisesRegex(Problem, "API key"):
                runtime.create({**body, "apiKey": key}, lan_ip="10.0.0.1", registration=True)
        for change in (
            {"access": "host"},
            {"access": "local"},
            {"access": "webui", "network": ""},
            {"network": "other"},
        ):
            with self.subTest(change=change), self.assertRaises(Problem):
                runtime.create(
                    {**body, "apiKey": "test-key-over-16-chars", **change}, lan_ip="10.0.0.1"
                )
        self.docker.assert_not_called()

    def test_change_access_only_and_preserve_existing_key(self):
        self.ops.lan_ip = "10.0.0.5"
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        self.ops.run({**self.edit, "budget": 30, "access": "lan", "network": "webui", "apiKey": ""})
        create = self.docker.call_args_list[1]
        self.assertIn("10.0.0.5:8002:8000", create.args)
        self.assertEqual(runtime.option(create.args, "--network"), "webui")
        self.assertEqual(create.kwargs["env"]["VLLM_API_KEY"], self.model.key)
        self.assertTrue(self.model.public()["has_key"])
        self.assertEqual(self.model.public()["access"], "webui")

    def test_lan_key_rotation_only(self):
        self.ops.lan_ip = "172.20.1.2"
        self.info["HostConfig"]["PortBindings"]["8000/tcp"][0]["HostIp"] = self.ops.lan_ip
        self.models[:] = [Model.from_docker(self.info)]
        self.assertEqual(self.models[0].public()["access"], "lan")
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        self.ops.run(
            {
                **self.edit,
                "budget": 30,
                "access": "lan",
                "network": "webui",
                "apiKey": "new-key-over-16-characters",
            }
        )
        create = self.docker.call_args_list[1]
        self.assertIn("172.20.1.2:8002:8000", create.args)
        self.assertEqual(create.kwargs["env"]["VLLM_API_KEY"], "new-key-over-16-characters")

    def test_edit_local_model_into_automatically_registered_webui(self):
        self.info["HostConfig"]["NetworkMode"] = "bridge"
        self.info["NetworkSettings"]["Networks"] = {"bridge": {}}
        self.info["Config"]["Env"] = []
        self.models[:] = [Model.from_docker(self.info)]
        self.ops.registration = unittest.mock.Mock()
        self.ops.registration.status.return_value = {"connected": True}
        self.docker.side_effect = ["sha256:local", "new", "", "", ""]
        self.ops.run({**self.edit, "budget": 30, "access": "webui", "network": "webui"})
        create = self.docker.call_args_list[1]
        self.assertIn("127.0.0.1:8002:8000", create.args)
        self.assertEqual(runtime.option(create.args, "--network"), "webui")
        self.assertTrue(create.kwargs["env"]["VLLM_API_KEY"].startswith("sk-"))
        self.ops.registration.register.assert_not_called()

    def test_refuse_running_unmanaged_or_stale_targets(self):
        for field, value in (
            ("managed", False),
            ("compose_service", "chat"),
            ("ephemeral", True),
            ("status", "serving"),
            ("status", "sleeping"),
            ("status", "loading"),
            ("status", "paused"),
        ):
            for data in (self.edit, self.delete):
                with (
                    self.subTest(field=field, value=value),
                    patch.object(self.model, field, value),
                    self.assertRaises(Problem),
                ):
                    self.ops.run(data)
        with patch.dict(os.environ, VLLM_CONTAINERS="example"):
            for data in (self.edit, self.delete):
                with self.assertRaises(Problem):
                    self.ops.run(data)
        self.info["State"]["Status"] = "running"
        with self.assertRaises(Problem):
            self.ops.run(self.delete)
        self.docker.assert_not_called()

    def test_reuse_create_validation_and_reject_other_model_port(self):
        self.models.append(deepcopy(self.model))
        self.models[-1].id = "other"
        self.models[-1].endpoint = ("127.0.0.1", 8001)
        for key, value in (
            ("image", "--privileged"),
            ("repo", "--flag"),
            ("budget", True),
            ("context", 0),
            ("budget", 101),
            ("port", 80),
            ("port", 8001),
            ("budget", 30),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(Problem):
                self.ops.run({**self.edit, key: value})
        self.docker.assert_not_called()

    def test_staged_failure_or_race_keeps_existing_container(self):
        self.docker.side_effect = ["sha256:local", Problem("create failed")]
        with self.assertRaisesRegex(Problem, "create failed"):
            self.ops.run(self.edit)
        self.assertEqual(self.docker.call_count, 2)
        self.docker.reset_mock()
        changed = deepcopy(self.info)
        changed["State"]["Status"] = "running"
        self.slots["inspect"].side_effect = [[self.info], [changed]]
        self.docker.side_effect = ["sha256:local", "new", ""]
        with self.assertRaisesRegex(Problem, "Original container kept"):
            self.ops.run(self.edit)
        self.assertEqual(self.docker.call_args_list[2:], [call("rm", "new", timeout=30)])

    def test_failed_swap_restores_original_but_timeout_leaves_both(self):
        self.docker.side_effect = [
            "sha256:local",
            "new",
            "",
            Problem("conflict"),
            "",
            "",
        ]
        with self.assertRaisesRegex(Problem, "Original container kept"):
            self.ops.run(self.edit)
        self.assertEqual(
            self.docker.call_args_list[-2:],
            [call("rename", "old", "example"), call("rm", "new", timeout=30)],
        )
        self.docker.reset_mock()
        self.docker.side_effect = [
            "sha256:local",
            "new",
            "",
            runtime.CommandTimeout("timeout"),
        ]
        with self.assertRaisesRegex(Problem, "timed out"):
            self.ops.run(self.edit)
        self.assertEqual(self.docker.call_count, 4)

    def test_mount_outside_library_rejected(self):
        args = [
            "--enable-lora",
            "--max-lora-rank",
            "8",
            "--max-loras",
            "1",
            "--lora-modules",
            "a=/adapters/a",
        ]
        with self.assertRaises(Problem):
            adapters.preserve_startup(
                args,
                [
                    {
                        "Type": "bind",
                        "Source": "/etc",
                        "Destination": "/adapters/a",
                        "RW": False,
                    }
                ],
            )


class ComposeTests(unittest.TestCase):
    def test_limits_keep_comments_quoting_and_unrelated_services(self):
        args = [
            "org/model",
            "--gpu-memory-utilization",
            "0.30",
            "--max-model-len",
            "128000",
        ]
        text = """services:
  llm:
    command:
      - org/model
      - --gpu-memory-utilization
      - "0.30" # keep
      - --max-model-len
      - '128000'
  peer:
    image: test
"""
        updated, command = compose_lora.edit_limits(text, "llm", args, 15, 32768)
        self.assertEqual(updated, text.replace("0.30", "0.15").replace("128000", "32768"))
        self.assertEqual(command[2::2], ["0.15", "32768"])
        with self.assertRaises(Problem):
            compose_lora.edit_limits(text.replace("0.30", "${BUDGET}"), "llm", args, 15, 32768)

    def test_cannot_delete_service_with_dependents(self):
        model = unittest.mock.Mock(compose_service="llm", ephemeral=False, status="stopped")
        config = {"services": {"llm": {}, "web": {"depends_on": {"llm": {}}}}}
        with (
            patch.object(compose_lora.ModelPlan, "load", return_value=(config, {}, [])),
            self.assertRaisesRegex(Problem, "depends"),
        ):
            compose_lora.ModelPlan(model, {"action": "delete_compose"})
