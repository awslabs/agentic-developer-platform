#!/usr/bin/env python3
"""Resolve the optional GitLab stage without treating failed reads as absence."""
import argparse
import json
import subprocess
from urllib.parse import urlsplit


def installed(document, environment):
    names = [f"/adp/{environment}/gitlab/enabled", f"/adp/{environment}/gitlab/url"]
    parameters = document.get("Parameters", [])
    missing = document.get("InvalidParameters", [])
    if not isinstance(parameters, list) or not isinstance(missing, list):
        raise ValueError("Malformed GitLab discovery response")
    found = {}
    for item in parameters:
        name = item.get("Name")
        if name not in names or name in found or item.get("Type") != "String":
            raise ValueError("Unexpected GitLab discovery parameter")
        found[name] = item.get("Value")
    if set(found) & set(missing) or len(missing) != len(set(missing)) or set(found) | set(missing) != set(names):
        raise ValueError("Incomplete GitLab discovery response")
    if names[0] in found:
        if found[names[0]] not in ("true", "false"):
            raise ValueError("GitLab enabled parameter must be true or false")
        return found[names[0]] == "true"
    if names[1] in found:
        value = found[names[1]]
        if not isinstance(value, str):
            raise ValueError("Invalid retained GitLab URL")
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Invalid retained GitLab URL")
        return True
    return False


def read_installed(region, environment):
    result = subprocess.run([
        "aws", "ssm", "get-parameters", "--region", region, "--names",
        f"/adp/{environment}/gitlab/enabled", f"/adp/{environment}/gitlab/url", "--output", "json",
    ], capture_output=True, text=True)
    if result.returncode:
        raise ValueError("Cannot read GitLab selection; check target SSM read permissions")
    try:
        return installed(json.loads(result.stdout), environment)
    except (TypeError, AttributeError, json.JSONDecodeError) as error:
        raise ValueError("Malformed GitLab discovery response") from error


def choose(mode, *, update=False, read=lambda: False):
    if mode not in ("", "on", "off"):
        raise ValueError("--gitlab requires on or off")
    if mode:
        return mode
    return "on" if update and read() else "off"


def product_dependency(gitlab_mode, product_mode, *, update=False, read=lambda: None):
    """Fresh GitLab selects its Product dependency; updates preserve admissions."""
    if gitlab_mode not in ("", "on", "off") or product_mode not in ("", "on", "off"):
        raise ValueError("Invalid GitLab or Product profile selection")
    if gitlab_mode != "on":
        return product_mode
    if product_mode == "off":
        raise ValueError("GitLab Product homes require Product profiles; --gitlab on conflicts with --product-profile off")
    if not update:
        return "on"
    if product_mode == "on":
        return "on"
    if read() is not True:
        raise ValueError("GitLab Product homes require enabled Product profiles. Use a full --update --product-profile on --gitlab on before GitLab-only setup")
    return ""


def read_product_enabled(region, environment):
    import product_profile_inputs
    name = f"/adp/{environment}/gateway/product-profile-enabled"
    return product_profile_inputs.live_setting(product_profile_inputs.read_live(region, environment), name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", default="", choices=("", "on", "off"))
    parser.add_argument("--env", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--update", action="store_true")
    parser.add_argument("--check-product", action="store_true")
    parser.add_argument("--product-mode", default="", choices=("", "on", "off"))
    args = parser.parse_args()
    try:
        if args.check_product:
            print(product_dependency(args.mode, args.product_mode, update=args.update,
                                     read=lambda: read_product_enabled(args.region, args.env)))
        else:
            print(choose(args.mode, update=args.update, read=lambda: read_installed(args.region, args.env)))
    except (ValueError, OSError, TypeError, AttributeError, subprocess.TimeoutExpired) as error:
        parser.exit(2, f"GitLab selection failed: {error}\n")


if __name__ == "__main__":
    main()
