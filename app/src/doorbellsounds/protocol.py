"""Baichuan frames and XML bodies for the D340W button-sound commands.

Recovered from the original DoorbellSounds 1.1.0 bytecode; byte layouts are unchanged.

Commands
  261  IMPORT   start an upload (<audioFileInfo>) and then carry 4 KiB binaryData chunks
  262  SAVE     commit the uploaded file into the custom slot
  410  EXPORT   stream the slot back (verified firmware adds a <verifiedAudioCapabilities> marker)
  789  GET_CFG  read <DoorbellAudioCfg>
  790  SET_CFG  write <DoorbellAudioCfg> (custom / default selection)
"""

from __future__ import annotations

import hashlib
import struct
import xml.etree.ElementTree as ET
from typing import Callable

from .adpcm import BYTES_PER_SECOND, MAX_BYTES

IMPORT, SAVE, EXPORT, GET_CFG, SET_CFG = 261, 262, 410, 789, 790
CHUNK_SIZE = 4096
MAGIC = 0x0ABCDEF0
MESSAGE_CLASS = 0x6414
HEADER = "<IIIIHHI"  # magic, cmd, body length, message id, status/encrypt, class, payload offset
HEADER_SIZE = 24
EXPORT_CHUNK_LIMIT = 38_000
CONTROL_EXTENSION = (
    b'<?xml version="1.0" encoding="UTF-8"?><Extension version="1.1"><channelId>0</channelId></Extension>'
)
BUILTIN_FILE_NAME = "default audio"


class ProtocolError(RuntimeError):
    """The doorbell replied in a way the verified flow does not accept. Nothing further is attempted."""


# ---------------------------------------------------------------- XML bodies

def xml(tag: str, **values) -> str:
    body = ET.Element("body")
    node = ET.SubElement(body, tag, version="1.1")
    for key, value in values.items():
        ET.SubElement(node, key).text = str(value)
    return ET.tostring(body, encoding="unicode", xml_declaration=True)


def import_xml(info: dict) -> str:
    return xml("audioFileInfo", channelId=0, fileSize=info["bytes"], audioLen=int(info["seconds"] + 0.999),
               fileName=info["name"], fileFormat="adpcm", type="doorbell")


def save_xml(info: dict) -> str:
    return xml("audioFileInfo", channelId=0, fileName=info["name"], fileFormat="adpcm", type="doorbell", extId="")


def select_xml(info: dict | None = None) -> str:
    """Select the uploaded custom sound (info given) or the firmware's built-in chime (None)."""
    if info:
        return xml("DoorbellAudioCfg", fileName=info["name"], id=-2, type="custom", extId="")
    return xml("DoorbellAudioCfg", fileName=BUILTIN_FILE_NAME, id=0, type="default", extId="")


def export_xml() -> str:
    return xml("audioFileInfo", channelId=0, type="doorbell", fileFormat="adpcm")


def cfg_node(cfg: str) -> ET.Element:
    root = ET.fromstring(cfg)
    node = root.find(".//DoorbellAudioCfg")
    if node is None or node.findtext("type") not in ("default", "custom"):
        raise ProtocolError("Invalid button configuration")
    return node


def cfg_summary(cfg: str) -> dict:
    node = cfg_node(cfg)
    return {k: node.findtext(k, "") for k in ("type", "fileName", "id", "extId")}


def restore_xml(cfg: str) -> str:
    """Rebuild a SET_CFG body that reproduces a previously read configuration."""
    original = cfg_node(cfg)
    body = ET.Element("body")
    node = ET.SubElement(body, "DoorbellAudioCfg", version="1.1")
    for key in ("fileName", "id", "type", "extId"):
        ET.SubElement(node, key).text = original.findtext(key, "")
    return ET.tostring(body, encoding="unicode", xml_declaration=True)


def same_selection(expected: str, actual: str) -> bool:
    a, b = cfg_node(expected), cfg_node(actual)
    return all(a.findtext(f, "") == b.findtext(f, "") for f in ("id", "type", "fileName", "extId"))


def sound_info(name: str, raw: bytes) -> dict:
    return {"name": name, "format": "adpcm", "bytes": len(raw), "seconds": len(raw) / BYTES_PER_SECOND,
            "sha256": hashlib.sha256(raw).hexdigest()}


# ---------------------------------------------------------------- frames

def full_message_id(mess_id: int) -> int:
    return (mess_id << 8) | 1


def control_frame(command: int, body: str, full_id: int, encrypt: Callable[[bytes], bytes]) -> bytes:
    data = body.encode()
    header = struct.pack(HEADER, MAGIC, command, len(CONTROL_EXTENSION) + len(data), full_id, 0, MESSAGE_CLASS,
                         len(CONTROL_EXTENSION))
    return header + encrypt(CONTROL_EXTENSION) + encrypt(data)


def payload_frame(raw: bytes, full_id: int, encrypt: Callable[[bytes], bytes]) -> bytes:
    """One upload chunk: encrypted binaryData extension followed by plain ADPCM bytes."""
    if not 1 <= len(raw) <= CHUNK_SIZE:
        raise ValueError("Invalid audio chunk length")
    ext = ET.Element("Extension", version="1.1")
    ET.SubElement(ext, "channelId").text = "0"
    ET.SubElement(ext, "binaryData").text = "1"
    ext_bytes = ET.tostring(ext, encoding="utf-8", xml_declaration=True)
    header = struct.pack(HEADER, MAGIC, IMPORT, len(ext_bytes) + len(raw), full_id, 0, MESSAGE_CLASS, len(ext_bytes))
    return header + encrypt(ext_bytes) + raw


def check_response(packet: bytes, header_size: int, payload: bytes) -> tuple[int, int, int, dict]:
    """Validate a modern 24-byte reply header; returns (cmd, message_id, status, audit_event)."""
    if header_size != HEADER_SIZE or len(packet) < HEADER_SIZE:
        raise ProtocolError("Expected a modern 24-byte response header")
    magic, cmd, size, message_id, status, cls, _offset = struct.unpack(HEADER, packet[:HEADER_SIZE])
    if magic != MAGIC or cls not in (0, MESSAGE_CLASS):
        raise ProtocolError("Unexpected response frame")
    if size != len(packet) - header_size + len(payload):
        raise ProtocolError("Response frame length mismatch")
    event = {"command": cmd, "message_id": message_id, "status": status, "body_bytes": size,
             "payload_bytes": len(payload), "header_hex": packet[:HEADER_SIZE].hex()}
    if status not in (200, 201):
        raise ProtocolError(f"Command {cmd} returned status {status}")
    return cmd, message_id, status, event


# ---------------------------------------------------------------- readback stream

class ExportCollector:
    """Parse a command-410 stream: metadata frame, binary data frames, then an empty 201 completion."""

    def __init__(self, message_id: int, decrypt: Callable[[bytes, int, int], str], audit: list | None = None):
        self.message_id = message_id
        self.decrypt = decrypt
        self.audit = audit if audit is not None else []
        self.metadata: dict | None = None
        self.parts: list[bytes] = []
        self.received = 0
        self.ended = False

    def feed(self, packet: bytes, header_size: int, payload: bytes):
        if self.ended:
            raise ProtocolError("Export data after completion")
        cmd, message_id, status, event = check_response(packet, header_size, payload)
        self.audit.append(event)
        if (cmd, message_id) != (EXPORT, self.message_id):
            raise ProtocolError("Export reply message ID mismatch")
        root = ET.fromstring(self.decrypt(packet, header_size, EXPORT))
        info = root.find(".//audioFileInfo")
        if info is not None:
            if self.metadata is not None or payload or status != 200 or len(root.findall(".//audioFileInfo")) != 1:
                raise ProtocolError("Invalid or repeated export metadata")
            size = int(info.findtext("fileSize", "0"))
            codec = info.findtext("fileFormat")
            if not 1 <= size <= MAX_BYTES or codec != "adpcm":
                raise ProtocolError("Readback must be bounded ADPCM audio")
            self.metadata = {"bytes": size, "format": codec}
            markers = info.findall("verifiedAudioCapabilities")
            all_markers = root.findall(".//verifiedAudioCapabilities")
            if markers or all_markers:
                m = markers[0] if markers else None
                if (len(markers) != 1 or len(all_markers) != 1 or len(m) or m.attrib
                        or len(m.text or "") > 4096):
                    self.metadata["capability_error"] = "invalid-xml-marker"
                else:
                    self.metadata["verifiedAudioCapabilities"] = m.text or ""
        else:
            if root.tag.lower() != "extension" or root.findtext("binaryData") != "1":
                raise ProtocolError("Unexpected export extension")
            if root.findtext("encryptLen") not in (None, "0"):
                raise ProtocolError("Encrypted export payload is not supported")
            if status == 201:
                if payload:
                    raise ProtocolError("Completion packet contained audio")
                self.ended = True
            else:
                if not payload:
                    raise ProtocolError("Empty export data packet without completion")
                if len(payload) > EXPORT_CHUNK_LIMIT:
                    raise ProtocolError("Export chunk exceeds native bound")
                self.received += len(payload)
                if self.received > MAX_BYTES:
                    raise ProtocolError("Export exceeds native size limit")
                self.parts.append(payload)
        if self.metadata is not None and self.received > self.metadata["bytes"]:
            raise ProtocolError("Export exceeds its declared byte count")
        if self.ended:
            if self.metadata is None or self.received != self.metadata["bytes"]:
                raise ProtocolError("Export ended with an incorrect byte count")
            raw = b"".join(self.parts)
            return self.metadata | {"sha256": hashlib.sha256(raw).hexdigest()}, raw
        return None
