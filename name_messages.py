NAME_MESSAGES = {
    0x01: "HELLO",
    0x02: "ACK_HELLO",
    0x03: "SEED_COMMIT",
    0x04: "SEED_REVEAL",
    0x05: "SCORE_REPORT",
    0x06: "LOBBY_VOTE_START",
    0x07: "LOBBY_ACK_START",
    0x08: "LOBBY_PRESENCE",
    0x09: "LOBBY_LEAVE",
    0x0A: "CARD_REVEAL",
    0x0B: "CARD_COMMIT",
    0x0C: "QUERY_RESOURCE",
    0x0D: "OFFER_RESOURCE",
    0x0E: "BUY_RESOURCE",
    0x0F: "RING_CONFIRM",
    0x10: "HAND_PASS",
    0x11: "AGE_END",
    0x12: "REPORT_SCORE",
    0x13: "GAME_END",
    0x14: "ERROR",
    0x17: "DISCONNECT",
}

def get_name_message(message_type):
    name = NAME_MESSAGES.get(message_type, "UNKNOWN")
    return f"{name} (0x{message_type:02X})"