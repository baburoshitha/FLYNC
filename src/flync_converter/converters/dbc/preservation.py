"""Self-contained DBC source archives and indexes of parsed source metadata."""

import base64
import hashlib
import json
import logging
from pathlib import Path
from typing import Dict

from ...base.converter_report import ConverterReport

ARCHIVE_KEY = "dbc.source_archive"
NODE_COMMENTS_KEY = "dbc.node_comments"

logger = logging.getLogger(__name__)


def _json_value(value):
    """Convert cantools metadata values recursively to JSON-compatible data."""
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return getattr(value, "name", str(value))


def _attributes(specifics) -> dict:
    """Extract applied attributes without interpreting OEM semantics."""
    return {name: _json_value(attribute.value) for name, attribute in specifics.attributes.items()} if specifics else {}


def _definitions(definitions) -> dict:
    """Index definitions and defaults as exposed by cantools."""
    return {
        name: {
            "kind": definition.kind,
            "type": definition.type_name,
            "default": definition.default_value,
            "choices": _json_value(definition.choices),
            "minimum": definition.minimum,
            "maximum": definition.maximum,
        }
        for name, definition in definitions.items()
    }


def _relation_values(value):
    """Convert cantools relation mappings to JSON-compatible attribute values."""
    if isinstance(value, dict):
        return {str(key): _relation_values(item) for key, item in value.items()}
    return getattr(value, "value", value)


def _source_index(db) -> dict:
    """Build a non-authoritative index; the byte archive remains the source of truth."""
    specifics = db.dbc
    relations = getattr(specifics, "relation_attributes", None)
    return {
        "attributes": _attributes(specifics),
        "definitions": _definitions(specifics.attribute_definitions) if specifics else {},
        "relation_definitions": _definitions(getattr(specifics, "relation_attribute_definitions", {})),
        "node_message_relations": _relation_values(getattr(relations, "node_message_relations", {})),
        "node_signal_relations": _relation_values(getattr(relations, "node_signal_relations", {})),
        "nodes": [{"name": node.name, "comment": node.comment, "attributes": _attributes(node.dbc)} for node in db.nodes],
        "messages": [
            {
                "name": message.name,
                "frame_id": message.frame_id,
                "extended": message.is_extended_frame,
                "senders": _json_value(message.senders),
                "attributes": _attributes(message.dbc),
                "signals": [
                    {"name": signal.name, "receivers": _json_value(signal.receivers), "attributes": _attributes(signal.dbc)}
                    for signal in message.signals
                ],
            }
            for message in db.messages
        ],
    }


def _report_unmapped(index: dict, filename: str, report: ConverterReport) -> None:
    """Flag source-only semantics, never derive safety behavior from OEM names."""
    names = set(index["definitions"]) | set(index["relation_definitions"])
    categories = {
        "oem_crc": ("crc", "checksum"),
        "oem_counters": ("counter", "alive"),
        "invalid_values": ("invalid", "errorvalue", "fehlerwert", "inactivevalue", "missingsourcevalue"),
        "receiver_timeouts": ("timeout", "tout"),
        "conditional_timing": ("fast", "ifactive", "delay", "repetition"),
    }
    for message in index["messages"]:
        names.update(signal["name"] for signal in message["signals"])
    for category, markers in categories.items():
        matched = sorted(name for name in names if any(marker in name.casefold() for marker in markers))
        if matched:
            reason = f"archival-only: {len(matched)} source names (examples: {matched[:20]}) have no native mapping; OEM behavior is not inferred"
            logger.warning("%s.%s: %s", filename, category, reason)
            report.unsupported(f"{filename}.{category}", reason=reason)
    unmapped = sorted(
        (set(index["definitions"]) - {"Baudrate", "BaudrateCANFD", "VFrameFormat", "GenMsgCycleTime", "GenMsgSendType"})
        | set(index["relation_definitions"])
    )
    if unmapped:
        report.unsupported(
            f"{filename}.source_attributes", reason=f"archival-only: unmapped attribute definitions/defaults/relationships {unmapped}"
        )


def archive_database(db, path: Path, report: ConverterReport) -> dict:
    """Archive original bytes or explicitly label a generated in-memory fallback."""
    encoding = getattr(db, "_flync_dbc_encoding", "cp1252")
    snapshot = getattr(db, "_flync_dbc_source", None)
    if snapshot is not None:
        source = snapshot
        fidelity = "original_bytes"
    else:
        try:
            source = path.read_bytes()
            fidelity = "original_bytes"
        except FileNotFoundError:
            encoding = "utf-8"
            source = db.as_dbc_string().encode(encoding)
            fidelity = "generated_database"
            report.unsupported(
                f"{path.name}.source_archive",
                reason="generated database archive fallback: in-memory source path is missing; not original-byte faithful",
            )
    index = _source_index(db)
    _report_unmapped(index, path.name, report)
    return {
        "filename": path.name,
        "encoding": encoding,
        "fidelity": fidelity,
        "sha256": hashlib.sha256(source).hexdigest(),
        "source_base64": base64.b64encode(source).decode("ascii"),
        "index": index,
    }


def archive_extensions(archives: list) -> Dict[str, str]:
    """Serialize the versioned archive into string-valued system extensions."""
    return {ARCHIVE_KEY: json.dumps({"version": 1, "sources": archives}, ensure_ascii=True)}


def node_comment_extensions(archives: list, name: str) -> Dict[str, str]:
    """Preserve per-source node comments even when node names span several buses."""
    comments = [
        {"filename": archive["filename"], "comment": node["comment"]}
        for archive in archives
        for node in archive["index"]["nodes"]
        if node["name"] == name and node["comment"] is not None
    ]
    return {NODE_COMMENTS_KEY: json.dumps({"version": 1, "comments": comments}, ensure_ascii=True)} if comments else {}
