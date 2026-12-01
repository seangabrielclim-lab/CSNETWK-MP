import copy
import socket
import struct
import threading
import time
from collections import deque

from codec import (
    FLAG_ACK, FLAG_RETRANSMIT, HEADER_SIZE,
    LOBBY_MESSAGE_TYPES, MSG_HELLO, MSG_HELLO_ACK,
    RELIABLE_MESSAGE_TYPES, PacketValidationError,
    deserialize_packet, serialize_packet,
)
from constants import RTO_INIT, RTO_MAX, RETRY_MAX, T_ACK_DELAY, T_JOIN_TIMEOUT

WINDOW = 4                 # 6.1: max unacknowledged messages in flight per channel
MAX_REORDER_AHEAD = 64     # drop sequence numbers absurdly far ahead (abuse guard)
MIN_RTO = 0.05


def _noop(*_a, **_k):
    pass


class _Channel:
    """State for one peer. All fields are guarded by Transport._lock."""

    def __init__(self, pid, addr, rto):
        self.pid = pid
        self.addr = addr
        # sending side
        self.next_seq = 1
        self.inflight = {}          # seq -> [msg_type, payload, deadline]
        self.backlog = deque()      # (msg_type, payload) waiting for window space
        self.rto = rto
        self.timeouts = 0           # consecutive timeouts
        self.failed = False         # RETRY_MAX hit: permanent for our sending direction
        self.closed = False         # peer dropped from the session: ignore everything
        # receiving side
        self.recv_next = 1          # next sequence number to release upward
        self.recv_buf = {}          # seq -> (msg_type, payload)
        self.ack_due = None         # time by which a bare ACK must go out
        # discovery (7.5)
        self.hello_seen = False
        self.hello_acked = False


class Transport:
    def __init__(self, sock, my_id, session_id, peers, clock=time.monotonic,
                 on_message=None, on_channel_failed=None, on_malformed=None,
                 rto_provider=None, packet_hook=None, strict_source=True, log=None):
        """
        sock          UDP socket (anything with sendto(data, addr); a real socket also gets
                      recvfrom in start()).
        my_id         my manifest peer_id (1..k).
        session_id    16-byte session id (the lobby_id).
        peers         {peer_id: (host, port)} from the manifest; may include my_id, it is skipped.
        on_message    fn(sender_peer_id, msg_type, payload) - GameCore.dispatch. May be set
                      later with set_handler(); messages that arrive before then are held.
        on_channel_failed  fn(peer_id) - GameCore.channel_failed.
        on_malformed  fn(peer_id_or_None, detail) for datagrams that fail codec validation.
        rto_provider  fn(peer_id) -> seconds, e.g. core.dm.rto_for (RTT-seeded RTO, Section 10).
        packet_hook   fn("SEND"|"RECV", raw_bytes, addr), e.g. for verbose mode.
        strict_source drop datagrams whose source address is not the manifest address.
        """
        self.sock = sock
        self.my_id = my_id
        self.session_id = bytes(session_id)
        self.clock = clock
        self.on_channel_failed = on_channel_failed
        self.on_malformed = on_malformed
        self.rto_provider = rto_provider
        self.packet_hook = packet_hook
        self.strict_source = strict_source
        self.log = log or _noop

        self._lock = threading.RLock()
        self._deliver_lock = threading.RLock()
        self._handler = on_message
        self._early = []            # delivered before a handler was attached

        self.channels = {
            pid: _Channel(pid, tuple(addr), self._base_rto(pid))
            for pid, addr in peers.items() if pid != my_id
        }

        self._running = False
        self._threads = []

    # ------------------------------------------------------------------ helpers
    def _base_rto(self, pid):
        rto = RTO_INIT
        if self.rto_provider is not None:
            try:
                rto = float(self.rto_provider(pid))
            except Exception:
                rto = RTO_INIT
        return max(MIN_RTO, min(RTO_MAX, rto))

    def set_handler(self, fn):
        """Attach GameCore.dispatch. Anything that arrived earlier is flushed in order."""
        with self._deliver_lock:
            self._handler = fn
            early, self._early = self._early, []
            for item in early:
                fn(*item)

    def _deliver(self, items):
        if not items:
            return
        with self._deliver_lock:
            for pid, t, p in items:
                if self._handler is None:
                    self._early.append((pid, t, p))
                else:
                    self._handler(pid, t, p)

    def _sendto(self, raw, addr):
        if self.packet_hook:
            self.packet_hook("SEND", raw, addr)
        try:
            self.sock.sendto(raw, addr)
        except OSError as exc:
            self.log("TRANSPORT", f"sendto {addr} failed: {exc}")

    # ------------------------------------------------------------------ sending
    def send(self, pid, msg_type, payload, reliable=True):
        """Net.send() entry point. Returns False if the message was not accepted."""
        ch = self.channels.get(pid)
        if ch is None or ch.closed:
            return False
        reliable = bool(reliable) and msg_type in RELIABLE_MESSAGE_TYPES
        payload = copy.deepcopy(payload)       # callers reuse and mutate payload dicts
        try:   # validate now so a bad payload fails here, not later inside tick()
            serialize_packet(msg_type, self.session_id, self.my_id, payload,
                             seq_num=1 if reliable else 0)
        except PacketValidationError as exc:
            self.log("TRANSPORT", f"not sending message 0x{msg_type:02X} to peer {pid}: {exc}")
            return False
        with self._lock:
            if not reliable:
                raw = serialize_packet(msg_type, self.session_id, self.my_id, payload,
                                       seq_num=0, ack_num=0, validate=False)
                self._sendto(raw, ch.addr)
                return True
            if ch.failed:
                return False                   # 6.3: permanent, no resumption
            self._enqueue(ch, msg_type, payload)
        return True

    def _enqueue(self, ch, msg_type, payload):
        if len(ch.inflight) < WINDOW and not ch.backlog:
            self._transmit_new(ch, msg_type, payload)
        else:
            ch.backlog.append((msg_type, payload))

    def _transmit_new(self, ch, msg_type, payload):
        seq = ch.next_seq
        ch.next_seq += 1
        ch.inflight[seq] = [msg_type, payload, self.clock() + ch.rto]
        self._emit(ch, msg_type, payload, seq, retransmit=False)

    def _emit(self, ch, msg_type, payload, seq, retransmit):
        ack = ch.recv_next - 1                 # cumulative: highest seq consumed in order
        flags = FLAG_ACK if ack > 0 else 0
        if retransmit:
            flags |= FLAG_RETRANSMIT
        raw = serialize_packet(msg_type, self.session_id, self.my_id, payload,
                               flags=flags, seq_num=seq, ack_num=ack, validate=False)
        ch.ack_due = None                      # the ACK rode along with this message
        self._sendto(raw, ch.addr)

    def _send_bare_ack(self, ch):
        raw = serialize_packet(MSG_HELLO_ACK, self.session_id, self.my_id, None,
                               flags=FLAG_ACK, seq_num=0, ack_num=ch.recv_next - 1,
                               validate=False)
        ch.ack_due = None
        self._sendto(raw, ch.addr)

    # ---------------------------------------------------------------- receiving
    def handle_datagram(self, raw, addr):
        """Feed one received datagram. Called by the receive thread (or by tests)."""
        if self.packet_hook:
            self.packet_hook("RECV", raw, addr)
        if len(raw) >= HEADER_SIZE and raw[4:20] != self.session_id:
            return                                      # someone else's session
        try:
            pkt = deserialize_packet(raw, expected_session_id=self.session_id)
        except PacketValidationError as exc:
            if self.on_malformed:
                sender = struct.unpack("!H", raw[20:22])[0] if len(raw) >= HEADER_SIZE else None
                self.on_malformed(sender if sender in self.channels else None, str(exc))
            return

        pid = pkt["sender_peer_id"]
        deliver = []
        with self._lock:
            ch = self.channels.get(pid)
            if ch is None or ch.closed:
                return
            if self.strict_source and tuple(addr) != ch.addr:
                self.log("TRANSPORT", f"dropping datagram claiming peer {pid} from {addr}")
                return
            now = self.clock()
            t = pkt["msg_type"]

            if pkt["flags"] & FLAG_ACK:
                self._on_ack(ch, pkt["ack_num"])
            if pkt["is_ack"] and pkt["payload_len"] == 0 and pkt["seq_num"] == 0:
                return                                  # bare ACK, nothing to deliver
            if t in LOBBY_MESSAGE_TYPES:
                return                                  # lobby traffic is not for this socket
            if t not in RELIABLE_MESSAGE_TYPES:         # PING / PONG / DISCONNECT
                deliver.append((pid, t, pkt["payload"]))
            else:
                self._on_reliable(ch, t, pkt["seq_num"], pkt["payload"], now, deliver)
        self._deliver(deliver)

    def _on_ack(self, ch, ack):
        if ack < 0 or ack >= ch.next_seq:
            return

        acked = [s for s in ch.inflight if s <= ack]
        
        for s in acked:
            del ch.inflight[s]

        if not acked:
            return
        
        ch.timeouts = 0
        ch.rto = self._base_rto(ch.pid)                 # 6.3: a successful ACK resets RTO
        while ch.backlog and len(ch.inflight) < WINDOW:
            t, p = ch.backlog.popleft()
            self._transmit_new(ch, t, p)

    def _on_reliable(self, ch, msg_type, seq, payload, now, deliver):
        if seq < 1:
            return
        if seq < ch.recv_next or seq in ch.recv_buf:   # 6.4: re-ACK, never deliver twice
            ch.ack_due = now
            return
        if seq > ch.recv_next + MAX_REORDER_AHEAD:
            return
        ch.recv_buf[seq] = (msg_type, payload)
        while ch.recv_next in ch.recv_buf:             # 6.1: release strictly in order
            t, p = ch.recv_buf.pop(ch.recv_next)
            ch.recv_next += 1
            self._consume(ch, t, p, deliver)
        if ch.ack_due is None:
            ch.ack_due = now + T_ACK_DELAY

    def _consume(self, ch, msg_type, payload, deliver):
        if msg_type == MSG_HELLO:                       # 7.5: answer, do not pass upward
            ch.hello_seen = True
            if not ch.failed:
                self._enqueue(ch, MSG_HELLO_ACK, {})
        elif msg_type == MSG_HELLO_ACK:
            ch.hello_acked = True
        else:
            deliver.append((ch.pid, msg_type, payload))

    # -------------------------------------------------------------------- timers
    def tick(self):
        """Retransmit timers and delayed ACKs. Call every ~20-50 ms."""
        now = self.clock()
        failed = []
        with self._lock:
            for ch in self.channels.values():
                if ch.closed:
                    continue
                if not ch.failed and ch.inflight:
                    expired = sorted(s for s, v in ch.inflight.items() if now >= v[2])
                    if expired:
                        ch.timeouts += 1
                        if ch.timeouts >= RETRY_MAX:
                            ch.failed = True
                            ch.inflight.clear()
                            ch.backlog.clear()
                            failed.append(ch.pid)
                        else:
                            ch.rto = min(RTO_MAX, ch.rto * 2)       # exponential backoff
                            for s in expired:
                                t, p, _ = ch.inflight[s]
                                ch.inflight[s][2] = now + ch.rto
                                self._emit(ch, t, p, s, retransmit=True)
                if ch.ack_due is not None and now >= ch.ack_due:
                    self._send_bare_ack(ch)
        for pid in failed:                                # outside the lock
            self.log("TRANSPORT", f"channel to peer {pid} hit RETRY_MAX; sending side is dead")
            if self.on_channel_failed:
                self.on_channel_failed(pid)

    # ----------------------------------------------------------------- discovery
    def start_discovery(self):
        """7.5: send HELLO to every other participant in the manifest."""
        for pid in list(self.channels):
            self.send(pid, MSG_HELLO, {})

    def discovery_complete(self):
        with self._lock:
            return all(ch.hello_acked for ch in self.channels.values() if not ch.closed)

    def live_peers(self):
        """Peers with a live, ACKed channel (a HELLO_ACK received and channel not failed)."""
        with self._lock:
            return {pid for pid, ch in self.channels.items()
                    if ch.hello_acked and not ch.failed and not ch.closed}

    def wait_for_peers(self, timeout=T_JOIN_TIMEOUT, poll=0.05):
        """Blocking helper for real runs (start() must already be running).
        Returns the live peer set after everyone ACKed or T_JOIN_TIMEOUT elapsed."""
        deadline = self.clock() + timeout
        while not self.discovery_complete() and self.clock() < deadline:
            time.sleep(poll)
        return self.live_peers()

    def close_channel(self, pid):
        """Stop all traffic with a peer that was dropped or disconnected."""
        with self._lock:
            ch = self.channels.get(pid)
            if ch is not None:
                ch.closed = True
                ch.inflight.clear()
                ch.backlog.clear()
                ch.recv_buf.clear()
                ch.ack_due = None

    # --------------------------------------------------------- real-socket runner
    def start(self, on_tick=None, on_tick_interval=0.05):
        """Spawn the receive thread and the timer thread. on_tick is typically core.tick."""
        self._running = True

        def recv_loop():
            self.sock.settimeout(0.1)
            while self._running:
                try:
                    data, addr = self.sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    self.handle_datagram(data, addr)
                except Exception as exc:                  # a bad datagram must not kill the thread
                    self.log("TRANSPORT", f"error handling datagram from {addr}: {exc!r}")

        def tick_loop():
            last = 0.0
            while self._running:
                self.tick()
                now = time.monotonic()
                if on_tick and now - last >= on_tick_interval:
                    last = now
                    try:
                        on_tick()
                    except Exception as exc:
                        self.log("TRANSPORT", f"on_tick error: {exc!r}")
                time.sleep(0.02)

        self._threads = [threading.Thread(target=recv_loop, daemon=True),
                         threading.Thread(target=tick_loop, daemon=True)]
        for th in self._threads:
            th.start()

    def stop(self):
        self._running = False
        for th in self._threads:
            th.join(timeout=1.0)
