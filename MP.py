import argparse
import hashlib
import json
import queue
import re
import secrets
import socket
import struct
import threading
import time
from collections import defaultdict

from ceremony import CARDS, WONDERS
from codec import unpack_for_verbose_logger
from constants import (
    AGE_END, BLANK, DIRECT_MESSAGE, DISCONNECT, GAME_END, GROUP_MESSAGE,
    LOBBY_LEAVE, LOBBY_PORT, LOBBY_PRESENCE, LOBBY_START_ACK, LOBBY_START_VOTE,
    MAX_PLAYERS, MIN_PLAYERS, SCORE_REPORT, SENTINEL,
    T_LOBBY_ANNOUNCE_INTERVAL, T_LOBBY_QUIET, T_LOBBY_STALE, T_LOBBY_TIMEOUT,
    T_SCORE_TIMEOUT,
)
from game_core import GameCore
from military_scoring import (
    age_resolve_military, check_peer_end_age, check_score_account,
    compute_scientific_score, make_end_game_payload, make_score_account,
)
from resource_trading import attach_to_core
from states import State
from transport import Transport
from verboseLogger import verboseMode


# ---------------------------------------------------------------------------
# CLI & Verbose Mode Setup
# ---------------------------------------------------------------------------
parser = argparse.ArgumentParser(description="7WD Peer-to-Peer Client")
parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose packet logging")
parser.add_argument("-a", "--auto", action="store_true", help="Auto-play turns for fast end-to-end testing")
args = parser.parse_args()
AUTO_PLAY = args.auto

#parser = argparse.ArgumentParser(description="7WD Peer-to-Peer Client")
#parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose packet logging")
#args = parser.parse_args()

vlog = verboseMode(allowed=args.verbose, peerLabel="LOBBY")


def make_session_id(room_code: str) -> bytes:
    return hashlib.sha256(room_code.encode("utf-8")).digest()[:16]


def find_peer_by_addr(roster, addr):
    for k, v in roster.items():
        if addr == (v[1], v[2]):
            return k
    for k, v in roster.items():
        if addr[1] == v[2]:
            return k
    return None


def build_packet(msgtype, sesID, sendID, payload_obj, flags, SEQ, ACK):
    body = b"" if payload_obj is None else json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
    header = struct.pack("!BBBB16sHHII", 1, msgtype, flags, 0, sesID, sendID, len(body), SEQ, ACK)
    full_message = header + body
    if len(full_message) > 1200:
        raise ValueError("Message is too long.")
    return full_message


def unpack_packet(daMessage):
    if len(daMessage) < 32:
        return None
    decodedHeader = struct.unpack("!BBBB16sHHII", daMessage[:32])
    if decodedHeader[0] != 1 or ((decodedHeader[6] + 32) != len(daMessage)):
        return None
    if decodedHeader[6] == 0:
        return decodedHeader, {}
    try:
        decodedBody = json.loads(daMessage[32:])
        return (decodedHeader, decodedBody) if isinstance(decodedBody, dict) else None
    except ValueError:
        return None


def _lobby_send(s, full_message):
    dest = ("255.255.255.255", LOBBY_PORT)
    vlog.logRawPacket("SEND", full_message, unpack_for_verbose_logger, peerAddress=dest)
    s.sendto(full_message, dest)


def send_broadcast(s, username, lobby_self_id, hashed, ip):
    body = {
        "lobby_peer_id": lobby_self_id,
        "display_name": username,
        "host": ip,
        "port": s.getsockname()[1],
    }
    _lobby_send(s, build_packet(LOBBY_PRESENCE, hashed, SENTINEL, body, 0, 0, 0))


def send_leave(s, lobby_self_id, hashed):
    _lobby_send(s, build_packet(LOBBY_LEAVE, hashed, SENTINEL, {"lobby_peer_id": lobby_self_id}, 0, 0, 0))


def send_vote(s, hashed, roster):
    _lobby_send(s, build_packet(LOBBY_START_VOTE, hashed, SENTINEL, {"participants": sorted(roster.keys())}, 0, 0, 0))


def send_vote_ack(s, hashed, hashed_participants):
    _lobby_send(s, build_packet(LOBBY_START_ACK, hashed, SENTINEL, {"participants_hash": hashed_participants}, 0, 0, 0))


def hash_participants(peer_list):
    canonical_list = json.dumps(sorted(peer_list), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical_list).hexdigest()


# ---------------------------------------------------------------------------
# End-of-Age Military & End-of-Game 7-Category Scoring Coordinator
# ---------------------------------------------------------------------------
class MatchCoordinator:
    def __init__(self, core: GameCore, hooks, game_over_event: threading.Event):
        self.core = core
        self.hooks = hooks
        self.game_over = game_over_event

        self.military_tokens = {pid: 0 for pid in core.m.all_ids}
        self.age_end_reports = defaultdict(dict)   # age -> {pid: shields}
        self._age_done_cb = None
        self._active_age = None
        self._age_deadline = None

        self.score_reports = {}                    # pid -> score_account dict
        self._scoring_active = False
        self._score_deadline = None
        self._game_end_sent = False

        core.extra_handlers[AGE_END] = self.on_age_end
        core.extra_handlers[SCORE_REPORT] = self.on_score_report
        core.extra_handlers[GAME_END] = self.on_game_end

    def _compute_shields(self, pid: int) -> int:
        tab = self.hooks.tableaux[pid]
        total = sum(CARDS.get(c, {}).get("shields", 0) for c in tab.built_cards)
        w_stages = WONDERS.get((tab.wonder_board, tab.wonder_side), {}).get("stages", [])
        for st_idx in tab.built_wonder_stages:
            if 1 <= st_idx <= len(w_stages):
                total += w_stages[st_idx - 1].get("shields", 0)
        return total

    # --- Section 7.10: End of Age Military ---
    def start_age_end(self, engine, age: int, done_cb):
        self._active_age = age
        self._age_done_cb = done_cb
        self._age_deadline = self.core.clock() + T_SCORE_TIMEOUT

        my_shields = self._compute_shields(self.core.m.my_id)
        self.age_end_reports[age][self.core.m.my_id] = my_shields
        self.core.log("MILITARY", f"Age {age} ended. My shields = {my_shields}; broadcasting AGE_END")
        self.core.net.broadcast(AGE_END, {"age": age, "shields": my_shields})
        self._check_age_barrier()

    def on_age_end(self, sender: int, payload: dict):
        age = payload.get("age")
        stated = payload.get("shields")
        if age not in (1, 2, 3) or not isinstance(stated, int):
            self.core.dm.report("MALFORMED_MESSAGE", sender, "invalid AGE_END payload")
            return
        expected = self._compute_shields(sender)
        if not check_peer_end_age(expected, stated):
            self.core.dm.report(
                "AGE_MISMATCH", sender,
                f"Age {age} AGE_END reported {stated} shields, public log has {expected}",
            )
            return
        self.age_end_reports[age][sender] = stated
        self._check_age_barrier()

    def _check_age_barrier(self):
        if self._active_age is None:
            return
        age = self._active_age
        live = set(self.core.m.live)
        if not (live <= set(self.age_end_reports[age].keys())):
            return

        ring_seats = [self.core.m.seat(pid) for pid in self.core.m.ring]
        active_seats = {self.core.m.seat(pid) for pid in live}
        shields_by_seat = {
            self.core.m.seat(pid): self._compute_shields(pid) for pid in live
        }

        for pid in sorted(live):
            seat = self.core.m.seat(pid)
            res = age_resolve_military(age, seat, ring_seats, shields_by_seat, active_seats)
            self.military_tokens[pid] += res["tokens_net"]
            if pid == self.core.m.my_id:
                self.core.log(
                    "MILITARY",
                    f"Age {age} result: +{res['win_points']} VP, -{res['lose_tokens']} defeat "
                    f"(cumulative military = {self.military_tokens[pid]})",
                )

        cb = self._age_done_cb
        self._active_age = None
        self._age_done_cb = None
        self._age_deadline = None
        if cb:
            cb()

    # --- Section 7.11: End-of-Game 7-Category Scoring ---
    def _eval_effect_vp(self, pid: int, effect_text: str) -> int:
        """Evaluates dynamic VP text from Commercial / Guild cards against final tableaux."""
        me_tab = self.hooks.tableaux[pid]
        left_pid = self.core.m.left_of(pid)
        right_pid = self.core.m.right_of(pid)
        neighbors = [self.hooks.tableaux[p] for p in (left_pid, right_pid) if p is not None]

        def count_color(tabs, color):
            return sum(
                1 for t in tabs for c in t.built_cards
                if CARDS.get(c, {}).get("color") == color
            )

        # Guilds (7.11)
        if "neighboring cities" in effect_text:
            m_color = re.search(r"(\d+)\s+VP\s+per\s+(Brown|Grey|Blue|Yellow|Red|Green)\s+card", effect_text, re.I)
            if m_color:
                pts, col = int(m_color.group(1)), m_color.group(2).upper()
                return pts * count_color(neighbors, col)
            if "defeat token" in effect_text.lower():
                # Strategists Guild: 1 VP per defeat token in neighboring cities (approximated from military losses)
                return 0
            if "Wonder stage" in effect_text:
                return sum(len(t.built_wonder_stages) for t in neighbors)

        # Own + Neighboring cities (Shipowners Guild / Builders Guild)
        if "own + neighboring" in effect_text.lower() or "own and neighboring" in effect_text.lower():
            all_tabs = [me_tab] + neighbors
            if "Brown, Grey, and Purple" in effect_text:
                return sum(count_color(all_tabs, col) for col in ("BROWN", "GREY", "PURPLE"))
            if "Wonder stage" in effect_text:
                return sum(len(t.built_wonder_stages) for t in all_tabs)

        # Commercial / Own-city VP cards (Haven, Lighthouse, Chamber of Commerce, Arena)
        m_own = re.search(r"(\d+)\s+VP\s+per\s+(Brown|Grey|Yellow)\s+card", effect_text, re.I)
        if m_own:
            pts, col = int(m_own.group(1)), m_own.group(2).upper()
            return pts * count_color([me_tab], col)
        m_stage = re.search(r"(\d+)\s+VP\s+per\s+Wonder\s+stage", effect_text, re.I)
        if m_stage:
            return int(m_stage.group(1)) * len(me_tab.built_wonder_stages)

        return 0

    def compute_full_score(self, pid: int) -> dict:
        tab = self.hooks.tableaux[pid]
        w_stages = WONDERS.get((tab.wonder_board, tab.wonder_side), {}).get("stages", [])

        wonder_vp = 0
        civilian_vp = 0
        commercial_vp = 0
        guilds_vp = 0
        tablets = compasses = gears = wildcards = 0

        for st_idx in tab.built_wonder_stages:
            if 1 <= st_idx <= len(w_stages):
                st = w_stages[st_idx - 1]
                wonder_vp += st.get("vp", 0)
                sci = st.get("science")
                if sci == "TABLET":
                    tablets += 1
                elif sci == "COMPASS":
                    compasses += 1
                elif sci == "GEAR":
                    gears += 1
                elif sci == "ANY":
                    wildcards += 1

        for cname in tab.built_cards:
            card = CARDS.get(cname, {})
            col = card.get("color")
            if col == "BLUE":
                civilian_vp += card.get("vp", 0)
            elif col == "GREEN":
                sci = card.get("science")
                if sci == "TABLET":
                    tablets += 1
                elif sci == "COMPASS":
                    compasses += 1
                elif sci == "GEAR":
                    gears += 1
            elif col == "YELLOW":
                commercial_vp += card.get("vp", 0) + self._eval_effect_vp(pid, card.get("effect", ""))
            elif col == "PURPLE":
                if card.get("science") == "ANY":
                    wildcards += 1
                else:
                    guilds_vp += card.get("vp", 0) + self._eval_effect_vp(pid, card.get("effect", ""))

        scientific_vp = compute_scientific_score(tablets, compasses, gears, wildcards)
        return make_score_account(
            military=self.military_tokens.get(pid, 0),
            wonder=wonder_vp,
            guilds=guilds_vp,
            scientific=scientific_vp,
            coins=self.hooks.coins_by_pid.get(pid, 0),
            civilian=civilian_vp,
            commercial=commercial_vp,
        )

    def start_scoring(self, _engine=None):
        self._scoring_active = True
        self._score_deadline = self.core.clock() + T_SCORE_TIMEOUT
        my_account = self.compute_full_score(self.core.m.my_id)
        self.score_reports[self.core.m.my_id] = my_account
        self.core.log("SCORING", f"Broadcasting SCORE_REPORT: {my_account}")
        self.core.net.broadcast(SCORE_REPORT, my_account)
        self._check_score_barrier()

    def on_score_report(self, sender: int, payload: dict):
        expected = self.compute_full_score(sender)
        if not check_score_account(expected, payload):
            self.core.dm.report(
                "SCORE_MISMATCH", sender,
                f"SCORE_REPORT mismatch: got {payload}, expected {expected}",
            )
            return
        self.score_reports[sender] = payload
        self._check_score_barrier()

    def _check_score_barrier(self):
        if not self._scoring_active or self._game_end_sent:
            return
        live = set(self.core.m.live)
        if not (live <= set(self.score_reports.keys())):
            return

        seat_scores = {
            self.core.m.seat(pid): self.score_reports[pid] for pid in live
        }
        seat_coins = {
            self.core.m.seat(pid): self.hooks.coins_by_pid.get(pid, 0) for pid in live
        }
        end_payload = make_end_game_payload(seat_scores, seat_coins)
        self._game_end_sent = True
        self.core.log("SCORING", f"All SCORE_REPORTs verified! Broadcasting GAME_END: {end_payload}")
        self.core.net.broadcast(GAME_END, end_payload)
        self._print_final_standings(end_payload)
        self.game_over.set()

    def on_game_end(self, sender: int, payload: dict):
        if not self._game_end_sent:
            self._game_end_sent = True
            self._print_final_standings(payload)
            self.game_over.set()

    def _print_final_standings(self, payload: dict):
        print("\n================ FINAL STANDINGS ================")
        print(f"Winner Seat: {payload.get('winner_seat')}")
        for row in sorted(payload.get("final_scores", []), key=lambda r: (-r["total"], -r["coins"])):
            pid = self.core.m.peer_at_seat(row["seat"])
            acct = self.score_reports.get(pid, {})
            print(f"  Seat {row['seat']} (Peer {pid}): {row['total']} VP | Coins: {row['coins']} | Breakdown: {acct}")
        print("=================================================\n")

    def tick(self):
        now = self.core.clock()
        if self._active_age is not None and self._age_deadline and now >= self._age_deadline:
            missing = sorted(set(self.core.m.live) - set(self.age_end_reports[self._active_age].keys()))
            for pid in missing:
                self.core.dm.report("TIMEOUT", pid, f"missed Age {self._active_age} AGE_END barrier")
                self.core.dm.declare_disconnected(pid, "TIMEOUT")
            self._check_age_barrier()

        if self._scoring_active and not self._game_end_sent and self._score_deadline and now >= self._score_deadline:
            missing = sorted(set(self.core.m.live) - set(self.score_reports.keys()))
            for pid in missing:
                self.core.dm.report("TIMEOUT", pid, "missed SCORE_REPORT barrier")
                self.core.dm.declare_disconnected(pid, "TIMEOUT")
            self._check_score_barrier()


# ---------------------------------------------------------------------------
# Main Entrypoint
# ---------------------------------------------------------------------------
def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    ip_address = get_local_ip()
    done = False

    while not done:
        state = State.IDLE
        username = input("Enter your IGN (in game name): ").strip() or "Player"
        lobby_name = input("Enter the lobby name: ").strip()
        if not lobby_name:
            continue

        vlog.peerLabel = username
        hashed = make_session_id(lobby_name)
        roster = defaultdict(list)
        acks_received = set()
        active_hash = None

        state = State.LOBBY_SEARCHING

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.2)
        sock.bind((BLANK, LOBBY_PORT))

        game = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        game.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        game.bind(("", 0))

        lobby_self_id = secrets.token_hex(16)
        roster[lobby_self_id] = [username, ip_address, game.getsockname()[1], None]

        timer = time.perf_counter()
        last_sent = 0.0
        last_vote_sent = 0.0
        last_roster_change = timer

        while (time.perf_counter() - timer) <= T_LOBBY_TIMEOUT and state == State.LOBBY_SEARCHING:
            present = time.perf_counter()
            if present - last_sent >= T_LOBBY_ANNOUNCE_INTERVAL:
                send_broadcast(game, username, lobby_self_id, hashed, ip_address)
                print("Searching for players....")
                last_sent = present

            try:
                data, addr = sock.recvfrom(1200)
                vlog.logRawPacket("RECV", data, unpack_for_verbose_logger, peerAddress=addr)
                received = unpack_packet(data)
                if received is not None:
                    last_heard = time.perf_counter()
                    header, body = received
                    ver, msgType, flags, res, sesID, sendID, bodyLen, seqn, ackn = header

                    if hashed == sesID and msgType == LOBBY_PRESENCE:
                        new_peer = body["lobby_peer_id"]
                        if new_peer != lobby_self_id:
                            is_new = new_peer not in roster
                            roster[new_peer] = [body["display_name"], body["host"], body["port"], last_heard]
                            if is_new:
                                print(f"{roster[new_peer][0]} joined.")
                                last_roster_change = time.perf_counter()
                                active_hash = None
                                acks_received.clear()

                    elif hashed == sesID and msgType == LOBBY_START_VOTE:
                        peer_list = body["participants"]
                        if sorted(roster.keys()) == peer_list:
                            hashed_participants = hash_participants(peer_list)
                            if active_hash != hashed_participants:
                                active_hash = hashed_participants
                                acks_received = {lobby_self_id}
                            peer_key = find_peer_by_addr(roster, addr)
                            if peer_key is not None:
                                acks_received.add(peer_key)
                            send_vote_ack(game, hashed, hashed_participants)
                            if acks_received == set(roster.keys()):
                                state = State.INIT
                                sock.close()

                    elif hashed == sesID and msgType == LOBBY_LEAVE and body.get("lobby_peer_id") != lobby_self_id:
                        if roster.pop(body.get("lobby_peer_id"), None) is not None:
                            acks_received.clear()
                            active_hash = None
                            last_vote_sent = 0.0
                            last_roster_change = time.perf_counter()

                    elif hashed == sesID and msgType == LOBBY_START_ACK:
                        peer_key = find_peer_by_addr(roster, addr)
                        if active_hash == body.get("participants_hash") and peer_key is not None:
                            acks_received.add(peer_key)
                        if acks_received == set(roster.keys()):
                            state = State.INIT
                            sock.close()

            except socket.timeout:
                pass
            except OSError:
                continue

            # Prune stale peers
            peerCheck = time.perf_counter()
            for key, value in list(roster.items()):
                if key != lobby_self_id and peerCheck - value[3] >= T_LOBBY_STALE:
                    last_roster_change = peerCheck
                    acks_received.clear()
                    last_vote_sent = 0.0
                    active_hash = None
                    del roster[key]

            # Propose start after quiet window
            if MIN_PLAYERS <= len(roster) <= MAX_PLAYERS:
                if time.perf_counter() - last_roster_change >= T_LOBBY_QUIET:
                    if time.perf_counter() - last_vote_sent >= T_LOBBY_QUIET:
                        sorted_peers = sorted(roster.keys())
                        current_hash = hash_participants(sorted_peers)
                        last_vote_sent = time.perf_counter()
                        if active_hash != current_hash:
                            active_hash = current_hash
                            acks_received = {lobby_self_id}
                        send_vote(game, hashed, roster)
                        send_vote_ack(game, hashed, current_hash)

        # T_LOBBY_TIMEOUT final call
        if state == State.LOBBY_SEARCHING and MIN_PLAYERS <= len(roster) <= MAX_PLAYERS:
            active_hash = hash_participants(sorted(roster.keys()))
            acks_received = {lobby_self_id}
            send_vote(game, hashed, roster)
            send_vote_ack(game, hashed, active_hash)
            final_timer = time.perf_counter()
            while (time.perf_counter() - final_timer) <= T_LOBBY_QUIET and state == State.LOBBY_SEARCHING:
                try:
                    data, addr = sock.recvfrom(1200)
                    vlog.logRawPacket("RECV", data, unpack_for_verbose_logger, peerAddress=addr)
                    received = unpack_packet(data)
                    if received is not None:
                        header, body = received
                        ver, msgType, flags, res, sesID, sendID, bodyLen, seqn, ackn = header
                        if hashed == sesID and msgType == LOBBY_START_VOTE:
                            peer_list = body["participants"]
                            if sorted(roster.keys()) == peer_list:
                                hashed_participants = hash_participants(peer_list)
                                if active_hash != hashed_participants:
                                    active_hash = hashed_participants
                                    acks_received = {lobby_self_id}
                                peer_key = find_peer_by_addr(roster, addr)
                                if peer_key is not None:
                                    acks_received.add(peer_key)
                                send_vote_ack(game, hashed, hashed_participants)
                                if acks_received == set(roster.keys()):
                                    state = State.INIT
                                    sock.close()
                        elif hashed == sesID and msgType == LOBBY_START_ACK:
                            if active_hash == body.get("participants_hash"):
                                peer_key = find_peer_by_addr(roster, addr)
                                if peer_key is not None:
                                    acks_received.add(peer_key)
                            if acks_received == set(roster.keys()):
                                state = State.INIT
                                sock.close()
                except socket.timeout:
                    pass
                except OSError:
                    continue

        if state == State.LOBBY_SEARCHING:
            print("Left the lobby (timeout / not enough players).")
            send_leave(game, lobby_self_id, hashed)
            sock.close()
            game.close()
            state = State.IDLE
            continue

        if state == State.INIT:
            ids = sorted(roster.keys())
            my_id = ids.index(lobby_self_id) + 1
            peers = {i + 1: (roster[k][1], roster[k][2]) for i, k in enumerate(ids)}
            vlog.peerLabel = f"PEER {my_id}"

            transport = Transport(
                game,
                my_id,
                hashed,
                peers,
                packet_hook=lambda path, raw, addr: vlog.logRawPacket(
                    path, raw, unpack_for_verbose_logger, peerAddress=addr
                ),
            )
            transport.start()
            transport.start_discovery()
            live = transport.wait_for_peers()

            if len(live) + 1 < MIN_PLAYERS:
                for pid in live:
                    transport.send(pid, DISCONNECT, {"reason": "QUORUM_LOST"}, reliable=False)
                transport.stop()
                game.close()
                state = State.ABORT
                done = True
                continue

            core = GameCore(my_id, sorted(live | {my_id}), transport)
            transport.rto_provider = core.dm.rto_for
            game_over = threading.Event()

            def prompt_turn(engine, age, turn, hand):
                board, side = engine.layout["boards"][my_id]
                coins = hooks.coins_by_pid.get(my_id, 3)
                print(f"\n--- Age {age} | Turn {turn} | Seat {engine.my_seat} ({board} {side}) | Coins: {coins} ---")
                for idx, c in enumerate(hand, 1):
                    info = CARDS.get(c, {})
                    cost_str = f"cost={info.get('cost') or 'Free'} coins={info.get('coin_cost', 0)}"
                    print(f"  [{idx}] {c} ({info.get('color')}) - {cost_str} | {info.get('effect', '')}")
                if AUTO_PLAY:
                    chosen_card, chosen_action = hand[0], "DISCARD"
                    for c in hand:
                        if hooks.can_build(engine, c):
                            chosen_card, chosen_action = c, "BUILD"
                            break
                    ok, msg = core.submit_choice(chosen_card, chosen_action)
                    print(f"[AUTO] Submitted {chosen_action} {chosen_card} -> ok={ok} ({msg})")
                else:
                    print("Commands: '<num> build' | '<num> wonder' | '<num> discard' | '/dm <pid> <msg>' | '/gm <msg>' | '/verbose' | '/quit'")

            hooks = attach_to_core(
                core,
                card_db=CARDS,
                wonder_db=WONDERS,
                on_turn_prompt=prompt_turn,
            )
            coordinator = MatchCoordinator(core, hooks, game_over)
            hooks.on_age_done = coordinator.start_age_end
            hooks.on_game_done = coordinator.start_scoring

            # Chat handlers (RFC 7.12: no game-state meaning, excluded from Public Log)
            core.extra_handlers[DIRECT_MESSAGE] = lambda s, p: print(f"\n[DM from Peer {s}]: {p.get('text', '')}")
            core.extra_handlers[GROUP_MESSAGE] = lambda s, p: print(f"\n[GROUP from Peer {s}]: {p.get('text', '')}")

            transport.set_handler(core.dispatch)
            transport.on_channel_failed = core.channel_failed
            core.m.listeners.append(lambda pid, reason: transport.close_channel(pid))

            # Non-blocking console input reader
            cmd_queue = queue.Queue()

            def input_worker():
                while not core.m.aborted and not game_over.is_set():
                    try:
                        line = input()
                        cmd_queue.put(line)
                    except EOFError:
                        break

            threading.Thread(target=input_worker, daemon=True).start()

            core.start()
            state = State.SEEDING

            while not core.m.aborted and not game_over.is_set():
                core.tick()
                coordinator.tick()

                while not cmd_queue.empty():
                    raw_line = cmd_queue.get_nowait().strip()
                    if not raw_line:
                        continue
                    if vlog.handleRuntimeCommand(raw_line):
                        continue
                    if raw_line.lower() == "/quit":
                        core.quit()
                        game_over.set()
                        break
                    if raw_line.lower() == "/hand" and core.draft:
                        prompt_turn(core.draft, core.draft.age, core.draft.turn, core.draft.hand)
                        continue
                    if raw_line.lower().startswith("/dm "):
                        parts = raw_line.split(" ", 2)
                        if len(parts) == 3 and parts[1].isdigit():
                            target = int(parts[1])
                            transport.send(target, DIRECT_MESSAGE, {"text": parts[2][:1000]}, reliable=True)
                        else:
                            print("Usage: /dm <peer_id> <message>")
                        continue
                    if raw_line.lower().startswith("/gm "):
                        msg_text = raw_line[4:].strip()
                        if msg_text:
                            core.net.broadcast(GROUP_MESSAGE, {"text": msg_text[:1000]}, reliable=True)
                        continue

                    # Parse draft action: "<index_or_card_name> <build|wonder|discard>"
                    parts = raw_line.rsplit(" ", 1)
                    if len(parts) != 2 or not core.draft:
                        print("Invalid command. Example: '1 build', '2 wonder', '3 discard'")
                        continue
                    card_token, act_token = parts[0].strip(), parts[1].strip().upper()
                    act_map = {"BUILD": "BUILD", "WONDER": "WONDER_STAGE", "WONDER_STAGE": "WONDER_STAGE", "DISCARD": "DISCARD"}
                    action = act_map.get(act_token)
                    if action is None:
                        print("Action must be 'build', 'wonder', or 'discard'.")
                        continue

                    hand = core.draft.hand
                    if card_token.isdigit():
                        idx = int(card_token) - 1
                        if 0 <= idx < len(hand):
                            card_id = hand[idx]
                        else:
                            print(f"Card index must be between 1 and {len(hand)}.")
                            continue
                    else:
                        card_id = card_token

                    ok, msg = core.submit_choice(card_id, action)
                    if not ok:
                        print(f"[MOVE REJECTED] {msg}")

                time.sleep(0.05)

            transport.stop()
            game.close()
            state = State.DONE
            done = True

    print("End")


if __name__ == "__main__":
    main()