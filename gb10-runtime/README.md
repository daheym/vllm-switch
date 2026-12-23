# NemoChonk on GB10

Use this optional runtime with a GB10, an ARM64 Docker host with NVIDIA support and an existing copy of [Mistral's NemoChonk Nano 95B A7B Preview](https://huggingface.co/mistralai/NemoChonk-Nano-95B-A7B-Preview). The model license and the engine licenses apply separately.

## What Switch runs

The [launch definitions](../gb10.py) use the [GB10 community patch](https://github.com/tonyd2wild/Mistral5-NemoChonk-Nano-DGX-Spark/tree/340d87d68cd44bc9f7c4ee44d89de993028b1b9a) on the [Mistral serving fork](https://github.com/mistral/Mistral5-NemoChonk-Preview/tree/16916ca8d880553d3fa46e40715654c1b6d2f2c3). The [Dockerfile](Dockerfile) pins the base image by digest and selects the ARM64 CUDA 13.2 wheel by commit. Python build packages can still change. Review each newly built image and keep a working stock container.

| Profile | Startup conversion | Intended comparison |
| --- | --- | --- |
| B | MXFP8 including the output head | Lower-precision alternative to stock |
| E | Mixed INT4, group 16, with attention and latent projections retained | Smaller groups |
| E32 | Mixed INT4, group 32, with attention and latent projections retained | Larger groups |

Conversion runs when the server loads. Switch leaves the saved checkpoint unchanged. B, E and E32 are choices for one editable GB10 variant. These profiles share a separate kernel cache, use the Mistral tokenizer and parsers, and cap scheduling at four sequences. This limit gives no guarantee that four maximum-length requests will fit. Compare your own languages, tools and long prompts before relying on a converted model.

## Prepare a local image

1. Review the Dockerfile and pinned upstream patch. Run `bash gb10-runtime/build.sh --check` to verify the source revisions and patch without building. By default this fetches the two public Git repositories. To check a previous build locally, set `SWITCH_SOURCE_ROOT` to an absolute directory containing the two Git repositories named `mistral` and `gb10`. Each checkout is fresh and uses only the pinned commit.
2. Run `bash gb10-runtime/build.sh`. It downloads dependencies, creates a timestamped candidate tag, and prints its image ID. Allow space for both compressed and unpacked image layers. This build does not download the model.
3. Review the image on the intended hardware. Keep the old image ID and a fallback tag before replacing an installation. Stop any running GB10 variant through Switch. A replacement image requires a fresh variant. Delete the stopped linked variant in Switch while its old pin is still valid. This keeps the base container, weights and Open WebUI connection.
4. Tag the reviewed image with the **exact** local name below. Set `candidate` to its reviewed tag first. These commands opt this host into the profiles. Never expose the Docker socket to a model container.

```bash
test -n "$candidate"
tag=switch-local/mistral5-gb10:340d87d-v1
docker image inspect --format '{{.Id}} {{.Architecture}} {{index .Config.Labels "local.switch.runtime"}}' "$candidate"
docker image tag "$candidate" "$tag"
install -d -m 700 ~/.config/model-webui
umask 077
docker image inspect --format '{{.Id}}' "$tag" > ~/.config/model-webui/gb10-image-id
```

5. Verify the existing Docker volume `model-webui-cache` before adding the variant. It must contain `hub/models--mistralai--NemoChonk-Nano-95B-A7B-Preview/snapshots/8b1fcd46eae2d962c3ccdab0d1dc929990ac2a07` and all referenced blobs. The engine mounts the model directory and shared `hub/blobs` read-only. Blobs may include other cached models. It gets a writable kernel cache named `model-webui-gb10-340d87d`. It has no need for a Hub token, a chat database or a Docker socket.
6. In the authenticated dashboard, open the stock model's menu and choose **Add GB10 variant**. The stock container must use the NemoChonk profile, its own name as its model ID, a private keyed Open WebUI connection and no startup adapters. Use **Variants** to select the new engine and **Switch** to load it.

## Add Fast and BF16 head alongside E32

These two fixed variants share one additional image and the kernel cache `model-webui-gb10-d85f0c0`. Both reuse the checkpoint and read-only mounts from step 5. On a GB10 with the original Switch image installed, allow about 38 GiB of extra disk space for the new image plus room for caches. Changing variants loads the model again and can take several minutes.

The [pinned recipe](https://github.com/Djordje-Stojanovic/dgx-spark-inferencetune/tree/d85f0c07b127ec36c74899fc0e0f1169c59ff29e/nemochonk-95b) uses the [dedene GB10 port](https://github.com/dedene/NemoChonk-Nano-95B-A7B-DGX-Spark/tree/8245b36188618aa11c3f30ad8553a2bff9423b27). Switch applies its parser and draft-head patches during the image build. Fast uses an FP8 output head and BF16 head keeps the original output head. Both convert 120 projections to MXFP8 and use an NVFP4 draft head. The scheduler uses two draft tokens for batches up to four and one for batches of five to ten. Both reserve a 75% budget in Switch, use a fixed 16 GiB KV cache, and set a 304,640-token context and 8,192-token batch limit. Ten maximum-length requests can exceed this cache.

1. Review and run `bash gb10-runtime/build-tuned.sh --check` to verify the pinned build inputs. Run `bash gb10-runtime/build-tuned.sh` to build a candidate. The original GB10 pin stays in place.
2. Set `candidate` to the reviewed candidate tag. For a first installation, record its independent image ID as follows. To replace a previous tuned build, switch back to another engine and retire both stopped tuned containers before changing this pin.

```bash
test -n "$candidate"
tag=switch-local/mistral5-gb10:d85f0c0-v1
docker image inspect --format '{{.Id}} {{.Architecture}} {{index .Config.Labels "local.switch.runtime"}}' "$candidate"
docker image tag "$candidate" "$tag"
install -d -m 700 ~/.config/model-webui
umask 077
docker image inspect --format '{{.Id}}' "$tag" > ~/.config/model-webui/gb10-tuned-image-id
```

3. In the authenticated dashboard, select **Variants** and choose the stock NemoChonk model. Use **⋯ → Add GB10 variant** once per new profile. Each is created stopped. The menu lists only missing variants. To compare engines, select one under **Variants** and confirm **Switch**. Keep the same prompts, sampling settings and reasoning level across trials.

## Switch back

If Switch shows the GB10 engine as **read-only**, the host pin is missing or differs from the container's image ID. Switch still reserves the shared endpoint and counts the running engine's configured memory budget. Check the image ID against your reviewed build and restore its approved pin before managing the engine. Refresh the dashboard after restoring the pin.

Choose **Variants**, select the original model and confirm **Switch**. All linked variants share a private port, Docker DNS name, key, served ID and reasoning menu. One can serve at a time. If the stock model is missing from this group, check custom family names. If a target fails to start, check **Activity** and wait for recovery before trying again.

To change B, E or E32, stop the GB10 variant or switch back to stock. Use **Edit model** on the stopped variant, choose its launch profile and confirm. **MTP draft tokens** sets the number of proposed tokens per speculative step from one to three. **Batch token limit** sets the scheduler budget to 4,096 or 8,192 tokens per iteration. A new linked variant starts with three drafts and 8,192 batch tokens. The context limit is separate. Try two drafts for interactive use and compare with your own inputs.

To retire the integration, switch back to stock, delete only the stopped variant, and then remove its opt-in pin. Image and cache cleanup is separate. Keep `model-webui-cache` for stock and other models.

## Trust boundary

The dashboard accepts only predefined command options and the installed tag with its approved image ID. A local image ID protects against a moved tag. It does not verify upstream code or authenticate the image publisher. Keep this dashboard within a trusted network. A user with Docker access already has administrative control over the host.
