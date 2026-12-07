"""Fail-closed check that the doorbell runs an approved verified-audio (V2) firmware build.

Same rules as the original app: the authenticated command-410 readback must carry exactly one
well-formed JSON marker for interface D340W-VERIFIED-AUDIO version 2, with the expected format,
and a build_id that is on the local allowlist. Anything else blocks uploads.
"""

from __future__ import annotations

import hashlib
import json
import re
from importlib import resources
from pathlib import Path

INTERFACE = "D340W-VERIFIED-AUDIO"
EXPECTED_FORMAT = {
    "codec": "ima-adpcm-raw", "sample_rate": 16000, "channels": 1, "nibble_order": "high-first",
    "initial_predictor": 0, "initial_index": 0, "max_bytes": 80000, "max_seconds": 10,
}
EXPECTED_KEYS = {"interface", "version", "build_id", "verified_audio_upload", "sha256_audio_readback",
                 "sha256_mode", "readback_resource", "format"}
READBACK_RESOURCES = {
    "fixed-custom-slot-with-default-fallback": "custom-slot",
    "selected-sound-plus-one-shot-new-upload": "selected",
}
BUILTIN_SOUNDS = {
    "c1b90ce5ac63e145839283eb83f677db44487cd53a643150c723ab365751bcdd": "Original Reolink chime",
    "47fc6551c5e64a123cc21d610e64156185fdf25ed4ab9d45e445e8afd496e0bb": "HalloweenTheme",
}
EXPLANATION = (
    "Verified audio interface support cannot be confirmed automatically. Version 1 and stock command 410 "
    "have no trusted V2 capability marker. Readback, its SHA-256, and the firmware version do not prove "
    "that the doorbell accepts checked uploads, so nothing will be uploaded."
)
_HEX64 = re.compile(r"[0-9a-f]{64}")


class CapabilityError(ValueError):
    pass


def _unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise CapabilityError("Duplicate capability JSON field")
        out[key] = value
    return out


def _read_manifest(text: str) -> frozenset[str]:
    data = json.loads(text, object_pairs_hook=_unique)
    if (type(data) is not dict or set(data) != {"interface", "version", "build_ids"}
            or data["interface"] != INTERFACE or data["version"] != 2):
        raise CapabilityError("Invalid approved-build manifest")
    ids = data["build_ids"]
    if type(ids) is not list or not ids or not all(type(i) is str and _HEX64.fullmatch(i) for i in ids):
        raise CapabilityError("Invalid approved-build IDs")
    return frozenset(ids)


def approved_build_ids(extra_manifest: Path | None = None) -> frozenset[str]:
    """Built-in allowlist (shipped with the original app) plus an optional local manifest."""
    try:
        ids = _read_manifest(resources.files(__package__).joinpath("data/approved_v2_builds.json").read_text())
        if extra_manifest:
            ids |= _read_manifest(Path(extra_manifest).read_text())
        return ids
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise CapabilityError(f"Approved V2 build manifest is missing or invalid: {exc}") from None


def parse_capability(text) -> dict:
    if type(text) is not str or not 1 <= len(text) <= 4096:
        raise CapabilityError("Missing or oversized V2 capability marker")
    try:
        value = json.loads(text, object_pairs_hook=_unique)
    except (ValueError, TypeError, RecursionError):
        raise CapabilityError("Malformed V2 capability JSON") from None
    if type(value) is not dict or set(value) != EXPECTED_KEYS:
        raise CapabilityError("Unexpected V2 capability fields")
    if value["interface"] != INTERFACE or type(value["version"]) is not int or value["version"] != 2:
        raise CapabilityError("Unsupported verified-audio interface/version")
    if type(value["build_id"]) is not str or not _HEX64.fullmatch(value["build_id"]):
        raise CapabilityError("Invalid V2 build ID")
    if value["verified_audio_upload"] is not True or value["sha256_audio_readback"] is not True:
        raise CapabilityError("V2 checked-upload/readback capability is not enabled")
    if value["sha256_mode"] != "client-computed-from-exact-readback":
        raise CapabilityError("Unsupported V2 SHA-256 verification mode")
    if value["readback_resource"] not in READBACK_RESOURCES:
        raise CapabilityError("Unsupported V2 readback resource semantics")
    fmt = value["format"]
    if type(fmt) is not dict or set(fmt) != set(EXPECTED_FORMAT):
        raise CapabilityError("Unexpected V2 format fields")
    for key, expected in EXPECTED_FORMAT.items():
        if type(fmt[key]) is not type(expected) or fmt[key] != expected:
            raise CapabilityError("Unsupported V2 audio format or limit")
    return value


def assess_readback(metadata: dict, raw: bytes, extra_manifest: Path | None = None) -> dict:
    result = {"status": "unconfirmed", "supported": None, "patch_identified": False, "readback": "available",
              "bytes": len(raw), "format": metadata.get("format"), "sha256": hashlib.sha256(raw).hexdigest(),
              "explanation": EXPLANATION}
    text = metadata.get("verifiedAudioCapabilities")
    if text is None and not metadata.get("capability_error"):
        return result
    try:
        if metadata.get("capability_error"):
            raise CapabilityError("Malformed or duplicate V2 XML marker")
        capability = parse_capability(text)
        if capability["build_id"] not in approved_build_ids(extra_manifest):
            raise CapabilityError("V2 build ID is not in the reviewed local allowlist")
        if metadata.get("format") != "adpcm" or not 1 <= len(raw) <= EXPECTED_FORMAT["max_bytes"]:
            raise CapabilityError("Readback does not satisfy the declared V2 format/size")
    except CapabilityError as exc:
        result.update(status="unsupported", supported=False, reason=str(exc),
                      explanation=f"Automatic upload blocked: {exc}. No audio was changed.")
        return result
    result.update(
        status="supported", supported=True, patch_identified=True, interface=INTERFACE, version=2,
        build_id=capability["build_id"], capabilities=capability,
        readback_semantics=READBACK_RESOURCES[capability["readback_resource"]],
        explanation=("Authenticated V2 marker matches the reviewed build allowlist; exact-byte SHA-256 readback "
                     "is available. The marker is a compatibility assertion from authenticated firmware, "
                     "not hardware attestation."),
    )
    return result
