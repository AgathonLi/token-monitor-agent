#!/usr/bin/env python3
"""Check GHCR tags consistency and decide build/push requirements."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
from typing import Sequence


MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_CONFIG_BYTES = 32 * 1024 * 1024


class LocalConfigError(RuntimeError):
    """Raised when a docker-save archive cannot yield one unambiguous config blob."""


def inspect_manifest(image_ref: str, timeout: int = 30) -> dict:
    """Run docker manifest inspect on image_ref and return parsed JSON."""
    result = subprocess.run(
        ["docker", "manifest", "inspect", image_ref],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"docker manifest inspect failed for {image_ref} (code {result.returncode}): {result.stderr.strip()}"
        )
    return json.loads(result.stdout)


def extract_digest(manifest_data: dict) -> str:
    # Single-platform config digest binds runtime settings and rootfs diff_ids.
    if not isinstance(manifest_data, dict) or manifest_data.get("schemaVersion") != 2:
        raise ValueError("Expected a schemaVersion 2 single-platform manifest")
    config = manifest_data.get("config")
    digest = config.get("digest") if isinstance(config, dict) else None
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("Missing or invalid config digest")
    return digest


def get_tag_digests(repo: str, tags: Sequence[str]) -> dict[str, str]:
    digests: dict[str, str] = {}
    for tag in tags:
        ref = f"{repo}:{tag}"
        manifest = inspect_manifest(ref)
        digest = extract_digest(manifest)
        digests[tag] = digest
    return digests


def check_tags_match(repo: str, tags: Sequence[str]) -> tuple[bool, str]:
    if not tags:
        return False, "no tags specified"
    try:
        digests = get_tag_digests(repo, tags)
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        return False, f"inspection failed: {exc}"

    first_tag = tags[0]
    expected_digest = digests[first_tag]
    mismatches = [f"{t} ({digests[t]})" for t in tags[1:] if digests[t] != expected_digest]
    if mismatches:
        return False, f"digest mismatch: {first_tag} is {expected_digest}, but {', '.join(mismatches)}"
    return True, expected_digest


def should_build(
    event_name: str,
    sync_changed: bool,
    repo: str,
    tags: Sequence[str],
) -> tuple[bool, str]:
    if event_name in ("push", "workflow_dispatch"):
        return True, f"forced by event '{event_name}'"
    if sync_changed:
        return True, "upstream lock was updated"
    matched, detail = check_tags_match(repo, tags)
    if matched:
        return False, f"all tags exist and match digest ({detail})"
    return True, f"rebuild needed: {detail}"



def verify_published_tags(repo: str, tags: Sequence[str], expected_digest: str) -> None:
    """Verify all published tags exist and match. Raises on mismatch/failure."""
    matched, detail = check_tags_match(repo, tags)
    if not matched:
        raise RuntimeError(f"Post-publish verification failed: {detail}")
    if detail != expected_digest:
        raise RuntimeError(f"Published tags do not match the tested image: {detail} != {expected_digest}")
    print(f"Verified {len(tags)} tags in {repo} match digest: {detail}")


def _archive_member_path(name: str) -> str:
    """Return a safe relative POSIX path for a tar member, rejecting traversal."""
    if not isinstance(name, str) or not name or "\x00" in name:
        raise LocalConfigError("archive member has an empty or invalid name")
    if name.startswith("/") or re.match(r"[A-Za-z]:", name):
        raise LocalConfigError(f"archive member uses an absolute path: {name!r}")
    if "\\" in name:
        raise LocalConfigError(f"archive member uses a non-POSIX path: {name!r}")
    parts = name.split("/")
    if ".." in parts:
        raise LocalConfigError(f"archive member escapes the archive root: {name!r}")
    normalized = "/".join(part for part in parts if part not in ("", "."))
    if not normalized:
        raise LocalConfigError(f"archive member has an empty path: {name!r}")
    return normalized


def _read_archive_member(
    archive: tarfile.TarFile,
    member: tarfile.TarInfo,
    limit: int,
    label: str,
) -> bytes:
    """Read one regular member without extracting it to disk."""
    if not member.isfile():
        raise LocalConfigError(f"{label} is not a regular file")
    if member.size > limit:
        raise LocalConfigError(f"{label} exceeds {limit} bytes")
    handle = archive.extractfile(member)
    if handle is None:
        raise LocalConfigError(f"{label} cannot be read from the archive")
    with handle:
        data = handle.read(limit + 1)
    if len(data) != member.size:
        raise LocalConfigError(f"{label} is truncated")
    return data


def local_config_digest(archive_path: str) -> str:
    """Return 'sha256:<hex>' of the config blob referenced by a docker-save archive.

    Only manifest.json and the single regular member it names are read; nothing
    is extracted, and the digest always comes from the config bytes themselves
    (never from a layer path, tag, or an ``.Id`` value).
    """
    path = os.fspath(archive_path)
    try:
        with tarfile.open(path, mode="r:*") as archive:
            members: dict[str, list[tarfile.TarInfo]] = {}
            for member in archive.getmembers():
                members.setdefault(_archive_member_path(member.name), []).append(member)

            manifest_members = members.get("manifest.json", [])
            if not manifest_members:
                raise LocalConfigError("manifest.json is missing from the archive")
            if len(manifest_members) > 1:
                raise LocalConfigError("archive contains multiple manifest.json members")
            manifest_bytes = _read_archive_member(
                archive, manifest_members[0], MAX_MANIFEST_BYTES, "manifest.json"
            )
            try:
                manifest_rows = json.loads(manifest_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise LocalConfigError(f"manifest.json is not valid JSON: {exc}") from exc
            if not isinstance(manifest_rows, list) or len(manifest_rows) != 1:
                raise LocalConfigError("manifest.json must list exactly one image")

            row = manifest_rows[0]
            config_ref = row.get("Config") if isinstance(row, dict) else None
            if not isinstance(config_ref, str) or not config_ref:
                raise LocalConfigError("manifest.json image has no Config reference")

            config_name = _archive_member_path(config_ref)
            config_members = members.get(config_name, [])
            if not config_members:
                raise LocalConfigError(f"config blob {config_name!r} is missing from the archive")
            if len(config_members) > 1:
                raise LocalConfigError(f"config blob {config_name!r} appears more than once")
            config_bytes = _read_archive_member(
                archive, config_members[0], MAX_CONFIG_BYTES, f"config blob {config_name!r}"
            )
    except tarfile.TarError as exc:
        raise LocalConfigError(f"cannot read tar archive {path}: {exc}") from exc

    if not config_bytes:
        raise LocalConfigError("config blob is empty")
    try:
        config_doc = json.loads(config_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LocalConfigError(f"config blob is not valid JSON: {exc}") from exc
    if not isinstance(config_doc, dict):
        raise LocalConfigError("config blob must be a JSON object")
    return "sha256:" + hashlib.sha256(config_bytes).hexdigest()


def write_output(**kwargs: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if not out:
        for key, value in kwargs.items():
            print(f"{key}={value}")
        return
    with open(out, "a", encoding="utf-8") as handle:
        for key, value in kwargs.items():
            handle.write(f"{key}={value}\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GHCR tag consistency and build checker")
    subparsers = parser.add_subparsers(dest="command", required=True)

    decide_parser = subparsers.add_parser("decide", help="Decide if image build & push should run")
    decide_parser.add_argument("--repo", required=True, help="Image repository")
    decide_parser.add_argument("--tags", nargs="+", required=True, help="Required tags to check")
    decide_parser.add_argument("--event", choices=["schedule", "push", "workflow_dispatch"], required=True)
    decide_parser.add_argument("--changed", default="false", help="Sync changed output")

    verify_parser = subparsers.add_parser("verify", help="Verify all tags exist and match")
    verify_parser.add_argument("--repo", required=True, help="Image repository")
    verify_parser.add_argument("--tags", nargs="+", required=True, help="Tags to verify")
    verify_parser.add_argument("--expected-digest", required=True, help="Config digest of the tested local image")

    digest_parser = subparsers.add_parser(
        "local-config-digest",
        help="Print the config digest of the image saved in a docker-save archive",
    )
    digest_parser.add_argument("--archive", required=True, help="Path to a docker image save archive")

    args = parser.parse_args(argv)

    if args.command == "decide":
        sync_changed = (args.changed.strip().lower() == "true")
        build, reason = should_build(args.event, sync_changed, args.repo, args.tags)
        print(f"Decide: build={build} ({reason})")
        write_output(build="true" if build else "false")
        return 0

    if args.command == "verify":
        try:
            verify_published_tags(args.repo, args.tags, args.expected_digest)
            return 0
        except Exception as exc:
            print(f"Verification error: {exc}", file=sys.stderr)
            return 1

    if args.command == "local-config-digest":
        try:
            digest = local_config_digest(args.archive)
        except (LocalConfigError, OSError, tarfile.TarError, ValueError) as exc:
            print(f"local-config-digest error: {exc}", file=sys.stderr)
            return 1
        print(digest)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
