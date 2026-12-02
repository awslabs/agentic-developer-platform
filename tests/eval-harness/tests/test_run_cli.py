"""#9710 R2-cli-sandbox: the documented --sandbox-command example must actually parse.

A reviewer found that `nargs="+"` made argparse treat a sandbox tool's own
flags (e.g. `--ro-bind`) as unrecognized harness options -- the README's own
bwrap example exited with status 2 before ever reading a token file. The CLI
now takes --sandbox-command as a single shell-quoted string and shlex-splits
it in main(); this tests the parser directly (no network, no tokens) against
exactly the command documented in README.md.
"""

import shlex

from run import build_parser

DOCUMENTED_BWRAP_EXAMPLE = (
    "bwrap --ro-bind /usr /usr --bind {workdir} {workdir} --unshare-net --"
)


def test_the_documented_bwrap_example_parses_as_one_argument_not_unrecognized_flags():
    parser = build_parser()
    args = parser.parse_args(
        [
            "--gateway-url",
            "https://gateway.example.test/api",
            "--admin-token-file",
            "/tmp/admin-token",
            "--test-token-file",
            "/tmp/test-token",
            "--sandbox-command",
            DOCUMENTED_BWRAP_EXAMPLE,
        ]
    )
    assert args.sandbox_command == DOCUMENTED_BWRAP_EXAMPLE


def test_shlex_split_of_the_parsed_value_is_the_exact_argv_a_sandbox_tool_expects():
    parsed = shlex.split(DOCUMENTED_BWRAP_EXAMPLE)
    assert parsed == [
        "bwrap",
        "--ro-bind",
        "/usr",
        "/usr",
        "--bind",
        "{workdir}",
        "{workdir}",
        "--unshare-net",
        "--",
    ]


def test_omitting_sandbox_command_leaves_it_none_so_the_scorer_still_fails_closed():
    parser = build_parser()
    args = parser.parse_args(
        [
            "--gateway-url",
            "https://gateway.example.test/api",
            "--admin-token-file",
            "/tmp/admin-token",
            "--test-token-file",
            "/tmp/test-token",
        ]
    )
    assert args.sandbox_command is None
    assert args.allow_unsandboxed_candidates is False
