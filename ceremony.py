# ceremony.py - Randomness Ceremony & Ring/Wonder/Guild/deck derivation (RFC 7.6)
# Sections: PRNG (ChaCha20) | card tables | the ceremony itself
import struct
import hashlib
import secrets
from constants import SEED_COMMIT, SEED_REVEAL, RING_CONFIRM, T_SEED_TIMEOUT



_MASK = 0xFFFFFFFF


def _rotl(v, c):
    return ((v << c) & _MASK) | (v >> (32 - c))


def _quarter_round(s, a, b, c, d):
    s[a] = (s[a] + s[b]) & _MASK; s[d] = _rotl(s[d] ^ s[a], 16)
    s[c] = (s[c] + s[d]) & _MASK; s[b] = _rotl(s[b] ^ s[c], 12)
    s[a] = (s[a] + s[b]) & _MASK; s[d] = _rotl(s[d] ^ s[a], 8)
    s[c] = (s[c] + s[d]) & _MASK; s[b] = _rotl(s[b] ^ s[c], 7)


def chacha20_block(key, counter, nonce):
    """One 64-byte ChaCha20 block (RFC 8439 Section 2.3)."""
    if len(key) != 32 or len(nonce) != 12:
        raise ValueError("ChaCha20 needs a 32-byte key and a 12-byte nonce")
    state = [0x61707865, 0x3320646E, 0x79622D32, 0x6B206574]
    state += list(struct.unpack("<8I", key))
    state += [counter & _MASK]
    state += list(struct.unpack("<3I", nonce))
    work = state[:]
    for _ in range(10):  # 20 rounds = 10 double rounds
        _quarter_round(work, 0, 4, 8, 12)
        _quarter_round(work, 1, 5, 9, 13)
        _quarter_round(work, 2, 6, 10, 14)
        _quarter_round(work, 3, 7, 11, 15)
        _quarter_round(work, 0, 5, 10, 15)
        _quarter_round(work, 1, 6, 11, 12)
        _quarter_round(work, 2, 7, 8, 13)
        _quarter_round(work, 3, 4, 9, 14)
    out = [(work[i] + state[i]) & _MASK for i in range(16)]
    return struct.pack("<16I", *out)


class ChaChaRNG:
    """Deterministic random numbers from a ChaCha20 keystream."""

    def __init__(self, key, nonce, counter=0):
        self.key = key
        self.nonce = nonce
        self.counter = counter
        self.buffer = b""

    def next_bytes(self, n):
        while len(self.buffer) < n:
            self.buffer += chacha20_block(self.key, self.counter, self.nonce)
            self.counter += 1
        out, self.buffer = self.buffer[:n], self.buffer[n:]
        return out

    def next_u32(self):
        return struct.unpack("<I", self.next_bytes(4))[0]

    def below(self, n):
        """Uniform integer in [0, n) using rejection sampling."""
        if n <= 0:
            raise ValueError("n must be positive")
        limit = (1 << 32) - ((1 << 32) % n)
        while True:
            r = self.next_u32()
            if r < limit:
                return r % n

    def shuffle(self, items):
        """Fisher-Yates shuffle, returns a new list."""
        items = list(items)
        for i in range(len(items) - 1, 0, -1):
            j = self.below(i + 1)
            items[i], items[j] = items[j], items[i]
        return items


def age_rng(seed, age):
    return ChaChaRNG(seed, bytes(11) + bytes([age]))


# Card tables. Names must match the official card database exactly.
# "Lumber Yard": [3, 4] = 1 copy with 3 players, 2 copies with 4+.


AGE1_CARDS = {
    # brown
    "Lumber Yard": [3, 4], "Stone Pit": [3, 5], "Clay Pool": [3, 5],
    "Ore Vein": [3, 4], "Tree Farm": [6], "Excavation": [4],
    "Clay Pit": [3], "Timber Yard": [3], "Forest Cave": [5], "Mine": [6],
    # grey
    "Loom": [3, 6], "Glassworks": [3, 6], "Press": [3, 6],
    # blue
    "Pawnshop": [4, 7], "Baths": [3, 7], "Altar": [3, 5], "Theater": [3, 6],
    # yellow
    "Tavern": [4, 5, 7], "East Trading Post": [3, 7],
    "West Trading Post": [3, 7], "Marketplace": [3, 6],
    # red
    "Stockade": [3, 7], "Barracks": [3, 5], "Guard Tower": [3, 4],
    # green
    "Apothecary": [3, 5], "Workshop": [3, 7], "Scriptorium": [3, 4],
}

AGE2_CARDS = {
    # brown
    "Sawmill": [3, 4], "Quarry": [3, 4], "Brickyard": [3, 4], "Foundry": [3, 4],
    # grey
    "Loom": [3, 5], "Glassworks": [3, 5], "Press": [3, 5],
    # blue
    "Aqueduct": [3, 7], "Temple": [3, 6], "Statue": [3, 7], "Courthouse": [3, 5],
    # yellow
    "Forum": [3, 6, 7], "Caravansery": [3, 5, 6], "Vineyard": [3, 6], "Bazar": [4, 7],
    # red
    "Walls": [3, 7], "Training Ground": [4, 6, 7], "Stables": [3, 5],
    "Archery Range": [3, 6],
    # green
    "Dispensary": [3, 4], "Laboratory": [3, 5], "Library": [3, 6], "School": [3, 7],
}

AGE3_CARDS = {  # guilds are added separately (k + 2 of them)
    # blue
    "Pantheon": [3, 6], "Gardens": [3, 4], "Town Hall": [3, 5, 6],
    "Palace": [3, 7], "Senate": [3, 5],
    # yellow
    "Haven": [3, 4], "Lighthouse": [3, 6], "Chamber of Commerce": [4, 6],
    "Arena": [3, 5, 7],
    # red
    "Fortifications": [3, 7], "Circus": [4, 5, 6], "Arsenal": [3, 4, 7],
    "Siege Workshop": [3, 5],
    # green
    "Lodge": [3, 6], "Observatory": [3, 7], "University": [3, 4],
    "Academy": [3, 7], "Study": [3, 5],
}

GUILDS = [
    "Workers Guild", "Craftsmens Guild", "Traders Guild", "Philosophers Guild",
    "Spies Guild", "Strategists Guild", "Shipowners Guild", "Scientists Guild",
    "Magistrates Guild", "Builders Guild",
]

WONDER_BOARDS = [
    "Alexandria", "Babylon", "Ephesos", "Gizah", "Halikarnassos", "Olympia", "Rhodos",
]

AGE_TABLES = {1: AGE1_CARDS, 2: AGE2_CARDS, 3: AGE3_CARDS}

HAND_SIZE = 7
TURNS_PER_AGE = 6


def base_deck(age, k, guilds=()):
    """Unshuffled deck for this Age and player count, in canonical (sorted) order."""
    deck = []
    for name, counts in AGE_TABLES[age].items():
        deck += [name] * sum(1 for c in counts if c <= k)
    if age == 3:
        deck += list(guilds)
    return sorted(deck)


def card_names_for_age(age):
    names = set(AGE_TABLES[age])
    if age == 3:
        names |= set(GUILDS)
    return names


# The ceremony (RFC 7.6):
#   1. SEED_COMMIT: broadcast SHA256(my nonce), wait for everyone's
#   2. SEED_REVEAL: broadcast my nonce, check each one against its commit
#   3. seed = SHA256(all nonces) -> ring, boards, guilds, decks
#   4. RING_CONFIRM: check everyone derived the same thing
# Missing a barrier or a bad reveal = dropped 

def sha256(b):
    return hashlib.sha256(b).digest()


# pure derivation functions
def combine_seed(nonces_by_pid):
    """seed = SHA256(n_1 || n_2 || ... ) in ascending Sender Peer ID order."""
    return sha256(b"".join(nonces_by_pid[pid] for pid in sorted(nonces_by_pid)))


def derive_ring(seed, peer_ids):
    """Sort live peers by SHA256(seed || peer_id as one unsigned byte)."""
    return sorted(peer_ids, key=lambda pid: sha256(seed + bytes([pid])))


def derive_boards(seed, k, use_both_sides=False):
    """First k boards by SHA256(seed || board_name); list index = seat."""
    order = sorted(WONDER_BOARDS, key=lambda b: sha256(seed + b.encode("utf-8")))[:k]
    out = []
    for b in order:
        side = "A"
        if use_both_sides:
            side = "B" if sha256(seed + b.encode("utf-8") + b"side")[-1] & 1 else "A"
        out.append((b, side))
    return out


def derive_guilds(seed, k):
    return sorted(GUILDS, key=lambda g: sha256(seed + g.encode("utf-8")))[:k + 2]


def derive_decks(seed, k, guilds):
    """Shuffled Age I/II/III decks; Age III includes the selected guilds."""
    return {age: age_rng(seed, age).shuffle(base_deck(age, k, guilds if age == 3 else ()))
            for age in (1, 2, 3)}


def derive_layout(seed, live_peer_ids, use_both_sides=False):
    ring = derive_ring(seed, live_peer_ids)
    k = len(ring)
    boards = derive_boards(seed, k, use_both_sides)
    guilds = derive_guilds(seed, k)
    return {
        "seed": seed,
        "ring": ring,                                     # peer_ids in seat order
        "seat_of": {pid: s for s, pid in enumerate(ring)},
        "boards": {pid: boards[s] for s, pid in enumerate(ring)},
        "guilds": guilds,
        "decks": derive_decks(seed, k, guilds),
    }


def deal(layout, age, seat):
    """7.7: slice the shuffled deck into 7-card hands, take mine by seat."""
    return layout["decks"][age][seat * 7:(seat + 1) * 7]


# the networked ceremony 
class SeedCeremony:
    def __init__(self, membership, net, dm, clock, log, use_both_sides=False, on_complete=None):
        self.m = membership
        self.net = net
        self.dm = dm
        self.clock = clock
        self.log = log
        self.use_both_sides = use_both_sides
        self.on_complete = on_complete
        self.phase = "IDLE"
        self.my_nonce = None
        self.commits = {}        # pid -> commitment hex
        self.reveals = {}        # pid -> nonce bytes
        self.confirms = {}       # pid -> payload
        self.layout = None
        self.deadline = None
        self.m.listeners.append(lambda pid, reason: self._recheck())

    # ---- steps ----
    def start(self):
        self.my_nonce = secrets.token_bytes(32)
        commitment = hashlib.sha256(self.my_nonce).hexdigest()
        self.commits[self.m.my_id] = commitment
        self.phase = "COMMIT"
        self.deadline = self.clock() + T_SEED_TIMEOUT
        self.log("SEED", f"generated my 256-bit nonce, broadcasting SEED_COMMIT {commitment[:16]}...")
        self.net.broadcast(SEED_COMMIT, {"commitment": commitment})
        self._recheck()

    def _start_reveal(self):
        self.phase = "REVEAL"
        self.deadline = self.clock() + T_SEED_TIMEOUT
        self.reveals[self.m.my_id] = self.my_nonce
        self.log("SEED", f"have SEED_COMMIT from all live peers {sorted(self.m.live)}; "
                         f"broadcasting SEED_REVEAL")
        self.net.broadcast(SEED_REVEAL, {"nonce": self.my_nonce.hex()})

    def _finish_reveal(self):
        self.phase = "VERIFYING"    # stops the membership listener re-entering this
        # verify every reveal against its commitment
        for pid in sorted(self.m.live):
            if pid == self.m.my_id:
                continue
            nonce = self.reveals.get(pid)
            if nonce is None:
                continue
            if hashlib.sha256(nonce).hexdigest() != self.commits.get(pid):
                self.log("SEED", f"peer {pid}'s SEED_REVEAL does NOT match its SEED_COMMIT")
                self.dm.report("COMMITMENT_MISMATCH", pid,
                               "SEED_REVEAL nonce does not hash to the earlier SEED_COMMIT")
                self.dm.declare_disconnected(pid, "PROTOCOL_VIOLATION")
        if self.m.aborted:
            self.phase = "ABORTED"
            return
        survivors = sorted(self.m.live)
        seed = combine_seed({pid: self.reveals[pid] for pid in survivors})
        self.layout = derive_layout(seed, survivors, self.use_both_sides)
        self.m.set_ring(self.layout["ring"])
        me = self.m.my_id
        seat = self.layout["seat_of"][me]
        board, side = self.layout["boards"][me]
        self.log("SEED", f"seed = {seed.hex()[:16]}... over peers {survivors}")
        self.log("RING", f"ring (seat order) = {self.layout['ring']}; I am seat {seat}, "
                         f"board {board} side {side}; guilds = {self.layout['guilds']}")
        self.phase = "CONFIRM"
        self.deadline = self.clock() + T_SEED_TIMEOUT
        self.confirms[me] = {"seat": seat, "wonder_board": board, "wonder_side": side}
        self.net.broadcast(RING_CONFIRM, self.confirms[me])
        for pid in list(self.confirms):
            if pid != me:
                self._check_confirm(pid)

    def _check_confirm(self, pid):
        p = self.confirms[pid]
        if pid not in self.layout["seat_of"]:
            self.dm.report("RING_MISMATCH", pid, "sent RING_CONFIRM but is not in my ring")
            return
        exp_seat = self.layout["seat_of"][pid]
        exp_board, exp_side = self.layout["boards"][pid]
        if (p["seat"], p["wonder_board"], p["wonder_side"]) != (exp_seat, exp_board, exp_side):
            self.dm.report("RING_MISMATCH", pid,
                           f"claimed seat {p['seat']} {p['wonder_board']}/{p['wonder_side']}, "
                           f"I computed seat {exp_seat} {exp_board}/{exp_side}")
        else:
            self.log("RING", f"RING_CONFIRM from peer {pid} matches (seat {exp_seat}, {exp_board})")

    def _done(self):
        self.phase = "DONE"
        self.log("RING", "ring confirmed, moving to Age I")
        if self.on_complete:
            self.on_complete(self.layout)

    def _recheck(self):
        live = set(self.m.live)
        if self.m.aborted:
            self.phase = "ABORTED"
            return
        if self.phase == "COMMIT" and live <= set(self.commits):
            self._start_reveal()
        if self.phase == "REVEAL" and live <= set(self.reveals):
            self._finish_reveal()
        if self.phase == "CONFIRM" and live <= set(self.confirms):
            self._done()

    # incoming 
    def on_seed_commit(self, sender, p):
        if self.phase not in ("IDLE", "COMMIT", "REVEAL") or (
                self.phase == "REVEAL" and sender not in self.commits):
            self.dm.report("OUT_OF_PHASE", sender, f"SEED_COMMIT received during {self.phase}")
            return
        if sender in self.commits and self.commits[sender] != p["commitment"]:
            self.dm.report("COMMITMENT_MISMATCH", sender, "sent two different SEED_COMMITs")
            return
        self.commits[sender] = p["commitment"]
        self._recheck()

    def on_seed_reveal(self, sender, p):
        if self.phase in ("CONFIRM", "DONE"):
            self.dm.report("OUT_OF_PHASE", sender, f"SEED_REVEAL received during {self.phase}")
            return
        self.reveals[sender] = bytes.fromhex(p["nonce"])
        self._recheck()

    def on_ring_confirm(self, sender, p):
        if self.phase == "DONE":
            self.log("RING", f"late RING_CONFIRM from peer {sender}, checking anyway")
        self.confirms[sender] = p
        if self.layout is not None:
            self._check_confirm(sender)
        self._recheck()

    # timers
    def tick(self):
        if self.phase not in ("COMMIT", "REVEAL", "CONFIRM") or self.clock() < self.deadline:
            return
        if self.phase == "CONFIRM":
            missing = sorted(set(self.m.live) - set(self.confirms))
            self.log("RING", f"T_SEED_TIMEOUT waiting for RING_CONFIRM from {missing}; "
                             f"proceeding (their seed agreement is unverified)")
            self._done()
            return
        have = self.commits if self.phase == "COMMIT" else self.reveals
        name = "SEED_COMMIT" if self.phase == "COMMIT" else "SEED_REVEAL"
        missing = sorted(set(self.m.live) - set(have))
        self.log("SEED", f"T_SEED_TIMEOUT: no {name} from {missing}; dropping them "
                         f"(broadcast-observable barrier miss)")
        for pid in missing:
            self.dm.report("TIMEOUT", pid, f"missed the {name} barrier")
            self.dm.declare_disconnected(pid, "TIMEOUT")
        self._recheck()

