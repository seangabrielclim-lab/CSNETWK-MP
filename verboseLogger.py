import json 
import datetime
from name_messages import get_name_message

class verboseMode:
    def __init__(own, allowed = False, peerLabel = "PEER"):
        own.allowed = bool(allowed)
        own.peerLabel = peerLabel

    def setAllowed(own, allowed):
        own.allowed = bool(allowed)
        status = "ON" if own.allowed else "OFF"
        
        print(f"[{own.timeStamp()}] [{own.peerLabel}] [VERBOSE] Verbose mode turned {status}.")

    def switch(own):
        own.setAllowed(not own.allowed)
        return own.allowed

    def isAllowed(own):
        return own.allowed

    def messageLog(own, path, header, body, peerAddress = None):
        if not own.allowed:
            return

        version, message_type, flag, reserved, sessionID, senderid, payloadLength, seq, ack = header

        message_label = get_name_message(message_type)
        sessionHex = (
            sessionID.hex() 
            if isinstance(sessionID, (bytes, bytearray))
            else str(sessionID)
        )

        addressPart = f" peer={peerAddress}" if peerAddress is not None else ""
        payloadStr = json.dumps(body if body is not None else {}, separators=(",", ":"))

        print(
            f"[{own.timeStamp()}] [{own.peerLabel}] [{path}] "
            f"{message_label}{addressPart} | version={version} flag=0x{flag:02X} "
            f"session={sessionHex} sender=0x{senderid:04X} "
            f"seq={seq} ack={ack} len={payloadLength} | payload={payloadStr}"
        )

    def logRawPacket(own, path, rawBytes, unpackFN, peerAddress=None):
        if not own.allowed:
            return

        unpacked = unpackFN(rawBytes)

        if unpacked is None:
            suffix_peer = f" peer={peerAddress}" if peerAddress is not None else ""

            print (
                f"[{own.timeStamp()}] [{own.peerLabel}] [{path}] "
                f"MALFORMED/UNPARSED ({len(rawBytes)} bytes){suffix_peer}"
            )

            return

        header, body = unpacked
        own.messageLog(path, header, body, peerAddress=peerAddress)

    def handleRuntimeCommand(own, line):
        cmd = " ".join(line.strip().lower().split())

        if cmd in ("/verbose", "/v", "/verbose toggle", "/v toggle", "verbose toggle"):
            own.switch()
            return True
        
        if cmd in ("/verbose on", "/v on", "verbose on"):
            own.setAllowed(True)
            return True
        
        if cmd in ("/verbose off", "/v off", "verbose off"):
            own.setAllowed(False)
            return True
        
        return False

    @staticmethod
    def timeStamp():
        return datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
