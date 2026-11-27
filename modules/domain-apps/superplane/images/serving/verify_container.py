#!/usr/bin/env python3
"""Exercise the real serving image without allocating a GPU or downloading a model."""

import argparse
import subprocess


PROGRAM = r"""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import sys

sys.path.insert(0, "/opt/adp-serving")
import vllm
from vllm.platforms import current_platform
# Only the parser and ASGI frontend run here. vLLM's parser constructs device
# defaults even without an engine; select CUDA metadata on this GPU-free builder.
# This is not an inference or CUDA qualification.
if not current_platform.device_type:
    current_platform.device_type = "cuda"
from vllm.model_executor.models import ModelRegistry
from vllm.entrypoints.openai.api_server import build_app
from vllm.entrypoints.openai.cli_args import make_arg_parser
from vllm.utils.argparse_utils import FlexibleArgumentParser
from adp_auth import TokenAuthentication
import httpx

assert os.getuid() != 0
with tempfile.TemporaryDirectory() as directory:
    token = Path(directory) / "token"
    token.write_text("image-qualification-only-" * 3)
    os.environ["SUPERPLANE_AUTH_TOKEN_FILE"] = str(token)
    args = make_arg_parser(FlexibleArgumentParser()).parse_args([
        "--model", "example/model", "--middleware", "adp_auth.TokenAuthentication"
    ])
    app = build_app(args)
    assert any(m.cls is TokenAuthentication for m in app.user_middleware)
    async def check():
        # An unknown route avoids engine startup while exercising the actual
        # vLLM/Starlette middleware stack and all-route authentication.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://serving") as client:
            assert (await client.get("/adp-runtime-check")).status_code == 401
            assert (await client.get("/adp-runtime-check", headers={
                "X-Superplane-Token": token.read_text()
            })).status_code == 404
    asyncio.run(check())
for variable in ("HOME", "HF_HOME", "XDG_CACHE_HOME"):
    directory = Path(os.environ[variable])
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=directory) as probe:
        probe.write(b"writable")
architectures = ModelRegistry.get_supported_archs()
required = json.loads(sys.argv[1])
assert set(required) <= set(architectures), "Selected image lacks a required model architecture"
print(json.dumps({"vllm_version": vllm.__version__, "nonroot": True,
                  "real_middleware_verified": True, "cache_writable": True,
                  "required_architectures": required}))
"""


def main():
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    parser.add_argument("--architecture", action="append", default=[])
    args = parser.parse_args()
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--entrypoint",
            "python3",
            args.image,
            "-",
            json.dumps(args.architecture),
        ],
        input=PROGRAM,
        text=True,
        check=True,
        timeout=180,
    )


if __name__ == "__main__":
    main()
