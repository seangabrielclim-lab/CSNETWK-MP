
import hashlib
import secrets
import struct
import unittest

from codec import (
    FLAG_ACK,
    FLAG_RETRANSMIT,
    HEADER_SIZE,
    LOBBY_SENDER_SENTINEL,
    MAX_DATAGRAM_SIZE,
    MESSAGE_NAMES,
    MSG_ACTION_ANNOUNCE,
    MSG_AGE_END,
    MSG_CARD_COMMIT,
    MSG_CARD_REVEAL,
    MSG_DIRECT_MESSAGE,
    MSG_DISCONNECT,
    MSG_ERROR,
    MSG_GAME_END,
    MSG_GROUP_MESSAGE,
    MSG_HAND_PASS,
    MSG_HELLO,
    MSG_HELLO_ACK,
    MSG_LOBBY_LEAVE,
    MSG_LOBBY_PRESENCE,
    MSG_LOBBY_START_ACK,
    MSG_LOBBY_START_VOTE,
    MSG_PING,
    MSG_PONG,
    MSG_RESOURCE_BUY,
    MSG_RESOURCE_OFFER,
    MSG_RESOURCE_QUERY,
    MSG_RING_CONFIRM,
    MSG_SCORE_REPORT,
    MSG_SEED_COMMIT,
    MSG_SEED_REVEAL,
    PacketValidationError,
    build_action_announce,
    build_age_end,
    build_card_commit,
    build_card_reveal,
    build_direct_message,
    build_disconnect,
    build_error,
    build_game_end,
    build_group_message,
    build_hand_pass,
    build_hello,
    build_hello_ack,
    build_lobby_leave,
    build_lobby_presence,
    build_lobby_start_ack,
    build_lobby_start_vote,
    build_ping,
    build_pong,
    build_resource_buy,
    build_resource_offer,
    build_resource_query,
    build_ring_confirm,
    build_score_report,
    build_seed_commit,
    build_seed_reveal,
    deserialize_packet,
    serialize_packet,
    unpack_for_verbose_logger,
)
from resource_trading import (
    PeerTableauView,
    ResourceTradingManager,
    compute_unit_price,
    evaluate_build_affordability,
)
import constants
import states
import verboseLogger
import military_scoring


class TestCodecAllMessages(unittest.TestCase):
    def setUp(self):
        self.session_id = hashlib.sha256(b"cs-netwk-w3").digest()[:16]
        self.hash64 = "a" * 64
        self.peer_hex1 = "1" * 32
        self.peer_hex2 = "2" * 32
        self.peer_hex3 = "3" * 32

    def test_all_25_message_types_roundtrip(self):
        packets = [
            build_lobby_presence(self.session_id, self.peer_hex1, "Alice", "192.168.1.10", 50001),
            build_lobby_leave(self.session_id, self.peer_hex1),
            build_lobby_start_vote(self.session_id, [self.peer_hex1, self.peer_hex2, self.peer_hex3]),
            build_lobby_start_ack(self.session_id, self.hash64),
            build_hello(self.session_id, 1, seq=1),
            build_hello_ack(self.session_id, 2, seq=1, ack=1),
            build_seed_commit(self.session_id, 1, seq=2, ack=1, commitment=self.hash64),
            build_seed_reveal(self.session_id, 1, seq=3, ack=2, nonce=self.hash64),
            build_ring_confirm(self.session_id, 1, seq=4, ack=3, seat=0, wonder_board="Rhodos", wonder_side="A"),
            build_card_commit(self.session_id, 1, seq=5, ack=4, age=1, turn=1, commitment=self.hash64),
            build_card_reveal(self.session_id, 1, seq=6, ack=5, age=1, turn=1, action="BUILD", nonce=self.hash64, card_id="Lumber Yard"),
            build_card_reveal(self.session_id, 1, seq=6, ack=5, age=1, turn=2, action="DISCARD", nonce=self.hash64),
            build_action_announce(
                self.session_id, 1, seq=7, ack=6, action="BUILD", age=1, turn=1,
                card_id="Baths", cost_paid={"coins": 1, "resources_bought": [{"from_seat": 1, "resource": "STONE", "qty": 1}]}
            ),
            build_action_announce(self.session_id, 1, seq=7, ack=6, action="WONDER_STAGE", age=1, turn=2, stage_index=1),
            build_action_announce(self.session_id, 1, seq=7, ack=6, action="DISCARD", age=1, turn=3),
            build_hand_pass(self.session_id, 1, seq=8, ack=7, age=1, turn=1, cards=["Altar", "Theater", "Tavern"]),
            build_hand_pass(self.session_id, 1, seq=13, ack=12, age=1, turn=6, cards=[]),
            build_resource_query(self.session_id, 1, seq=9, ack=8, resource="ORE", qty=1),
            build_resource_offer(self.session_id, 2, seq=9, ack=9, resource="ORE", qty_available=1, price_per_unit=2),
            build_resource_buy(self.session_id, 1, seq=10, ack=9, resource="ORE", qty=1, coins=2),
            build_age_end(self.session_id, 1, seq=14, ack=13, age=1, shields=3),
            build_score_report(self.session_id, 1, seq=15, ack=14, military=5, treasury=2, wonder=3, civilian=6, scientific=10, commercial=0, guilds=4),
            build_game_end(self.session_id, 1, seq=16, ack=15, winner_seat=0, final_scores=[{"seat": 0, "total": 30, "coins": 6}]),
            build_error(self.session_id, 1, seq=17, ack=16, code="TIMEOUT", offending_peer=2, detail="No offer", incident_id="0123456789abcdef"),
            build_ping(self.session_id, 1, sent_at_ms=123456789),
            build_pong(self.session_id, 2, echo_sent_at_ms=123456789),
            build_disconnect(self.session_id, 1, reason="USER_QUIT"),
            build_direct_message(self.session_id, 1, seq=18, ack=17, text="Want to trade stone?"),
            build_group_message(self.session_id, 1, seq=19, ack=18, text="Good luck everyone!"),
        ]

        seen_types = set()
        for raw in packets:
            parsed = deserialize_packet(raw, expected_session_id=self.session_id)
            self.assertEqual(parsed["version"], 1)
            self.assertEqual(parsed["session_id"], self.session_id)
            seen_types.add(parsed["msg_type"])

        self.assertEqual(seen_types, set(MESSAGE_NAMES.keys()))

    def test_header_flags_and_reserved_bits(self):
        # Reserved flag bits (2..7) and reserved byte MUST be zero on send and ignored on receipt
        raw = serialize_packet(
            MSG_HELLO, self.session_id, 1, {}, flags=0xFF, seq_num=1, ack_num=0
        )
        ver, mtype, flags, reserved, _, _, _, _, _ = struct.unpack("!BBBB16sHHII", raw[:HEADER_SIZE])
        self.assertEqual(flags, FLAG_ACK | FLAG_RETRANSMIT)
        self.assertEqual(reserved, 0)

        # Simulate foreign peer sending non-zero reserved bits/byte
        mutated = bytearray(raw)
        mutated[2] = 0xFC | FLAG_ACK
        mutated[3] = 0xAA
        parsed = deserialize_packet(bytes(mutated))
        self.assertTrue(parsed["is_ack"])
        self.assertFalse(parsed["is_retransmit"])

    def test_malformed_and_rule_violations_rejected(self):
        # 1. CARD_REVEAL with DISCARD must NOT include card_id
        with self.assertRaises(PacketValidationError):
            serialize_packet(
                MSG_CARD_REVEAL, self.session_id, 1,
                {"age": 1, "turn": 1, "action": "DISCARD", "nonce": self.hash64, "card_id": "Tavern"},
                seq_num=1,
            )

        # 2. Turn 6 HAND_PASS must have empty cards list
        with self.assertRaises(PacketValidationError):
            build_hand_pass(self.session_id, 1, seq=1, ack=0, age=1, turn=6, cards=["Tavern"])

        # 3. SCORE_REPORT with mismatched total raises SCORE_MISMATCH
        with self.assertRaises(PacketValidationError) as ctx:
            serialize_packet(
                MSG_SCORE_REPORT, self.session_id, 1,
                {"military": 1, "treasury": 1, "wonder": 1, "civilian": 1, "scientific": 1, "commercial": 1, "guilds": 1, "total": 99},
                seq_num=1,
            )
        self.assertEqual(ctx.exception.error_code, "SCORE_MISMATCH")

        # 4. Chat message > 1000 UTF-8 bytes rejected
        with self.assertRaises(PacketValidationError):
            build_group_message(self.session_id, 1, seq=1, ack=0, text="x" * 1001)

        # 5. Datagram > 1200 bytes rejected
        with self.assertRaises(PacketValidationError):
            build_hand_pass(self.session_id, 1, seq=1, ack=0, age=1, turn=1, cards=["CardNameLong" * 10] * 15)


class TestResourceTradingAndConsensus(unittest.TestCase):
    def setUp(self):
        self.buyer = PeerTableauView(
            seat=0, peer_id=1, wonder_board="Olympia", wonder_side="B",
            tradable_production={"WOOD": 1}
        )
        self.left = PeerTableauView(
            seat=2, peer_id=3, wonder_board="Rhodos", wonder_side="A",
            tradable_production={"ORE": 2, "STONE": 1, "GLASS": 1}
        )
        self.right = PeerTableauView(
            seat=1, peer_id=2, wonder_board="Alexandria", wonder_side="A",
            tradable_production={"CLAY": 1, "STONE": 1, "PAPYRUS": 1}
        )

    def test_discount_pricing_rules(self):
        # Base price is 2 coins
        self.assertEqual(compute_unit_price(self.buyer, "LEFT", "STONE"), 2)
        self.assertEqual(compute_unit_price(self.buyer, "RIGHT", "STONE"), 2)
        self.assertEqual(compute_unit_price(self.buyer, "LEFT", "GLASS"), 2)

        # West Trading Post -> 1 coin raw materials from LEFT only
        self.buyer.built_cards.append("West Trading Post")
        self.assertEqual(compute_unit_price(self.buyer, "LEFT", "STONE"), 1)
        self.assertEqual(compute_unit_price(self.buyer, "RIGHT", "STONE"), 2)
        self.assertEqual(compute_unit_price(self.buyer, "LEFT", "GLASS"), 2)

        # East Trading Post -> 1 coin raw materials from RIGHT
        self.buyer.built_cards.append("East Trading Post")
        self.assertEqual(compute_unit_price(self.buyer, "RIGHT", "CLAY"), 1)

        # Marketplace -> 1 coin manufactured goods from EITHER neighbor
        self.buyer.built_cards.append("Marketplace")
        self.assertEqual(compute_unit_price(self.buyer, "LEFT", "GLASS"), 1)
        self.assertEqual(compute_unit_price(self.buyer, "RIGHT", "PAPYRUS"), 1)

        # Olympia Side B Stage 1 -> 1 coin raw materials from EITHER neighbor (never < 1)
        buyer_olympia = PeerTableauView(
            seat=0, peer_id=1, wonder_board="Olympia", wonder_side="B", built_wonder_stages={1}
        )
        self.assertEqual(compute_unit_price(buyer_olympia, "LEFT", "ORE"), 1)
        self.assertEqual(compute_unit_price(buyer_olympia, "RIGHT", "CLAY"), 1)
        self.assertEqual(compute_unit_price(buyer_olympia, "LEFT", "GLASS"), 2)

    def test_pre_commit_affordability_and_chaining(self):
        # Needs 1 WOOD (self), 1 STONE, 1 GLASS -> missing 1 STONE + 1 GLASS = 4 coins without discounts
        res = evaluate_build_affordability(
            buyer=self.buyer,
            buyer_coins=3,
            card_name="Aqueduct",
            resource_cost={"WOOD": 1, "STONE": 1, "GLASS": 1},
            left_neighbor=self.left,
            right_neighbor=self.right,
        )
        self.assertFalse(res.affordable)
        self.assertEqual(res.total_coin_cost, 4)

        # With 4 coins, it becomes affordable
        res_ok = evaluate_build_affordability(
            buyer=self.buyer,
            buyer_coins=4,
            card_name="Aqueduct",
            resource_cost={"WOOD": 1, "STONE": 1, "GLASS": 1},
            left_neighbor=self.left,
            right_neighbor=self.right,
        )
        self.assertTrue(res_ok.affordable)

        # With prerequisite Baths built, Aqueduct chains for 0 coins
        self.buyer.built_cards.append("Baths")
        res_chain = evaluate_build_affordability(
            buyer=self.buyer,
            buyer_coins=0,
            card_name="Aqueduct",
            resource_cost={"STONE": 3},
            chain_from=["Baths"],
            left_neighbor=self.left,
            right_neighbor=self.right,
        )
        self.assertTrue(res_chain.affordable)
        self.assertTrue(res_chain.is_free_chain)
        self.assertEqual(res_chain.total_coin_cost, 0)

    def test_query_offer_buy_flow_and_timeout_fallback(self):
        buyer_mgr = ResourceTradingManager(self_seat=0, self_peer_id=1, timeout_sec=5.0)
        seller_mgr = ResourceTradingManager(self_seat=2, self_peer_id=3, timeout_sec=5.0)

        # Buyer queries Left neighbor (seat 2) for 1 ORE at t=10.0
        q_payload = buyer_mgr.register_outgoing_query(neighbor_seat=2, resource="ORE", qty=1, now=10.0)

        # Seller responds with offer
        offer_payload = seller_mgr.handle_incoming_query(
            seller_view=self.left,
            buyer_view=self.buyer,
            buyer_direction_from_seller="RIGHT",  # Buyer is to seller's RIGHT -> seller is to buyer's LEFT
            resource=q_payload["resource"],
            requested_qty=q_payload["qty"],
        )
        self.assertEqual(offer_payload, {"resource": "ORE", "qty_available": 2, "price_per_unit": 2})

        buyer_mgr.record_incoming_offer(neighbor_seat=2, offer_payload=offer_payload)
        ok, purchases = buyer_mgr.finalize_purchases(missing_resources={"ORE": 1}, available_coins=3)
        self.assertTrue(ok)
        self.assertEqual(len(purchases), 1)
        self.assertEqual(purchases[0].total_coins, 2)

        # Seller validates RESOURCE_BUY
        self.assertTrue(seller_mgr.handle_incoming_buy(buyer_seat=0, resource="ORE", qty=1, coins=2))
        self.assertEqual(seller_mgr.coins_earned_this_turn, 2)

        # Now test timeout -> single retry -> fallback discard
        buyer_mgr.reset_turn_state()
        buyer_mgr.register_outgoing_query(neighbor_seat=2, resource="STONE", qty=1, now=100.0)

        # At t=105.0 (1st timeout), should retry once
        resends, unresponsive = buyer_mgr.poll_query_timeouts(now=105.0)
        self.assertEqual(len(resends), 1)
        self.assertEqual(unresponsive, [])

        # At t=110.0 (2nd timeout), neighbor marked unresponsive -> finalize_purchases fails -> DISCARD fallback
        resends2, unresponsive2 = buyer_mgr.poll_query_timeouts(now=110.0)
        self.assertEqual(resends2, [])
        self.assertEqual(unresponsive2, [2])
        ok2, _ = buyer_mgr.finalize_purchases(missing_resources={"STONE": 1}, available_coins=5)
        self.assertFalse(ok2)
        self.assertEqual(buyer_mgr.build_fallback_discard_announcement(1, 2), {"action": "DISCARD", "age": 1, "turn": 2})

    def test_consensus_incident_corroboration(self):
        # 3-player game: seats {0, 1, 2}. Seat 0 reports seat 2 timed out on RESOURCE_QUERY.
        live_seats = {0, 1, 2}
        mgr0 = ResourceTradingManager(self_seat=0, self_peer_id=1, timeout_sec=5.0)
        mgr1 = ResourceTradingManager(self_seat=1, self_peer_id=2, timeout_sec=5.0)

        err_payload = mgr0.create_local_timeout_incident(offending_peer_seat=2, now=10.0)
        inc_id = err_payload["incident_id"]

        # Seat 1 receives Seat 0's ERROR -> must send PING to Seat 2 first (cannot unilaterally disconnect)
        step1 = mgr1.receive_timeout_error_report(sender_seat=0, error_payload=err_payload, live_seats=live_seats, now=10.1)
        self.assertEqual(step1["action"], "SEND_PING")
        self.assertFalse(step1["should_disconnect_offender"])

        # 1st PING times out at t=15.1 -> Seat 1 sends 2nd PING
        pings, errs, disc = mgr1.poll_incident_pings(live_seats=live_seats, now=15.1)
        self.assertEqual(pings, [(2, inc_id)])
        self.assertEqual(errs, [])
        self.assertEqual(disc, [])

        # 2nd PING times out at t=20.1 -> Seat 1 broadcasts corroborating ERROR with same incident_id
        # Since live_seats - {2} == {0, 1} and both have now corroborated, Seat 1 reaches DISCONNECT consensus
        pings2, errs2, disc2 = mgr1.poll_incident_pings(live_seats=live_seats, now=20.1)
        self.assertEqual(pings2, [])
        self.assertEqual(len(errs2), 1)
        self.assertEqual(errs2[0]["incident_id"], inc_id)
        self.assertEqual(disc2, [2])

        # Seat 0 receives Seat 1's corroborating ERROR and also reaches DISCONNECT consensus
        step2 = mgr0.receive_timeout_error_report(sender_seat=1, error_payload=errs2[0], live_seats=live_seats, now=20.2)
        self.assertTrue(step2["should_disconnect_offender"])


class TestTeamModuleInterop(unittest.TestCase):
    def test_interop_with_constants_states_and_verbose_logger(self):
        self.assertEqual(constants.LOBBY_PORT, 7777)
        self.assertEqual(constants.SENTINEL, LOBBY_SENDER_SENTINEL)
        self.assertEqual(states.State.DEALT.name, "DEALT")

        logger = verboseLogger.verboseMode(allowed=False, peerLabel="TEST")
        sid = hashlib.sha256(b"room").digest()[:16]
        pkt = build_resource_query(sid, sender_peer_id=1, seq=4, ack=3, resource="CLAY", qty=1)
        logger.logRawPacket("SEND", pkt, unpack_for_verbose_logger, peerAddress=("127.0.0.1", 9000))

    def test_interop_with_military_scoring(self):
        res = military_scoring.age_resolve_military(
            age=2, seat=0, ring_seats=[0, 1, 2], shields_by_seat={0: 3, 1: 1, 2: 4}, active_seats={0, 1, 2}
        )
        self.assertEqual(res["tokens_net"], 2)  # +3 vs right (seat 1), -1 vs left (seat 2)


if __name__ == "__main__":
    unittest.main()