import json
import os
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, call, patch

import gb10
import runtime
from operations import Operations
from runtime import Model, Problem


def base(name="nemo", profile="nemochonk"):
    return Model(
        id="id-" + name,
        name=name,
        repo=gb10.CHECKPOINT,
        title=name,
        image="vllm/vllm-openai:local",
        alias="nemo",
        status="stopped",
        endpoint=("127.0.0.1", 8003),
        managed=True,
        api_network="lab",
        profile=profile,
        key="very-long-synthetic-test-key",
        budget=0.65,
        context=262144,
        ephemeral=False,
        sleep_enabled=False,
    )


class InventoryTests(unittest.TestCase):
    def test_unverified_engine_reserves_memory_and_endpoint_without_control(self):
        image_id = "sha256:" + "4" * 64
        engine = {
            "Id": "engine",
            "Name": "/nemo-gb10",
            "Image": image_id,
            "State": {"Status": "running"},
            "Config": {
                "Image": gb10.IMAGE,
                "Labels": {
                    "local.switch.runtime": gb10.RUNTIME,
                    "model-webui.created": "true",
                    "model-webui.profile": "nemochonk-e32",
                    "model-webui.variant-of": "nemo",
                },
                "Env": ["VLLM_API_KEY=private"],
                "Cmd": runtime.server_command(
                    gb10.CHECKPOINT, "nemo", 0.65, 262144, "nemochonk-e32"
                ),
            },
            "HostConfig": {"NetworkMode": "lab", "AutoRemove": False},
            "NetworkSettings": {
                "Ports": {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8003"}]},
                "Networks": {"lab": {"Aliases": ["nemo"]}},
            },
        }
        with (
            patch.dict(os.environ, VLLM_CONTAINERS="", VLLM_MAX_TOTAL_BUDGET="85"),
            patch("runtime.docker") as docker,
            patch("runtime.inspect", return_value=[engine]),
            patch.object(Model, "request") as request,
        ):
            for pin, image in (("", gb10.IMAGE), ("sha256:" + "5" * 64, image_id)):
                docker.return_value = f"engine nemo-gb10 {image} {gb10.RUNTIME}"
                with self.subTest(pin=pin), patch.dict(os.environ, VLLM_GB10_IMAGE_ID=pin):
                    (model,), _, _ = runtime.discover()
                    self.assertTrue(model.public()["unverified"])
                    self.assertFalse(model.managed or model.key or model.internal_url)
                    self.assertEqual(model.variant_of, "nemo")
                    self.assertEqual(model.endpoint, ("127.0.0.1", 8003))
                    self.assertEqual(model.budget, 0.65)
                    request.assert_not_called()
                    target = base("qwen")
                    target.budget = 0.38
                    stock = base()
                    ops = Operations(Path("/nonexistent/history.json"))
                    with patch(
                        "runtime.discover", return_value=([model, stock, target], None, None)
                    ):
                        for action, error in (
                            ({"action": "start", "id": target.id}, "85%"),
                            ({"action": "start", "id": stock.id}, "share an endpoint"),
                            ({"action": "stop", "id": model.id}, "pin"),
                            ({"action": "switch", "id": target.id, "release": [model.id]}, "pin"),
                        ):
                            with self.assertRaisesRegex(Problem, error):
                                ops.run(action)
                        model.status = "stopped"
                        with self.assertRaisesRegex(Problem, "pin"):
                            ops.run({"action": "start", "id": model.id})
            with patch.dict(os.environ, VLLM_GB10_IMAGE_ID=image_id):
                (verified,), _, _ = runtime.discover(probe=False)
                self.assertTrue(verified.managed)
                self.assertFalse(verified.unverified)
            self.assertTrue(all(c.args[0] == "ps" for c in docker.call_args_list))


class GB10Tests(unittest.TestCase):
    def setUp(self):
        self.base = base()
        self.image_id = "sha256:" + "4" * 64
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch.dict(os.environ, VLLM_CONTAINERS="", VLLM_GB10_IMAGE_ID=self.image_id)
        )
        self.docker = stack.enter_context(patch("runtime.docker", return_value="new-id"))
        self.discover = stack.enter_context(
            patch("runtime.discover", return_value=([self.base], "web", "lab"))
        )
        stack.enter_context(patch("runtime.images", return_value=[self.base.image, gb10.IMAGE]))

    def test_tuned_profiles_share_only_the_base_endpoint_and_tuned_image(self):
        alt = base("nemo-gb10", "nemochonk-e32")
        alt.variant_of, alt.status = "nemo", "serving"
        self.discover.return_value = ([self.base, alt], "web", "lab")
        pin = "sha256:" + "6" * 64
        self.docker.return_value = pin
        with patch.dict(os.environ, VLLM_GB10_TUNED_IMAGE_ID=pin):
            for profile in gb10.TUNED:
                with self.subTest(profile=profile):
                    name = runtime.create_variant(self.base, profile)
                    self.assertEqual(name, "nemo-gb10-" + profile.split("-")[-1])
                    cmd = self.docker.call_args.args
                    self.assertEqual(runtime.option(cmd, "--served-model-name"), "nemo")
                    self.assertEqual(runtime.option(cmd, "--network-alias"), "nemo")
                    self.assertEqual(runtime.option(cmd, "--publish"), "127.0.0.1:8003:8000")
                    self.assertEqual(runtime.option(cmd, "--max-num-seqs"), "10")
                    self.assertEqual(runtime.option(cmd, "--max-model-len"), "304640")
                    self.assertIn(gb10.TUNED_IMAGE, cmd)
                    self.assertIn(gb10.TUNED_CACHE + ":/root/.cache", cmd)
                    self.assertNotIn(self.base.key, " ".join(cmd))
                    self.assertEqual(
                        self.docker.call_args.kwargs["env"]["VLLM_API_KEY"], self.base.key
                    )
                    self.assertNotIn("VLLM_DISABLED_KERNELS", " ".join(cmd))
                    spec = json.loads(runtime.option(cmd, "--speculative-config"))
                    self.assertEqual(spec["draft_lm_head_quantization"], "nvfp4")
                    self.assertEqual(
                        spec["num_speculative_tokens_per_batch_size"], [[1, 4, 2], [5, 10, 1]]
                    )
                    targets = json.loads(runtime.option(cmd, "--quantization-config"))["targets"]
                    self.assertEqual(
                        "fp8_per_channel" in targets.values(), profile == "nemochonk-fast"
                    )
                    peer = base(name, profile)
                    peer.variant_of = self.base.name
                    self.discover.return_value[0].append(peer)
                    with self.assertRaisesRegex(Problem, "already exists"):
                        runtime.create_variant(self.base, profile)
                    with self.assertRaisesRegex(Problem, "share an endpoint"):
                        Operations(Path("/nonexistent/history.json")).run(
                            {"action": "start", "id": peer.id}
                        )

    def test_tuned_pin_and_link_are_required(self):
        with (
            patch.dict(os.environ, VLLM_GB10_TUNED_IMAGE_ID=""),
            self.assertRaisesRegex(Problem, "pin"),
        ):
            runtime.create_variant(self.base, "nemochonk-fast")
        self.docker.assert_not_called()
        with patch.dict(os.environ, VLLM_GB10_TUNED_IMAGE_ID=self.image_id):
            with self.assertRaisesRegex(Problem, "pin"):
                runtime.create_variant(self.base, "nemochonk-fast")
            self.docker.return_value = self.image_id
            sibling = base("nemo-gb10", "nemochonk-e32")
            sibling.variant_of = "nemo"
            sibling.key = "different"
            self.discover.return_value[0].append(sibling)
            with self.assertRaisesRegex(Problem, "private endpoint"):
                runtime.create_variant(self.base, "nemochonk-fast")
            with self.assertRaisesRegex(Problem, "stock NemoChonk"):
                runtime.create(
                    {
                        "name": "test",
                        "repo": gb10.CHECKPOINT,
                        "profile": "nemochonk-fast",
                        "image": gb10.TUNED_IMAGE,
                        "variant_of": "nemo",
                        "port": 8003,
                        "budget": 75,
                        "context": 304640,
                    }
                )
            self.assertTrue(all(c.args[0] == "image" for c in self.docker.call_args_list))

    def test_tuned_engine_cannot_use_the_original_image_pin(self):
        labels = {
            "model-webui.created": "true",
            "model-webui.profile": "nemochonk-bf16head",
            "local.switch.runtime": gb10.TUNED_RUNTIME,
        }
        doc = {"Image": self.image_id, "Config": {"Image": gb10.TUNED_IMAGE, "Labels": labels}}
        self.assertTrue(gb10.declared(doc))
        pin = "sha256:" + "6" * 64
        with patch.dict(os.environ, VLLM_GB10_TUNED_IMAGE_ID=pin):
            self.assertFalse(gb10.recognized(doc))
            doc["Image"] = pin
            self.assertTrue(gb10.recognized(doc))
            labels["model-webui.profile"] = "nemochonk-e32"
            self.assertFalse(gb10.recognized(doc))

    def test_variant_commands(self):
        for profile in gb10.PROFILES:
            with self.subTest(profile=profile):
                self.assertEqual(runtime.create_variant(self.base, profile), "nemo-gb10")
                cmd = self.docker.call_args.args
                self.assertEqual(runtime.option(cmd, "--served-model-name"), self.base.alias)
                self.assertEqual(runtime.option(cmd, "--publish"), "127.0.0.1:8003:8000")
                self.assertEqual(runtime.option(cmd, "--network-alias"), self.base.name)
                self.assertIn(gb10.SNAPSHOT, cmd)
                self.assertEqual(self.docker.call_args.kwargs["env"]["VLLM_API_KEY"], self.base.key)
                self.assertNotIn(self.base.key, " ".join(cmd))
                self.assertEqual(
                    len([s for s in cmd if "volume-subpath=" in s and "readonly" in s]),
                    2,
                )
                self.assertIn(gb10.IMAGE, cmd)
                self.assertNotIn("--trust-remote-code", cmd)
                self.assertNotIn("--privileged", cmd)
                self.assertNotIn("host", cmd)
                if profile == "nemochonk-b":
                    self.assertIn("VLLM_ML5_ONLINE_MXFP8=1", cmd)
                else:
                    self.assertIn(
                        "VLLM_ML5_INT4_GROUP_SIZE=" + ("32" if profile.endswith("32") else "16"),
                        cmd,
                    )
                self.assertEqual(
                    json.loads(runtime.option(cmd, "--speculative-config"))[
                        "num_speculative_tokens"
                    ],
                    3,
                )

    def test_tuning_is_limited_to_reviewed_gb10_values(self):
        args = (gb10.CHECKPOINT, "nemo", 0.65, 262144, "nemochonk-e32")
        for drafts in (1, 2, 3):
            for batch in (4096, 8192):
                cmd = runtime.server_command(*args, drafts=drafts, batch=batch)
                self.assertEqual(runtime.option(cmd, "--max-num-batched-tokens"), str(batch))
                config = json.loads(runtime.option(cmd, "--speculative-config"))
                self.assertEqual(config, {"method": "mtp", "num_speculative_tokens": drafts})
        for bad in (None, True, 0, 4, "2", [], {}):
            with self.assertRaises(Problem):
                runtime.server_command(*args, drafts=bad)
            with self.assertRaises(Problem):
                runtime.server_command(*args, batch=bad)
        with self.assertRaises(Problem):
            runtime.server_command(*args[:4], "nemochonk", drafts=1)
        self.docker.assert_not_called()

    def test_missing_pin_wrong_tag_and_untrusted_image(self):
        doc = {
            "Image": self.image_id,
            "Config": {
                "Image": gb10.IMAGE,
                "Labels": {
                    "local.switch.runtime": "mistral5-gb10-v1",
                    "model-webui.created": "true",
                    "model-webui.profile": "nemochonk-b",
                },
            },
        }
        self.assertTrue(gb10.recognized(doc))
        self.assertFalse(gb10.recognized({**doc, "Image": "sha256:" + "5" * 64}))
        with patch.dict(os.environ, VLLM_GB10_IMAGE_ID=""):
            self.assertFalse(gb10.recognized(doc))
        doc["Config"]["Image"] = "alien/runtime:latest"
        self.assertFalse(gb10.recognized(doc))

    def test_variant_refuses_untrusted_inputs(self):
        for profile in ("--privileged", "standard", [], None):
            with self.assertRaises(Problem):
                runtime.create_variant(self.base, profile)
        for key, value in (
            ("managed", False),
            ("key", ""),
            ("api_network", "other"),
            ("lora_rank", 8),
            ("repo", "org/fake"),
            ("endpoint", ("192.168.10.1", 8003)),
        ):
            with patch.object(self.base, key, value), self.assertRaises(Problem):
                runtime.create_variant(self.base, "nemochonk-e32")
        self.docker.assert_not_called()

    def test_ordinary_create_cannot_inherit_keys(self):
        with self.assertRaises(Problem):
            runtime.create(
                {
                    "name": "other",
                    "repo": gb10.CHECKPOINT,
                    "budget": 65,
                    "port": 8003,
                    "context": 262144,
                    "profile": "nemochonk-b",
                    "image": gb10.IMAGE,
                    "variant_of": "nemo",
                }
            )
        self.docker.assert_not_called()

    def test_conflicting_variant_cannot_start(self):
        target = base("nemo-gb10", "nemochonk-e32")
        target.variant_of = self.base.name
        self.base.status = "serving"
        self.discover.return_value = ([self.base, target], "web", "lab")
        with self.assertRaisesRegex(Problem, "share an endpoint"):
            Operations(Path("/nonexistent/history.json")).run({"action": "start", "id": target.id})
        self.docker.assert_not_called()

    def test_budget_limit_before_releasing_any_models(self):
        target = base("target")
        self.base.status = "serving"
        self.base.budget = 0.30
        self.base.requests = 0
        self.discover.return_value = ([self.base, target], "web", "lab")
        ops = Operations(Path("/nonexistent/history.json"))
        with patch.dict(os.environ, VLLM_MAX_TOTAL_BUDGET="85", VLLM_RESTORE_SELECTED=""):
            with self.assertRaisesRegex(Problem, "85%"):
                ops.run({"action": "start", "id": target.id})
            with patch.object(ops, "activate", return_value="OK") as activate:
                self.assertEqual(
                    ops.run({"action": "switch", "id": target.id, "release": [self.base.id]}),
                    "OK",
                )
                activate.assert_called_once_with(target, [self.base])
                self.base.budget = 0.20
                self.assertEqual(ops.run({"action": "start", "id": target.id}), "OK")
        with patch.dict(os.environ, VLLM_MAX_TOTAL_BUDGET="0.85"), self.assertRaises(Problem):
            runtime.budget_limit()
        self.docker.assert_not_called()

    def test_auto_restore_refuses_unconfirmed_idle_switch(self):
        target = base("target")
        self.base.status = "serving"
        self.base.requests = None
        self.discover.return_value = ([self.base, target], "web", "lab")
        ops = Operations(Path("/nonexistent/history.json"))
        with (
            patch.dict(os.environ, VLLM_RESTORE_SELECTED="1"),
            self.assertRaisesRegex(Problem, "idle"),
        ):
            ops.run({"action": "switch", "id": target.id, "release": [self.base.id]})
        self.docker.assert_not_called()

    def test_only_healthy_selection_is_restored(self):
        self.base.status = "running"
        other = base("old")
        other.restart_policy = "unless-stopped"
        ignored = base("unrelated")
        ignored.managed = False
        ignored.restart_policy = "always"
        self.discover.return_value = ([self.base, other, ignored], "web", "lab")
        with patch.object(self.base, "probe", return_value=base()), self.assertRaises(Problem):
            runtime.select_restart(self.base)
        self.docker.assert_not_called()
        ready = base()
        ready.status = "serving"
        with patch.object(self.base, "probe", return_value=ready):
            runtime.select_restart(self.base)
        self.assertEqual(
            [call.args for call in self.docker.call_args_list],
            [
                ("update", "--restart", "unless-stopped", self.base.id),
                ("update", "--restart", "no", other.id),
            ],
        )

    def test_failed_selection_keeps_previous_policy_and_syncs_webui(self):
        old = base("old")
        old.restart_policy = "unless-stopped"
        self.base.internal_url = "http://nemo:8000/v1"
        running = base()
        running.status = "running"
        self.discover.side_effect = [([self.base, old], None, None), ([running, old], None, None)]
        self.docker.side_effect = Problem("update denied")
        registration = Mock()
        registration.status.return_value = {"connected": True}
        registration.register.return_value = "Model list refreshed."
        ops = Operations(Path("/nonexistent/history.json"), registration=registration)
        ops.job = {}
        with (
            patch.dict(os.environ, VLLM_RESTORE_SELECTED="1"),
            patch.object(ops, "activate", return_value="Nemo is ready."),
            patch.object(running, "probe", return_value=Mock(status="serving")),
            self.assertRaisesRegex(Problem, "ready.*Restart policy.*update denied.*refreshed"),
        ):
            ops.run({"action": "start", "id": self.base.id})
        self.docker.assert_called_once_with("update", "--restart", "unless-stopped", self.base.id)
        registration.register.assert_called_once_with(self.base, create=True)

    def test_failed_peer_cleanup_restores_completed_policy_changes(self):
        self.base.status = "running"
        self.base.restart_policy = "on-failure:3"
        first, second = base("first"), base("second")
        first.restart_policy = "always"
        second.restart_policy = "unless-stopped"
        self.discover.return_value = ([self.base, first, second], None, None)
        self.docker.side_effect = [None, None, Problem("cleanup failed"), None, None]
        with (
            patch.object(self.base, "probe", return_value=Mock(status="serving")),
            self.assertRaisesRegex(Problem, "cleanup failed"),
        ):
            runtime.select_restart(self.base)
        self.assertEqual(
            self.docker.call_args_list,
            [
                call("update", "--restart", "unless-stopped", self.base.id),
                call("update", "--restart", "no", first.id),
                call("update", "--restart", "no", second.id),
                call("update", "--restart", "on-failure:3", self.base.id),
                call("update", "--restart", "always", first.id),
            ],
        )

    def test_uncertain_policy_failure_warns_about_reboot(self):
        self.base.status = "running"
        self.docker.side_effect = runtime.CommandTimeout("Docker timed out.")
        with (
            patch.object(self.base, "probe", return_value=Mock(status="serving")),
            self.assertRaisesRegex(Problem, "Verify Docker restart policies"),
        ):
            runtime.select_restart(self.base)
