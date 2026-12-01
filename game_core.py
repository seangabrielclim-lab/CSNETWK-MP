# GameCore: connects the ceremony, draft and disconnect parts.
# The network layer calls core.dispatch(sender, type, payload) for each message
# and core.tick() every ~50 ms. 

import datetime
import threading
import time
import traceback

from constants import (
    SEED_COMMIT, SEED_REVEAL, RING_CONFIRM, CARD_COMMIT, CARD_REVEAL, HAND_PASS,
    ERROR, PING, PONG, DISCONNECT, ACTION_ANNOUNCE,
)
from disconnect import Membership, Net, DisconnectManager, validate
from ceremony import SeedCeremony
from draft import DraftEngine
from name_messages import get_name_message


def make_logger(label, clock=None):
    def log(tag, msg):
        if clock is None:
            ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        else:
            ts = f"t={clock():8.3f}"
        print(f"[{ts}] [{label}] [{tag}] {msg}")
    return log


class GameCore:
    def __init__(self, my_id, peer_ids, transport, clock=time.monotonic, log=None,
                 hooks=None, use_both_sides=False, on_abort=None):
        self.lock = threading.RLock()
        self.clock = clock
        self.log = log or make_logger(f"PEER {my_id}")
        self.hooks = hooks
        self.on_abort_cb = on_abort
        self.m = Membership(my_id, peer_ids, self.log)
        self.net = Net(transport, self.m)
        self.dm = DisconnectManager(self.m, self.net, clock, self.log, on_abort=self._aborted)
        self.ceremony = SeedCeremony(self.m, self.net, self.dm, clock, self.log,
                                     use_both_sides=use_both_sides, on_complete=self._ring_ready)
        self.draft = None
        self.layout = None
        self._early_draft_msgs = []     # draft traffic that beat our own RING_CONFIRM barrier
        self.extra_handlers = {}

    # lifecycle
    def start(self):
        with self.lock:
            self.ceremony.start()

    def quit(self):
        with self.lock:
            self.dm.leave()

    def _ring_ready(self, layout):
        self.layout = layout
        self.draft = DraftEngine(self.m, self.net, self.dm, self.clock, self.log, layout, self.hooks)
        self.draft.start_age(1)
        early, self._early_draft_msgs = self._early_draft_msgs, []
        for sender, t, p in early:
            self._route(sender, t, p)

    def _aborted(self):
        if self.on_abort_cb:
            self.on_abort_cb()

    # inbound
    def dispatch(self, sender, msg_type, payload):
        with self.lock:
            try:
                self._dispatch(sender, msg_type, payload)
            except Exception:
                # 11.2: a bad message must never take the peer down
                self.log("BUG", f"exception while handling {get_name_message(msg_type)} from "
                                f"peer {sender}:\n{traceback.format_exc()}")

    def _dispatch(self, sender, msg_type, payload):
        if self.m.aborted:
            return
        if sender not in self.m.all_ids:
            self.log("DROP", f"{get_name_message(msg_type)} from unknown peer {sender}")
            return
        if not self.m.is_live(sender):
            self.log("DROP", f"{get_name_message(msg_type)} from disconnected peer {sender}")
            return
        err = validate(msg_type, payload)
        if err:
            self.dm.report("MALFORMED_MESSAGE", sender, f"{get_name_message(msg_type)}: {err}")
            return
        self._route(sender, msg_type, payload)

    def _route(self, sender, t, p):
        if t == ERROR:
            self.dm.on_error(sender, p)
        elif t == PING:
            self.dm.on_ping(sender, p)
        elif t == PONG:
            self.dm.on_pong(sender, p)
        elif t == DISCONNECT:
            self.dm.on_disconnect(sender, p)
        elif t == SEED_COMMIT:
            self.ceremony.on_seed_commit(sender, p)
        elif t == SEED_REVEAL:
            self.ceremony.on_seed_reveal(sender, p)
        elif t == RING_CONFIRM:
            self.ceremony.on_ring_confirm(sender, p)
        elif t in (CARD_COMMIT, CARD_REVEAL, HAND_PASS):
            if self.draft is None:
                self._early_draft_msgs.append((sender, t, p))
            elif t == CARD_COMMIT:
                self.draft.on_card_commit(sender, p)
            elif t == CARD_REVEAL:
                self.draft.on_card_reveal(sender, p)
            else:
                self.draft.on_hand_pass(sender, p)
        else:
            if t == ACTION_ANNOUNCE and self.draft is not None:
                self.draft.on_action_announce(sender, p)     # public-log checks (7.8 step 5)
            if t in self.extra_handlers:
                self.extra_handlers[t](sender, p)

    # hooks
    def channel_failed(self, pid):
        """The ARQ layer calls this when RETRY_MAX is exceeded on our channel to pid."""
        with self.lock:
            self.dm.on_channel_failed(pid)

    def resource_timeout(self, pid, detail="no RESOURCE_OFFER within T_RESOURCE_TIMEOUT (after 1 retry)"):
        """Resource trading calls this after its own retry also times out (7.9)."""
        with self.lock:
            return self.dm.start_incident(pid, detail)

    def submit_choice(self, card_id, action):
        with self.lock:
            if self.draft is None:
                return False, "game has not started"
            return self.draft.submit_choice(card_id, action)

    # timers
    def tick(self):
        with self.lock:
            if self.m.aborted:
                return
            try:
                self.dm.tick()
                self.ceremony.tick()
                if self.draft:
                    self.draft.tick()
                    hook_tick = getattr(self.hooks, "tick", None)   # e.g. resource trading timeouts
                    if callable(hook_tick):
                        hook_tick()
            except Exception:
                self.log("BUG", f"exception in tick:\n{traceback.format_exc()}")
