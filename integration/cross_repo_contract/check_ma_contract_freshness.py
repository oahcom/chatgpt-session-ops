#!/usr/bin/env python3
"""Fail-closed check of MA contract content and reviewed-history ancestry."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[2]
PIN_PATH = ROOT / "integration/cross_repo_contract/ma_contract_pin.json"
HEADER_PREFIX = b"<!-- SO-MA-VENDOR-PROVENANCE\n"
HEADER_END = b"-->\n"
API_VERSION = "2022-11-28"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")


class GateError(Exception):
    """A fail-closed gate error with an actionable message."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise GateError(message)


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise GateError(f"required pin record is missing: {path}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GateError(f"cannot read valid JSON pin record {path}: {exc}") from exc

    require(isinstance(value, dict), "pin record must be a JSON object")
    return value


def api_get_json(url: str, token: str) -> dict:
    request = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "chatgpt-session-ops-ma-contract-freshness",
        },
        method="GET",
    )

    try:
        with urlopen(request, timeout=30) as response:
            status = response.status
            raw = response.read()
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise GateError(
            f"GitHub API returned HTTP {exc.code} for {url}: {detail}"
        ) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise GateError(f"GitHub API request failed for {url}: {exc}") from exc

    require(
        status == 200,
        f"GitHub API returned unexpected HTTP status {status} for {url}",
    )

    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise GateError(f"GitHub API returned invalid JSON for {url}: {exc}") from exc

    require(isinstance(value, dict), f"GitHub API response is not an object: {url}")
    return value


def parse_vendor_header(path: Path) -> tuple[dict[str, str], bytes]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise GateError(f"cannot read vendored contract {path}: {exc}") from exc

    require(
        raw.startswith(HEADER_PREFIX),
        "vendored contract provenance header is missing or is not at byte zero",
    )

    end = raw.find(HEADER_END, len(HEADER_PREFIX))
    require(end >= 0, "vendored contract provenance header has no closing marker")

    try:
        header_text = raw[:end].decode("ascii")
    except UnicodeDecodeError as exc:
        raise GateError("vendored contract provenance header must be ASCII") from exc

    lines = header_text.splitlines()
    require(
        lines and lines[0] == "<!-- SO-MA-VENDOR-PROVENANCE",
        "vendored contract provenance header has an invalid opening marker",
    )

    fields: dict[str, str] = {}
    for line in lines[1:]:
        require(": " in line, f"invalid provenance header field: {line!r}")
        key, value = line.split(": ", 1)
        require(key not in fields, f"duplicate provenance header field: {key}")
        fields[key] = value

    body = raw[end + len(HEADER_END):]
    return fields, body


def check_vendor_copy(pin: dict, ma: dict, vendor: dict) -> None:
    vendor_path_value = vendor.get("path")
    require(
        isinstance(vendor_path_value, str) and vendor_path_value,
        "vendored_copy.path must be a non-empty string",
    )
    vendor_path = ROOT / vendor_path_value
    fields, body = parse_vendor_header(vendor_path)

    expected_header = {
        "status": vendor["status"],
        "upstream_repository": ma["repository"],
        "upstream_branch": ma["branch"],
        "upstream_reviewed_head_sha": ma["reviewed_head_sha"],
        "upstream_contract_path": ma["contract_path"],
        "upstream_contract_blob_sha": ma["expected_contract_blob_sha"],
        "upstream_contract_bytes": str(ma["expected_contract_bytes"]),
        "vendored_body_sha256": vendor["body_sha256"],
        "vendored_body_bytes": str(vendor["body_bytes"]),
        "vendored_body_lines": str(vendor["body_lines"]),
        "source_revision": vendor["source_revision"],
        "divergence": vendor["divergence"],
    }

    require(
        fields == expected_header,
        "vendored contract provenance header does not match "
        "integration/cross_repo_contract/ma_contract_pin.json",
    )

    expected_body_hash = vendor["body_sha256"]
    expected_body_bytes = vendor["body_bytes"]
    expected_body_lines = vendor["body_lines"]

    require(
        isinstance(expected_body_hash, str)
        and SHA256.fullmatch(expected_body_hash) is not None,
        "vendored body_sha256 must be a canonical lowercase SHA-256",
    )
    require(
        isinstance(expected_body_bytes, int) and expected_body_bytes > 0,
        "vendored body_bytes must be a positive integer",
    )
    require(
        isinstance(expected_body_lines, int) and expected_body_lines > 0,
        "vendored body_lines must be a positive integer",
    )

    actual_hash = hashlib.sha256(body).hexdigest()
    actual_bytes = len(body)
    actual_lines = len(body.splitlines())

    require(
        actual_hash == expected_body_hash,
        "vendored contract body SHA-256 mismatch: "
        f"expected {expected_body_hash}, got {actual_hash}",
    )
    require(
        actual_bytes == expected_body_bytes,
        "vendored contract body byte-count mismatch: "
        f"expected {expected_body_bytes}, got {actual_bytes}",
    )
    require(
        actual_lines == expected_body_lines,
        "vendored contract body line-count mismatch: "
        f"expected {expected_body_lines}, got {actual_lines}",
    )


def validate_pin(pin: dict) -> tuple[dict, dict]:
    require(pin.get("schema_version") == 1, "unsupported pin record schema_version")

    ma = pin.get("ma")
    vendor = pin.get("vendored_copy")
    require(isinstance(ma, dict), "pin record ma section must be an object")
    require(isinstance(vendor, dict), "pin record vendored_copy section must be an object")

    require(
        ma.get("repository") == "oahcom/ai-memory-adapter",
        "unexpected MA repository in pin record",
    )
    require(ma.get("branch") == "main", "MA freshness gate must track the main branch")

    reviewed_head = ma.get("reviewed_head_sha")
    require(
        isinstance(reviewed_head, str) and SHA40.fullmatch(reviewed_head) is not None,
        "reviewed_head_sha must be a lowercase 40-character commit SHA",
    )

    contract_path = ma.get("contract_path")
    require(
        isinstance(contract_path, str)
        and contract_path
        and not contract_path.startswith("/")
        and ".." not in Path(contract_path).parts,
        "contract_path must be a safe repository-relative path",
    )

    expected_blob = ma.get("expected_contract_blob_sha")
    require(
        isinstance(expected_blob, str) and SHA40.fullmatch(expected_blob) is not None,
        "expected_contract_blob_sha must be a lowercase 40-character Git blob SHA",
    )

    expected_bytes = ma.get("expected_contract_bytes")
    require(
        isinstance(expected_bytes, int) and expected_bytes > 0,
        "expected_contract_bytes must be a positive integer",
    )

    for key in ("status", "source_revision", "divergence"):
        require(
            isinstance(vendor.get(key), str) and vendor[key],
            f"vendored_copy.{key} must be a non-empty string",
        )

    return ma, vendor


def main() -> int:
    token = os.environ.get("MA_TOKEN", "")
    require(
        bool(token),
        "MA_CHECKOUT_TOKEN is missing; the MA contract freshness gate cannot authenticate",
    )

    pin = read_json(PIN_PATH)
    ma, vendor = validate_pin(pin)

    repository = ma["repository"]
    branch = ma["branch"]
    reviewed_head = ma["reviewed_head_sha"]
    contract_path = ma["contract_path"]
    expected_blob = ma["expected_contract_blob_sha"]
    expected_bytes = ma["expected_contract_bytes"]

    api_root = "https://api.github.com/repos/" + repository
    branch_url = api_root + "/commits/" + quote(branch, safe="")

    first_head_response = api_get_json(branch_url, token)
    live_head = first_head_response.get("sha")
    require(
        isinstance(live_head, str) and SHA40.fullmatch(live_head) is not None,
        "GitHub API did not return a valid MA main commit SHA",
    )

    # Allow MA code-only commits, but only along the reviewed commit's
    # first-parent-independent ancestry path: reviewed_head must be the
    # merge base, and the comparison must report the live head as ahead.
    compare_url = (
        api_root
        + "/compare/"
        + quote(reviewed_head, safe="")
        + "..."
        + quote(live_head, safe="")
    )
    compare_response = api_get_json(compare_url, token)

    compare_status = compare_response.get("status")
    ahead_by = compare_response.get("ahead_by")
    base_commit = compare_response.get("base_commit")
    merge_base_commit = compare_response.get("merge_base_commit")

    require(
        compare_status in ("identical", "ahead"),
        "live MA main is not the reviewed commit or its descendant: "
        f"GitHub compare status is {compare_status!r}",
    )
    require(
        isinstance(ahead_by, int) and ahead_by >= 0,
        "GitHub compare response has an invalid ahead_by value",
    )
    require(
        isinstance(base_commit, dict)
        and base_commit.get("sha") == reviewed_head,
        "GitHub compare response does not identify the reviewed commit as its base",
    )
    require(
        isinstance(merge_base_commit, dict)
        and merge_base_commit.get("sha") == reviewed_head,
        "reviewed MA commit is not the merge base of live MA main; refusing "
        "a behind or diverged history",
    )
    require(
        (compare_status == "identical" and ahead_by == 0)
        or (compare_status == "ahead" and ahead_by > 0),
        "GitHub compare status and ahead_by are inconsistent",
    )

    encoded_path = quote(contract_path, safe="/")
    contents_url = (
        api_root
        + "/contents/"
        + encoded_path
        + "?ref="
        + quote(live_head, safe="")
    )
    contract_response = api_get_json(contents_url, token)

    live_blob = contract_response.get("sha")
    live_bytes = contract_response.get("size")
    live_type = contract_response.get("type")

    require(live_type == "file", "MA contract path did not resolve to a file")
    require(
        isinstance(live_blob, str) and SHA40.fullmatch(live_blob) is not None,
        "GitHub API did not return a valid MA contract blob SHA",
    )
    require(
        isinstance(live_bytes, int) and live_bytes > 0,
        "GitHub API did not return a valid MA contract byte count",
    )

    second_head_response = api_get_json(branch_url, token)
    second_head = second_head_response.get("sha")
    require(
        second_head == live_head,
        "MA main moved while the freshness probe was running; rerun after "
        "reviewing the new MA main revision",
    )

    errors = []
    if live_blob != expected_blob:
        errors.append(
            "MA v0.2 contract blob drift: "
            f"recorded {expected_blob}, live {live_blob}"
        )
    if live_bytes != expected_bytes:
        errors.append(
            "MA v0.2 contract byte-count drift: "
            f"recorded {expected_bytes}, live {live_bytes}"
        )

    try:
        check_vendor_copy(pin, ma, vendor)
    except (KeyError, TypeError, OSError, GateError) as exc:
        errors.append(f"SO vendored contract provenance check failed: {exc}")

    if errors:
        print("FAIL: cross-repository MA contract freshness gate", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        print(
            "Action: review the MA main commit and contract diff. In an SO PR, "
            "refresh the reviewed_head_sha and contract pin in "
            "integration/cross_repo_contract/ma_contract_pin.json, and update "
            "the vendored provenance header together. If the SO copy is "
            "synchronized, replace its body with the reviewed MA contract "
            "blob and update its recorded body digest, byte count, and line "
            "count. Do not bypass or silently skip this gate.",
            file=sys.stderr,
        )
        return 1

    if live_head != reviewed_head:
        print(
            "WARNING: MA main advanced along the reviewed history "
            f"({reviewed_head} -> {live_head}; {ahead_by} commit(s)); "
            "the pinned v0.2 contract blob and byte count are unchanged."
        )

    print("PASS: MA main descends from the reviewed commit")
    print("PASS: MA v0.2 contract blob and byte count match the reviewed pin")
    print("PASS: SO vendored contract body matches its declared provenance digest")
    print(f"REVIEWED_MA_HEAD_SHA={reviewed_head}")
    print(f"LIVE_MA_HEAD_SHA={live_head}")
    print(f"MA_CONTRACT_BLOB_SHA={live_blob}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except GateError as exc:
        print(
            f"FAIL: cross-repository MA contract freshness gate: {exc}",
            file=sys.stderr,
        )
        print(
            "Action: check MA_CHECKOUT_TOKEN and GitHub API availability; "
            "then review MA main and refresh the committed SO pin/provenance "
            "in a pull request. This gate does not skip on errors.",
            file=sys.stderr,
        )
        raise SystemExit(1)
