
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from codec import (
    RAW_RESOURCES,
    MANUFACTURED_RESOURCES,
    VALID_RESOURCES,
    MSG_ACTION_ANNOUNCE,
    MSG_RESOURCE_QUERY,
    MSG_RESOURCE_OFFER,
    MSG_RESOURCE_BUY,
    PacketValidationError,
)

try:
    from draft import DraftHooks as _BaseDraftHooks
except ImportError:
    class _BaseDraftHooks:
        pass

T_RESOURCE_TIMEOUT = 5.0  # 5 seconds


@dataclass
class PeerTableauView:
    """
    Publicly observable state of a peer derived strictly from the Public Log (Section 2 & 7.9).
    """
    seat: int
    peer_id: int
    wonder_board: str
    wonder_side: str
    built_cards: List[str] = field(default_factory=list)
    built_wonder_stages: Set[int] = field(default_factory=set)  # 1-based stage indices
    # Fixed/tradable resources produced by Brown/Grey cards and starting Wonder resource.
    tradable_production: Dict[str, int] = field(default_factory=dict)
    # Self-production may also include non-tradable choice resources (list of resource sets)
    self_choice_production: List[Set[str]] = field(default_factory=list)


@dataclass
class TradePurchase:
    from_seat: int
    resource: str
    qty: int
    price_per_unit: int
    total_coins: int


@dataclass
class AffordabilityResult:
    affordable: bool
    is_free_chain: bool
    coin_cost_to_bank: int
    missing_resources: Dict[str, int]
    minimum_trade_coins: int
    total_coin_cost: int
    recommended_purchases: List[TradePurchase]


# ----------------------------
# Pricing & Discount Rules
# ----------------------------
def compute_unit_price(
    buyer: PeerTableauView,
    direction: str,  # "LEFT" or "RIGHT"
    resource: str,
) -> int:
    """
    Computes the resource trading price per unit (1 or 2 coins) based strictly
    on the BUYER's own built structures and Wonder stages:
      - West Trading Post: Raw materials (W, O, S, C) from LEFT neighbor -> 1 coin
      - East Trading Post: Raw materials (W, O, S, C) from RIGHT neighbor -> 1 coin
      - Marketplace: Manufactured goods (G, P, L) from EITHER neighbor -> 1 coin
      - Olympia Wonder Side B, Stage 1: Raw materials (W, O, S, C) from EITHER neighbor -> 1 coin
      - Base price otherwise -> 2 coins
    """
    if direction not in ("LEFT", "RIGHT"):
        raise ValueError(f"Direction must be 'LEFT' or 'RIGHT', got {direction!r}")
    if resource not in VALID_RESOURCES:
        raise ValueError(f"Invalid resource: {resource!r}")

    built = set(buyer.built_cards)

    if resource in RAW_RESOURCES:
        if direction == "LEFT" and "West Trading Post" in built:
            return 1
        if direction == "RIGHT" and "East Trading Post" in built:
            return 1
        if buyer.wonder_board == "Olympia" and buyer.wonder_side == "B" and 1 in buyer.built_wonder_stages:
            return 1

    if resource in MANUFACTURED_RESOURCES:
        if "Marketplace" in built:
            return 1

    return 2


# ------------------------------------------------------
# Pre-Commit Affordability & Optimal Purchase Planner
# ------------------------------------------------------
def compute_missing_resources(
    buyer: PeerTableauView,
    required_resources: Dict[str, int],
) -> Dict[str, int]:
    """
    Computes how many units of each resource the buyer still lacks after using
    their own fixed production and any multi-resource choice cards (e.g., Caravansery/Forum).
    """
    needed = Counter({res: qty for res, qty in required_resources.items() if qty > 0})

    for res, qty in buyer.tradable_production.items():
        if res in needed:
            used = min(needed[res], qty)
            needed[res] -= used
            if needed[res] == 0:
                del needed[res]

    if not needed or not buyer.self_choice_production:
        return dict(needed)

    choices = [c for c in buyer.self_choice_production if any(r in needed for r in c)]

    def _search(idx: int, rem: Counter) -> Counter:
        if not rem or idx == len(choices):
            return rem
        best = rem
        for opt in choices[idx]:
            if rem.get(opt, 0) > 0:
                nxt = rem.copy()
                nxt[opt] -= 1
                if nxt[opt] == 0:
                    del nxt[opt]
                candidate = _search(idx + 1, nxt)
                if sum(candidate.values()) < sum(best.values()):
                    best = candidate
                    if not best:
                        return best
        candidate = _search(idx + 1, rem)
        if sum(candidate.values()) < sum(best.values()):
            best = candidate
        return best

    final_missing = _search(0, needed)
    return dict(final_missing)


def evaluate_build_affordability(
    buyer: PeerTableauView,
    buyer_coins: int,
    card_name: str,
    resource_cost: Dict[str, int],
    coin_cost: int = 0,
    chain_from: Optional[List[str]] = None,
    left_neighbor: Optional[PeerTableauView] = None,
    right_neighbor: Optional[PeerTableauView] = None,
) -> AffordabilityResult:
    if card_name in buyer.built_cards:
        return AffordabilityResult(
            affordable=False,
            is_free_chain=False,
            coin_cost_to_bank=coin_cost,
            missing_resources=dict(resource_cost),
            minimum_trade_coins=0,
            total_coin_cost=coin_cost,
            recommended_purchases=[],
        )

    if chain_from and any(prereq in buyer.built_cards for prereq in chain_from):
        return AffordabilityResult(
            affordable=True,
            is_free_chain=True,
            coin_cost_to_bank=0,
            missing_resources={},
            minimum_trade_coins=0,
            total_coin_cost=0,
            recommended_purchases=[],
        )

    missing = compute_missing_resources(buyer, resource_cost)
    purchases: List[TradePurchase] = []
    trade_coins = 0

    for res, qty_needed in missing.items():
        options: List[Tuple[int, PeerTableauView, int]] = []
        if left_neighbor is not None:
            avail_l = left_neighbor.tradable_production.get(res, 0)
            if avail_l > 0:
                options.append((compute_unit_price(buyer, "LEFT", res), left_neighbor, avail_l))
        if right_neighbor is not None:
            avail_r = right_neighbor.tradable_production.get(res, 0)
            if avail_r > 0:
                options.append((compute_unit_price(buyer, "RIGHT", res), right_neighbor, avail_r))

        options.sort(key=lambda item: item[0])
        remaining_for_res = qty_needed
        for unit_price, neighbor, avail in options:
            if remaining_for_res <= 0:
                break
            buy_qty = min(remaining_for_res, avail)
            cost = buy_qty * unit_price
            purchases.append(
                TradePurchase(
                    from_seat=neighbor.seat,
                    resource=res,
                    qty=buy_qty,
                    price_per_unit=unit_price,
                    total_coins=cost,
                )
            )
            trade_coins += cost
            remaining_for_res -= buy_qty

        if remaining_for_res > 0:
            return AffordabilityResult(
                affordable=False,
                is_free_chain=False,
                coin_cost_to_bank=coin_cost,
                missing_resources=missing,
                minimum_trade_coins=trade_coins,
                total_coin_cost=coin_cost + trade_coins,
                recommended_purchases=[],
            )

    total_cost = coin_cost + trade_coins
    return AffordabilityResult(
        affordable=(buyer_coins >= total_cost),
        is_free_chain=False,
        coin_cost_to_bank=coin_cost,
        missing_resources=missing,
        minimum_trade_coins=trade_coins,
        total_coin_cost=total_cost,
        recommended_purchases=purchases,
    )


# -----------------------------------------
# Stateful Resource Trading Manager 
# -----------------------------------------
class ResourceTradingManager:

    def __init__(
        self,
        self_seat: int,
        self_peer_id: int,
        timeout_sec: float = T_RESOURCE_TIMEOUT,
        on_resource_timeout: Optional[Callable[[int], None]] = None,
    ):
        self.self_seat = self_seat
        self.self_peer_id = self_peer_id
        self.timeout_sec = timeout_sec
        self.on_resource_timeout = on_resource_timeout

        # Seller-side active offers: (buyer_seat, resource) -> (qty_available, price_per_unit)
        self.active_offers_sent: Dict[Tuple[int, str], Tuple[int, int]] = {}
        self.coins_earned_this_turn: int = 0

        # Buyer-side state for the current turn's RESOLVE step
        self.pending_queries: Dict[Tuple[int, str], Dict] = {}
        self.received_offers: Dict[Tuple[int, str], Dict] = {}
        self.completed_purchases: List[TradePurchase] = []

    def reset_turn_state(self) -> None:
        self.active_offers_sent.clear()
        self.coins_earned_this_turn = 0
        self.pending_queries.clear()
        self.received_offers.clear()
        self.completed_purchases.clear()

    # -----------------------------------------------------------------------
    # Seller Role: Answering RESOURCE_QUERY and Verifying RESOURCE_BUY
    # -----------------------------------------------------------------------
    def handle_incoming_query(
        self,
        seller_view: PeerTableauView,
        buyer_view: PeerTableauView,
        buyer_direction_from_seller: str,  # "LEFT" or "RIGHT" (buyer's seat relative to seller)
        resource: str,
        requested_qty: int,
    ) -> Dict[str, int]:
        if resource not in VALID_RESOURCES:
            raise PacketValidationError(f"Invalid resource queried: {resource}")

        seller_side_relative_to_buyer = "RIGHT" if buyer_direction_from_seller == "LEFT" else "LEFT"
        unit_price = compute_unit_price(buyer_view, seller_side_relative_to_buyer, resource)
        qty_available = seller_view.tradable_production.get(resource, 0)

        self.active_offers_sent[(buyer_view.seat, resource)] = (qty_available, unit_price)
        return {
            "resource": resource,
            "qty_available": qty_available,
            "price_per_unit": unit_price,
        }

    def handle_incoming_buy(
        self,
        buyer_seat: int,
        resource: str,
        qty: int,
        coins: int,
    ) -> bool:
        offer = self.active_offers_sent.get((buyer_seat, resource))
        if offer is None:
            raise PacketValidationError(
                f"Received RESOURCE_BUY for {resource} from seat {buyer_seat} without prior offer",
                error_code="OUT_OF_PHASE",
            )

        qty_available, price_per_unit = offer
        if qty <= 0 or qty > qty_available:
            raise PacketValidationError(
                f"RESOURCE_BUY qty {qty} exceeds offered qty_available {qty_available}",
                error_code="MALFORMED_MESSAGE",
            )

        expected_coins = qty * price_per_unit
        if coins != expected_coins:
            raise PacketValidationError(
                f"RESOURCE_BUY coins {coins} != expected {expected_coins} ({qty} * {price_per_unit})",
                error_code="MALFORMED_MESSAGE",
            )

        self.active_offers_sent[(buyer_seat, resource)] = (qty_available - qty, price_per_unit)
        self.coins_earned_this_turn += coins
        return True

    # -----------------------------------------------------------------------
    # Buyer Role: Sending Queries, Retrying Once on Timeout, Buying or Fallback
    # -----------------------------------------------------------------------
    def register_outgoing_query(self, neighbor_seat: int, resource: str, qty: int, now: Optional[float] = None) -> Dict:
        ts = time.monotonic() if now is None else now
        self.pending_queries[(neighbor_seat, resource)] = {
            "neighbor_seat": neighbor_seat,
            "resource": resource,
            "qty": qty,
            "sent_at": ts,
            "retries": 0,
            "timed_out": False,
        }
        return {"resource": resource, "qty": qty}

    def record_incoming_offer(self, neighbor_seat: int, offer_payload: Dict) -> None:
        res = offer_payload["resource"]
        self.received_offers[(neighbor_seat, res)] = {
            "neighbor_seat": neighbor_seat,
            "resource": res,
            "qty_available": offer_payload["qty_available"],
            "price_per_unit": offer_payload["price_per_unit"],
        }
        self.pending_queries.pop((neighbor_seat, res), None)

    def poll_query_timeouts(self, now: Optional[float] = None) -> Tuple[List[Tuple[int, Dict]], List[int]]:
        ts = time.monotonic() if now is None else now
        to_resend: List[Tuple[int, Dict]] = []
        unresponsive_seats: List[int] = []

        for key, entry in list(self.pending_queries.items()):
            if entry["timed_out"]:
                continue
            if (ts - entry["sent_at"]) >= self.timeout_sec:
                if entry["retries"] == 0:
                    entry["retries"] = 1
                    entry["sent_at"] = ts
                    to_resend.append((entry["neighbor_seat"], {"resource": entry["resource"], "qty": entry["qty"]}))
                else:
                    entry["timed_out"] = True
                    neighbor = entry["neighbor_seat"]
                    if neighbor not in unresponsive_seats:
                        unresponsive_seats.append(neighbor)
                        if self.on_resource_timeout is not None:
                            self.on_resource_timeout(neighbor)

        return to_resend, unresponsive_seats

    def finalize_purchases(
        self,
        missing_resources: Dict[str, int],
        available_coins: int,
    ) -> Tuple[bool, List[TradePurchase]]:
        selected: List[TradePurchase] = []
        total_coins = 0

        for res, qty_needed in missing_resources.items():
            if qty_needed <= 0:
                continue
            matching_offers = [
                off for (seat, r), off in self.received_offers.items()
                if r == res and off["qty_available"] > 0
            ]
            matching_offers.sort(key=lambda o: o["price_per_unit"])

            rem = qty_needed
            for off in matching_offers:
                if rem <= 0:
                    break
                take = min(rem, off["qty_available"])
                cost = take * off["price_per_unit"]
                selected.append(
                    TradePurchase(
                        from_seat=off["neighbor_seat"],
                        resource=res,
                        qty=take,
                        price_per_unit=off["price_per_unit"],
                        total_coins=cost,
                    )
                )
                total_coins += cost
                rem -= take

            if rem > 0:
                return False, []

        if total_coins > available_coins:
            return False, []

        self.completed_purchases = selected
        return True, selected

    @staticmethod
    def build_fallback_discard_announcement(age: int, turn: int) -> Dict:
        return {"action": "DISCARD", "age": age, "turn": turn}

class ResourceTradingHooks(_BaseDraftHooks):
    """
    Implements Derk's DraftHooks directly inside resource_trading.py so no separate
    bridge file is needed. Attach to Derk's GameCore via `attach_to_core(...)`.
    """

    def __init__(
        self,
        core,
        card_db: Optional[Dict[str, Dict]] = None,
        wonder_db: Optional[Dict[Tuple[str, str], Dict]] = None,
        initial_coins: int = 3,
        on_turn_prompt: Optional[Callable] = None,
        on_age_done: Optional[Callable] = None,
        on_game_done: Optional[Callable] = None,
    ):
        self.core = core
        self.card_db = card_db or {}
        self.wonder_db = wonder_db or {}
        self.on_turn_prompt = on_turn_prompt
        self.on_age_done = on_age_done
        self.on_game_done = on_game_done

        self.coins_by_pid: Dict[int, int] = {pid: initial_coins for pid in core.m.all_ids}
        self.tableaux: Dict[int, PeerTableauView] = {}
        self._active_resolve: Optional[Dict] = None

        self.trading = ResourceTradingManager(
            self_seat=0,
            self_peer_id=core.m.my_id,
            on_resource_timeout=self._on_neighbor_timeout,
        )

        self.core.extra_handlers[MSG_RESOURCE_QUERY] = self._on_resource_query
        self.core.extra_handlers[MSG_RESOURCE_OFFER] = self._on_resource_offer
        self.core.extra_handlers[MSG_RESOURCE_BUY] = self._on_resource_buy
        self.core.extra_handlers[MSG_ACTION_ANNOUNCE] = self._on_action_announce

    def _init_tableaux(self, layout: Dict) -> None:
        if self.tableaux:
            return
        self.trading.self_seat = layout["seat_of"][self.core.m.my_id]
        for pid, seat in layout["seat_of"].items():
            board, side = layout["boards"][pid]
            start_res = self.wonder_db.get((board, side), {}).get("starting_resource")
            prod = {start_res: 1} if start_res else {}
            self.tableaux[pid] = PeerTableauView(
                seat=seat,
                peer_id=pid,
                wonder_board=board,
                wonder_side=side,
                tradable_production=prod,
            )

    def _on_neighbor_timeout(self, neighbor_seat: int) -> None:
        neighbor_pid = self.core.m.peer_at_seat(neighbor_seat)
        if neighbor_pid is not None:
            self.core.resource_timeout(neighbor_pid)

    # --- DraftHooks interface ---
    def on_turn_start(self, engine, age, turn, hand):
        self._init_tableaux(engine.layout)
        self.trading.reset_turn_state()
        if self.on_turn_prompt is not None:
            self.on_turn_prompt(engine, age, turn, hand)

    def can_build(self, engine, card_id):
        self._init_tableaux(engine.layout)
        me = self.core.m.my_id
        left_pid = self.core.m.left_of(me)
        right_pid = self.core.m.right_of(me)
        card = self.card_db.get(card_id, {})

        result = evaluate_build_affordability(
            buyer=self.tableaux[me],
            buyer_coins=self.coins_by_pid[me],
            card_name=card_id,
            resource_cost=card.get("cost", {}),
            coin_cost=card.get("coin_cost", 0),
            chain_from=card.get("chain_from", []),
            left_neighbor=self.tableaux.get(left_pid),
            right_neighbor=self.tableaux.get(right_pid),
        )
        return result.affordable

    def on_reveal(self, engine, pid, payload):
        self._init_tableaux(engine.layout)
        if payload.get("action") != "BUILD" or pid not in self.tableaux:
            return
        card_id = payload.get("card_id")
        if not card_id or card_id not in self.card_db:
            return

        left_pid = self.core.m.left_of(pid)
        right_pid = self.core.m.right_of(pid)
        card = self.card_db[card_id]

        result = evaluate_build_affordability(
            buyer=self.tableaux[pid],
            buyer_coins=self.coins_by_pid[pid],
            card_name=card_id,
            resource_cost=card.get("cost", {}),
            coin_cost=card.get("coin_cost", 0),
            chain_from=card.get("chain_from", []),
            left_neighbor=self.tableaux.get(left_pid),
            right_neighbor=self.tableaux.get(right_pid),
        )
        if not result.affordable:
            self.core.dm.report(
                "PROTOCOL_VIOLATION",
                pid,
                f"revealed unaffordable BUILD for {card_id} (coins={self.coins_by_pid[pid]}, "
                f"needed={result.total_coin_cost})",
            )

    def resolve(self, engine, age, turn, card_id, action, nonce, done):
        self._init_tableaux(engine.layout)
        me = self.core.m.my_id

        if action != "BUILD":
            if action == "DISCARD":
                self.coins_by_pid[me] += 3
                announce = {"action": "DISCARD", "age": age, "turn": turn}
            else:
                stage_idx = len(self.tableaux[me].built_wonder_stages) + 1
                self._record_wonder_stage(me, stage_idx)
                announce = {"action": "WONDER_STAGE", "age": age, "turn": turn, "stage_index": stage_idx}
            self.core.net.broadcast(MSG_ACTION_ANNOUNCE, announce)
            done(action)
            return

        left_pid = self.core.m.left_of(me)
        right_pid = self.core.m.right_of(me)
        card = self.card_db.get(card_id, {})

        plan = evaluate_build_affordability(
            buyer=self.tableaux[me],
            buyer_coins=self.coins_by_pid[me],
            card_name=card_id,
            resource_cost=card.get("cost", {}),
            coin_cost=card.get("coin_cost", 0),
            chain_from=card.get("chain_from", []),
            left_neighbor=self.tableaux.get(left_pid),
            right_neighbor=self.tableaux.get(right_pid),
        )

        if not plan.missing_resources:
            self.coins_by_pid[me] -= plan.coin_cost_to_bank
            self._record_built_card(me, card_id)
            announce = {
                "action": "BUILD",
                "age": age,
                "turn": turn,
                "card_id": card_id,
                "cost_paid": {"coins": plan.coin_cost_to_bank, "resources_bought": []},
            }
            self.core.net.broadcast(MSG_ACTION_ANNOUNCE, announce)
            done("BUILD")
            return

        now = self.core.clock()
        self._active_resolve = {
            "age": age,
            "turn": turn,
            "card_id": card_id,
            "plan": plan,
            "done": done,
        }
        for res, qty in plan.missing_resources.items():
            for n_pid in (left_pid, right_pid):
                if n_pid is not None and self.tableaux[n_pid].tradable_production.get(res, 0) > 0:
                    n_seat = self.tableaux[n_pid].seat
                    q_payload = self.trading.register_outgoing_query(n_seat, res, qty, now=now)
                    self.core.net.send(n_pid, MSG_RESOURCE_QUERY, q_payload)

    def on_age_complete(self, engine, age, done):
        if self.on_age_done is not None:
            self.on_age_done(engine, age, done)
        else:
            done()

    def on_draft_complete(self, engine):
        if self.on_game_done is not None:
            self.on_game_done(engine)

    def tick(self) -> None:
        """Polls T_RESOURCE_TIMEOUT retries and finalizes pending purchases."""
        if self._active_resolve is None:
            return

        now = self.core.clock()
        resends, _ = self.trading.poll_query_timeouts(now=now)
        for neighbor_seat, q_payload in resends:
            n_pid = self.core.m.peer_at_seat(neighbor_seat)
            if n_pid is not None:
                self.core.net.send(n_pid, MSG_RESOURCE_QUERY, q_payload)

        if any(not q["timed_out"] for q in self.trading.pending_queries.values()):
            return

        ctx = self._active_resolve
        self._active_resolve = None
        me = self.core.m.my_id
        plan = ctx["plan"]
        available_for_trade = self.coins_by_pid[me] - plan.coin_cost_to_bank

        ok, purchases = self.trading.finalize_purchases(plan.missing_resources, available_for_trade)
        if not ok:
            self.coins_by_pid[me] += 3
            fallback = self.trading.build_fallback_discard_announcement(ctx["age"], ctx["turn"])
            self.core.net.broadcast(MSG_ACTION_ANNOUNCE, fallback)
            ctx["done"]("DISCARD")
            return

        bought_log = []
        total_trade_coins = 0
        for p in purchases:
            seller_pid = self.core.m.peer_at_seat(p.from_seat)
            self.core.net.send(
                seller_pid,
                MSG_RESOURCE_BUY,
                {"resource": p.resource, "qty": p.qty, "coins": p.total_coins},
            )
            bought_log.append({"from_seat": p.from_seat, "resource": p.resource, "qty": p.qty})
            total_trade_coins += p.total_coins

        self.coins_by_pid[me] -= (plan.coin_cost_to_bank + total_trade_coins)
        self._record_built_card(me, ctx["card_id"])
        announce = {
            "action": "BUILD",
            "age": ctx["age"],
            "turn": ctx["turn"],
            "card_id": ctx["card_id"],
            "cost_paid": {"coins": plan.coin_cost_to_bank, "resources_bought": bought_log},
        }
        self.core.net.broadcast(MSG_ACTION_ANNOUNCE, announce)
        ctx["done"]("BUILD")

    # --- Wire Handlers ---
    def _on_resource_query(self, sender_pid: int, payload: Dict) -> None:
        if sender_pid not in self.tableaux:
            return
        me = self.core.m.my_id
        direction = "LEFT" if sender_pid == self.core.m.left_of(me) else "RIGHT"
        offer = self.trading.handle_incoming_query(
            seller_view=self.tableaux[me],
            buyer_view=self.tableaux[sender_pid],
            buyer_direction_from_seller=direction,
            resource=payload["resource"],
            requested_qty=payload["qty"],
        )
        self.core.net.send(sender_pid, MSG_RESOURCE_OFFER, offer)

    def _on_resource_offer(self, sender_pid: int, payload: Dict) -> None:
        if sender_pid not in self.tableaux:
            return
        sender_seat = self.tableaux[sender_pid].seat
        self.trading.record_incoming_offer(sender_seat, payload)
        self.tick()

    def _on_resource_buy(self, sender_pid: int, payload: Dict) -> None:
        """
        Validates the incoming RESOURCE_BUY against the active offer.
        Coin balances for both buyer and seller are updated cleanly once when
        the buyer broadcasts ACTION_ANNOUNCE (preventing double-counting).
        """
        if sender_pid not in self.tableaux:
            return
        sender_seat = self.tableaux[sender_pid].seat
        self.trading.handle_incoming_buy(
            buyer_seat=sender_seat,
            resource=payload["resource"],
            qty=payload["qty"],
            coins=payload["coins"],
        )

    def _on_action_announce(self, sender_pid: int, payload: Dict) -> None:
        """
        Updates the Public Log view and reconciles coin balances across all peers.
        Also enforces Section 7.8 Step 5: a zero-cost BUILD must match a valid
        chain_from prerequisite (or an inherently free card), else PROTOCOL_VIOLATION.
        """
        if sender_pid not in self.tableaux:
            return
        if sender_pid == self.core.m.my_id:
            return

        act = payload["action"]
        if act == "BUILD":
            card_id = payload["card_id"]
            cp = payload["cost_paid"]

            if cp["coins"] == 0 and not cp["resources_bought"] and card_id in self.card_db:
                card = self.card_db[card_id]
                has_resource_or_coin_cost = bool(card.get("cost")) or card.get("coin_cost", 0) > 0
                chain_prereqs = card.get("chain_from", [])
                built_set = set(self.tableaux[sender_pid].built_cards)
                if has_resource_or_coin_cost and not any(p in built_set for p in chain_prereqs):
                    self.core.dm.report(
                        "PROTOCOL_VIOLATION",
                        sender_pid,
                        f"zero-cost BUILD for {card_id} without a valid chain_from prerequisite",
                    )

            self._record_built_card(sender_pid, card_id)
            self.coins_by_pid[sender_pid] -= cp["coins"]
            for item in cp["resources_bought"]:
                seller_pid = self.core.m.peer_at_seat(item["from_seat"])
                direction = "LEFT" if seller_pid == self.core.m.left_of(sender_pid) else "RIGHT"
                unit_p = compute_unit_price(self.tableaux[sender_pid], direction, item["resource"])
                spent = item["qty"] * unit_p
                self.coins_by_pid[sender_pid] -= spent
                if seller_pid is not None:
                    self.coins_by_pid[seller_pid] += spent
        elif act == "WONDER_STAGE":
            self._record_wonder_stage(sender_pid, payload["stage_index"])
        elif act == "DISCARD":
            self.coins_by_pid[sender_pid] += 3

    def _record_built_card(self, pid: int, card_id: str) -> None:
        tab = self.tableaux[pid]
        tab.built_cards.append(card_id)
        card = self.card_db.get(card_id, {})
        for res, qty in card.get("produces", {}).items():
            tab.tradable_production[res] = tab.tradable_production.get(res, 0) + qty
        if "produces_choice" in card:
            tab.self_choice_production.append(set(card["produces_choice"]))

    def _record_wonder_stage(self, pid: int, stage_index: int) -> None:
        tab = self.tableaux[pid]
        tab.built_wonder_stages.add(stage_index)
        stages = self.wonder_db.get((tab.wonder_board, tab.wonder_side), {}).get("stages", [])
        if 1 <= stage_index <= len(stages):
            stage = stages[stage_index - 1]
            for res, qty in stage.get("produces", {}).items():
                tab.tradable_production[res] = tab.tradable_production.get(res, 0) + qty
            if "produces_choice" in stage:
                tab.self_choice_production.append(set(stage["produces_choice"]))                    


def attach_to_core(core, card_db=None, wonder_db=None, **kwargs) -> ResourceTradingHooks:
    """
    One-line helper to bind ResourceTradingHooks onto Derk's GameCore instance
    and ensure core.tick() automatically drives trading timeout retries.
    """
    hooks = ResourceTradingHooks(core, card_db=card_db, wonder_db=wonder_db, **kwargs)
    core.hooks = hooks
    return hooks