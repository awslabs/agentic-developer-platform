"""Serve a configured Strands decision model with workspace authentication."""

import argparse

from adp_auth import TokenAuthentication, read_token


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--dtype", choices=("float16", "bfloat16"), default="bfloat16")
    parser.add_argument("--max-length", type=int)
    parser.add_argument("--revision")
    parser.add_argument("--max-concurrency", type=int, default=1)
    args = parser.parse_args()
    read_token()
    from strands_decider.server import create_app
    import uvicorn

    app = create_app(
        args.model,
        device="cuda",
        dtype=args.dtype,
        max_length=args.max_length,
        revision=args.revision,
        max_concurrency=args.max_concurrency,
    )
    uvicorn.run(TokenAuthentication(app), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
