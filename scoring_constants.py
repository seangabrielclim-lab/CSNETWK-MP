# Type codes for messages from the RFC
AGE_END = 0x11
SCORE_REPORT = 0x12
GAME_END = 0x13
ERROR = 0x14
DISCONNECT = 0x17

# Error codes from the RFC
MALFORMED_MESSAGE_ERR = "MALFORMED_MESSAGE"
AGE_MISMATCH_ERR = "AGE_MISMATCH"
TIMEOUT_ERR = "TIMEOUT"
RING_MISMATCH_ERR = "RING_MISMATCH"
COMMITMENT_MISMATCH_ERR = "COMMITMENT_MISMATCH"
OUT_OF_PHASE_ERR = "OUT_OF_PHASE"
SCORE_MISMATCH_ERR = "SCORE_MISMATCH"

# Disconnect causes from the RFC
TIMEOUT_DISC = "TIMEOUT"
QUORUM_LOST_DISC = "QUORUM_LOST"
USER_QUIT_DISC = "USER_QUIT"
PROTOCOL_VIOLATION_DISC = "PROTOCOL_VIOLATION"

# Default timeout score (10 seconds) from the RFC
TIMEOUT_SEC_SCORE = 10.0

# Seven scoring categories and sum of the score report from the RFC
SCORE_CATEGORIES = (
    "civilian",
    "commercial",
    "guilds",
    "military",
    "scientific",
    "treasury",
    "wonder",
)
SUM_SCORE = "sum"
