FROM vllm/vllm-omni@sha256:83ed4af2c538c67cb594874f64ab6eec0dcdde577f084cc99193a55d3d2c8c71
LABEL local.switch.runtime="mistral5-gb10-v1" local.switch.recipe="340d87d68cd44bc9f7c4ee44d89de993028b1b9a" local.switch.fork="16916ca8d880553d3fa46e40715654c1b6d2f2c3"
WORKDIR /work
COPY gb10/scripts/constraints.txt gb10/LICENSE gb10/NOTICE /work/recipe/
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 UV_NO_CACHE=1 PIP_NO_CACHE_DIR=1
RUN uv venv --seed --system-site-packages --python /usr/bin/python3 /work/venv && \
    /work/venv/bin/python -m pip install 'setuptools>=78.1.1,<81.0.0' 'setuptools-rust>=1.9.0,<1.14' 'setuptools-scm>=8'
WORKDIR /work/src
COPY mistral/ .
RUN VLLM_USE_PRECOMPILED=1 VLLM_PRECOMPILED_WHEEL_COMMIT=5443de9e975463966b139b7d0432f074b3f0cfc2 VLLM_MAIN_CUDA_VERSION=13.2 \
    /work/venv/bin/python -m pip install -e . --no-build-isolation -c /work/recipe/constraints.txt
ENV PYTHONPATH=/work/src VLLM_PLUGINS="" HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 VLLM_NO_USAGE_STATS=1 DO_NOT_TRACK=1 \
    TRITON_CACHE_DIR=/work/cache/triton VLLM_CACHE_ROOT=/work/cache/vllm FLASHINFER_WORKSPACE_BASE=/work/cache/flashinfer TORCHINDUCTOR_CACHE_DIR=/work/cache/inductor CUDA_CACHE_PATH=/work/cache/nv
ENTRYPOINT ["/work/venv/bin/vllm","serve"]
CMD []
