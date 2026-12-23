"""Dependency-free checks. No real Docker or GPU access required."""

import json
import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import runtime
from operations import Operations
from runtime import Model, Problem
from server import Dashboard, ThreadingHTTPServer


def fixture(ident="abc", status="running", ephemeral=False):
    ports = {"8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8001"}]}
    return Model.from_docker(
        {
            "Id": ident,
            "Name": "/server-" + ident,
            "State": {"Status": status, "ExitCode": 0},
            "Config": {
                "Image": "vllm/vllm-openai:nightly",
                "Cmd": [
                    "org/Model",
                    "--served-model-name=example-35b",
                    "--api-key",
                    "fake-secret",
                    "--gpu-memory-utilization",
                    "0.35",
                ],
                "Env": ["HF_TOKEN=fake-hf", "SOME_OTHER_CONFIG=private"],
            },
            "HostConfig": {"NetworkMode": "bridge", "PortBindings": ports, "AutoRemove": ephemeral},
            "NetworkSettings": {"Ports": ports if status == "running" else {}},
        }
    )


class RuntimeTests(unittest.TestCase):
    def test_titles_restore_upstream_spelling_and_leave_api_ids_alone(self):
        examples = (
            ("vllm-qwen3-5-4b", "Qwen/Qwen3.5-4B", "Qwen3.5 4B"),
            ("vllm-nemochonk-nano-95b-a7b", runtime.NEMOCHONK_REPO, "NemoChonk Nano 95B A7B"),
            ("VLLM_demo", "org/unrelated", "Demo"),
            ("custom-id", "org/model", "Custom Id"),
        )
        for alias, repo, title in examples:
            self.assertEqual(runtime.pretty(alias, repo), title)
        m = fixture()
        public = m.public({m.name: "My model"})
        self.assertEqual(public["default_title"], "Example 35B")
        self.assertEqual(public["title"], "My model")
        self.assertEqual(public["alias"], "example-35b")
        self.assertEqual(public["weights"], ["example-35b"])

    def test_inventory_and_metrics(self):
        model = fixture()
        replies = {
            "/health": "",
            "/v1/models": json.dumps(
                {
                    "data": [
                        {"id": "example-35b", "max_model_len": 131072},
                        {"id": "adapter", "parent": "example-35b"},
                    ]
                }
            ),
            "/metrics": 'vllm:num_requests_running{engine="0"} 2.0\n'
            'vllm:num_requests_waiting{engine="0"} 3\n'
            'vllm:num_requests_waiting_by_reason{reason="capacity"} 3\n',
        }
        with patch.object(Model, "request", side_effect=replies.__getitem__):
            model.probe()
        self.assertEqual(model.title, "Example 35B")
        self.assertEqual(model.endpoint, ("127.0.0.1", 8001))
        self.assertEqual(model.requests, 5)
        self.assertEqual(model.weights, ["example-35b", "adapter"])
        self.assertEqual(model.context, 131072)
        self.assertEqual(model.budget, 0.35)
        self.assertNotIn("secret", json.dumps(model.public()))
        self.assertNotIn("fake-hf", json.dumps(model.public()))
        self.assertNotIn("private", json.dumps(model.public()))
        self.assertNotIn("secret", repr(model))

    def test_no_probing_stopped_container(self):
        model = fixture(status="exited")
        with patch.object(Model, "request") as request:
            model.probe()
        request.assert_not_called()
        self.assertEqual(model.status, "stopped")
        self.assertEqual(model.endpoint, ("127.0.0.1", 8001))

    def test_gpu_and_unified(self):
        with (
            patch("runtime.command", return_value="NVIDIA GB10, 0, 33, 11.1, [N/A], [N/A]"),
            patch.object(
                Path, "read_text", return_value="MemTotal: 10485760 kB\nMemAvailable: 3145728 kB"
            ),
        ):
            gpu = runtime.hardware()
            self.assertEqual(
                (gpu["kind"], gpu["total"], gpu["available"]), ("Unified memory", 10, 3)
            )
        with patch("runtime.command", return_value="NVIDIA A, 3, 32, 40, 24576, 8192"):
            gpu = runtime.hardware()
            self.assertEqual((gpu["kind"], gpu["total"], gpu["available"]), ("GPU memory", 24, 8))

    @patch.dict(os.environ, {"VLLM_CONTAINERS": ""})
    def test_create_restricts_arguments(self):
        image = "vllm/vllm-openai:local"
        body = {
            "repo": "test/model",
            "image": image,
            "name": "my-server",
            "budget": 34,
            "port": 8002,
            "context": 8192,
        }
        with (
            patch("runtime.images", return_value=[image]),
            patch("runtime.discover", return_value=([], None, "openwebui")),
            patch("runtime.docker") as docker,
        ):
            for field, value in [
                ("repo", "--privileged"),
                ("repo", "../model"),
                ("image", "other"),
                ("name", "-v"),
                ("port", 1),
                ("budget", 101),
                ("network", "host"),
                ("network", "openwebui"),
            ]:
                with self.subTest(field=field, value=value), self.assertRaises(Problem):
                    runtime.create({**body, field: value})
            docker.assert_not_called()
            runtime.create(body)
            self.assertEqual(docker.call_args.args[0], "create")
            self.assertIn("127.0.0.1:8002:8000", docker.call_args.args)
            self.assertNotIn("--trust-remote-code", docker.call_args.args)
            self.assertNotIn("--network", docker.call_args.args)


class ActionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ops = Operations(Path(tmp.name) / "history.json")
        self.ops.job = {}
        self.old = fixture("old")
        self.old.status = "serving"
        self.new = fixture("new", "created")
        self.payload = {"action": "switch", "id": "new", "release": ["old"]}
        self.discover = patch("runtime.discover", return_value=([self.old, self.new], None, None))
        self.discover.start()
        self.addCleanup(self.discover.stop)

    def test_reject_stale_duplicate_or_arbitrary_ids(self):
        with patch("runtime.docker") as docker:
            for update in [
                {"id": "webui"},
                {"release": ["webui"]},
                {"release": ["old", "old"]},
                {"release": ["new"]},
                {"release": []},
                {"action": "stop"},
            ]:
                with self.subTest(update=update), self.assertRaises(Problem):
                    self.ops.run({**self.payload, **update})
            docker.assert_not_called()

    def test_rename_is_durable_without_touching_a_running_container(self):
        data = {"action": "rename", "id": "old", "displayName": "  My 35B  "}
        self.old.requests = 2
        self.old.compose_service = "existing"
        with patch("runtime.docker") as docker:
            self.ops.run(data)
            saved = Operations(self.ops.path)
            self.assertEqual(saved.names, {self.old.name: "My 35B"})
            self.assertEqual(saved.names_path.stat().st_mode & 0o777, 0o600)
            for value in (None, False, [], "a" * 97, "one\ntwo"):
                with self.subTest(value=value), self.assertRaises(Problem):
                    self.ops.run({**data, "displayName": value})
            with self.assertRaises(Problem):
                self.ops.run({**data, "openWebUI": True, "displayName": "Offline"})
            self.assertEqual(self.ops.names, saved.names)
            self.ops.run({**data, "displayName": " "})
            self.assertEqual(Operations(self.ops.path).names, {})
            docker.assert_not_called()

    def test_busy_or_auto_remove_never_stopped(self):
        with patch("runtime.docker") as docker:
            self.old.requests = 1
            with self.assertRaisesRegex(Problem, "queued"):
                self.ops.run(self.payload)
            self.old.requests = 0
            self.old.ephemeral = True
            with self.assertRaisesRegex(Problem, "auto-remove"):
                self.ops.run(self.payload)
            docker.assert_not_called()

    def test_rollback_order(self):
        failed = fixture("new", "exited")
        with (
            patch("runtime.docker") as docker,
            patch("operations.read_one", return_value=failed),
            self.assertRaisesRegex(Problem, "Previous containers restarted"),
        ):
            self.ops.run(self.payload)
        self.assertEqual(
            [(c.args[0], c.args[-1]) for c in docker.call_args_list],
            [("stop", "old"), ("start", "new"), ("start", "old")],
        )

    def test_second_job_cannot_interleave(self):
        with self.assertRaisesRegex(Problem, "in progress"):
            self.ops.job = {"id": 99}
            self.ops.submit(self.payload)


class HttpTests(unittest.TestCase):
    def test_local_api_boundaries(self):
        with (
            ThreadingHTTPServer(("127.0.0.1", 0), Dashboard) as http,
            patch("runtime.snapshot", return_value={"models": []}),
        ):
            http.ops = Operations(Path("/nonexistent/history.json"))
            threading.Thread(target=http.serve_forever, daemon=True).start()

            def get(path, headers):
                client = HTTPConnection(*http.server_address, timeout=2)
                client.request("GET", path, headers=headers)
                result = client.getresponse()
                result.read()
                client.close()
                return result.status

            try:
                local = {"X-Model-UI": "1"}
                self.assertEqual(get("/manifest.webmanifest", {}), 200)
                self.assertEqual(get("/icon-512.png", {}), 200)
                self.assertEqual(get("/api/state", local), 200)
                self.assertEqual(get("/api/state", {}), 403)
                self.assertEqual(get("/api/state", {**local, "Host": "example.org"}), 403)
                self.assertEqual(get("/api/state", {**local, "Origin": "http://example.org"}), 403)
                self.assertEqual(get("/.data/history.json", local), 404)
                self.assertEqual(get("/../server.py", local), 404)
                for path, action in (
                    ("/api/adapters/preview", "save_lora"),
                    ("/api/models/preview", "delete_compose"),
                    ("/api/action", "save_lora"),
                    ("/api/action", "edit_compose"),
                    ("/api/action", "delete_compose"),
                ):
                    client = HTTPConnection(*http.server_address, timeout=2)
                    client.request(
                        "POST",
                        path,
                        json.dumps({"action": action}),
                        headers={**local, "Content-Type": "application/json"},
                    )
                    self.assertEqual(client.getresponse().status, 403)
                    client.close()
                self.assertIsNone(http.ops.job)
            finally:
                http.shutdown()


if __name__ == "__main__":
    unittest.main()
