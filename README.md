# vLLM Switch

Manage Docker-hosted vLLM models from a small web dashboard. Keep several models available on disk, start the ones that fit in memory, and switch between them without typing Docker commands. Optionally register models in Open WebUI when they start.

The dashboard runs on the Docker host. It uses the Python standard library and the Docker CLI, with no build step or external frontend assets.

![A screenshot of vLLM Switch UI with 2 models loaded.](.img/screenshot_2models.png)

## Quick start on the host

Use Linux with Python 3.10+ and access to a local Docker engine. The dashboard discovers running and stopped `vllm/vllm-openai` containers. You can also create containers from a locally installed vLLM image. Running models requires a compatible GPU and Docker GPU support.

From the checkout directory, run the following command.

```sh
python3 server.py
```

Open [http://127.0.0.1:3030](http://127.0.0.1:3030) on the host. This mode binds to loopback **without authentication**. Use it only on a trusted host and keep it off proxies and tunnels. Stop it with Ctrl+C before starting the LAN service on the same port.

## Use the dashboard from another computer

The supplied systemd user service uses HTTPS, a shared administrator login and a private IPv4 subnet. It requires OpenSSL. Keep the dashboard on a trusted LAN. Anyone with the login can control model containers. Treat [Docker access](https://docs.docker.com/engine/security/) as privileged.

### 1. Configure the host

For a fresh installation, copy the [example settings](service.env.example) outside the checkout.

```sh
install -d -m 700 ~/.config/model-webui
install -m 600 service.env.example ~/.config/model-webui/service.env
pwd
ip -brief -4 address
```

Edit `~/.config/model-webui/service.env` on the Docker host. Put only service settings here. Enter API keys through the dashboard.

| Setting | Value |
| --- | --- |
| `SWITCH_DIR` | Required. Use the absolute checkout path printed by `pwd`. |
| `SWITCH_LAN` | Required. Use the host's LAN address **with its subnet prefix**, for example `192.168.1.50/24`. Only clients in that subnet and on loopback can connect. |
| `PORT` | Dashboard port. Defaults to `3030`. |
| `OPEN_WEBUI_CONTAINER` | Optional. Set the exact Docker container name to enable Open WebUI registration. |
| `VLLM_CONTAINERS` | Optional. A comma-separated list of exact names restricts management to those containers, permits custom images and disables **Add model**. |

### 2. Start the service and sign in

Run the following commands from the checkout. Save the one-time setup code printed by the first command. Running it again replaces the existing login.

```sh
python3 server.py --reset-login
systemctl --user enable --now "$PWD/model-webui.service"
systemctl --user status model-webui.service
openssl x509 -in ~/.config/model-webui/cert.pem -noout -fingerprint -sha256
```

On another computer, open `https://<host-ip>:<port>` using the address without its subnet prefix. For the example above, that would be `https://192.168.1.50:3030`. On the host, you can also use `https://127.0.0.1:3030`.

The first start generates a self-signed certificate. Before entering credentials, compare its SHA-256 fingerprint in the browser's certificate viewer with the output from the host. Enter the setup code and choose a separate password of at least 12 characters. Sessions expire after 12 hours or a service restart. Use **Settings → Sign out** to end the current session.

## Manage models

| Control | Effect |
| --- | --- |
| **Start** | Load a stopped model and keep the other models running. Review the combined memory estimate before confirming. |
| **Switch** | Choose which running models to stop before loading the target. |
| **Serve only** | Stop selected peers while the current model keeps serving. |
| **Stop** | Release memory and preserve the container and its settings. |
| **Sleep / Wake** | Offload or restore weights on a server with [sleep mode](https://docs.vllm.ai/en/stable/features/sleep_mode/) enabled. |
| **Weights** | Choose the base model or an advertised [LoRA adapter](https://docs.vllm.ai/en/stable/features/lora/) for new chats opened from this browser. |

**Add model** creates a stopped container. Choose a local `vllm/vllm-openai` image tag, a public Hugging Face model ID, a context limit and a memory budget. First start downloads safetensors to the `model-webui-cache` Docker volume. New servers use all GPUs, 8 GiB of shared memory and a loopback host port. Switch leaves remote model code disabled. For gated models or custom arguments, create the container separately and let Switch discover it.

**Weights** uses the IDs returned by `/v1/models`. It leaves existing chats and other API clients alone. To change the base checkpoint, switch containers. **Sleep** requires `--enable-sleep-mode` and a working `/is_sleeping` endpoint. Keep [vLLM development endpoints](https://docs.vllm.ai/en/stable/usage/security/) private. Switch never enables them.

### Memory and recovery

The gauge shows GPU 0 when dedicated VRAM is available, otherwise it uses Linux system memory. On unified-memory systems, CPU and GPU workloads share the pool. Stopping a container can free more memory than moving weights to the CPU. Budgets estimate `--gpu-memory-utilization` against a single pool. Actual allocations vary.

Switch runs one operation at a time. It protects auto-remove containers and checks running and queued requests when vLLM exposes metrics. New traffic can arrive after this check. Avoid sending requests during a switch. Docker allows 45 seconds for graceful shutdown.

**Serving** means the server passed its health check. **Running** confirms Docker state when no endpoint is detectable. If a loading container exits, times out or is canceled, Switch attempts to restart the containers it stopped once it can confirm the target is down. Check **Activity** before retrying a failed switch. Keep the dashboard running during changes.

## Connect Open WebUI

Registration is optional. It requires the authenticated LAN service, `OPEN_WEBUI_CONTAINER` and a running Open WebUI container on a user-defined Docker network. Switch contacts that container on port 8080. **Settings → Open WebUI URL** controls chat links in the browser only.

1. In Open WebUI, obtain an administrator [API key](https://docs.openwebui.com/reference/api/). If endpoint restrictions are enabled, allow GET `/openai/config`, GET `/api/models`, POST `/openai/verify` and POST `/openai/config/update`.
2. In Switch, open **Settings → Open WebUI registration → Connect**. Enter the key. Connecting checks access and leaves existing providers unchanged.
3. In **Add model**, keep **Register in Open WebUI on start** checked. Switch joins the shared network and generates a separate vLLM key if you leave the field blank. The model key is stored in the container environment.
4. Start the model. Once ready, Switch asks Open WebUI to verify the model ID, adds an OpenAI-compatible provider and refreshes the model list.

After a start, wake or switch, Switch refreshes Open WebUI's model list for matching connections, including existing Compose containers. This lets API clients resume chats without opening the Open WebUI model picker first. Starting a Compose container alone never creates a provider. If you start a server outside Switch, refresh the model list in Open WebUI before retrying a missing model.

Use **⋯ → Register in Open WebUI** to retry or register an existing running container with a vLLM key on the shared network. Registration failure leaves the model running. Switch recognizes Docker names and aliases and preserves disabled providers and differing keys. Avoid concurrent admin edits because Open WebUI updates the entire connection list.

If the Open WebUI container ID changes, reconnect with **Manage → Replace key**. **Disconnect and forget key** removes the saved administrator key. Existing providers remain configured. Revoke the key separately in Open WebUI if needed.

For manual setup, select **Join the Open WebUI network**, supply your own vLLM key and add the **Open WebUI API** URL from **Model details** to Open WebUI with that key.

## Maintenance

- **Service settings** — After editing `service.env`, run `systemctl --user restart model-webui.service`. If the unit file changed, run `systemctl --user daemon-reload` first. The service follows the lifetime of your systemd user manager.
- **Login recovery** — Stop the service, run `python3 server.py --reset-login` from the checkout, then start the service and use the new code.
- **Certificate renewal** — The certificate lasts one year. To renew it or change the LAN IP, stop the service, move both `cert.pem` and `key.pem` to a private backup, update the settings and restart. Verify the new fingerprint.
- **Private files** — Keep `~/.config/model-webui/` private. It contains the service settings, certificate, private key, salted login hash and, if connected, the Open WebUI administrator key in `registration.json`. The dashboard keeps up to 100 operations in `.data/history.json` inside the checkout.

## Tests

Run the unit tests with Python and OpenSSL. They require no GPU or Docker daemon.

```sh
python3 -m unittest discover -s tests -v
```

Optional browser tests use Python Playwright, Chromium and a local `node:22-bookworm-slim` image. They create disposable Docker containers and use no model weights. The second test also needs a local Open WebUI image. Replace `open-webui` with your container name to test its image in isolation.

```sh
python3 tests/docker_smoke.py
python3 tests/registration_smoke.py "$(docker inspect -f '{{.Image}}' open-webui)" --browser
```

## License

vLLM Switch is licensed under the [MIT License](LICENSE). The bundled Inter font is distributed under the [SIL Open Font License 1.1](static/Inter-LICENSE.txt).
