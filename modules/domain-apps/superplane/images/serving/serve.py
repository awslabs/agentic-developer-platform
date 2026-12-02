"""Run the upstream vLLM entrypoint with the workspace authentication middleware."""

import runpy
import sys

from adp_auth import read_token

if __name__ == "__main__":
    read_token()
    sys.argv += ["--middleware", "adp_auth.TokenAuthentication"]
    runpy.run_module("vllm.entrypoints.openai.api_server", run_name="__main__")
