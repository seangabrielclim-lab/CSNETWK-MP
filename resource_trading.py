
import secrets
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from codec import (
    RAW_RESOURCES,
    MANUFACTURED_RESOURCES,
    VALID_RESOURCES,
    PacketValidationError,
)

T_RESOURCE_TIMEOUT = 5.0 


@dataclass
class PeerTableauView:
    """
    Publicly observable state of a peer derived strictly from the Public Log
    """
    seat: int
    peer_id: int
    wonder_board: str
    wonder_side: str
    built_cards: List[str] = field(default_factory=list)
    built_wonder_stages: Set[int] = field(default_factory=set)  # 1-based stage indices
    # Fixed/tradable resources produced by Brown/Grey cards and starting Wonder resource.
    # Note: Yellow/Wonder choice resources cannot be sold to neighbors
    # in standard 7 Wonders rules; only Brown, Grey, and starting Wonder resource are tradable.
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


@dataclass
class IncidentState:
    """
    Tracks a T_RESOURCE_TIMEOUT incident across the mesh until consensus is reached.
    """
    incident_id: str
    reporter_seat: int
    offending_peer_seat: int
    created_at: float
    corroborated_by_seats: Set[int] = field(default_factory=set)
    local_ping_attempts: int = 0
    local_ping_sent_at: Optional[float] = None
    local_pong_received: bool = False
    resolved_disconnected: bool = False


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


# ---------------------------------------------------
# Pre-Commit Affordability & Optimal Purchase Planner 
# ---------------------------------------------------
def compute_missing_resources(
    buyer: PeerTableauView,
    required_resources: Dict[str, int],
) -> Dict[str, int]:
    """
    Computes how many units of each resource the buyer still lacks after using
    their own fixed production and any multi-resource choice cards
    """
    needed = Counter({res: qty for res, qty in required_resources.items() if qty > 0})

    # 1. Subtract fixed own production
    for res, qty in buyer.tradable_production.items():
        if res in needed:
            used = min(needed[res], qty)
            needed[res] -= used
            if needed[res] == 0:
                del needed[res]

    if not needed or not buyer.self_choice_production:
        return dict(needed)

    # 2. Greedily/backtracking assign choice production slots to cover remaining needs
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
    """
    Determines BEFORE CARD_COMMIT whether a BUILD is payable using
    only the buyer's Public Log view and current coin count.
    """
    # Duplicate structure rule: cannot build a card with the exact same name twice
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

    # Free build via chaining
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
        options: List[Tuple[int, PeerTableauView, int]] = []  # (unit_price, neighbor, avail_qty)
        if left_neighbor is not None:
            avail_l = left_neighbor.tradable_production.get(res, 0)
            if avail_l > 0:
                options.append((compute_unit_price(buyer, "LEFT", res), left_neighbor, avail_l))
        if right_neighbor is not None:
            avail_r = right_neighbor.tradable_production.get(res, 0)
            if avail_r > 0:
                options.append((compute_unit_price(buyer, "RIGHT", res), right_neighbor, avail_r))

        # Buy cheapest units first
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
            # Neither neighbor (or combined neighbors) produces enough of this resource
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


# -------------------------------------------------------
# Stateful Resource Trading & Incident Consensus Manager 
# -------------------------------------------------------
class ResourceTradingManager:

    def __init__(self, self_seat: int, self_peer_id: int, timeout_sec: float = T_RESOURCE_TIMEOUT):
        self.self_seat = self_seat
        self.self_peer_id = self_peer_id
        self.timeout_sec = timeout_sec

        # Seller-side active offers: (buyer_seat, resource) -> (qty_available, price_per_unit)
        self.active_offers_sent: Dict[Tuple[int, str], Tuple[int, int]] = {}
        self.coins_earned_this_turn: int = 0

        # Buyer-side state for the current turn's RESOLVE step
        self.pending_queries: Dict[Tuple[int, str], Dict] = {}
        self.received_offers: Dict[Tuple[int, str], Dict] = {}
        self.completed_purchases: List[TradePurchase] = []

        # Mesh-wide timeout consensus tracking: incident_id -> IncidentState
        self.incidents: Dict[str, IncidentState] = {}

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
        """
        Prepares the RESOURCE_OFFER payload in response to a neighbor's RESOURCE_QUERY.
        Note: If the buyer sits to the seller's LEFT, then the seller sits to the buyer's RIGHT.
        """
        if resource not in VALID_RESOURCES:
            raise PacketValidationError(f"Invalid resource queried: {resource}")

        # Flip direction because discounts depend on the buyer's relation to the seller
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
        """
        Validates a neighbor's RESOURCE_BUY against our most recent RESOURCE_OFFER.
        A neighbor MUST NOT decline a valid RESOURCE_BUY.
        Returns True if valid and records the coins earned; raises PacketValidationError otherwise.
        """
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

        # Deduct sold capacity for this turn and credit seller's coins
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
                    if entry["neighbor_seat"] not in unresponsive_seats:
                        unresponsive_seats.append(entry["neighbor_seat"])

        return to_resend, unresponsive_seats

    def finalize_purchases(
        self,
        missing_resources: Dict[str, int],
        available_coins: int,
    ) -> Tuple[bool, List[TradePurchase]]:
        """
        Selects the cheapest combination of received RESOURCE_OFFERs to cover
        missing_resources within available_coins.
        Returns (success, purchases_to_send). If False, caller MUST fall back to DISCARD.
        """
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
        """
        When no neighbor supplies a needed resource in time, the buyer
        broadcasts ACTION_ANNOUNCE as a DISCARD (+3 coins).
        """
        return {"action": "DISCARD", "age": age, "turn": turn}

    # ------------------------------------------------
    # Consensus Incident Handling (ERROR + PING/PONG)
    # ------------------------------------------------
    @staticmethod
    def generate_incident_id() -> str:
        return secrets.token_hex(8)

    def create_local_timeout_incident(self, offending_peer_seat: int, now: Optional[float] = None) -> Dict:
        """
        Called by the querying peer after a neighbor fails to reply to RESOURCE_QUERY
        even after 1 retry. Creates an IncidentState and returns the ERROR payload to broadcast.
        """
        ts = time.monotonic() if now is None else now
        inc_id = self.generate_incident_id()
        state = IncidentState(
            incident_id=inc_id,
            reporter_seat=self.self_seat,
            offending_peer_seat=offending_peer_seat,
            created_at=ts,
            corroborated_by_seats={self.self_seat},
        )
        self.incidents[inc_id] = state
        return {
            "code": "TIMEOUT",
            "offending_peer": offending_peer_seat,
            "detail": f"RESOURCE_QUERY timeout against seat {offending_peer_seat} after retry",
            "incident_id": inc_id,
        }

    def receive_timeout_error_report(
        self,
        sender_seat: int,
        error_payload: Dict,
        live_seats: Set[int],
        now: Optional[float] = None,
    ) -> Dict[str, Optional[object]]:
        """
        Handles an incoming broadcast ERROR { code: "TIMEOUT", offending_peer, incident_id }.
          - Records sender_seat's corroboration for that exact incident_id.
          - If we have not yet probed offending_peer for this incident, schedules a PING check.
          - Checks whether ALL live peers (excluding offending_peer) have now corroborated
            this exact incident_id -> if so, consensus is reached to mark offending_peer DISCONNECTED.
        """
        ts = time.monotonic() if now is None else now
        inc_id = error_payload.get("incident_id")
        offending_seat = error_payload["offending_peer"]

        if not inc_id:
            return {"action": "IGNORE", "should_disconnect_offender": False}

        inc = self.incidents.get(inc_id)
        if inc is None:
            inc = IncidentState(
                incident_id=inc_id,
                reporter_seat=sender_seat,
                offending_peer_seat=offending_seat,
                created_at=ts,
            )
            self.incidents[inc_id] = inc

        # Guard against conflicting reports reusing an incident_id for a different peer
        if inc.offending_peer_seat != offending_seat:
            return {"action": "IGNORE", "should_disconnect_offender": False}

        inc.corroborated_by_seats.add(sender_seat)

        # Check if consensus across all live peers (other than the offender) is already met
        required_voters = {s for s in live_seats if s != offending_seat}
        if required_voters and required_voters.issubset(inc.corroborated_by_seats):
            inc.resolved_disconnected = True
            return {
                "action": "CONSENSUS_DISCONNECT",
                "offending_peer": offending_seat,
                "incident_id": inc_id,
                "should_disconnect_offender": True,
            }

        # Otherwise, if this peer hasn't started its own PING/PONG verification yet, start it now
        if self.self_seat != offending_seat and self.self_seat not in inc.corroborated_by_seats and inc.local_ping_attempts == 0:
            inc.local_ping_attempts = 1
            inc.local_ping_sent_at = ts
            return {
                "action": "SEND_PING",
                "target_seat": offending_seat,
                "incident_id": inc_id,
                "should_disconnect_offender": False,
            }

        return {"action": "RECORDED", "should_disconnect_offender": False}

    def record_pong_from_peer(self, peer_seat: int) -> None:
        """Marks any active incident probing peer_seat as answered (so we will NOT corroborate)."""
        for inc in self.incidents.values():
            if inc.offending_peer_seat == peer_seat and not inc.resolved_disconnected:
                inc.local_pong_received = True

    def poll_incident_pings(
        self,
        live_seats: Set[int],
        now: Optional[float] = None,
    ) -> Tuple[List[Tuple[int, str]], List[Dict], List[int]]:
        ts = time.monotonic() if now is None else now
        pings_to_send: List[Tuple[int, str]] = []
        errors_to_broadcast: List[Dict] = []
        disconnected_seats: List[int] = []

        for inc in self.incidents.values():
            if inc.resolved_disconnected or inc.local_pong_received:
                continue
            if self.self_seat == inc.offending_peer_seat or self.self_seat in inc.corroborated_by_seats:
                continue
            if inc.local_ping_sent_at is None:
                continue

            if (ts - inc.local_ping_sent_at) >= self.timeout_sec:
                if inc.local_ping_attempts == 1:
                    inc.local_ping_attempts = 2
                    inc.local_ping_sent_at = ts
                    pings_to_send.append((inc.offending_peer_seat, inc.incident_id))
                elif inc.local_ping_attempts >= 2:
                    inc.corroborated_by_seats.add(self.self_seat)
                    errors_to_broadcast.append(
                        {
                            "code": "TIMEOUT",
                            "offending_peer": inc.offending_peer_seat,
                            "detail": f"Corroborated TIMEOUT for seat {inc.offending_peer_seat}",
                            "incident_id": inc.incident_id,
                        }
                    )
                    required_voters = {s for s in live_seats if s != inc.offending_peer_seat}
                    if required_voters and required_voters.issubset(inc.corroborated_by_seats):
                        inc.resolved_disconnected = True
                        disconnected_seats.append(inc.offending_peer_seat)

        return pings_to_send, errors_to_broadcast, disconnected_seats