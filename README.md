# vLLM Switch

Manage Docker-hosted vLLM models from a small web dashboard. Keep several models available on disk, start the ones that fit in memory, and switch between them without typing Docker commands. Optionally register models in Open WebUI when they start.

The dashboard runs on the Docker host. It uses the Python standard library and the Docker CLI, with no build step or external frontend assets.

Use Switch to choose which models run and configure how they serve requests. Send chats and API requests to Open WebUI or directly to the selected vLLM server. Switch stays out of the inference path, so restarting the dashboard leaves running models online.

![A screenshot of vLLM Switch UI with 2 models loaded.](.img/screenshot-4-models.png)

## Quick start on the host

Use Linux with Python 3.10+ and access to a local Docker engine. The dashboard discovers running and stopped `vllm/vllm-openai` containers. You can also create containers from a locally installed vLLM image. Running models requires a compatible GPU and Docker GPU support.

From the checkout directory, run the following command.

```sh
python3 server.py
```

Open [http://127.0.0.1:3030](http://127.0.0.1:3030) on the host. This mode binds to loopback **without authentication**. Use it only on a trusted host and keep it off proxies and tunnels. Stop it with Ctrl+C before starting the LAN service on the same port.

## Use the dashboard from another computer

The supplied systemd user service uses HTTPS, a shared administrator login and a private IPv4 subnet. Generating certificates requires [OpenSSL 3.0 or later](https://docs.openssl.org/3.0/man1/openssl-req/). Keep the dashboard on a trusted LAN. Anyone with the login can control model containers. Treat [Docker access](https://docs.docker.com/engine/security/) as privileged.

**Already running the LAN service?** If your browser shows a certificate warning or won't save your password, [start at step 3](#3-trust-the-dashboard-certificate-and-sign-in). You can keep your current password and leave the service running.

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
| `OPEN_WEBUI_PUBLIC_URL` | Optional. Default browser URL when a proxy handles HTTPS. The dashboard contacts the internal Docker endpoint for registration. |
| `VLLM_SHARED_SERVICES` | Optional. Comma-separated companion container names shown in Settings. These entries expose status only. |
| `VLLM_RESTORE_SELECTED` | Set to `1` to let Docker restore the last healthy model started in Switch. See [Memory and recovery](#memory-and-recovery). |
| `VLLM_MAX_TOTAL_BUDGET` | Optional integer from 1 to 100. Caps the combined configured percentage for starts, switches and wakes on this host. |
| `VLLM_CONTAINERS` | Optional. A comma-separated list of exact names restricts management to those containers, permits custom images and disables creation, replacement and deletion of standalone containers. |
| `VLLM_ADAPTERS_DIR` | Optional. Absolute path to a trusted directory of local LoRA adapters on the Docker host. |
| `VLLM_COMPOSE_FILE` | Optional. Absolute path to one trusted Compose file. Allows signed-in administrators to edit model limits, add startup LoRAs and delete eligible model services. |

### 2. Start the service

Run the following commands from the checkout. Save the one-time setup code printed by the first command. Running it again replaces the existing login.

```sh
python3 server.py --reset-login
systemctl --user enable --now "$PWD/model-webui.service"
systemctl --user status model-webui.service
```

### 3. Trust the dashboard certificate and sign in

On first start, Switch creates a local certificate authority (CA) and signs a separate HTTPS certificate for the LAN IP, `127.0.0.1` and `localhost`. The CA signing key is discarded. Install only the public **`vllm-switch-ca.crt`** on each client device. **Keep the server's private key (`key.pem`) on the host.**

Existing certificates stay in place during upgrades. If your installation has only the old self-signed server certificate, follow [Certificate renewal](#maintenance) first. The old `vllm-switch.crt` is a server certificate and Android may ask for a private key if you try to install it.

#### Export the certificate on the Docker host

Switch exports the public CA automatically. Run this command on the host and keep the 64-character SHA-256 fingerprint for the next step. Installing a CA changes which issuers the device trusts, so verify the file before importing it.

```sh
sha256sum ~/.config/model-webui/vllm-switch-ca.crt
```

#### Copy and verify the certificate on your computer

On Windows, open PowerShell. Replace `user@192.168.1.50` with your SSH username and the Docker host's LAN IP. When prompted, paste just the fingerprint from the host.

```powershell
$cert = "$HOME\Downloads\vllm-switch-ca.crt"
scp user@192.168.1.50:.config/model-webui/vllm-switch-ca.crt $cert
if ($LASTEXITCODE -ne 0) { throw "Certificate copy failed" }
$actual = (Get-FileHash -LiteralPath $cert -Algorithm SHA256).Hash
$actual -eq (Read-Host "SHA-256 fingerprint from the Docker host").Trim()
```

Continue only if the copy succeeded and PowerShell printed `True`. On Linux, copy the file with `scp user@192.168.1.50:.config/model-webui/vllm-switch-ca.crt .` and check that `sha256sum vllm-switch-ca.crt` matches the host fingerprint.

#### Import the verified certificate in your browser

| Browser | Paste into the address bar |
| --- | --- |
| Chrome | `chrome://certificate-manager/localcerts/usercerts` |
| Edge | `edge://certificate-manager/localcerts/usercerts` |

Under **Trusted Certificates**, select **Import** and choose the verified `vllm-switch-ca.crt` file. [Chrome on Windows](https://chromium.googlesource.com/chromium/src/+/main/net/data/ssl/chrome_root_store/faq.md) also recognizes the Windows **Current User → Trusted Root Certification Authorities** store.

On **Android**, copy the verified file to the phone over USB. Open Settings and search for **Install a certificate**. On a Pixel, look under **Security & privacy → More security settings → Encryption & credentials**. Select **CA certificate**, confirm the screen lock and choose `vllm-switch-ca.crt`. Menu names vary by manufacturer. If asked for a private key, cancel and check both the file and the certificate category. The VPN and app certificate option is for client identities.

Open `https://<host-ip>:<port>`, for example `https://192.168.1.50:3030`. If a warning remains, stop and check the IP, expiration date and fingerprint before entering credentials. Once the page opens without a warning, bookmark that HTTPS address and use it each time you sign in.

For a new installation, enter the setup code and choose a separate password of at least 12 characters. Existing users can sign in with their current password. If Chrome skips the save prompt, [add a password in Google Password Manager](https://support.google.com/chrome/answer/95606) with the full HTTPS dashboard URL including its port, username `admin`, and your dashboard password. To check autofill after saving, choose **Settings → Sign out** and sign in again. Sessions expire after 12 hours or a service restart.

## Install vLLM Switch from your browser

Open the dashboard on the device where you want the app. Use the [trusted HTTPS address](#3-trust-the-dashboard-certificate-and-sign-in) on the LAN or [the local address](http://127.0.0.1:3030) on the host in loopback mode.

- **Chrome or Edge** — Select the install icon in the address bar or use the browser menu. When the browser offers installation, you can also choose **Settings → Install** in Switch. [Chrome may wait for some interaction](https://web.dev/articles/install-criteria) before showing the option.
- **iPhone or iPad** — In Safari, choose **Share → Add to Home Screen**, enable **Open as Web App** if shown, then tap **Add**. See [Apple’s instructions](https://support.apple.com/guide/iphone/turn-a-website-into-an-app-iph42ab2f3a7/ios).

The wave icon opens Switch in its own window. The dashboard service must be reachable, and the same sign-in rules apply. Installation leaves Docker and your models on the host.

## Manage models

| Control | Effect |
| --- | --- |
| **Start** | Load a stopped model and keep the other models running. Review the combined memory estimate before confirming. |
| **Switch** | Choose which running models to stop before loading the target. |
| **Serve only** | Stop selected peers while the current model keeps serving. |
| **Stop** | Release memory and preserve the container and its settings. |
| **⋯ → Edit model** | Change a stopped or failed model's settings. The replacement stays stopped until you start it. |
| **⋯ → Delete model** | Review the disk estimate and type the container name to permanently remove a stopped or failed model and its unshared cached weights. |
| **Sleep / Wake** | Offload or restore weights on a server with [sleep mode](https://docs.vllm.ai/en/stable/features/sleep_mode/) enabled. |
| **Weights** | Choose the base model or an advertised [LoRA adapter](https://docs.vllm.ai/en/stable/features/lora/) for new chats opened from this browser. |
| **+ LoRA** | Review and save a startup adapter for an existing Compose model. |

**Add model** creates a stopped, standalone Docker container and leaves Compose unchanged. Signed-in administrators can see the trusted Compose path in **Settings**. Choose a local `vllm/vllm-openai` image tag, a public Hugging Face model ID, a context limit, a memory budget and API access. First start downloads safetensors to the `model-webui-cache` Docker volume. New servers use all GPUs and 8 GiB of shared memory. Switch leaves remote model code disabled. For gated models or custom arguments, create the container separately and let Switch discover it.

**Weights** uses the IDs returned by `/v1/models`. It leaves existing chats and other API clients alone. To change the base checkpoint, switch containers. **Sleep** requires `--enable-sleep-mode` and a working `/is_sleeping` endpoint. Keep [vLLM development endpoints](https://docs.vllm.ai/en/stable/usage/security/) private. Switch never enables them.

### Choose a display name

Set **Display name** in **Add model** or open **⋯ → Rename model** on an existing card. You can rename a running model without restarting it. Leave the field blank to restore its automatic name. Switch omits a leading `vllm-` and uses the repository spelling where possible, so `vllm-qwen3-5-4b` becomes **Qwen3.5 4B**.

Switch saves names for all dashboard users in `.data/display-names.json`. The Docker name, API model ID, LoRA adapter IDs and connections stay unchanged. **Model details** shows the Docker name and **Copy model ID** copies the exact ID for API clients.

When Switch registers a new connection for a Switch-managed model, it uses the display name for the base model and preserves any existing Open WebUI customization. For a registered, serving model, check **Also update Open WebUI** in the rename dialog to update the base model's name for all users. Existing access permissions and adapter names stay in place.

### Copy a model to Pi

Set `"api": "openai-completions"` and `baseUrl` once on the Open WebUI provider in [Pi's `models.json`](https://docs.pi.dev/latest/models). The file defaults to `~/.pi/agent/models.json` or `%USERPROFILE%\.pi\agent\models.json` on Windows. Keep your Open WebUI API key there.

Use the Open WebUI API address with `/api/v1` appended. For example, use `http://192.168.1.50:3000/api/v1` on a trusted LAN where the proxy accepts HTTP model requests, or `https://192.168.1.50:3000/api/v1` for TLS. HTTP exposes the API key and chat contents to anyone who can capture the traffic. Browser sign-in can use HTTPS independently.

Select the desired variant and **Weights**, then use **⋯ → Copy Pi JSON**. Paste the object into that provider's `models` array, replacing any entry with the same ID. Open `/model` in Pi to reload the file. **Model details → Pi models.json** previews the selected ID, name and context window when known. NemoChonk also declares image input and [supported reasoning levels](https://recipes.vllm.ai/mistralai/NemoChonk-Nano-95B-A7B-Preview).

Switch leaves the connection settings on the provider. If you copied an entry that includes `baseUrl` or `api`, remove those fields from that model to inherit the [provider defaults](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/models-configuration.md#chat-models). This lets you switch between HTTP and HTTPS for all models in one place.

An HTML **403 Forbidden** with “Request forbidden by administrative rules” can come from the proxy before Open WebUI receives the request. Check the scheme, hostname and port on both the provider and any existing model overrides. A browser redirect from HTTP does not establish that API POST requests are allowed.

#### Optional HTTPS setup for Pi on Windows

Skip this step for HTTP. If Pi reports `SELF_SIGNED_CERT_IN_CHAIN` over HTTPS and Open WebUI uses the same CA as Switch, [copy and verify the public CA](#copy-and-verify-the-certificate-on-your-computer) first. Switch exports a binary DER file. [Node reads extra CAs in PEM format at startup](https://nodejs.org/api/cli.html#node_extra_ca_certsfile). Close Pi and run this in PowerShell with the verified file in Downloads. The setting applies to all Node apps launched by your Windows user, including Pi with any model.

```powershell
& {
    $ErrorActionPreference = 'Stop'
    $crt = Join-Path $HOME 'Downloads\vllm-switch-ca.crt'
    $pem = Join-Path $HOME '.pi\agent\vllm-switch-ca.pem'
    if ($env:NODE_EXTRA_CA_CERTS -and $env:NODE_EXTRA_CA_CERTS -ne $pem) {
        throw "Keep your existing CA bundle at $env:NODE_EXTRA_CA_CERTS. Add the Switch CA to a combined PEM first."
    }
    $b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($crt), 'InsertLineBreaks')
    Set-Content -LiteralPath $pem -Encoding ascii -Value @('-----BEGIN CERTIFICATE-----', $b64, '-----END CERTIFICATE-----')
    $env:NODE_EXTRA_CA_CERTS = $pem
    [Environment]::SetEnvironmentVariable('NODE_EXTRA_CA_CERTS', $pem, 'User')
}
```

Start `pi` from that PowerShell window. Restart any other terminals or editors that launch Pi so they inherit the setting. Repeat after a CA change. If the CA is already trusted in the Windows certificate store, supported versions of Node can also [use the system CA store](https://nodejs.org/learn/http/enterprise-network-configuration).

### Launch profiles

Paste the Hugging Face ID in **Add model** to select a matching profile for Gemma 4, Muse Glimmer 1.5, Qwen3.5 4B or NemoChonk. Open **Tool calling flags** below the local image to review the arguments before saving. To enable tools on an existing Switch model, stop it, choose **⋯ → Edit model**, select the profile, save and start it again.

**Standard · Safetensors** leaves automatic tool calling off. Images appear newest first. Tag a known working engine build separately before updating a moving tag such as `nightly`. Switch uses the selected local image and never pulls one on its own.

**Gemma 4 · reasoning and tools** supports Google's instruction-tuned E2B, E4B, 26B-A4B and 31B models. It uses [vLLM's Gemma 4 recipe](https://docs.vllm.ai/projects/recipes/en/stable/Google/Gemma4.html) with automatic tool choice, both `gemma4` parsers and the image's `examples/tool_chat_template_gemma4.jinja`. Choosing this profile on a blank form fills in `google/gemma-4-E2B-it` with a suggested 15% budget and 128,000 tokens. Check memory and context for your host and checkpoint.

**Tool calling · choose parsers** keeps the model ID you enter. Select a tool parser and, optionally, a reasoning parser from the chosen image. Switch adds `--enable-auto-tool-choice`, `--tool-call-parser` and the optional `--reasoning-parser`. Check the model's documentation for the right combination. This option uses the checkpoint's own chat template.

Switch checks stock images in a temporary read-only container without a GPU, network or model cache. It reads the parser registries and checks for the Gemma template, then caches the result by image ID. A missing required parser or template prevents saving that profile. If the registry layout is unfamiliar, Switch shows a warning and keeps built-in profiles available. The manual picker needs a readable registry. A successful check confirms the files exist. It cannot predict how reliably a model will use a tool.

[Open WebUI's file tools](https://docs.openwebui.com/features/knowledge/) can send `tool_choice: "auto"` when you attach a PDF. If vLLM rejects that choice, enable a compatible tool profile. PDF text extraction and OCR are separate Open WebUI settings.

**Qwen3.5 4B · reasoning and tools** loads [Qwen/Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B) with the `qwen3` reasoning parser and `qwen3_coder` tool parser. Its suggested limits are 15% memory and 131,072 tokens. Confirm they fit the intended host. Direct API clients receive reasoning in a separate field. Select Standard · Safetensors instead for the generic command.

**Muse Glimmer 1.5 30B NVFP4 · DFlash** selects `vllm/vllm-openai:muse-glimmer-15` when installed. Run `docker pull vllm/vllm-openai:muse-glimmer-15` on the host if needed. The [NVFP4 model](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4) and its [DFlash assistant](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant) total about 19.3 GB. Cache both before enabling offline mode. Deleting the base model leaves the separate assistant repository cached.

The [DGX Spark recipe](https://recipes.vllm.ai/meta-models/Muse-Glimmer-1.5-30B) suggests 70% memory, one GPU, both `muse_glimmer` parsers, automatic tool choice, 64 sequences and 15 speculative tokens. Leave context blank for `--max-model-len auto` or enter a fixed limit. Switch displays the resolved limit once vLLM is serving. The profile adds `--skip-mm-profiling` to avoid a long video warmup on each start. Image and video input stay enabled. Leave memory available for media because the startup estimate excludes their peak usage.

**Mistral · NemoChonk Nano (GB10)** fills in `mistralai/NemoChonk-Nano-95B-A7B-Preview`, a 65% memory budget and 262,144 tokens. Pasting that model ID also selects the profile. Choose a build with [Mistral 5 support](https://github.com/vllm-project/vllm/pull/75326). The profile uses Mistral's tokenizer, configuration, checkpoint loader, tool and reasoning parsers, and three speculative tokens per step following the [DGX Spark recipe](https://github.com/vllm-project/vllm/blob/main/recipes/models/mistralai/NemoChonk-Nano-95B-A7B-Preview.yaml).

Start NemoChonk on its own first. The [checkpoint](https://huggingface.co/mistralai/NemoChonk-Nano-95B-A7B-Preview/tree/main) takes about 63 GB on disk. Switch allows two hours for startup with this profile and 15 minutes by default for other models. The `--startup-timeout` option overrides both in seconds.

The optional [GB10 launch profiles](gb10-runtime/README.md) require reviewed local images, host pins and the exact cached checkpoint. Use **Add GB10 variant** on a private stock NemoChonk model to share its existing model ID, credential and endpoint. You can keep an editable E32/E/B engine, Fast and BF16 head together. Fast and BF16 head share one additional image. Select any engine under **Variants** and confirm **Switch**. Keep the original as a fallback.

### Choose API access

For a standalone server whose entire model and adapters are already cached, check **Use cached Hugging Face files only**. Switch sets `HF_HUB_OFFLINE=1`. A missing file will prevent startup. Uncheck the setting on the stopped model to allow downloads again. New Switch-created containers disable vLLM usage reporting and Hugging Face telemetry and limit Docker logs to three files of 20 MB each. Hub offline mode controls Hub access only.

Use **Add model** or **⋯ → Edit model** for a stopped or failed Switch container. The preview updates as you change the access mode or host port. Open **⋯ → Model details** to copy the saved endpoint.

| API access | How clients connect |
| --- | --- |
| **Localhost only** | Switch publishes the host port on `127.0.0.1`. Choosing this mode removes the model key and disconnects the container from the Open WebUI network. |
| **LAN with API key** | Switch publishes the port on the private IPv4 address configured with `--lan` (`SWITCH_LAN` in the service). Enter or generate a vLLM key. Check **Also join the Open WebUI network** to use both endpoints. |
| **Open WebUI network** | Open WebUI uses `http://<container-name>:8000/v1` on its shared Docker network. The published host port stays on `127.0.0.1`. This is the default when registration is connected and the network is available. |

LAN clients use `http://<LAN-IP>:<host-port>/v1` with the model's API key. Use a trusted network and restrict access to the published port. The dashboard's HTTPS and subnet checks cover the dashboard itself. The model endpoint uses HTTP, and [vLLM leaves some routes accessible without a key](https://docs.vllm.ai/en/stable/usage/security/#api-key-authentication-limitations).

Use **Generate** and the copy button to save a new key before submitting. Switch stores it in the container environment and never displays saved keys. Leave the key field blank when editing to keep the current key in either keyed mode. Replacing a key requires updating existing clients and any existing Open WebUI connection. Switching away from a shared network leaves saved Open WebUI providers in place.

### Edit or delete a model

Select the variant you want to change, then open its **⋯** menu. Stop a running model first. A failed model is already stopped. Both actions remove the old container's writable layer, including files stored only inside it. Editing keeps the cached weights.

**Delete model is permanent.** Archive any weights you want to keep first. Review the warning, check the estimated disk space and type the exact container name. When this is the last user of the repository in that cache, Switch removes **all cached revisions** and unfinished downloads for the model. Reinstalling an offline model requires a backup or another download. The Compose backup contains configuration only.

Switch checks stopped and running containers and the other services in the trusted Compose project. Deleting a GB10 variant keeps its base checkpoint. Remove linked variants before deleting the base. The Hugging Face cache manager preserves blobs referenced by other repositories. Docker images, volumes, local adapters, templates, kernel caches and Open WebUI connections stay in place.

Cleanup supports the standard `model-webui-cache` volume and a verified Compose bind mount at `/root/.cache/huggingface` using the local vLLM image. The warning tells you when weights will stay on disk. Avoid external downloads and container changes during deletion. Switch checks the preview again before removing the container, then cleans the cache. If cleanup fails after removal, check **Activity** for the result before attempting further changes.

**Models added in Switch** support editing API access, memory budget, context window, host port, installed image and Hugging Face model ID. Startup adapters pin their base model. Switch keeps the container name, served ID and startup adapters. Saving stages a replacement before removing the old container. Choose **Start** when ready to load the new settings.

The memory estimate includes the weights, runtime and KV cache. For example, on a machine with 121.7 GiB of unified memory, 15% sets an 18.3 GiB budget. Actual usage and the context length that fits depend on the model.

**Models in the trusted Compose file** require dashboard login. Edit the memory and context limits using existing literal values for `--gpu-memory-utilization` and `--max-model-len`, with each argument on its own line. Review the changes before saving. Deleting a Compose model removes its service definition as well as its container. Switch refuses deletion if another service depends on it. It checks the rendered configuration and saves the previous file at `~/.config/model-webui/compose.previous.yaml` before writing. Each change replaces that private backup.

Manage other containers in their original Docker or Compose configuration. Switch leaves edit and delete unavailable for auto-remove containers.

### Model families

Models named `Qwen4-8B`, `Qwen4-35B-FP8` and `Qwen4-35B-AWQ` share a **Qwen4** card. Switch looks for common size and quantization markers in the model path or repository name, then the served name. Each variant needs its own discovered container. A single model keeps its usual card.

Open **Variants** at the top of the card to see each container's status and memory budget. Selecting one shows its controls without changing what runs. The card initially shows a serving variant when available. Choose **Start** to run another alongside it, or **Switch** to replace it. When another variant is serving and can be stopped, **Switch** preselects only serving variants in that family. Review the selection before confirming.

Use **⋯ → Model family** to assign the same name to related containers or select **Show this model separately**. Clear the name and uncheck that option to restore automatic grouping. These preferences stay in this browser. Each variant keeps its own **Weights** selection for LoRA adapters.

### Load LoRA adapters

**Existing Compose model.** Click **+ LoRA** next to **Weights**, pick the source, give the adapter a unique served ID and select **Review changes**. Nothing is saved until you confirm. **Save and restart** updates the Compose command and recreates only the selected container. Switch requires zero active or queued requests and checks the advertised model IDs after restart. **Save and keep stopped** recreates a stopped container without starting it. In that case the adapter loads on the next start.

To enable **+ LoRA**, set `VLLM_COMPOSE_FILE` in the [service settings](service.env.example), restart the dashboard and sign in. Use Docker Compose v2 with a single file owned by the service user, an explicit `container_name` and a YAML `command` list with one argument per line. Switch checks the service against the existing container and local image. Pending environment additions stay in the file if Compose can verify the current settings independently. Reconcile other differences before saving.

Recreation changes the container ID and discards files stored only in its writable layer. Keep model data in mounts. Switch saves the previous file at `~/.config/model-webui/compose.previous.yaml` before each edit. This backup may contain secrets. If a running model fails to load, Switch attempts to restore its previous configuration and restart just that model. After a Docker timeout, check the container and backup before retrying.

**New model.** Use **Add model → Add LoRA adapter**. You can configure up to eight startup adapters per model. The served IDs appear in **Weights** and can be used in Open WebUI or an API client.

- **Local** — Set `VLLM_ADAPTERS_DIR` and restart the dashboard. Each folder should contain `adapter_config.json` and `adapter_model.safetensors`, either directly or under `vllm/`. For example, `<library>/code/vllm/adapter_config.json` appears under **Local · code**. Use regular files and directories. Existing containers need this library bind-mounted at `/adapters`. **Add model** mounts each selected folder read-only.
- **Hugging Face** — Enter a public `owner/repository` and choose **Check**. The two files must be at the repository root. Switch reads public metadata. vLLM downloads the repository when it loads the adapter, so use trusted sources and allow for disk space. The repository can change between checks. Use a local copy for reproducible weights.

Switch checks [PEFT LoRA metadata](https://huggingface.co/docs/peft/en/developer_guides/checkpoint) and sets the startup rank limit and adapter count. If the declared base differs or is missing, verify compatibility before confirming. The model architecture, target layers, quantization and vLLM build must also support the adapter. Larger ranks and more adapters can increase memory use.

For temporary changes, open **Weights → Load adapter** on a serving container already configured with `--enable-lora` and `VLLM_ALLOW_RUNTIME_LORA_UPDATING=True`. For local files, bind the library at `/adapters` in that container. Select a live adapter to **Unload selected**. Both operations affect all clients. Switch checks for busy requests, verifies the result with vLLM and refreshes matching Open WebUI connections. Live changes expire when the model server restarts.

Switch leaves live loading off when creating containers. [vLLM warns about runtime adapter endpoints](https://docs.vllm.ai/en/stable/usage/security/#dynamic-lora-loading). Enable them only on an isolated server where trusted administrators alone can reach them.

### Memory and recovery

If `VLLM_MAX_TOTAL_BUDGET` is set, Switch sums known GPU memory budgets after subtracting the models selected to stop. It excludes sleeping models. The limit applies to new starts and wakes, including those started by **Switch**. Unknown budgets and actual runtime overhead still require judgment. Leave space for desktop applications, other containers, the OS and model loading.

With `VLLM_RESTORE_SELECTED=1`, Switch verifies the target again after startup and sets its [Docker restart policy](https://docs.docker.com/engine/containers/start-containers-automatically/) to `unless-stopped`. It clears automatic restart policies on other discovered Switch models and eligible models in the trusted Compose file. Models started alongside it stay up for the current session. Stopping the selected model deliberately leaves it stopped. If metrics are unavailable, automatic replacement of a serving peer is blocked. Check the peer before using the explicit Stop action.

Switch saves the new policy before clearing the previous selection. If a later update fails, Switch tries to restore the previous policies. The healthy model stays online and Switch still attempts the Open WebUI refresh. Check **Activity** and **Model details → Docker restart** before rebooting if Docker reports an error.

Keep GPU services in an opt-in [Compose profile](https://docs.docker.com/compose/how-tos/profiles/) with `restart: "no"` and avoid making shared services depend on a model. Recreating a model outside Switch can replace its Docker policy. Use Switch to load it again. The **Settings** dialog shows companion service status.

The memory bar shows dedicated VRAM on GPU 0 when available. Otherwise it shows Linux system memory. A second bar shows GPU utilization when `nvidia-smi` reports it. On both bars, filled segments turn amber starting at 80% and coral starting at 90%.

On unified-memory systems, CPU and GPU workloads share the pool. Stopping a container can free more memory than moving weights to the CPU. Budgets estimate `--gpu-memory-utilization` against a single pool. Actual allocations vary.

Switch runs one operation at a time. It protects auto-remove containers and checks running and queued requests when vLLM exposes metrics. New traffic can arrive after this check. Avoid sending requests during a switch. Docker allows 45 seconds for graceful shutdown.

**Serving** means the server passed its health check. **Running** confirms Docker state when no endpoint is detectable. The pattern on a model card moves only when the latest refresh shows running or queued requests for the displayed variant. It stays still if you prefer reduced motion.

If a loading container exits, times out or is canceled, Switch attempts to restart the containers it stopped once it can confirm the target is down. Check **Activity** before retrying a failed switch. Keep the dashboard running during changes.

## Connect Open WebUI

Registration is optional. It requires the authenticated LAN service, `OPEN_WEBUI_CONTAINER` and a running Open WebUI container on a user-defined Docker network. Switch contacts that container on port 8080. **Settings → Open WebUI URL** controls chat links in the browser only. To sync display names with a restricted admin key, also allow GET `/api/v1/models/model`, POST `/api/v1/models/create` and POST `/api/v1/models/model/update`.

1. In Open WebUI, obtain an administrator [API key](https://docs.openwebui.com/reference/api/). If endpoint restrictions are enabled, allow GET `/openai/config`, GET `/api/models`, POST `/openai/verify` and POST `/openai/config/update`.
2. In Switch, open **Settings → Open WebUI registration → Connect**. Enter the key. Connecting checks access and leaves existing providers unchanged.
3. In **Add model** or **Edit model**, choose **Open WebUI network**. For a new connection Switch generates a separate vLLM key if you leave the field blank. For LAN access as well, choose **LAN with API key**, provide a key and check **Also join the Open WebUI network**.
4. Start the model. Once ready, Switch asks Open WebUI to verify the model ID, adds an OpenAI-compatible provider and refreshes the model list.

After a start, wake or switch, Switch refreshes Open WebUI's model list for matching connections, including existing Compose containers. This lets API clients resume chats without opening the Open WebUI model picker first. Starting a Compose container alone never creates a provider. If you start a server outside Switch, refresh the model list in Open WebUI before retrying a missing model.

Use **⋯ → Register in Open WebUI** to retry or register an existing running container with a vLLM key on the shared network. Registration failure leaves the model running. Switch recognizes Docker names and aliases and preserves disabled providers and differing keys. Avoid concurrent admin edits because Open WebUI updates the entire connection list.

If the Open WebUI container ID changes, reconnect with **Manage → Replace key**. **Disconnect and forget key** removes the saved administrator key. Existing providers remain configured. Revoke the key separately in Open WebUI if needed.

For manual setup, select **Open WebUI network**, supply your own vLLM key and add the **Open WebUI API** URL from **Model details** to Open WebUI with that key.

### Publish reasoning presets

On a serving base model choose **⋯ → Reasoning presets**. Review the provider, labels and default before publishing. Refresh existing Open WebUI tabs. This feature requires an authenticated Switch session, the administrator connection, and an Open WebUI build that interprets `params.model_controls`. It uses the same model endpoints as display-name synchronization.

| Base model | Fast | Standard (default) | Deep |
| --- | --- | --- | --- |
| NemoChonk Nano 95B A7B Preview | low | high | max |
| Inkling 2 Mini | low | high | max |
| Muse Glimmer 1.5 30B NVFP4 | low | high | xhigh |
| RadixArk Qwen4 35B A3B NVFP4 | low | high | xhigh |

Qwen3.5 4B has two choices. **Fast** sets `chat_template_kwargs.enable_thinking` to false. **Think** sets it to true and is the default. The native parser separates thinking from the final answer. The published options only supply request parameters. They do not execute any tools.

The menu needs no extra model server or weight copy. Longer generations still consume cache and time. Switching linked NemoChonk engines retains the menu. Switch verifies the active provider and base model ID, preserves other controls and grants, and rejects stale previews and conflicting manual settings. A custom menu or a manually fixed effort requires review in Open WebUI.

## Maintenance

- **Service settings** — After editing `service.env`, run `systemctl --user restart model-webui.service`. If the unit file changed, run `systemctl --user daemon-reload` first. The service follows the lifetime of your systemd user manager.
- **Login recovery** — Stop the service, run `python3 server.py --reset-login` from the checkout, then start the service and use the new code.
- **Certificate renewal** — The server certificate lasts one year. To renew it, migrate from a self-signed server certificate or change the LAN IP, stop the service. Move `cert.pem`, `key.pem` and any previous `vllm-switch-ca.crt` or `vllm-switch.crt` from `~/.config/model-webui/` into a private backup. Update the LAN settings if needed and restart the service. Reload any proxy sharing the certificate. [Verify and install the new CA](#3-trust-the-dashboard-certificate-and-sign-in) on each device, then remove the previous trust entry. Keep `login.json` in place to preserve the login.
- **Private files** — Keep `~/.config/model-webui/` private. It contains the service settings, certificate, private key, salted login hash and, if connected, the Open WebUI administrator key in `registration.json`. The dashboard keeps up to 100 operations in `.data/history.json` inside the checkout.

## Tests

Run the unit tests with Python and OpenSSL 3.0 or later. They require no GPU or Docker daemon.

```sh
python3 -m unittest discover -s tests -v
```

Optional browser tests use Python Playwright and Chromium. The login, family and profile tests use a simulated inventory and need no Docker daemon. The login and profile tests use Linux `certutil` (`libnss3-tools` on Ubuntu) to trust a temporary certificate in an isolated browser profile. The other tests use a local `node:22-bookworm-slim` image and disposable Docker containers without model weights. The Compose test exercises confirmation, recovery and stopped models in a temporary project. The registration test also needs a local Open WebUI image. Replace `open-webui` with your container name to test its image in isolation.

```sh
python3 tests/login_smoke.py
python3 tests/families_smoke.py
python3 tests/profiles_smoke.py
python3 tests/manage_smoke.py
python3 tests/docker_smoke.py
python3 tests/compose_smoke.py
python3 tests/cache_smoke.py vllm/vllm-openai:YOUR_LOCAL_TAG
python3 tests/registration_smoke.py "$(docker inspect -f '{{.Image}}' open-webui)" --browser
```

The cache smoke test needs a local vLLM image with Hugging Face shared-blob support. It creates tiny disposable caches and verifies both deletion paths without loading a model or using the GPU.

## License

vLLM Switch is licensed under the [MIT License](LICENSE). The bundled Inter font is distributed under the [SIL Open Font License 1.1](static/Inter-LICENSE.txt).
