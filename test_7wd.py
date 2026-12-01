
import hashlib
import struct
import unittest

from codec import (
    FLAG_ACK,
    FLAG_RETRANSMIT,
    HEADER_SIZE,
    LOBBY_SENDER_SENTINEL,
    MESSAGE_NAMES,
    MSG_CARD_REVEAL,
    MSG_HELLO,
    MSG_SCORE_REPORT,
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
    attach_to_core,
    compute_unit_price,
    evaluate_build_affordability,
)
import constants
import states
import verboseLogger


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
        raw = serialize_packet(
            MSG_HELLO, self.session_id, 1, {}, flags=0xFF, seq_num=1, ack_num=0
        )
        ver, mtype, flags, reserved, _, _, _, _, _ = struct.unpack("!BBBB16sHHII", raw[:HEADER_SIZE])
        self.assertEqual(flags, FLAG_ACK | FLAG_RETRANSMIT)
        self.assertEqual(reserved, 0)

        mutated = bytearray(raw)
        mutated[2] = 0xFC | FLAG_ACK
        mutated[3] = 0xAA
        parsed = deserialize_packet(bytes(mutated))
        self.assertTrue(parsed["is_ack"])
        self.assertFalse(parsed["is_retransmit"])

    def test_malformed_and_rule_violations_rejected(self):
        with self.assertRaises(PacketValidationError):
            serialize_packet(
                MSG_CARD_REVEAL, self.session_id, 1,
                {"age": 1, "turn": 1, "action": "DISCARD", "nonce": self.hash64, "card_id": "Tavern"},
                seq_num=1,
            )

        with self.assertRaises(PacketValidationError):
            build_hand_pass(self.session_id, 1, seq=1, ack=0, age=1, turn=6, cards=["Tavern"])

        with self.assertRaises(PacketValidationError) as ctx:
            serialize_packet(
                MSG_SCORE_REPORT, self.session_id, 1,
                {"military": 1, "treasury": 1, "wonder": 1, "civilian": 1, "scientific": 1, "commercial": 1, "guilds": 1, "total": 99},
                seq_num=1,
            )
        self.assertEqual(ctx.exception.error_code, "SCORE_MISMATCH")

        with self.assertRaises(PacketValidationError):
            build_group_message(self.session_id, 1, seq=1, ack=0, text="x" * 1001)

        with self.assertRaises(PacketValidationError):
            build_hand_pass(self.session_id, 1, seq=1, ack=0, age=1, turn=1, cards=["CardNameLong" * 10] * 15)


class TestResourceTrading(unittest.TestCase):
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
        self.assertEqual(compute_unit_price(self.buyer, "LEFT", "STONE"), 2)
        self.assertEqual(compute_unit_price(self.buyer, "RIGHT", "STONE"), 2)
        self.assertEqual(compute_unit_price(self.buyer, "LEFT", "GLASS"), 2)

        self.buyer.built_cards.append("West Trading Post")
        self.assertEqual(compute_unit_price(self.buyer, "LEFT", "STONE"), 1)
        self.assertEqual(compute_unit_price(self.buyer, "RIGHT", "STONE"), 2)
        self.assertEqual(compute_unit_price(self.buyer, "LEFT", "GLASS"), 2)

        self.buyer.built_cards.append("East Trading Post")
        self.assertEqual(compute_unit_price(self.buyer, "RIGHT", "CLAY"), 1)

        self.buyer.built_cards.append("Marketplace")
        self.assertEqual(compute_unit_price(self.buyer, "LEFT", "GLASS"), 1)
        self.assertEqual(compute_unit_price(self.buyer, "RIGHT", "PAPYRUS"), 1)

        buyer_olympia = PeerTableauView(
            seat=0, peer_id=1, wonder_board="Olympia", wonder_side="B", built_wonder_stages={1}
        )
        self.assertEqual(compute_unit_price(buyer_olympia, "LEFT", "ORE"), 1)
        self.assertEqual(compute_unit_price(buyer_olympia, "RIGHT", "CLAY"), 1)
        self.assertEqual(compute_unit_price(buyer_olympia, "LEFT", "GLASS"), 2)

    def test_pre_commit_affordability_and_chaining(self):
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

        res_ok = evaluate_build_affordability(
            buyer=self.buyer,
            buyer_coins=4,
            card_name="Aqueduct",
            resource_cost={"WOOD": 1, "STONE": 1, "GLASS": 1},
            left_neighbor=self.left,
            right_neighbor=self.right,
        )
        self.assertTrue(res_ok.affordable)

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

    def test_query_offer_buy_flow_and_timeout_delegation(self):
        timed_out_neighbors = []

        buyer_mgr = ResourceTradingManager(
            self_seat=0,
            self_peer_id=1,
            timeout_sec=5.0,
            on_resource_timeout=timed_out_neighbors.append,
        )
        seller_mgr = ResourceTradingManager(self_seat=2, self_peer_id=3, timeout_sec=5.0)

        q_payload = buyer_mgr.register_outgoing_query(neighbor_seat=2, resource="ORE", qty=1, now=10.0)
        offer_payload = seller_mgr.handle_incoming_query(
            seller_view=self.left,
            buyer_view=self.buyer,
            buyer_direction_from_seller="RIGHT",
            resource=q_payload["resource"],
            requested_qty=q_payload["qty"],
        )
        self.assertEqual(offer_payload, {"resource": "ORE", "qty_available": 2, "price_per_unit": 2})

        buyer_mgr.record_incoming_offer(neighbor_seat=2, offer_payload=offer_payload)
        ok, purchases = buyer_mgr.finalize_purchases(missing_resources={"ORE": 1}, available_coins=3)
        self.assertTrue(ok)
        self.assertEqual(len(purchases), 1)
        self.assertEqual(purchases[0].total_coins, 2)

        self.assertTrue(seller_mgr.handle_incoming_buy(buyer_seat=0, resource="ORE", qty=1, coins=2))
        self.assertEqual(seller_mgr.coins_earned_this_turn, 2)

        buyer_mgr.reset_turn_state()
        buyer_mgr.register_outgoing_query(neighbor_seat=2, resource="STONE", qty=1, now=100.0)

        resends, unresponsive = buyer_mgr.poll_query_timeouts(now=105.0)
        self.assertEqual(len(resends), 1)
        self.assertEqual(unresponsive, [])
        self.assertEqual(timed_out_neighbors, [])

        resends2, unresponsive2 = buyer_mgr.poll_query_timeouts(now=110.0)
        self.assertEqual(resends2, [])
        self.assertEqual(unresponsive2, [2])
        self.assertEqual(timed_out_neighbors, [2])

        ok2, _ = buyer_mgr.finalize_purchases(missing_resources={"STONE": 1}, available_coins=5)
        self.assertFalse(ok2)
        self.assertEqual(buyer_mgr.build_fallback_discard_announcement(1, 2), {"action": "DISCARD", "age": 1, "turn": 2})


class TestTeamModuleInterop(unittest.TestCase):
    def test_interop_with_constants_states_and_verbose_logger(self):
        self.assertEqual(constants.LOBBY_PORT, 7777)
        self.assertEqual(constants.SENTINEL, LOBBY_SENDER_SENTINEL)
        self.assertEqual(states.State.DEALT.name, "DEALT")

        logger = verboseLogger.verboseMode(allowed=False, peerLabel="TEST")
        sid = hashlib.sha256(b"room").digest()[:16]
        pkt = build_resource_query(sid, sender_peer_id=1, seq=4, ack=3, resource="CLAY", qty=1)
        logger.logRawPacket("SEND", pkt, unpack_for_verbose_logger, peerAddress=("127.0.0.1", 9000))

    def test_interop_with_derk_game_core(self):
        try:
            from game_core import GameCore
        except ImportError:
            self.skipTest("game_core.py not in directory")

        class DummyTransport:
            def __init__(self):
                self.sent = []
            def send(self, pid, msg_type, payload, reliable=True):
                self.sent.append((pid, msg_type, payload, reliable))

        transport = DummyTransport()
        core = GameCore(my_id=1, peer_ids=[1, 2, 3], transport=transport, log=lambda *a: None)
        hooks = attach_to_core(core)
        self.assertIs(core.hooks, hooks)
        self.assertIn(0x0E, core.extra_handlers)
        self.assertIn(0x0F, core.extra_handlers)
        self.assertIn(0x10, core.extra_handlers)


if __name__ == "__main__":
    unittest.main()