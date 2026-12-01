# disconnect.py - Peer disconnection consensus & error handling (RFC 10, 11)
# Sections: membership (who is live, seats) | send helper | payload validation | consensus

import re
import secrets# disconnect.py - Peer disconnection consensus & error handling (RFC 10, 11)
# Sections: membership (who is live, seats) | send helper | payload validation | consensus

import re
import secrets

from constants import (
    MIN_PLAYERS,
    SEED_COMMIT, SEED_REVEAL, RING_CONFIRM, CARD_COMMIT, CARD_REVEAL,
    HAND_PASS, ERROR, PING, PONG, DISCONNECT,
    T_RESOURCE_TIMEOUT, T_PING_INTERVAL, RTO_INIT, RTO_MAX,
)


# Membership: who is still live, and who sits in which seat.


class Membership:
    def __init__(self, my_id, peer_ids, log):
        self.my_id = my_id
        self.all_ids = sorted(peer_ids)           # manifest peer_ids, 1..k
        self.live = set(peer_ids)
        self.reasons = {}                          # peer_id -> disconnect reason
        self.ring = []                             # peer_ids in Seat order (set after 7.6)
        self.seat_of = {}
        self.listeners = []                        # fn(peer_id, reason)
        self.aborted = False
        self.log = log

    # ring
    def set_ring(self, ring_peer_ids):
        self.ring = list(ring_peer_ids)
        self.seat_of = {pid: seat for seat, pid in enumerate(self.ring)}

    def seat(self, pid):
        return self.seat_of.get(pid)

    def peer_at_seat(self, seat):
        if 0 <= seat < len(self.ring):
            return self.ring[seat]
        return None

    def label(self, pid):
        """How a peer is named in ERROR.offending_peer: its seat once seats exist."""
        s = self.seat(pid)
        return s if s is not None else pid

    def _walk(self, pid, step):
        if pid not in self.seat_of:
            return None
        k = len(self.ring)
        pos = self.seat_of[pid]
        for off in range(1, k):
            cand = self.ring[(pos + step * off) % k]
            if cand in self.live:
                return cand if cand != pid else None
        return None

    def left_of(self, pid):
        """Left Neighbor = Seat (i-1 mod k), skipping disconnected seats (11.3)."""
        return self._walk(pid, -1)

    def right_of(self, pid):
        return self._walk(pid, +1)

    # liveness
    def is_live(self, pid):
        return pid in self.live

    def others(self):
        return sorted(p for p in self.live if p != self.my_id)

    def has_quorum(self):
        return len(self.live) >= MIN_PLAYERS

    def mark_disconnected(self, pid, reason):
        """Returns True if this call newly removed the peer."""
        if pid not in self.live:
            return False
        self.live.discard(pid)
        self.reasons[pid] = reason
        self.log("MEMBERSHIP", f"peer {pid} (seat {self.seat(pid)}) DISCONNECTED: {reason}. "
                               f"live now = {sorted(self.live)}")
        for fn in list(self.listeners):
            fn(pid, reason)
        return True


# Send helper. transport.send(peer_id, type, payload, reliable) is all we need.
# Broadcast = one send to every live peer.

class Net:
    def __init__(self, transport, membership):
        self.transport = transport
        self.m = membership

    def send(self, pid, msg_type, payload, reliable=True):
        self.transport.send(pid, msg_type, payload, reliable)

    def broadcast(self, msg_type, payload, reliable=True):
        for pid in self.m.others():
            self.transport.send(pid, msg_type, payload, reliable)



# Payload checks. A bad payload -> ERROR MALFORMED_MESSAGE.


HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX16 = re.compile(r"^[0-9a-f]{16}$")
ACTIONS = ("BUILD", "WONDER_STAGE", "DISCARD")
ERROR_CODES = ("COMMITMENT_MISMATCH", "RING_MISMATCH", "AGE_MISMATCH", "SCORE_MISMATCH",
               "MALFORMED_MESSAGE", "OUT_OF_PHASE", "TIMEOUT", "PROTOCOL_VIOLATION")
DISCONNECT_REASONS = ("USER_QUIT", "QUORUM_LOST", "PROTOCOL_VIOLATION", "TIMEOUT")


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _age_turn(p):
    if not (_int(p.get("age")) and 1 <= p["age"] <= 3):
        return "age must be 1..3"
    if not (_int(p.get("turn")) and 1 <= p["turn"] <= 6):
        return "turn must be 1..6"
    return None


def v_seed_commit(p):
    if not isinstance(p.get("commitment"), str) or not HEX64.match(p["commitment"]):
        return "commitment must be 64 lowercase hex chars"


def v_seed_reveal(p):
    if not isinstance(p.get("nonce"), str) or not HEX64.match(p["nonce"]):
        return "nonce must be 64 lowercase hex chars"


def v_ring_confirm(p):
    if not _int(p.get("seat")):
        return "seat must be a non-negative int"
    if not isinstance(p.get("wonder_board"), str):
        return "wonder_board must be a string"
    if p.get("wonder_side") not in ("A", "B"):
        return "wonder_side must be A or B"


def v_card_commit(p):
    return _age_turn(p) or v_seed_commit(p)


def v_card_reveal(p):
    err = _age_turn(p)
    if err:
        return err
    if p.get("action") not in ACTIONS:
        return "action must be BUILD, WONDER_STAGE or DISCARD"
    if not isinstance(p.get("nonce"), str) or not HEX64.match(p["nonce"]):
        return "nonce must be 64 lowercase hex chars"
    if p["action"] == "BUILD" and not isinstance(p.get("card_id"), str):
        return "card_id is required when action == BUILD"


def v_hand_pass(p):
    err = _age_turn(p)
    if err:
        return err
    cards = p.get("cards")
    if not isinstance(cards, list) or not all(isinstance(c, str) for c in cards):
        return "cards must be a list of card_id strings"
    expected = 0 if p["turn"] == 6 else 7 - p["turn"]
    if len(cards) != expected:
        return f"turn {p['turn']} HAND_PASS must carry {expected} cards, got {len(cards)}"


def v_error(p):
    if p.get("code") not in ERROR_CODES:
        return "unknown error code"
    if not _int(p.get("offending_peer")):
        return "offending_peer must be a non-negative int"
    if not isinstance(p.get("detail", ""), str):
        return "detail must be a string"
    inc = p.get("incident_id")
    if inc is not None and (not isinstance(inc, str) or not HEX16.match(inc)):
        return "incident_id must be 16 lowercase hex chars"


def v_ping(p):
    if not _int(p.get("sent_at_ms")):
        return "sent_at_ms must be a non-negative int"


def v_pong(p):
    if not _int(p.get("echo_sent_at_ms")):
        return "echo_sent_at_ms must be a non-negative int"


def v_disconnect(p):
    if p.get("reason") not in DISCONNECT_REASONS:
        return "unknown disconnect reason"


VALIDATORS = {
    SEED_COMMIT: v_seed_commit, SEED_REVEAL: v_seed_reveal, RING_CONFIRM: v_ring_confirm,
    CARD_COMMIT: v_card_commit, CARD_REVEAL: v_card_reveal, HAND_PASS: v_hand_pass,
    ERROR: v_error, PING: v_ping, PONG: v_pong, DISCONNECT: v_disconnect,
}


def validate(msg_type, payload):
    if not isinstance(payload, dict):
        return "payload is not a JSON object"
    fn = VALIDATORS.get(msg_type)
    return fn(payload) if fn else None


# Disconnection

class DisconnectManager:
    INCIDENT_LIFETIME = 6 * T_RESOURCE_TIMEOUT

    def __init__(self, membership, net, clock, log, on_abort=None, on_rto=None):
        self.m = membership
        self.net = net
        self.clock = clock
        self.log = log
        self.on_abort = on_abort
        self.on_rto = on_rto              # fn(peer_id, rto_seconds) for the ARQ layer
        self.incidents = {}
        self.error_log = []        
        self.srtt, self.rttvar, self.rto = {}, {}, {}
        self.outstanding_pings = {}       
        self.last_ping = {}
        self.last_pong = {}             
        self.m.listeners.append(self._on_member_change)

    def now_ms(self):
        return int(self.clock() * 1000)

    # =================== ERROR (11.2) ===================
    def report(self, code, offending_pid, detail, incident_id=None):
        payload = {
            "code": code,
            "offending_peer": self.m.label(offending_pid),
            "offending_peer_id": offending_pid,
            "detail": detail,
        }
        if incident_id is not None:
            payload["incident_id"] = incident_id
        self.error_log.append(("SENT", self.clock(), self.m.my_id, payload))
        self.log("ERROR-OUT", f"{code} about peer {offending_pid}: {detail}"
                 + (f" [incident {incident_id}]" if incident_id else ""))
        self.net.broadcast(ERROR, payload)

    def _resolve_offender(self, p):
        pid = p.get("offending_peer_id")
        if isinstance(pid, int) and pid in self.m.all_ids:
            return pid
        if self.m.ring:
            return self.m.peer_at_seat(p["offending_peer"])
        return p["offending_peer"]

    def on_error(self, sender, p):
        """Handle a received ERROR. Never raises: a bad ERROR is just logged."""
        try:
            offender = self._resolve_offender(p)
        except Exception:
            offender = None
        self.error_log.append(("RECV", self.clock(), sender, p))
        self.log("ERROR-IN", f"from peer {sender}: {p.get('code')} about peer {offender}: "
                             f"{p.get('detail', '')}"
                 + (f" [incident {p['incident_id']}]" if p.get("incident_id") else ""))
        if p.get("code") == "TIMEOUT" and p.get("incident_id") and offender is not None:
            self._timeout_report(sender, offender, p["incident_id"])

    # consensus
    def start_incident(self, offender, detail):
        """Call this when a private/directed exchange with `offender` timed out."""
        if offender == self.m.my_id or not self.m.is_live(offender):
            return None
        for iid, inc in self.incidents.items():          # one open incident per offender
            if inc["offender"] == offender and not inc["done"]:
                return iid
        iid = secrets.token_hex(8)
        now = self.clock()
        self.incidents[iid] = {"offender": offender, "reporters": set(), "verdict": "silent",
                               "pings": 0, "deadline": None, "probe_ms": None,
                               "created": now, "done": False, "echoed": True}
        self.log("CONSENSUS", f"opening incident {iid} against peer {offender}: {detail}")
        self.report("TIMEOUT", offender, detail, iid)
        self._check(iid)
        return iid

    def on_channel_failed(self, pid):
        """ARQ layer calls this when RETRY_MAX is hit on our channel to pid (6.3)."""
        self.log("CONSENSUS", f"my channel to peer {pid} hit RETRY_MAX; not marking it "
                              f"DISCONNECTED on my own, asking the mesh")
        return self.start_incident(pid, "RETRY_MAX exceeded on my channel")

    def _timeout_report(self, sender, offender, iid):
        if offender == self.m.my_id:
            self.log("CONSENSUS", f"peer {sender} thinks I am unresponsive (incident {iid}); "
                                  f"my PONGs to the other peers will refute it")
            return
        if sender == offender:
            return
        if not self.m.is_live(offender):
            if offender in self.m.reasons and iid not in self.incidents:
                self.incidents[iid] = {"offender": offender, "reporters": {sender},
                                       "verdict": "silent", "pings": 0, "deadline": None,
                                       "probe_ms": None, "created": self.clock(),
                                       "done": True, "echoed": True}
                self.report("TIMEOUT", offender,
                            f"corroborated: already DISCONNECTED here ({self.m.reasons[offender]})",
                            iid)
            return
        inc = self.incidents.get(iid)
        if inc is None:
            inc = {"offender": offender, "reporters": set(), "verdict": "testing",
                   "pings": 0, "deadline": None, "probe_ms": None,
                   "created": self.clock(), "done": False, "echoed": False}
            self.incidents[iid] = inc
            self.log("CONSENSUS", f"incident {iid}: peer {sender} reports peer {offender} silent; "
                                  f"testing my own channel with PING")
            self._probe(iid)
        elif inc["offender"] != offender:
            self.log("CONSENSUS", f"incident {iid}: report names a different peer, ignored")
            return
        inc["reporters"].add(sender)
        self._check(iid)

    def _probe(self, iid):
        inc = self.incidents[iid]
        ms = self._send_ping(inc["offender"])
        if inc["probe_ms"] is None:
            inc["probe_ms"] = ms
        inc["pings"] += 1
        inc["deadline"] = self.clock() + T_RESOURCE_TIMEOUT

    def _suspects(self, except_pid):
        """Peers that are themselves suspected dead don't have to vouch for anyone."""
        return {inc["offender"] for inc in self.incidents.values()
                if not inc["done"] and inc["verdict"] == "silent" and inc["reporters"]
                and inc["offender"] != except_pid}

    def _check(self, iid):
        inc = self.incidents.get(iid)
        if inc is None or inc["done"] or inc["verdict"] != "silent":
            return
        needed = set(self.m.others()) - {inc["offender"]} - self._suspects(inc["offender"])
        missing = needed - inc["reporters"]
        if missing:
            self.log("CONSENSUS", f"incident {iid}: still need corroboration from {sorted(missing)}")
            return
        inc["done"] = True
        self.log("CONSENSUS", f"incident {iid}: every live peer corroborated "
                              f"({sorted(inc['reporters'])}) -> peer {inc['offender']} DISCONNECTED")
        self.declare_disconnected(inc["offender"], "TIMEOUT")
        for other in list(self.incidents):      # may unblock an incident that waited on it
            self._check(other)

    # PING
    def _send_ping(self, pid):
        ms = self.now_ms()
        self.outstanding_pings[(pid, ms)] = self.clock()
        self.last_ping[pid] = self.clock()
        self.net.send(pid, PING, {"sent_at_ms": ms}, reliable=False)
        return ms

    def on_ping(self, sender, p):
        self.net.send(sender, PONG, {"echo_sent_at_ms": p["sent_at_ms"]}, reliable=False)

    def on_pong(self, sender, p):
        echo = p["echo_sent_at_ms"]
        self.last_pong[sender] = self.clock()
        sent = self.outstanding_pings.pop((sender, echo), None)
        if sent is not None:
            self._update_rtt(sender, self.clock() - sent)
        for iid, inc in self.incidents.items():
            if (inc["offender"] == sender and inc["verdict"] == "testing"
                    and inc["probe_ms"] is not None and echo >= inc["probe_ms"]):
                inc["verdict"] = "alive"
                self.log("CONSENSUS", f"incident {iid}: peer {sender} answered my PING, "
                                      f"so I will NOT corroborate")

    def _update_rtt(self, pid, rtt):
        # RFC 6298-style estimator
        if pid not in self.srtt:
            self.srtt[pid], self.rttvar[pid] = rtt, rtt / 2
        else:
            self.rttvar[pid] = 0.75 * self.rttvar[pid] + 0.25 * abs(self.srtt[pid] - rtt)
            self.srtt[pid] = 0.875 * self.srtt[pid] + 0.125 * rtt
        rto = min(RTO_MAX, max(0.05, self.srtt[pid] + 4 * self.rttvar[pid]))
        self.rto[pid] = rto
        if self.on_rto:
            self.on_rto(pid, rto)

    def rto_for(self, pid):
        return self.rto.get(pid, RTO_INIT)

    # DISCONNECT
    def declare_disconnected(self, pid, reason):
        if self.m.mark_disconnected(pid, reason):
            # "peer"/"peer_id" are extension fields naming who was dropped (PROTOCOL_NOTES.md)
            self.net.broadcast(DISCONNECT, {"reason": reason, "peer": self.m.label(pid),
                                            "peer_id": pid}, reliable=False)

    def on_disconnect(self, sender, p):
        target = p.get("peer_id")
        if target is None or target == sender:
            # the sender is telling us it is leaving
            self.log("DISCONNECT-IN", f"peer {sender} is leaving: {p['reason']}")
            self.m.mark_disconnected(sender, p["reason"])
        else:
            self.log("DISCONNECT-IN", f"peer {sender} says peer {target} is disconnected "
                                      f"({p['reason']}); noted, not acting on it alone")

    def leave(self):
        self.net.broadcast(DISCONNECT, {"reason": "USER_QUIT"}, reliable=False)

    def _on_member_change(self, pid, reason):
        for iid, inc in list(self.incidents.items()):
            if inc["offender"] == pid:
                if not inc["done"] and not inc["echoed"] and inc["verdict"] != "alive":
                    inc["echoed"] = True
                    self.report("TIMEOUT", pid, f"corroborated: now DISCONNECTED here ({reason})", iid)
                inc["done"] = True
        for iid in list(self.incidents):
            self._check(iid)         
        if not self.m.has_quorum() and not self.m.aborted:
            self.abort()

    def abort(self):
        self.m.aborted = True
        self.log("ABORT", f"only {len(self.m.live)} live peers left (< min_players); "
                          f"broadcasting DISCONNECT QUORUM_LOST and halting")
        self.net.broadcast(DISCONNECT, {"reason": "QUORUM_LOST"}, reliable=False)
        if self.on_abort:
            self.on_abort()

    # timers
    def tick(self):
        now = self.clock()
        for pid in self.m.others():
            if now - self.last_ping.get(pid, -1e9) >= T_PING_INTERVAL:
                self._send_ping(pid)
            # watchdog: a channel that has gone quiet is treated like RETRY_MAX (6.3):
            heard = self.last_pong.setdefault(pid, now)
            if now - heard > 3 * T_PING_INTERVAL:
                self.last_pong[pid] = now          # don't re-open every tick
                self.start_incident(pid, f"no PONG for {3 * T_PING_INTERVAL}s")
        for iid, inc in list(self.incidents.items()):
            if inc["done"]:
                continue
            if inc["verdict"] == "testing" and now >= inc["deadline"]:
                if inc["pings"] < 2:
                    self.log("CONSENSUS", f"incident {iid}: no PONG yet, re-sending PING once")
                    self._probe(iid)
                else:
                    inc["verdict"] = "silent"
                    inc["echoed"] = True
                    self.log("CONSENSUS", f"incident {iid}: my own channel to peer "
                                          f"{inc['offender']} is silent too -> corroborating")
                    self.report("TIMEOUT", inc["offender"],
                                "corroborated: no PONG after 2 PINGs", iid)
                    self._check(iid)
            if not inc["done"] and now - inc["created"] > self.INCIDENT_LIFETIME:
                inc["done"] = True
                self.log("CONSENSUS", f"incident {iid} against peer {inc['offender']} closed "
                                      f"without consensus; peer stays connected")
        # forget pings that will never be answered
        for key, t in list(self.outstanding_pings.items()):
            if now - t > 30:
                del self.outstanding_pings[key]



from constants import (
    MIN_PLAYERS,
    SEED_COMMIT, SEED_REVEAL, RING_CONFIRM, CARD_COMMIT, CARD_REVEAL,
    HAND_PASS, ERROR, PING, PONG, DISCONNECT,
    T_RESOURCE_TIMEOUT, T_PING_INTERVAL, RTO_INIT, RTO_MAX,
)


# Membership: who is still live, and who sits in which seat.


class Membership:
    def __init__(self, my_id, peer_ids, log):
        self.my_id = my_id
        self.all_ids = sorted(peer_ids)           # manifest peer_ids, 1..k
        self.live = set(peer_ids)
        self.reasons = {}                          # peer_id -> disconnect reason
        self.ring = []                             # peer_ids in Seat order (set after 7.6)
        self.seat_of = {}
        self.listeners = []                        # fn(peer_id, reason)
        self.aborted = False
        self.log = log

    # ring
    def set_ring(self, ring_peer_ids):
        self.ring = list(ring_peer_ids)
        self.seat_of = {pid: seat for seat, pid in enumerate(self.ring)}

    def seat(self, pid):
        return self.seat_of.get(pid)

    def peer_at_seat(self, seat):
        if 0 <= seat < len(self.ring):
            return self.ring[seat]
        return None

    def label(self, pid):
        """How a peer is named in ERROR.offending_peer: its seat once seats exist."""
        s = self.seat(pid)
        return s if s is not None else pid

    def _walk(self, pid, step):
        if pid not in self.seat_of:
            return None
        k = len(self.ring)
        pos = self.seat_of[pid]
        for off in range(1, k):
            cand = self.ring[(pos + step * off) % k]
            if cand in self.live:
                return cand if cand != pid else None
        return None

    def left_of(self, pid):
        """Left Neighbor = Seat (i-1 mod k), skipping disconnected seats (11.3)."""
        return self._walk(pid, -1)

    def right_of(self, pid):
        return self._walk(pid, +1)

    # liveness
    def is_live(self, pid):
        return pid in self.live

    def others(self):
        return sorted(p for p in self.live if p != self.my_id)

    def has_quorum(self):
        return len(self.live) >= MIN_PLAYERS

    def mark_disconnected(self, pid, reason):
        """Returns True if this call newly removed the peer."""
        if pid not in self.live:
            return False
        self.live.discard(pid)
        self.reasons[pid] = reason
        self.log("MEMBERSHIP", f"peer {pid} (seat {self.seat(pid)}) DISCONNECTED: {reason}. "
                               f"live now = {sorted(self.live)}")
        for fn in list(self.listeners):
            fn(pid, reason)
        return True


# Send helper. transport.send(peer_id, type, payload, reliable) is all we need.
# Broadcast = one send to every live peer.

class Net:
    def __init__(self, transport, membership):
        self.transport = transport
        self.m = membership

    def send(self, pid, msg_type, payload, reliable=True):
        self.transport.send(pid, msg_type, payload, reliable)

    def broadcast(self, msg_type, payload, reliable=True):
        for pid in self.m.others():
            self.transport.send(pid, msg_type, payload, reliable)



# Payload checks. A bad payload -> ERROR MALFORMED_MESSAGE.


HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX16 = re.compile(r"^[0-9a-f]{16}$")
ACTIONS = ("BUILD", "WONDER_STAGE", "DISCARD")
ERROR_CODES = ("COMMITMENT_MISMATCH", "RING_MISMATCH", "AGE_MISMATCH", "SCORE_MISMATCH",
               "MALFORMED_MESSAGE", "OUT_OF_PHASE", "TIMEOUT")
DISCONNECT_REASONS = ("USER_QUIT", "QUORUM_LOST", "PROTOCOL_VIOLATION", "TIMEOUT")


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _age_turn(p):
    if not (_int(p.get("age")) and 1 <= p["age"] <= 3):
        return "age must be 1..3"
    if not (_int(p.get("turn")) and 1 <= p["turn"] <= 6):
        return "turn must be 1..6"
    return None


def v_seed_commit(p):
    if not isinstance(p.get("commitment"), str) or not HEX64.match(p["commitment"]):
        return "commitment must be 64 lowercase hex chars"


def v_seed_reveal(p):
    if not isinstance(p.get("nonce"), str) or not HEX64.match(p["nonce"]):
        return "nonce must be 64 lowercase hex chars"


def v_ring_confirm(p):
    if not _int(p.get("seat")):
        return "seat must be a non-negative int"
    if not isinstance(p.get("wonder_board"), str):
        return "wonder_board must be a string"
    if p.get("wonder_side") not in ("A", "B"):
        return "wonder_side must be A or B"


def v_card_commit(p):
    return _age_turn(p) or v_seed_commit(p)


def v_card_reveal(p):
    err = _age_turn(p)
    if err:
        return err
    if p.get("action") not in ACTIONS:
        return "action must be BUILD, WONDER_STAGE or DISCARD"
    if not isinstance(p.get("nonce"), str) or not HEX64.match(p["nonce"]):
        return "nonce must be 64 lowercase hex chars"
    if p["action"] == "BUILD" and not isinstance(p.get("card_id"), str):
        return "card_id is required when action == BUILD"


def v_hand_pass(p):
    err = _age_turn(p)
    if err:
        return err
    cards = p.get("cards")
    if not isinstance(cards, list) or not all(isinstance(c, str) for c in cards):
        return "cards must be a list of card_id strings"
    expected = 0 if p["turn"] == 6 else 7 - p["turn"]
    if len(cards) != expected:
        return f"turn {p['turn']} HAND_PASS must carry {expected} cards, got {len(cards)}"


def v_error(p):
    if p.get("code") not in ERROR_CODES:
        return "unknown error code"
    if not _int(p.get("offending_peer")):
        return "offending_peer must be a non-negative int"
    if not isinstance(p.get("detail", ""), str):
        return "detail must be a string"
    inc = p.get("incident_id")
    if inc is not None and (not isinstance(inc, str) or not HEX16.match(inc)):
        return "incident_id must be 16 lowercase hex chars"


def v_ping(p):
    if not _int(p.get("sent_at_ms")):
        return "sent_at_ms must be a non-negative int"


def v_pong(p):
    if not _int(p.get("echo_sent_at_ms")):
        return "echo_sent_at_ms must be a non-negative int"


def v_disconnect(p):
    if p.get("reason") not in DISCONNECT_REASONS:
        return "unknown disconnect reason"


VALIDATORS = {
    SEED_COMMIT: v_seed_commit, SEED_REVEAL: v_seed_reveal, RING_CONFIRM: v_ring_confirm,
    CARD_COMMIT: v_card_commit, CARD_REVEAL: v_card_reveal, HAND_PASS: v_hand_pass,
    ERROR: v_error, PING: v_ping, PONG: v_pong, DISCONNECT: v_disconnect,
}


def validate(msg_type, payload):
    if not isinstance(payload, dict):
        return "payload is not a JSON object"
    fn = VALIDATORS.get(msg_type)
    return fn(payload) if fn else None


# Disconnection

class DisconnectManager:
    INCIDENT_LIFETIME = 6 * T_RESOURCE_TIMEOUT

    def __init__(self, membership, net, clock, log, on_abort=None, on_rto=None):
        self.m = membership
        self.net = net
        self.clock = clock
        self.log = log
        self.on_abort = on_abort
        self.on_rto = on_rto              # fn(peer_id, rto_seconds) for the ARQ layer
        self.incidents = {}
        self.error_log = []        
        self.srtt, self.rttvar, self.rto = {}, {}, {}
        self.outstanding_pings = {}       
        self.last_ping = {}
        self.last_pong = {}             
        self.m.listeners.append(self._on_member_change)

    def now_ms(self):
        return int(self.clock() * 1000)

    # =================== ERROR (11.2) ===================
    def report(self, code, offending_pid, detail, incident_id=None):
        payload = {
            "code": code,
            "offending_peer": self.m.label(offending_pid),
            "offending_peer_id": offending_pid,
            "detail": detail,
        }
        if incident_id is not None:
            payload["incident_id"] = incident_id
        self.error_log.append(("SENT", self.clock(), self.m.my_id, payload))
        self.log("ERROR-OUT", f"{code} about peer {offending_pid}: {detail}"
                 + (f" [incident {incident_id}]" if incident_id else ""))
        self.net.broadcast(ERROR, payload)

    def _resolve_offender(self, p):
        pid = p.get("offending_peer_id")
        if isinstance(pid, int) and pid in self.m.all_ids:
            return pid
        if self.m.ring:
            return self.m.peer_at_seat(p["offending_peer"])
        return p["offending_peer"]

    def on_error(self, sender, p):
        """Handle a received ERROR. Never raises: a bad ERROR is just logged."""
        try:
            offender = self._resolve_offender(p)
        except Exception:
            offender = None
        self.error_log.append(("RECV", self.clock(), sender, p))
        self.log("ERROR-IN", f"from peer {sender}: {p.get('code')} about peer {offender}: "
                             f"{p.get('detail', '')}"
                 + (f" [incident {p['incident_id']}]" if p.get("incident_id") else ""))
        if p.get("code") == "TIMEOUT" and p.get("incident_id") and offender is not None:
            self._timeout_report(sender, offender, p["incident_id"])

    # consensus
    def start_incident(self, offender, detail):
        """Call this when a private/directed exchange with `offender` timed out."""
        if offender == self.m.my_id or not self.m.is_live(offender):
            return None
        for iid, inc in self.incidents.items():          # one open incident per offender
            if inc["offender"] == offender and not inc["done"]:
                return iid
        iid = secrets.token_hex(8)
        now = self.clock()
        self.incidents[iid] = {"offender": offender, "reporters": set(), "verdict": "silent",
                               "pings": 0, "deadline": None, "probe_ms": None,
                               "created": now, "done": False, "echoed": True}
        self.log("CONSENSUS", f"opening incident {iid} against peer {offender}: {detail}")
        self.report("TIMEOUT", offender, detail, iid)
        self._check(iid)
        return iid

    def on_channel_failed(self, pid):
        """ARQ layer calls this when RETRY_MAX is hit on our channel to pid (6.3)."""
        self.log("CONSENSUS", f"my channel to peer {pid} hit RETRY_MAX; not marking it "
                              f"DISCONNECTED on my own, asking the mesh")
        return self.start_incident(pid, "RETRY_MAX exceeded on my channel")

    def _timeout_report(self, sender, offender, iid):
        if offender == self.m.my_id:
            self.log("CONSENSUS", f"peer {sender} thinks I am unresponsive (incident {iid}); "
                                  f"my PONGs to the other peers will refute it")
            return
        if sender == offender:
            return
        if not self.m.is_live(offender):
            if offender in self.m.reasons and iid not in self.incidents:
                self.incidents[iid] = {"offender": offender, "reporters": {sender},
                                       "verdict": "silent", "pings": 0, "deadline": None,
                                       "probe_ms": None, "created": self.clock(),
                                       "done": True, "echoed": True}
                self.report("TIMEOUT", offender,
                            f"corroborated: already DISCONNECTED here ({self.m.reasons[offender]})",
                            iid)
            return
        inc = self.incidents.get(iid)
        if inc is None:
            inc = {"offender": offender, "reporters": set(), "verdict": "testing",
                   "pings": 0, "deadline": None, "probe_ms": None,
                   "created": self.clock(), "done": False, "echoed": False}
            self.incidents[iid] = inc
            self.log("CONSENSUS", f"incident {iid}: peer {sender} reports peer {offender} silent; "
                                  f"testing my own channel with PING")
            self._probe(iid)
        elif inc["offender"] != offender:
            self.log("CONSENSUS", f"incident {iid}: report names a different peer, ignored")
            return
        inc["reporters"].add(sender)
        self._check(iid)

    def _probe(self, iid):
        inc = self.incidents[iid]
        ms = self._send_ping(inc["offender"])
        if inc["probe_ms"] is None:
            inc["probe_ms"] = ms
        inc["pings"] += 1
        inc["deadline"] = self.clock() + T_RESOURCE_TIMEOUT

    def _suspects(self, except_pid):
        """Peers that are themselves suspected dead don't have to vouch for anyone."""
        return {inc["offender"] for inc in self.incidents.values()
                if not inc["done"] and inc["verdict"] == "silent" and inc["reporters"]
                and inc["offender"] != except_pid}

    def _check(self, iid):
        inc = self.incidents.get(iid)
        if inc is None or inc["done"] or inc["verdict"] != "silent":
            return
        needed = set(self.m.others()) - {inc["offender"]} - self._suspects(inc["offender"])
        missing = needed - inc["reporters"]
        if missing:
            self.log("CONSENSUS", f"incident {iid}: still need corroboration from {sorted(missing)}")
            return
        inc["done"] = True
        self.log("CONSENSUS", f"incident {iid}: every live peer corroborated "
                              f"({sorted(inc['reporters'])}) -> peer {inc['offender']} DISCONNECTED")
        self.declare_disconnected(inc["offender"], "TIMEOUT")
        for other in list(self.incidents):      # may unblock an incident that waited on it
            self._check(other)

    # PING
    def _send_ping(self, pid):
        ms = self.now_ms()
        self.outstanding_pings[(pid, ms)] = self.clock()
        self.last_ping[pid] = self.clock()
        self.net.send(pid, PING, {"sent_at_ms": ms}, reliable=False)
        return ms

    def on_ping(self, sender, p):
        self.net.send(sender, PONG, {"echo_sent_at_ms": p["sent_at_ms"]}, reliable=False)

    def on_pong(self, sender, p):
        echo = p["echo_sent_at_ms"]
        self.last_pong[sender] = self.clock()
        sent = self.outstanding_pings.pop((sender, echo), None)
        if sent is not None:
            self._update_rtt(sender, self.clock() - sent)
        for iid, inc in self.incidents.items():
            if (inc["offender"] == sender and inc["verdict"] == "testing"
                    and inc["probe_ms"] is not None and echo >= inc["probe_ms"]):
                inc["verdict"] = "alive"
                self.log("CONSENSUS", f"incident {iid}: peer {sender} answered my PING, "
                                      f"so I will NOT corroborate")

    def _update_rtt(self, pid, rtt):
        # RFC 6298-style estimator
        if pid not in self.srtt:
            self.srtt[pid], self.rttvar[pid] = rtt, rtt / 2
        else:
            self.rttvar[pid] = 0.75 * self.rttvar[pid] + 0.25 * abs(self.srtt[pid] - rtt)
            self.srtt[pid] = 0.875 * self.srtt[pid] + 0.125 * rtt
        rto = min(RTO_MAX, max(0.05, self.srtt[pid] + 4 * self.rttvar[pid]))
        self.rto[pid] = rto
        if self.on_rto:
            self.on_rto(pid, rto)

    def rto_for(self, pid):
        return self.rto.get(pid, RTO_INIT)

    # DISCONNECT
    def declare_disconnected(self, pid, reason):
        if self.m.mark_disconnected(pid, reason):
            # "peer"/"peer_id" are extension fields naming who was dropped (PROTOCOL_NOTES.md)
            self.net.broadcast(DISCONNECT, {"reason": reason, "peer": self.m.label(pid),
                                            "peer_id": pid}, reliable=False)

    def on_disconnect(self, sender, p):
        target = p.get("peer_id")
        if target is None or target == sender:
            # the sender is telling us it is leaving
            self.log("DISCONNECT-IN", f"peer {sender} is leaving: {p['reason']}")
            self.m.mark_disconnected(sender, p["reason"])
        else:
            self.log("DISCONNECT-IN", f"peer {sender} says peer {target} is disconnected "
                                      f"({p['reason']}); noted, not acting on it alone")

    def leave(self):
        self.net.broadcast(DISCONNECT, {"reason": "USER_QUIT"}, reliable=False)

    def _on_member_change(self, pid, reason):
        for iid, inc in list(self.incidents.items()):
            if inc["offender"] == pid:
                if not inc["done"] and not inc["echoed"] and inc["verdict"] != "alive":
                    inc["echoed"] = True
                    self.report("TIMEOUT", pid, f"corroborated: now DISCONNECTED here ({reason})", iid)
                inc["done"] = True
        for iid in list(self.incidents):
            self._check(iid)         
        if not self.m.has_quorum() and not self.m.aborted:
            self.abort()

    def abort(self):
        self.m.aborted = True
        self.log("ABORT", f"only {len(self.m.live)} live peers left (< min_players); "
                          f"broadcasting DISCONNECT QUORUM_LOST and halting")
        self.net.broadcast(DISCONNECT, {"reason": "QUORUM_LOST"}, reliable=False)
        if self.on_abort:
            self.on_abort()

    # timers
    def tick(self):
        now = self.clock()
        for pid in self.m.others():
            if now - self.last_ping.get(pid, -1e9) >= T_PING_INTERVAL:
                self._send_ping(pid)
            # watchdog: a channel that has gone quiet is treated like RETRY_MAX (6.3):
            heard = self.last_pong.setdefault(pid, now)
            if now - heard > 3 * T_PING_INTERVAL:
                self.last_pong[pid] = now          # don't re-open every tick
                self.start_incident(pid, f"no PONG for {3 * T_PING_INTERVAL}s")
        for iid, inc in list(self.incidents.items()):
            if inc["done"]:
                continue
            if inc["verdict"] == "testing" and now >= inc["deadline"]:
                if inc["pings"] < 2:
                    self.log("CONSENSUS", f"incident {iid}: no PONG yet, re-sending PING once")
                    self._probe(iid)
                else:
                    inc["verdict"] = "silent"
                    inc["echoed"] = True
                    self.log("CONSENSUS", f"incident {iid}: my own channel to peer "
                                          f"{inc['offender']} is silent too -> corroborating")
                    self.report("TIMEOUT", inc["offender"],
                                "corroborated: no PONG after 2 PINGs", iid)
                    self._check(iid)
            if not inc["done"] and now - inc["created"] > self.INCIDENT_LIFETIME:
                inc["done"] = True
                self.log("CONSENSUS", f"incident {iid} against peer {inc['offender']} closed "
                                      f"without consensus; peer stays connected")
        # forget pings that will never be answered
        for key, t in list(self.outstanding_pings.items()):
            if now - t > 30:
                del self.outstanding_pings[key]

