# Draft Turn engine (RFC 7.7 - 7.8). Each turn:
#   1. CHOOSING     player picks a card (submit_choice)
#   2. COMMIT_WAIT  broadcast CARD_COMMIT, wait for everyone's
#   3. REVEAL_WAIT  broadcast CARD_REVEAL, check each against its commit
#   4. RESOLVING    trading + ACTION_ANNOUNCE (teammates' hook)
#   5. PASS_WAIT    HAND_PASS to neighbor (left in Age I/III, right in II)
# Turn 6: the leftover card is set aside, HAND_PASS is empty.

import hashlib
import secrets

from constants import CARD_COMMIT, CARD_REVEAL, HAND_PASS, T_TURN_TIMEOUT, T_RESOURCE_TIMEOUT
from collections import Counter

from ceremony import card_names_for_age, TURNS_PER_AGE, deal, CARDS, WONDERS

PHASES = ["IDLE", "CHOOSING", "COMMIT_WAIT", "REVEAL_WAIT", "RESOLVING", "PASS_WAIT",
          "AGE_END", "DONE"]
ACTIONS = ("BUILD", "WONDER_STAGE", "DISCARD")
# how far ahead of us another peer can legitimately be (after a crash peers drift apart);
# messages further ahead than this are OUT_OF_PHASE, closer ones are buffered
MAX_AHEAD = TURNS_PER_AGE + 1


def card_commitment(card_id, action, nonce):
    return hashlib.sha256(card_id.encode("utf-8") + action.encode("ascii") + nonce).hexdigest()


def step_of(age, turn):
    return (age - 1) * TURNS_PER_AGE + (turn - 1)


class DraftHooks:
    """Override these to plug in the UI, trading, ACTION_ANNOUNCE and AGE_END parts."""

    def on_turn_start(self, engine, age, turn, hand):
        """Show the hand; eventually call engine.submit_choice(card_id, action)."""

    def can_build(self, engine, card_id):
        """7.9: affordability MUST be decided before CARD_COMMIT (own coins + public log)."""
        return True

    def can_build_wonder(self, engine):
        return True

    def on_reveal(self, engine, pid, payload):
        """Another peer's verified CARD_REVEAL (feeds the public log)."""

    def resolve(self, engine, age, turn, card_id, action, nonce, done):
        """Resource trading + ACTION_ANNOUNCE. Call done(final_action) when finished.
        (7.9: if trading fails, final_action becomes 'DISCARD'.)"""
        done(action)

    def on_age_complete(self, engine, age, done):
        """AGE_END / military. Call done() to start the next Age."""
        done()

    def on_draft_complete(self, engine):
        """All three Ages drafted; scoring starts here."""


class DraftEngine:
    def __init__(self, membership, net, dm, clock, log, layout, hooks=None):
        self.m = membership
        self.net = net
        self.dm = dm
        self.clock = clock
        self.log = log
        self.layout = layout
        self.hooks = hooks or DraftHooks()
        self.me = membership.my_id
        self.my_seat = layout["seat_of"][self.me]
        self.age, self.turn = 1, 1
        self.phase = "IDLE"
        self.hand = []
        self.choice = None                 # (card_id, action, nonce)
        self.remaining = []
        self.commits, self.reveals, self.hands_in = {}, {}, {}   # step -> {pid: ...}
        self.participants = set()          # peers whose commit made this turn's barrier
        self.missed_this_turn = set()
        self.misses = {}                   # pid -> consecutive missed barriers
        self.miss_log = set()              # (pid, step) pairs counted as a miss
        self.blocked_on = {}               # pid -> neighbor it is stuck waiting on
        self.sent_pass_to = None
        self.deadline = None
        self.outbox = {}                   # step -> (target, payload) of my HAND_PASS
        self.history = []                  # my own (age, turn, card, action)
        self.set_aside = []                # my turn-6 unplayed cards
        self.public_builds = {}            # pid -> [(step, card_id)] from ACTION_ANNOUNCE
        self.public_stages = {}            # pid -> [step, ...] wonder stages built
        self.m.listeners.append(self._on_member_change)

    # helpers
    @property
    def step(self):
        return step_of(self.age, self.turn)

    def _pi(self):
        return PHASES.index(self.phase)

    def _bucket(self, store, s):
        return store.setdefault(s, {})

    def outbound(self, age=None):
        age = age or self.age
        return self.m.left_of(self.me) if age in (1, 3) else self.m.right_of(self.me)

    def inbound(self, age=None):
        age = age or self.age
        return self.m.right_of(self.me) if age in (1, 3) else self.m.left_of(self.me)

    # flow
    def start_age(self, age):
        self.age, self.turn = age, 1
        self.hand = deal(self.layout, age, self.my_seat)
        self.log("DRAFT", f"=== Age {age} === dealt hand (seat {self.my_seat}): {self.hand}; "
                          f"passing {'LEFT' if age in (1, 3) else 'RIGHT'}")
        self._begin_turn()

    def _begin_turn(self):
        if self.m.aborted:
            return
        self.phase = "CHOOSING"
        self.choice = None
        self.participants = set()
        self.missed_this_turn = set()
        self.sent_pass_to = None
        self.log("DRAFT", f"Age {self.age} turn {self.turn}: hand = {self.hand}")
        self.hooks.on_turn_start(self, self.age, self.turn, list(self.hand))

    def submit_choice(self, card_id, action):
        """Called by the UI/bot. Returns (ok, reason)."""
        if self.phase != "CHOOSING":
            return False, f"not choosing right now (phase {self.phase})"
        if card_id not in self.hand:
            return False, f"{card_id} is not in your hand"
        if action not in ACTIONS:
            return False, f"unknown action {action}"
        if action == "BUILD" and not self.hooks.can_build(self, card_id):
            return False, f"you cannot afford {card_id}; pick another card or action"
        if action == "WONDER_STAGE" and not self.hooks.can_build_wonder(self):
            return False, "no affordable wonder stage left"
        nonce = secrets.token_bytes(32)
        self.choice = (card_id, action, nonce)
        commitment = card_commitment(card_id, action, nonce)
        self._bucket(self.commits, self.step)[self.me] = commitment
        self.phase = "COMMIT_WAIT"
        self.deadline = self.clock() + T_TURN_TIMEOUT
        self.log("DRAFT", f"committed privately to {action} {card_id}; "
                          f"broadcasting CARD_COMMIT {commitment[:16]}...")
        self.net.broadcast(CARD_COMMIT, {"age": self.age, "turn": self.turn,
                                         "commitment": commitment})
        self._recheck()
        return True, "committed"

    def _close_commit_barrier(self):
        have = self._bucket(self.commits, self.step)
        live = set(self.m.live)
        self.participants = live & set(have)
        missing = sorted(live - set(have))
        self.phase = "REVEAL_WAIT"
        self.deadline = self.clock() + T_TURN_TIMEOUT
        card_id, action, nonce = self.choice
        payload = {"age": self.age, "turn": self.turn, "action": action, "nonce": nonce.hex()}
        if action == "BUILD":
            payload["card_id"] = card_id        # omitted for WONDER_STAGE / DISCARD (7.8)
        self._bucket(self.reveals, self.step)[self.me] = payload
        self.log("DRAFT", f"commit barrier closed ({sorted(self.participants)} committed); "
                          f"broadcasting CARD_REVEAL {action}"
                          + (f" {card_id}" if action == "BUILD" else " (card hidden)"))
        self.net.broadcast(CARD_REVEAL, payload)
        self._drop(self._record_misses(missing, "CARD_COMMIT"))
        self._recheck()

    def _verify_reveal(self, pid, p):
        commitment = self._bucket(self.commits, self.step).get(pid)
        nonce = bytes.fromhex(p["nonce"])
        if p["action"] == "BUILD":
            return card_commitment(p["card_id"], "BUILD", nonce) == commitment
        # card_id is hidden for WONDER_STAGE/DISCARD, but the commitment must still
        # match *some* card of this Age
        return any(card_commitment(c, p["action"], nonce) == commitment
                   for c in card_names_for_age(self.age))

    def _close_reveal_barrier(self):
        self.phase = "RESOLVING"
        got = self._bucket(self.reveals, self.step)
        no_reveal, bad_reveal = [], []
        for pid in sorted(self.participants - {self.me}):
            if not self.m.is_live(pid):
                continue
            p = got.get(pid)
            if p is None:
                no_reveal.append(pid)
            elif not self._verify_reveal(pid, p):
                self.dm.report("COMMITMENT_MISMATCH", pid,
                               f"CARD_REVEAL age {self.age} turn {self.turn} ({p['action']}"
                               f"{' ' + p['card_id'] if p.get('card_id') else ''}) "
                               f"does not match its CARD_COMMIT")
                bad_reveal.append(pid)
            else:
                self.log("DRAFT", f"peer {pid} reveal verified: {p['action']}"
                                  + (f" {p['card_id']}" if p.get("card_id") else ""))
                self.hooks.on_reveal(self, pid, p)
                if p["action"] == "BUILD":
                    self._check_affordable(pid, p["card_id"])
        drops = self._record_misses(no_reveal, "CARD_REVEAL")
        drops += self._record_misses(bad_reveal, "valid CARD_REVEAL", excusable=False)
        self._drop(drops)

        card_id, action, nonce = self.choice
        rest = list(self.hand)
        rest.remove(card_id)
        if self.turn == TURNS_PER_AGE:
            self.set_aside += rest          # 7.8: never committed, revealed or announced
            self.log("DRAFT", f"turn 6: setting aside {rest} silently")
            rest = []
        self.remaining = rest
        self.hand = []
        self.hooks.resolve(self, self.age, self.turn, card_id, action, nonce, self._resolved)

    def _resolved(self, final_action=None):
        card_id, action, _ = self.choice
        final_action = final_action or action
        if final_action != action:
            self.log("DRAFT", f"{action} {card_id} could not be completed, became {final_action}")
        self.history.append((self.age, self.turn, card_id, final_action))
        if final_action == "BUILD":           # my own build is public too (neighbors trade with me)
            self.public_builds.setdefault(self.me, []).append((self.step, card_id))
        elif final_action == "WONDER_STAGE":
            self.public_stages.setdefault(self.me, []).append(self.step)
        self.phase = "PASS_WAIT"
        self.deadline = self.clock() + T_TURN_TIMEOUT
        self._send_pass()
        self._recheck()

    def _send_pass(self):
        target = self.outbound()
        if target is None:
            return
        self.sent_pass_to = target
        payload = {"age": self.age, "turn": self.turn, "cards": list(self.remaining)}
        self.outbox[self.step] = (target, payload)
        for old in [s for s in self.outbox if s < self.step - TURNS_PER_AGE]:
            del self.outbox[old]
        self.log("DRAFT", f"HAND_PASS -> peer {target} (seat {self.m.seat(target)}): "
                          f"{self.remaining}")
        self.net.send(target, HAND_PASS, payload)
        # 12.4: if my inbound neighbor already missed a barrier this turn, don't sit
        # silently for T_TURN_TIMEOUT; ask the mesh about it right away
        src = self.inbound()
        if src in self.missed_this_turn and src not in self._bucket(self.hands_in, self.step):
            self.dm.start_incident(src, f"missed a barrier and no HAND_PASS yet for age "
                                        f"{self.age} turn {self.turn}")

    def _finish_turn(self):
        src = self.inbound()
        cards = self._bucket(self.hands_in, self.step)[src]
        for pid in self.participants - self.missed_this_turn:
            self.misses[pid] = 0
            self.blocked_on.pop(pid, None)
        for store in (self.commits, self.reveals, self.hands_in):
            store.pop(self.step, None)
        if self.turn < TURNS_PER_AGE:
            self.hand = list(cards)
            self.log("DRAFT", f"received HAND_PASS from peer {src}: {cards}")
            self.turn += 1
            self._begin_turn()
        else:
            self.phase = "AGE_END"
            self.log("DRAFT", f"Age {self.age} draft finished")
            self.hooks.on_age_complete(self, self.age, self._age_done)

    def _age_done(self):
        if self.m.aborted:
            return
        if self.age < 3:
            self.start_age(self.age + 1)
        else:
            self.phase = "DONE"
            self.log("DRAFT", "all three Ages drafted")
            self.hooks.on_draft_complete(self)

    def _recheck(self):
        if self.m.aborted:
            return
        live = set(self.m.live)
        if self.phase == "COMMIT_WAIT" and live <= set(self._bucket(self.commits, self.step)):
            self._close_commit_barrier()
        if self.phase == "REVEAL_WAIT":
            need = self.participants & live
            if need <= set(self._bucket(self.reveals, self.step)):
                self._close_reveal_barrier()
        if self.phase == "PASS_WAIT":
            src = self.inbound()
            if src is not None and src in self._bucket(self.hands_in, self.step):
                self._finish_turn()

    # misses
    def _inbound_of(self, pid, s):
        """Who should have handed pid the cards it needs to play step s."""
        prev_age = (s - 1) // TURNS_PER_AGE + 1
        return self.m.right_of(pid) if prev_age in (1, 3) else self.m.left_of(pid)

    def _record_misses(self, pids, what, excusable=True):
        """Count missed barriers. Returns peers to drop (2 misses in a row).
        A peer stuck waiting on a neighbor who also missed is excused, not counted."""
        pids = [p for p in pids if self.m.is_live(p) and p not in self.missed_this_turn]
        for pid in pids:
            self.missed_this_turn.add(pid)
            self.miss_log.add((pid, self.step))
        drops = []
        for pid in pids:
            s = self.step
            inb = self._inbound_of(pid, s) if s > 0 else None
            blocker = None
            if inb is not None and ((inb, s) in self.miss_log or (inb, s - 1) in self.miss_log):
                blocker = inb
            elif self.m.is_live(self.blocked_on.get(pid)):
                blocker = self.blocked_on[pid]      # still stuck behind the same peer
            if excusable and blocker is not None:
                self.blocked_on[pid] = blocker
                self.log("DRAFT", f"peer {pid} missed the {what} barrier, excused: it is "
                                  f"waiting on a hand from peer {blocker}, who also missed one")
                continue
            self.blocked_on.pop(pid, None)
            self.misses[pid] = self.misses.get(pid, 0) + 1
            self.log("DRAFT", f"peer {pid} missed the {what} barrier "
                              f"({self.misses[pid]} in a row)")
            if self.misses[pid] >= 2:
                drops.append(pid)
        return drops

    def _drop(self, pids):
        # done after all bookkeeping, since dropping re-enters _recheck via the listener
        for pid in pids:
            self.dm.report("TIMEOUT", pid, "missed two consecutive Draft Turn barriers")
            self.dm.declare_disconnected(pid, "TIMEOUT")

    # incoming
    def _phase_check(self, sender, name, p, closed_from):
        """Returns True if the message should be stored, else reports OUT_OF_PHASE."""
        s_in = step_of(p["age"], p["turn"])
        if s_in > self.step + MAX_AHEAD:
            self.dm.report("OUT_OF_PHASE", sender, f"{name} for age {p['age']} turn {p['turn']} "
                                                   f"is too far ahead of age {self.age} turn {self.turn}")
            return False
        late = s_in < self.step or (s_in == self.step and self._pi() >= PHASES.index(closed_from))
        if late:
            self.dm.report("OUT_OF_PHASE", sender, f"{name} for age {p['age']} turn {p['turn']} "
                                                   f"arrived after that barrier closed")
            if (sender, s_in) in self.miss_log:
                # late but alive -> forgive the miss
                self.miss_log.discard((sender, s_in))
                self.misses[sender] = max(0, self.misses.get(sender, 0) - 1)
                self.log("DRAFT", f"peer {sender} is alive but behind; that missed barrier "
                                  f"is forgiven ({self.misses[sender]} in a row now)")
            return False
        return True

    def on_card_commit(self, sender, p):
        if not self._phase_check(sender, "CARD_COMMIT", p, "REVEAL_WAIT"):
            return
        bucket = self._bucket(self.commits, step_of(p["age"], p["turn"]))
        if sender in bucket and bucket[sender] != p["commitment"]:
            self.dm.report("COMMITMENT_MISMATCH", sender, "sent two different CARD_COMMITs "
                                                          f"for age {p['age']} turn {p['turn']}")
            return
        bucket[sender] = p["commitment"]
        self._recheck()

    def on_card_reveal(self, sender, p):
        if not self._phase_check(sender, "CARD_REVEAL", p, "RESOLVING"):
            return
        s_in = step_of(p["age"], p["turn"])
        if s_in == self.step and self._pi() >= PHASES.index("REVEAL_WAIT") \
                and sender not in self.participants:
            self.dm.report("OUT_OF_PHASE", sender, "CARD_REVEAL from a peer that missed "
                                                   "this turn's commit barrier")
            return
        self._bucket(self.reveals, s_in)[sender] = p
        self._recheck()

    def on_hand_pass(self, sender, p):
        s_in = step_of(p["age"], p["turn"])
        stale = s_in < self.step
        if p.get("rerouted") and s_in < self.step:
            self.log("DRAFT", f"ignoring re-routed HAND_PASS for age {p['age']} turn {p['turn']} "
                              f"from peer {sender}: already past that turn")
            return
        if stale or (s_in > self.step + MAX_AHEAD and not p.get("rerouted")):
            self.dm.report("OUT_OF_PHASE", sender, f"HAND_PASS for age {p['age']} turn {p['turn']} "
                                                   f"while I am on age {self.age} turn {self.turn}")
            return
        unknown = [c for c in p["cards"] if c not in card_names_for_age(p["age"])]
        if unknown:
            self.dm.report("MALFORMED_MESSAGE", sender, f"HAND_PASS has cards not in Age "
                                                        f"{p['age']}: {unknown}")
            return
        self._bucket(self.hands_in, s_in)[sender] = list(p["cards"])
        self._recheck()

    # public-log checks (7.8 step 5, 7.9)
    # Only builds that are impossible from public information are flagged, so a peer
    # paying nothing because it produces the resources itself is NOT a violation.
    def _built_before(self, pid, step):
        return [c for s, c in self.public_builds.get(pid, []) if s < step]

    def _production(self, pid, step, tradable_only=False):
        """(fixed Counter, [choice sets]) a peer had before `step`, from the public log."""
        board, side = self.layout["boards"][pid]
        wonder = WONDERS[(board, side)]
        fixed, choices = Counter({wonder["starting_resource"]: 1}), []
        for c in self._built_before(pid, step):
            card = CARDS[c]
            fixed.update(card.get("produces", {}))
            if card.get("produces_choice") and (card.get("choice_tradable") or not tradable_only):
                choices.append(set(card["produces_choice"]))
        if not tradable_only:      # wonder-stage resources are never sold to neighbors
            n = len([s for s in self.public_stages.get(pid, []) if s < step])
            choices += [set(st["produces_choice"]) for st in wonder["stages"][:n]
                        if st.get("produces_choice")]
        return fixed, choices

    @staticmethod
    def _uncovered(need, fixed, choices):
        """Resources still missing after using fixed production, then one unit per choice
        card (best assignment, by augmenting paths)."""
        units = []
        for res, qty in need.items():
            units += [res] * max(0, qty - fixed.get(res, 0))
        owner = {}                                   # unit index -> choice index

        def assign(ci, seen):
            for ui, res in enumerate(units):
                if res in choices[ci] and ui not in seen:
                    seen.add(ui)
                    if ui not in owner or assign(owner[ui], seen):
                        owner[ui] = ci
                        return True
            return False
        for ci in range(len(choices)):
            assign(ci, set())
        return Counter(units[ui] for ui in range(len(units)) if ui not in owner)

    def _free_build_allowed(self, pid, card_id, step):
        if set(CARDS[card_id]["chain_from"]) & set(self._built_before(pid, step)):
            return True                                   # chaining
        board, side = self.layout["boards"][pid]
        stages = len([s for s in self.public_stages.get(pid, []) if s < step])
        if (board, side) == ("Olympia", "A") and stages >= 2:
            return True                                   # ONE_FREE_PER_AGE
        if (board, side) == ("Babylon", "B") and stages >= 2 and step % TURNS_PER_AGE == 5:
            return True                                   # PLAY_LAST_CARD on turn 6
        return False

    def _check_affordable(self, pid, card_id):
        """7.9: a revealed BUILD nobody could have paid for is a PROTOCOL_VIOLATION."""
        card = CARDS.get(card_id)
        if card is None or self._free_build_allowed(pid, card_id, self.step):
            return
        fixed, choices = self._production(pid, self.step)
        missing = self._uncovered(Counter(card["cost"]), fixed, choices)
        if not missing:
            return
        supply_fixed, supply_choices = Counter(), []
        # current neighbors plus the original seat neighbors: if a neighbor died after
        # this peer committed, it could still have planned to buy from it (no fault)
        ring, seat = self.m.ring, self.m.seat(pid)
        sellers = {self.m.left_of(pid), self.m.right_of(pid),
                   ring[(seat - 1) % len(ring)], ring[(seat + 1) % len(ring)]} - {None, pid}
        for nb in sellers:
            f, c = self._production(nb, self.step, tradable_only=True)
            supply_fixed.update(f)
            supply_choices += c
        still = self._uncovered(missing, supply_fixed, supply_choices)
        if still:
            self.dm.report("PROTOCOL_VIOLATION", pid,
                           f"revealed BUILD {card_id} (age {self.age} turn {self.turn}) but neither it "
                           f"nor its neighbors can produce {dict(still)}")

    def on_action_announce(self, sender, p):
        """Record public builds; 7.8 step 5: a zero-cost BUILD needs a reason to be free."""
        step = step_of(p.get("age", self.age), p.get("turn", self.turn))
        if p.get("action") == "WONDER_STAGE":
            self.public_stages.setdefault(sender, []).append(step)
            return
        if p.get("action") != "BUILD" or p.get("card_id") not in CARDS:
            return
        card_id = p["card_id"]
        paid = p.get("cost_paid") or {}
        if paid.get("coins", 0) == 0 and not paid.get("resources_bought"):
            card = CARDS[card_id]
            fixed, choices = self._production(sender, step)
            self_paid = card["coin_cost"] == 0 and not self._uncovered(Counter(card["cost"]), fixed, choices)
            if not self_paid and not self._free_build_allowed(sender, card_id, step):
                self.dm.report("PROTOCOL_VIOLATION", sender,
                               f"BUILD {card_id} announced with zero cost_paid, but no chain card "
                               f"({', '.join(card['chain_from']) or 'none exist'}) was built before "
                               f"and its own production doesn't cover {card['cost'] or card['coin_cost']}")
        self.public_builds.setdefault(sender, []).append((step, card_id))

    # disconnects / timers
    def _on_member_change(self, pid, reason):
        # the dropped seat is skipped. Any hand I passed to it recently may never
        # have been forwarded, so re-send it to my new outbound neighbor.
        for s, (target, payload) in sorted(self.outbox.items()):
            if target != pid:
                continue
            new_target = self.outbound(payload["age"])     # same direction the hand was going
            if new_target is None:
                continue
            payload = dict(payload, rerouted=True)      
            self.outbox[s] = (new_target, payload)
            if s == self.step:
                self.sent_pass_to = new_target
            self.log("DRAFT", f"outbound neighbor {pid} dropped; re-routing my age "
                              f"{payload['age']} turn {payload['turn']} hand to peer {new_target}")
            self.net.send(new_target, HAND_PASS, payload)
        self._recheck()

    def tick(self):
        if self.m.aborted or self.deadline is None or self.clock() < self.deadline:
            return
        if self.phase == "COMMIT_WAIT":
            self.log("DRAFT", f"T_TURN_TIMEOUT on the CARD_COMMIT barrier")
            self._close_commit_barrier()
        elif self.phase == "REVEAL_WAIT":
            self.log("DRAFT", f"T_TURN_TIMEOUT on the CARD_REVEAL barrier")
            self._close_reveal_barrier()
        elif self.phase == "PASS_WAIT":
            src = self.inbound()
            self.log("DRAFT", f"!!! STALLED: no HAND_PASS from peer {src} for age {self.age} "
                              f"turn {self.turn}. This is a private observation, asking the mesh "
                              f"to corroborate (RFC 12.4)")
            self.dm.start_incident(src, f"no HAND_PASS for age {self.age} turn {self.turn}")
            self.deadline = self.clock() + 3 * T_RESOURCE_TIMEOUT
