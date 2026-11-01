"""Capture real provider and Profile reads, never a pilot criterion pass receipt."""

import argparse
import hashlib
import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, destination):
        raise ValueError("live source redirected")


def private_json(path):
    path = Path(path)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("source input must be an absolute private file")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
            details = os.fstat(source.fileno())
            if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid() or
                    stat.S_IMODE(details.st_mode) != 0o600 or details.st_size > 65536):
                raise ValueError("source input must be private and bounded")
            document = json.load(source)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("source input is unavailable or invalid") from error
    if not isinstance(document, dict):
        raise ValueError("source input must be an object")
    return document


def read_json(url, authorization, allowed_hosts):
    parsed = urlsplit(url) if isinstance(url, str) else None
    if (parsed is None or parsed.scheme != "https" or parsed.username or parsed.password or
            parsed.fragment or parsed.hostname not in allowed_hosts or parsed.port not in (None, 443) or
            not parsed.path):
        raise ValueError("source endpoint is not an approved HTTPS address")
    if not isinstance(authorization, str) or not authorization.startswith(("Bearer ", "Basic ")) or not authorization.split(" ", 1)[1]:
        raise ValueError("source access is missing")
    try:
        with build_opener(NoRedirect()).open(
                Request(url, headers={"Authorization": authorization, "Accept": "application/json"}),
                timeout=30) as response:
            if response.status != 200:
                raise ValueError("live source returned a non-success response")
            raw = response.read(1024 * 1024 + 1)
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise ValueError("live source is unavailable") from error
    if len(raw) > 1024 * 1024:
        raise ValueError("live source response is too large")
    try:
        document = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("live source response is invalid") from error
    if not isinstance(document, dict):
        raise ValueError("live source response must be an object")
    return document, hashlib.sha256(raw).hexdigest()


def collect(config, revision, read=None):
    read = read or read_json
    if config.get("source_revision") != revision or not revision:
        raise ValueError("source revision does not match selected release")
    hosts, providers, gateway = (config.get(field) for field in ("allowed_hosts", "providers", "gateway"))
    if (not isinstance(hosts, list) or not hosts or
            any(not isinstance(host, str) or not host for host in hosts) or
            not isinstance(providers, dict) or set(providers) != {"github", "jira"} or
            not isinstance(gateway, dict)):
        raise ValueError("two approved provider sources and a Profile API are required")
    observations = {}
    for provider in ("github", "jira"):
        source = providers[provider]
        if not isinstance(source, dict) or not str(source.get("native_id") or ""):
            raise ValueError("provider source identity is missing")
        upstream, digest = read(source.get("url"), source.get("authorization"), hosts)
        native_id = str(upstream.get("id") or "")
        if native_id != str(source["native_id"]) or not upstream.get("name"):
            raise ValueError("provider source identity differs from approved selection")
        observations[provider] = {"response_sha256": digest,
                                  "native_id_sha256": hashlib.sha256(native_id.encode()).hexdigest()}
    if any(not gateway.get(field) for field in ("profile_url", "bindings_url", "authorization", "product_id", "project_id")):
        raise ValueError("Profile API access or project scope is missing")
    profile, profile_digest = read(gateway["profile_url"], gateway["authorization"], hosts)
    listing, bindings_digest = read(gateway["bindings_url"], gateway["authorization"], hosts)
    basic = profile.get("configuration", {}).get("basic") if isinstance(profile.get("configuration"), dict) else None
    if (profile.get("product_id") != gateway["product_id"] or
            profile.get("project_id") != gateway["project_id"] or
            type(profile.get("revision")) is not int or profile["revision"] < 1 or
            not isinstance(listing.get("items"), list) or listing.get("next_cursor") or
            not isinstance(basic, dict) or not isinstance(profile.get("provenance"), list)):
        raise ValueError("Profile API scope or bounded binding readback is incomplete")
    for provider, field, kind in (("github", "repositories", "repository"), ("jira", "trackers", "tracker")):
        native_id = str(providers[provider]["native_id"])
        matched = [item for item in listing["items"] if isinstance(item, dict) and
                   item.get("status") == "healthy" and
                   isinstance(item.get("selection"), dict) and
                   item["selection"].get("provider") == provider and
                   item["selection"].get("kind") == kind and
                   str(item["selection"].get("native_id")) == native_id]
        refs = basic.get(field)
        if not isinstance(refs, list):
            raise ValueError("Profile API source reference is missing")
        linked = [ref for ref in refs if isinstance(ref, dict) and ref.get("record_type") == kind and
                  str(ref.get("record_id")) == native_id and ref.get("project_id") == gateway["project_id"]]
        proofs = [proof for proof in profile["provenance"] if isinstance(proof, dict) and
                  proof.get("state") == "accepted" and proof.get("method") == "connector" and
                  proof.get("coverage") == "complete" and proof.get("paths") ==
                  ["/configuration/basic/" + field] and proof.get("source_refs") == linked and
                  matched and proof.get("binding_id") == matched[0].get("id")]
        if len(matched) != 1 or len(linked) != 1 or len(proofs) != 1:
            raise ValueError("independent provider, binding and Profile API readbacks differ")
    observations["profile"] = {"response_sha256": profile_digest,
                               "bindings_sha256": bindings_digest, "revision": profile["revision"]}
    return {"scope": "live-source-measurement", "source_revision": revision,
            "observed_at": datetime.now(timezone.utc).isoformat(), "observations": observations}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read independent provider and Profile API sources")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        manifest = private_json(args.manifest)
        if manifest.get("source_revision") != args.revision:
            raise ValueError("campaign manifest differs from source revision")
        result = collect(private_json(args.config), args.revision)
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(result, output, sort_keys=True)
    except (ValueError, OSError) as error:
        print(f"FAIL provider/Profile source: {error if isinstance(error, ValueError) else 'output unavailable'}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
