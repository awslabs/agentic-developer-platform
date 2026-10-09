"""Validate lineage v1 records against the shared JSON Schemas."""

import argparse
import json
import sys
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource


ROOT = Path(__file__).resolve().parent
SCHEMA_DIR = ROOT / "lineage" / "v1"
FIXTURE_DIR = ROOT / "fixtures" / "v1"
RECORD_TYPES = ("story", "task", "commit_pr", "deployment", "test_run")
SCHEMA_TYPES = (*RECORD_TYPES, "quarantine")


def load_schema(record_type):
    if record_type not in SCHEMA_TYPES:
        raise ValueError(f"unknown lineage record type: {record_type}")
    return json.loads((SCHEMA_DIR / f"{record_type}.schema.json").read_text())


def validate_record(record, record_type):
    registry = Registry().with_resource(
        "envelope.schema.json",
        Resource.from_contents(json.loads((SCHEMA_DIR / "envelope.schema.json").read_text())),
    )
    schema = load_schema(record_type)
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())
    return list(validator.iter_errors(record))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", type=Path, help="JSON records (default: five v1 fixtures)")
    parser.add_argument("--schema", choices=SCHEMA_TYPES, help="record type for supplied files")
    args = parser.parse_args(argv)
    if args.files and not args.schema:
        parser.error("--schema is required when supplying files")
    if not args.files and args.schema:
        parser.error("supply at least one file with --schema")

    records = ((args.schema, path) for path in args.files) if args.files else (
        (record_type, FIXTURE_DIR / f"{record_type}.json") for record_type in RECORD_TYPES
    )
    failures = 0
    for record_type, path in records:
        try:
            errors = validate_record(json.loads(path.read_text()), record_type)
        except (OSError, ValueError) as error:
            print(f"{path}: {error}", file=sys.stderr)
            failures += 1
            continue
        for error in errors:
            print(f"{path}: {'.'.join(map(str, error.absolute_path)) or record_type}: {error.message}", file=sys.stderr)
            failures += 1
        if not errors:
            print(f"{path}: valid")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
