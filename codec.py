"""
codec.py — RFC 7WD-1 Message Serialization, Deserialization, and Validation

"""

import json
import re
import struct
from typing import Any, Dict, Optional, Tuple

# ----------------------
# Protocol Constants
# ----------------------
PROTOCOL_VERSION = 1
HEADER_FORMAT = "!BBBB16sHHII"
HEADER_SIZE = 32
MAX_DATAGRAM_SIZE = 1200
SESSION_ID_LEN = 16
LOBBY_SENDER_SENTINEL = 0xFFFF

# Header Flags
FLAG_NONE = 0x00
FLAG_ACK = 0x01
FLAG_RETRANSMIT = 0x02

# Message Type Codes
MSG_LOBBY_PRESENCE = 0x01
MSG_LOBBY_LEAVE = 0x02
MSG_LOBBY_START_VOTE = 0x03
MSG_LOBBY_START_ACK = 0x04
MSG_HELLO = 0x05
MSG_HELLO_ACK = 0x06
MSG_SEED_COMMIT = 0x07
MSG_SEED_REVEAL = 0x08
MSG_RING_CONFIRM = 0x09
MSG_CARD_COMMIT = 0x0A
MSG_CARD_REVEAL = 0x0B
MSG_ACTION_ANNOUNCE = 0x0C
MSG_HAND_PASS = 0x0D
MSG_RESOURCE_QUERY = 0x0E
MSG_RESOURCE_OFFER = 0x0F
MSG_RESOURCE_BUY = 0x10
MSG_AGE_END = 0x11
MSG_SCORE_REPORT = 0x12
MSG_GAME_END = 0x13
MSG_ERROR = 0x14
MSG_PING = 0x15
MSG_PONG = 0x16
MSG_DISCONNECT = 0x17
MSG_DIRECT_MESSAGE = 0x18
MSG_GROUP_MESSAGE = 0x19

MESSAGE_NAMES: Dict[int, str] = {
    0x01: "LOBBY_PRESENCE",
    0x02: "LOBBY_LEAVE",
    0x03: "LOBBY_START_VOTE",
    0x04: "LOBBY_START_ACK",
    0x05: "HELLO",
    0x06: "HELLO_ACK",
    0x07: "SEED_COMMIT",
    0x08: "SEED_REVEAL",
    0x09: "RING_CONFIRM",
    0x0A: "CARD_COMMIT",
    0x0B: "CARD_REVEAL",
    0x0C: "ACTION_ANNOUNCE",
    0x0D: "HAND_PASS",
    0x0E: "RESOURCE_QUERY",
    0x0F: "RESOURCE_OFFER",
    0x10: "RESOURCE_BUY",
    0x11: "AGE_END",
    0x12: "SCORE_REPORT",
    0x13: "GAME_END",
    0x14: "ERROR",
    0x15: "PING",
    0x16: "PONG",
    0x17: "DISCONNECT",
    0x18: "DIRECT_MESSAGE",
    0x19: "GROUP_MESSAGE",
}

LOBBY_MESSAGE_TYPES = {
    MSG_LOBBY_PRESENCE,
    MSG_LOBBY_LEAVE,
    MSG_LOBBY_START_VOTE,
    MSG_LOBBY_START_ACK,
}

RELIABLE_MESSAGE_TYPES = {
    MSG_HELLO,
    MSG_HELLO_ACK,
    MSG_SEED_COMMIT,
    MSG_SEED_REVEAL,
    MSG_RING_CONFIRM,
    MSG_CARD_COMMIT,
    MSG_CARD_REVEAL,
    MSG_ACTION_ANNOUNCE,
    MSG_HAND_PASS,
    MSG_RESOURCE_QUERY,
    MSG_RESOURCE_OFFER,
    MSG_RESOURCE_BUY,
    MSG_AGE_END,
    MSG_SCORE_REPORT,
    MSG_GAME_END,
    MSG_ERROR,
    MSG_DIRECT_MESSAGE,
    MSG_GROUP_MESSAGE,
}

# Shared Enumerations
VALID_ACTIONS = {"BUILD", "WONDER_STAGE", "DISCARD"}
RAW_RESOURCES = {"WOOD", "ORE", "CLAY", "STONE"}
MANUFACTURED_RESOURCES = {"GLASS", "PAPYRUS", "TEXTILE"}
VALID_RESOURCES = RAW_RESOURCES | MANUFACTURED_RESOURCES

VALID_ERROR_CODES = {
    "COMMITMENT_MISMATCH",
    "RING_MISMATCH",
    "AGE_MISMATCH",
    "SCORE_MISMATCH",
    "MALFORMED_MESSAGE",
    "OUT_OF_PHASE",
    "TIMEOUT",
}

VALID_DISCONNECT_REASONS = {
    "USER_QUIT",
    "QUORUM_LOST",
    "PROTOCOL_VIOLATION",
    "TIMEOUT",
}

_HEX_16_RE = re.compile(r"^[0-9a-f]{16}$")
_HEX_32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX_64_RE = re.compile(r"^[0-9a-f]{64}$")


class PacketValidationError(ValueError):
    """Raised when a packet fails structural, framing, or payload schema validation."""

    def __init__(self, message: str, error_code: str = "MALFORMED_MESSAGE"):
        super().__init__(message)
        self.error_code = error_code


# ----------------------
# Validation Helpers
# ----------------------
def _is_uint(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _is_seat(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and 0 <= val <= 6


def _require_fields(payload: Dict[str, Any], required: Tuple[str, ...], msg_name: str) -> None:
    for field in required:
        if field not in payload:
            raise PacketValidationError(f"{msg_name}: missing required field '{field}'")


def validate_payload(msg_type: int, payload: Dict[str, Any], is_ack_only: bool = False) -> None:
    if msg_type not in MESSAGE_NAMES:
        raise PacketValidationError(f"Unknown message type: 0x{msg_type:02X}")

    if not isinstance(payload, dict):
        raise PacketValidationError("Payload must be a JSON object")

    # Bare ACK packets
    if is_ack_only and len(payload) == 0:
        return

    name = MESSAGE_NAMES[msg_type]

    if msg_type == MSG_LOBBY_PRESENCE:
        _require_fields(payload, ("lobby_peer_id", "display_name", "host", "port"), name)
        if not isinstance(payload["lobby_peer_id"], str) or not _HEX_32_RE.match(payload["lobby_peer_id"]):
            raise PacketValidationError(f"{name}: invalid lobby_peer_id")
        if not isinstance(payload["display_name"], str) or not payload["display_name"]:
            raise PacketValidationError(f"{name}: invalid display_name")
        if not isinstance(payload["host"], str) or not payload["host"]:
            raise PacketValidationError(f"{name}: invalid host")
        if not _is_uint(payload["port"]) or not (1 <= payload["port"] <= 65535):
            raise PacketValidationError(f"{name}: invalid port")

    elif msg_type == MSG_LOBBY_LEAVE:
        _require_fields(payload, ("lobby_peer_id",), name)
        if not isinstance(payload["lobby_peer_id"], str) or not _HEX_32_RE.match(payload["lobby_peer_id"]):
            raise PacketValidationError(f"{name}: invalid lobby_peer_id")

    elif msg_type == MSG_LOBBY_START_VOTE:
        _require_fields(payload, ("participants",), name)
        parts = payload["participants"]
        if not isinstance(parts, list) or not (3 <= len(parts) <= 7):
            raise PacketValidationError(f"{name}: participants must be list of 3..7 peer IDs")
        for pid in parts:
            if not isinstance(pid, str) or not _HEX_32_RE.match(pid):
                raise PacketValidationError(f"{name}: invalid lobby_peer_id in participants")

    elif msg_type == MSG_LOBBY_START_ACK:
        _require_fields(payload, ("participants_hash",), name)
        if not isinstance(payload["participants_hash"], str) or not _HEX_64_RE.match(payload["participants_hash"]):
            raise PacketValidationError(f"{name}: invalid participants_hash")

    elif msg_type in (MSG_HELLO, MSG_HELLO_ACK):
        # Empty JSON object {} expected (unknown fields ignored)
        pass

    elif msg_type == MSG_SEED_COMMIT:
        _require_fields(payload, ("commitment",), name)
        if not isinstance(payload["commitment"], str) or not _HEX_64_RE.match(payload["commitment"]):
            raise PacketValidationError(f"{name}: invalid commitment hex")

    elif msg_type == MSG_SEED_REVEAL:
        _require_fields(payload, ("nonce",), name)
        if not isinstance(payload["nonce"], str) or not _HEX_64_RE.match(payload["nonce"]):
            raise PacketValidationError(f"{name}: invalid nonce hex")

    elif msg_type == MSG_RING_CONFIRM:
        _require_fields(payload, ("seat", "wonder_board", "wonder_side"), name)
        if not _is_seat(payload["seat"]):
            raise PacketValidationError(f"{name}: invalid seat")
        if not isinstance(payload["wonder_board"], str) or not payload["wonder_board"]:
            raise PacketValidationError(f"{name}: invalid wonder_board")
        if payload["wonder_side"] not in ("A", "B"):
            raise PacketValidationError(f"{name}: wonder_side must be 'A' or 'B'")

    elif msg_type == MSG_CARD_COMMIT:
        _require_fields(payload, ("age", "turn", "commitment"), name)
        if payload["age"] not in (1, 2, 3) or isinstance(payload["age"], bool):
            raise PacketValidationError(f"{name}: invalid age")
        if not isinstance(payload["turn"], int) or isinstance(payload["turn"], bool) or not (1 <= payload["turn"] <= 6):
            raise PacketValidationError(f"{name}: invalid turn")
        if not isinstance(payload["commitment"], str) or not _HEX_64_RE.match(payload["commitment"]):
            raise PacketValidationError(f"{name}: invalid commitment")

    elif msg_type == MSG_CARD_REVEAL:
        _require_fields(payload, ("age", "turn", "action", "nonce"), name)
        if payload["age"] not in (1, 2, 3) or isinstance(payload["age"], bool):
            raise PacketValidationError(f"{name}: invalid age")
        if not isinstance(payload["turn"], int) or isinstance(payload["turn"], bool) or not (1 <= payload["turn"] <= 6):
            raise PacketValidationError(f"{name}: invalid turn")
        if payload["action"] not in VALID_ACTIONS:
            raise PacketValidationError(f"{name}: invalid action")
        if not isinstance(payload["nonce"], str) or not _HEX_64_RE.match(payload["nonce"]):
            raise PacketValidationError(f"{name}: invalid nonce")
        if payload["action"] == "BUILD":
            if "card_id" not in payload or not isinstance(payload["card_id"], str) or not payload["card_id"]:
                raise PacketValidationError(f"{name}: card_id required when action == BUILD")
        else:
            if "card_id" in payload and payload["card_id"] is not None:
                raise PacketValidationError(f"{name}: card_id must be omitted when action != BUILD")

    elif msg_type == MSG_ACTION_ANNOUNCE:
        _require_fields(payload, ("action", "age", "turn"), name)
        if payload["age"] not in (1, 2, 3) or isinstance(payload["age"], bool):
            raise PacketValidationError(f"{name}: invalid age")
        if not isinstance(payload["turn"], int) or isinstance(payload["turn"], bool) or not (1 <= payload["turn"] <= 6):
            raise PacketValidationError(f"{name}: invalid turn")
        action = payload["action"]
        if action not in VALID_ACTIONS:
            raise PacketValidationError(f"{name}: invalid action")

        if action == "BUILD":
            _require_fields(payload, ("card_id", "cost_paid"), name)
            if not isinstance(payload["card_id"], str) or not payload["card_id"]:
                raise PacketValidationError(f"{name}: invalid card_id")
            cp = payload["cost_paid"]
            if not isinstance(cp, dict) or "coins" not in cp or "resources_bought" not in cp:
                raise PacketValidationError(f"{name}: invalid cost_paid structure")
            if not _is_uint(cp["coins"]) or not isinstance(cp["resources_bought"], list):
                raise PacketValidationError(f"{name}: invalid cost_paid values")
            for item in cp["resources_bought"]:
                if not isinstance(item, dict):
                    raise PacketValidationError(f"{name}: invalid resources_bought entry")
                _require_fields(item, ("from_seat", "resource", "qty"), name)
                if not _is_seat(item["from_seat"]):
                    raise PacketValidationError(f"{name}: invalid from_seat")
                if item["resource"] not in VALID_RESOURCES:
                    raise PacketValidationError(f"{name}: invalid resource in resources_bought")
                if not _is_uint(item["qty"]) or item["qty"] < 1:
                    raise PacketValidationError(f"{name}: invalid qty in resources_bought")

        elif action == "WONDER_STAGE":
            _require_fields(payload, ("stage_index",), name)
            if not _is_uint(payload["stage_index"]):
                raise PacketValidationError(f"{name}: invalid stage_index")
            if "card_id" in payload and payload["card_id"] is not None:
                raise PacketValidationError(f"{name}: card_id must not be present for WONDER_STAGE")

        elif action == "DISCARD":
            if "card_id" in payload and payload["card_id"] is not None:
                raise PacketValidationError(f"{name}: card_id must not be present for DISCARD")

    elif msg_type == MSG_HAND_PASS:
        _require_fields(payload, ("age", "turn", "cards"), name)
        if payload["age"] not in (1, 2, 3) or isinstance(payload["age"], bool):
            raise PacketValidationError(f"{name}: invalid age")
        if not isinstance(payload["turn"], int) or isinstance(payload["turn"], bool) or not (1 <= payload["turn"] <= 6):
            raise PacketValidationError(f"{name}: invalid turn")
        cards = payload["cards"]
        if not isinstance(cards, list) or not all(isinstance(c, str) and c for c in cards):
            raise PacketValidationError(f"{name}: cards must be a list of card_id strings")
        if payload["turn"] == 6 and len(cards) != 0:
            raise PacketValidationError(f"{name}: Turn 6 HAND_PASS must carry empty cards array")

    elif msg_type == MSG_RESOURCE_QUERY:
        _require_fields(payload, ("resource", "qty"), name)
        if payload["resource"] not in VALID_RESOURCES:
            raise PacketValidationError(f"{name}: invalid resource")
        if not _is_uint(payload["qty"]) or payload["qty"] < 1:
            raise PacketValidationError(f"{name}: qty must be >= 1")

    elif msg_type == MSG_RESOURCE_OFFER:
        _require_fields(payload, ("resource", "qty_available", "price_per_unit"), name)
        if payload["resource"] not in VALID_RESOURCES:
            raise PacketValidationError(f"{name}: invalid resource")
        if not _is_uint(payload["qty_available"]):
            raise PacketValidationError(f"{name}: invalid qty_available")
        if payload["price_per_unit"] not in (1, 2) or isinstance(payload["price_per_unit"], bool):
            raise PacketValidationError(f"{name}: price_per_unit must be 1 or 2")

    elif msg_type == MSG_RESOURCE_BUY:
        _require_fields(payload, ("resource", "qty", "coins"), name)
        if payload["resource"] not in VALID_RESOURCES:
            raise PacketValidationError(f"{name}: invalid resource")
        if not _is_uint(payload["qty"]) or payload["qty"] < 1:
            raise PacketValidationError(f"{name}: qty must be >= 1")
        if not _is_uint(payload["coins"]) or payload["coins"] < 1:
            raise PacketValidationError(f"{name}: coins must be >= 1")

    elif msg_type == MSG_AGE_END:
        _require_fields(payload, ("age", "shields"), name)
        if payload["age"] not in (1, 2, 3) or isinstance(payload["age"], bool):
            raise PacketValidationError(f"{name}: invalid age")
        if not _is_uint(payload["shields"]):
            raise PacketValidationError(f"{name}: invalid shields")

    elif msg_type == MSG_SCORE_REPORT:
        cats = ("military", "treasury", "wonder", "civilian", "scientific", "commercial", "guilds")
        _require_fields(payload, cats + ("total",), name)
        for k in cats:
            if not isinstance(payload[k], int) or isinstance(payload[k], bool):
                raise PacketValidationError(f"{name}: category '{k}' must be int")
        if not isinstance(payload["total"], int) or isinstance(payload["total"], bool):
            raise PacketValidationError(f"{name}: total must be int")
        if payload["total"] != sum(payload[k] for k in cats):
            raise PacketValidationError(f"{name}: total does not match sum of categories", error_code="SCORE_MISMATCH")

    elif msg_type == MSG_GAME_END:
        _require_fields(payload, ("winner_seat", "final_scores"), name)
        if not _is_seat(payload["winner_seat"]):
            raise PacketValidationError(f"{name}: invalid winner_seat")
        fs = payload["final_scores"]
        if not isinstance(fs, list) or len(fs) == 0:
            raise PacketValidationError(f"{name}: final_scores must be non-empty list")
        for entry in fs:
            if not isinstance(entry, dict):
                raise PacketValidationError(f"{name}: invalid entry in final_scores")
            _require_fields(entry, ("seat", "total", "coins"), name)
            if not _is_seat(entry["seat"]):
                raise PacketValidationError(f"{name}: invalid seat in final_scores")
            if not isinstance(entry["total"], int) or isinstance(entry["total"], bool):
                raise PacketValidationError(f"{name}: invalid total in final_scores")
            if not _is_uint(entry["coins"]):
                raise PacketValidationError(f"{name}: invalid coins in final_scores")

    elif msg_type == MSG_ERROR:
        _require_fields(payload, ("code", "offending_peer", "detail"), name)
        if payload["code"] not in VALID_ERROR_CODES:
            raise PacketValidationError(f"{name}: invalid error_code '{payload['code']}'")
        if not _is_seat(payload["offending_peer"]):
            raise PacketValidationError(f"{name}: invalid offending_peer")
        if not isinstance(payload["detail"], str):
            raise PacketValidationError(f"{name}: detail must be string")
        if "incident_id" in payload and payload["incident_id"] is not None:
            if not isinstance(payload["incident_id"], str) or not _HEX_16_RE.match(payload["incident_id"]):
                raise PacketValidationError(f"{name}: incident_id must be 16-char lowercase hex")

    elif msg_type == MSG_PING:
        _require_fields(payload, ("sent_at_ms",), name)
        if not _is_uint(payload["sent_at_ms"]):
            raise PacketValidationError(f"{name}: invalid sent_at_ms")

    elif msg_type == MSG_PONG:
        _require_fields(payload, ("echo_sent_at_ms",), name)
        if not _is_uint(payload["echo_sent_at_ms"]):
            raise PacketValidationError(f"{name}: invalid echo_sent_at_ms")

    elif msg_type == MSG_DISCONNECT:
        _require_fields(payload, ("reason",), name)
        if payload["reason"] not in VALID_DISCONNECT_REASONS:
            raise PacketValidationError(f"{name}: invalid disconnect reason")

    elif msg_type in (MSG_DIRECT_MESSAGE, MSG_GROUP_MESSAGE):
        _require_fields(payload, ("text",), name)
        if not isinstance(payload["text"], str):
            raise PacketValidationError(f"{name}: text must be string")
        if len(payload["text"].encode("utf-8")) > 1000:
            raise PacketValidationError(f"{name}: chat text exceeds 1000 bytes UTF-8")


# --------------------------------------
# Serialization & Deserialization API
# --------------------------------------
def serialize_packet(
    msg_type: int,
    session_id: bytes,
    sender_peer_id: int,
    payload: Optional[Dict[str, Any]] = None,
    flags: int = FLAG_NONE,
    seq_num: int = 0,
    ack_num: int = 0,
    validate: bool = True,
) -> bytes:
  
    if msg_type not in MESSAGE_NAMES:
        raise PacketValidationError(f"Unknown message type: 0x{msg_type:02X}")

    if not isinstance(session_id, (bytes, bytearray)) or len(session_id) != SESSION_ID_LEN:
        raise PacketValidationError("session_id must be exactly 16 bytes")

    if not (0 <= sender_peer_id <= 0xFFFF):
        raise PacketValidationError("sender_peer_id must fit in uint16")

    if msg_type in LOBBY_MESSAGE_TYPES and sender_peer_id != LOBBY_SENDER_SENTINEL:
        raise PacketValidationError("Lobby messages must use 0xFFFF sentinel as sender_peer_id")

    if msg_type not in LOBBY_MESSAGE_TYPES and sender_peer_id in (0, LOBBY_SENDER_SENTINEL):
        raise PacketValidationError("Post-lobby messages require manifest peer_id (1..65534)")

    # Mask reserved flag bits
    clean_flags = flags & (FLAG_ACK | FLAG_RETRANSMIT)
    is_bare_ack = bool(clean_flags & FLAG_ACK) and (payload is None or payload == {})

    if payload is None:
        body_bytes = b""
    else:
        if validate:
            validate_payload(msg_type, payload, is_ack_only=is_bare_ack)
        body_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    payload_len = len(body_bytes)
    header = struct.pack(
        HEADER_FORMAT,
        PROTOCOL_VERSION,
        msg_type,
        clean_flags,
        0,  # Reserved byte MUST be 0 on send
        bytes(session_id),
        sender_peer_id,
        payload_len,
        seq_num,
        ack_num,
    )

    datagram = header + body_bytes
    if len(datagram) > MAX_DATAGRAM_SIZE:
        raise PacketValidationError(
            f"Datagram size {len(datagram)} bytes exceeds {MAX_DATAGRAM_SIZE}-byte MTU limit"
        )
    return datagram


def deserialize_packet(
    raw_bytes: bytes,
    expected_session_id: Optional[bytes] = None,
    validate: bool = True,
) -> Dict[str, Any]:
    """
    Deserializes and validates a raw UDP datagram into a structured dictionary.
    Raises PacketValidationError (with error_code='MALFORMED_MESSAGE') on failure.
    """
    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) < HEADER_SIZE:
        raise PacketValidationError("Datagram shorter than 32-byte 7WD header")

    if len(raw_bytes) > MAX_DATAGRAM_SIZE:
        raise PacketValidationError(f"Datagram exceeds {MAX_DATAGRAM_SIZE} bytes")

    (
        version,
        msg_type,
        flags,
        reserved,
        session_id,
        sender_peer_id,
        payload_len,
        seq_num,
        ack_num,
    ) = struct.unpack(HEADER_FORMAT, raw_bytes[:HEADER_SIZE])

    if version != PROTOCOL_VERSION:
        raise PacketValidationError(f"Unsupported protocol version: {version}")

    if msg_type not in MESSAGE_NAMES:
        raise PacketValidationError(f"Unknown message type: 0x{msg_type:02X}")

    if expected_session_id is not None and session_id != expected_session_id:
        raise PacketValidationError("Session ID mismatch")

    actual_body = raw_bytes[HEADER_SIZE:]
    if len(actual_body) != payload_len:
        raise PacketValidationError(
            f"Payload length mismatch: header={payload_len}, actual={len(actual_body)}"
        )

    # Ignore reserved bits 2-7 in flags and reserved header byte on receipt
    is_ack = bool(flags & FLAG_ACK)
    is_retransmit = bool(flags & FLAG_RETRANSMIT)

    if payload_len == 0:
        payload: Dict[str, Any] = {}
    else:
        try:
            decoded = json.loads(actual_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PacketValidationError(f"Invalid UTF-8 JSON payload: {exc}") from exc

        if not isinstance(decoded, dict):
            raise PacketValidationError("JSON payload root must be an object")
        payload = decoded

    if validate:
        is_bare_ack = is_ack and payload_len == 0
        if not is_bare_ack:
            if msg_type in LOBBY_MESSAGE_TYPES and sender_peer_id != LOBBY_SENDER_SENTINEL:
                raise PacketValidationError("Lobby message missing 0xFFFF sender sentinel")
            if msg_type not in LOBBY_MESSAGE_TYPES and sender_peer_id in (0, LOBBY_SENDER_SENTINEL):
                raise PacketValidationError("Game message has invalid sender_peer_id")
        validate_payload(msg_type, payload, is_ack_only=is_bare_ack)

    header_tuple = (
        version,
        msg_type,
        flags,
        reserved,
        session_id,
        sender_peer_id,
        payload_len,
        seq_num,
        ack_num,
    )

    return {
        "version": version,
        "msg_type": msg_type,
        "msg_name": MESSAGE_NAMES[msg_type],
        "flags": flags,
        "is_ack": is_ack,
        "is_retransmit": is_retransmit,
        "session_id": session_id,
        "sender_peer_id": sender_peer_id,
        "payload_len": payload_len,
        "seq_num": seq_num,
        "ack_num": ack_num,
        "payload": payload,
        "header_tuple": header_tuple,
    }


def unpack_for_verbose_logger(raw_bytes: bytes) -> Optional[Tuple[Tuple[Any, ...], Dict[str, Any]]]:
    try:
        parsed = deserialize_packet(raw_bytes, validate=True)
        return parsed["header_tuple"], parsed["payload"]
    except PacketValidationError:
        return None


# -----------------------------------------------------
# Typed Convenience Builders for All 25 Message Types 
# -----------------------------------------------------
def build_lobby_presence(session_id: bytes, lobby_peer_id: str, display_name: str, host: str, port: int) -> bytes:
    return serialize_packet(
        MSG_LOBBY_PRESENCE, session_id, LOBBY_SENDER_SENTINEL,
        {"lobby_peer_id": lobby_peer_id, "display_name": display_name, "host": host, "port": port},
    )


def build_lobby_leave(session_id: bytes, lobby_peer_id: str) -> bytes:
    return serialize_packet(
        MSG_LOBBY_LEAVE, session_id, LOBBY_SENDER_SENTINEL,
        {"lobby_peer_id": lobby_peer_id},
    )


def build_lobby_start_vote(session_id: bytes, participants: list[str]) -> bytes:
    return serialize_packet(
        MSG_LOBBY_START_VOTE, session_id, LOBBY_SENDER_SENTINEL,
        {"participants": sorted(participants)},
    )


def build_lobby_start_ack(session_id: bytes, participants_hash: str) -> bytes:
    return serialize_packet(
        MSG_LOBBY_START_ACK, session_id, LOBBY_SENDER_SENTINEL,
        {"participants_hash": participants_hash},
    )


def build_hello(session_id: bytes, sender_peer_id: int, seq: int, ack: int = 0, flags: int = 0) -> bytes:
    return serialize_packet(MSG_HELLO, session_id, sender_peer_id, {}, flags=flags, seq_num=seq, ack_num=ack)


def build_hello_ack(session_id: bytes, sender_peer_id: int, seq: int, ack: int, flags: int = FLAG_ACK) -> bytes:
    return serialize_packet(MSG_HELLO_ACK, session_id, sender_peer_id, {}, flags=flags, seq_num=seq, ack_num=ack)


def build_seed_commit(session_id: bytes, sender_peer_id: int, seq: int, ack: int, commitment: str, flags: int = 0) -> bytes:
    return serialize_packet(
        MSG_SEED_COMMIT, session_id, sender_peer_id, {"commitment": commitment}, flags=flags, seq_num=seq, ack_num=ack
    )


def build_seed_reveal(session_id: bytes, sender_peer_id: int, seq: int, ack: int, nonce: str, flags: int = 0) -> bytes:
    return serialize_packet(
        MSG_SEED_REVEAL, session_id, sender_peer_id, {"nonce": nonce}, flags=flags, seq_num=seq, ack_num=ack
    )


def build_ring_confirm(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    seat: int, wonder_board: str, wonder_side: str, flags: int = 0
) -> bytes:
    return serialize_packet(
        MSG_RING_CONFIRM, session_id, sender_peer_id,
        {"seat": seat, "wonder_board": wonder_board, "wonder_side": wonder_side},
        flags=flags, seq_num=seq, ack_num=ack,
    )


def build_card_commit(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    age: int, turn: int, commitment: str, flags: int = 0
) -> bytes:
    return serialize_packet(
        MSG_CARD_COMMIT, session_id, sender_peer_id,
        {"age": age, "turn": turn, "commitment": commitment},
        flags=flags, seq_num=seq, ack_num=ack,
    )


def build_card_reveal(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    age: int, turn: int, action: str, nonce: str, card_id: Optional[str] = None, flags: int = 0
) -> bytes:
    body: Dict[str, Any] = {"age": age, "turn": turn, "action": action, "nonce": nonce}
    if action == "BUILD" and card_id is not None:
        body["card_id"] = card_id
    return serialize_packet(MSG_CARD_REVEAL, session_id, sender_peer_id, body, flags=flags, seq_num=seq, ack_num=ack)


def build_action_announce(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    action: str, age: int, turn: int,
    card_id: Optional[str] = None,
    cost_paid: Optional[Dict[str, Any]] = None,
    stage_index: Optional[int] = None,
    flags: int = 0,
) -> bytes:
    body: Dict[str, Any] = {"action": action, "age": age, "turn": turn}
    if action == "BUILD":
        body["card_id"] = card_id
        body["cost_paid"] = cost_paid if cost_paid is not None else {"coins": 0, "resources_bought": []}
    elif action == "WONDER_STAGE":
        body["stage_index"] = stage_index
    return serialize_packet(MSG_ACTION_ANNOUNCE, session_id, sender_peer_id, body, flags=flags, seq_num=seq, ack_num=ack)


def build_hand_pass(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    age: int, turn: int, cards: list[str], flags: int = 0
) -> bytes:
    return serialize_packet(
        MSG_HAND_PASS, session_id, sender_peer_id,
        {"age": age, "turn": turn, "cards": cards},
        flags=flags, seq_num=seq, ack_num=ack,
    )


def build_resource_query(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    resource: str, qty: int, flags: int = 0
) -> bytes:
    return serialize_packet(
        MSG_RESOURCE_QUERY, session_id, sender_peer_id,
        {"resource": resource, "qty": qty},
        flags=flags, seq_num=seq, ack_num=ack,
    )


def build_resource_offer(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    resource: str, qty_available: int, price_per_unit: int, flags: int = 0
) -> bytes:
    return serialize_packet(
        MSG_RESOURCE_OFFER, session_id, sender_peer_id,
        {"resource": resource, "qty_available": qty_available, "price_per_unit": price_per_unit},
        flags=flags, seq_num=seq, ack_num=ack,
    )


def build_resource_buy(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    resource: str, qty: int, coins: int, flags: int = 0
) -> bytes:
    return serialize_packet(
        MSG_RESOURCE_BUY, session_id, sender_peer_id,
        {"resource": resource, "qty": qty, "coins": coins},
        flags=flags, seq_num=seq, ack_num=ack,
    )


def build_age_end(session_id: bytes, sender_peer_id: int, seq: int, ack: int, age: int, shields: int, flags: int = 0) -> bytes:
    return serialize_packet(
        MSG_AGE_END, session_id, sender_peer_id, {"age": age, "shields": shields}, flags=flags, seq_num=seq, ack_num=ack
    )


def build_score_report(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    military: int, treasury: int, wonder: int, civilian: int,
    scientific: int, commercial: int, guilds: int, flags: int = 0
) -> bytes:
    total = military + treasury + wonder + civilian + scientific + commercial + guilds
    body = {
        "military": military,
        "treasury": treasury,
        "wonder": wonder,
        "civilian": civilian,
        "scientific": scientific,
        "commercial": commercial,
        "guilds": guilds,
        "total": total,
    }
    return serialize_packet(MSG_SCORE_REPORT, session_id, sender_peer_id, body, flags=flags, seq_num=seq, ack_num=ack)


def build_game_end(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    winner_seat: int, final_scores: list[Dict[str, int]], flags: int = 0
) -> bytes:
    return serialize_packet(
        MSG_GAME_END, session_id, sender_peer_id,
        {"winner_seat": winner_seat, "final_scores": final_scores},
        flags=flags, seq_num=seq, ack_num=ack,
    )


def build_error(
    session_id: bytes, sender_peer_id: int, seq: int, ack: int,
    code: str, offending_peer: int, detail: str, incident_id: Optional[str] = None, flags: int = 0
) -> bytes:
    body: Dict[str, Any] = {"code": code, "offending_peer": offending_peer, "detail": detail}
    if incident_id is not None:
        body["incident_id"] = incident_id
    return serialize_packet(MSG_ERROR, session_id, sender_peer_id, body, flags=flags, seq_num=seq, ack_num=ack)


def build_ping(session_id: bytes, sender_peer_id: int, sent_at_ms: int) -> bytes:
    # PING is exempt from ARQ
    return serialize_packet(MSG_PING, session_id, sender_peer_id, {"sent_at_ms": sent_at_ms}, flags=0, seq_num=0, ack_num=0)


def build_pong(session_id: bytes, sender_peer_id: int, echo_sent_at_ms: int) -> bytes:
    # PONG is exempt from ARQ
    return serialize_packet(MSG_PONG, session_id, sender_peer_id, {"echo_sent_at_ms": echo_sent_at_ms}, flags=0, seq_num=0, ack_num=0)


def build_disconnect(session_id: bytes, sender_peer_id: int, reason: str, seq: int = 0, ack: int = 0) -> bytes:
    return serialize_packet(MSG_DISCONNECT, session_id, sender_peer_id, {"reason": reason}, flags=0, seq_num=seq, ack_num=ack)


def build_direct_message(session_id: bytes, sender_peer_id: int, seq: int, ack: int, text: str, flags: int = 0) -> bytes:
    return serialize_packet(MSG_DIRECT_MESSAGE, session_id, sender_peer_id, {"text": text}, flags=flags, seq_num=seq, ack_num=ack)


def build_group_message(session_id: bytes, sender_peer_id: int, seq: int, ack: int, text: str, flags: int = 0) -> bytes:
    return serialize_packet(MSG_GROUP_MESSAGE, session_id, sender_peer_id, {"text": text}, flags=flags, seq_num=seq, ack_num=ack)