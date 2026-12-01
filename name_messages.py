from codec import MESSAGE_NAMES

NAME_MESSAGES = dict(MESSAGE_NAMES)

def get_name_message(message_type):
    name = NAME_MESSAGES.get(message_type, "UNKNOWN")
    return f"{name} (0x{message_type:02X})"
