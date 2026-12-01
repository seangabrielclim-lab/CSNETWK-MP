"""Tests for transport.py using an in-memory lossy network and a fake clock (no sockets)."""

import hashlib
import heapq
import random
import unittest

from codec import MSG_GROUP_MESSAGE, MSG_PING
from constants import RETRY_MAX, T_JOIN_TIMEOUT
from transport import Transport, WINDOW

SESSION = hashlib.sha256(b"cs-netwk-w3").digest()[:16]


class SimNet:
    """Delivers datagrams between Transports with loss, duplication and random delay."""

    def __init__(self, loss=0.0, dup=0.0, jitter=0.0, seed=1):
        self.now = 0.0
        self.loss, self.dup, self.jitter = loss, dup, jitter
        self.rng = random.Random(seed)
        self.queue = []                 # (deliver_at, n, dst, raw, src)
        self.n = 0
        self.nodes = {}                 # addr -> Transport
        self.sent = []                  # (time, src, dst) for every datagram handed to the net
        self.blackhole = set()          # addrs that receive nothing

    def sock(self, addr):
        net = self

        class _S:
            def sendto(self, data, dst):
                net.sent.append((net.now, addr, dst))
                copies = 2 if net.rng.random() < net.dup else 1
                for _ in range(copies):
                    if net.rng.random() < net.loss:
                        continue
                    net.n += 1
                    at = net.now + 0.005 + net.rng.random() * net.jitter
                    heapq.heappush(net.queue, (at, net.n, dst, bytes(data), addr))
        return _S()

    def step(self, dt=0.01, extra=None):
        self.now += dt
        while self.queue and self.queue[0][0] <= self.now:
            _, _, dst, raw, src = heapq.heappop(self.queue)
            node = self.nodes.get(dst)
            if node is not None and dst not in self.blackhole:
                node.handle_datagram(raw, src)
        for node in list(self.nodes.values()):
            node.tick()
        if extra:
            extra()


def make_nodes(net, ids, **kw):
    addrs = {i: ("10.0.0.%d" % i, 5000 + i) for i in ids}
    inbox = {i: [] for i in ids}
    failed = {i: [] for i in ids}
    nodes = {}
    for i in ids:
        t = Transport(net.sock(addrs[i]), i, SESSION, addrs, clock=lambda: net.now,
                      on_message=lambda pid, ty, p, me=i: inbox[me].append((pid, ty, p)),
                      on_channel_failed=lambda pid, me=i: failed[me].append(pid), **kw)
        net.nodes[addrs[i]] = t
        nodes[i] = t
    return nodes, inbox, failed, addrs


class TestReliability(unittest.TestCase):
    def test_in_order_exactly_once_under_loss_dup_and_reordering(self):
        net = SimNet(loss=0.10, dup=0.20, jitter=0.08, seed=7)
        nodes, inbox, failed, _ = make_nodes(net, [1, 2])
        for i in range(200):
            self.assertTrue(nodes[1].send(2, MSG_GROUP_MESSAGE, {"text": str(i)}))
        for _ in range(60000):
            net.step()
            if len(inbox[2]) >= 200 and not nodes[1].channels[2].inflight:
                break
        got = [p["text"] for _, _, p in inbox[2]]
        self.assertEqual(got, [str(i) for i in range(200)])
        self.assertEqual(failed[1], [])

    def test_window_limits_unacked_messages(self):
        net = SimNet(loss=1.0)
        nodes, _, _, _ = make_nodes(net, [1, 2])
        for i in range(10):
            nodes[1].send(2, MSG_GROUP_MESSAGE, {"text": str(i)})
        ch = nodes[1].channels[2]
        self.assertEqual(len(ch.inflight), WINDOW)
        self.assertEqual(len(ch.backlog), 10 - WINDOW)

    def test_duplicate_datagram_is_delivered_once_and_reacked(self):
        net = SimNet()
        nodes, inbox, _, addrs = make_nodes(net, [1, 2])
        captured = []
        orig = nodes[2].handle_datagram
        nodes[2].handle_datagram = lambda raw, src: (captured.append((raw, src)), orig(raw, src))
        nodes[1].send(2, MSG_GROUP_MESSAGE, {"text": "once"})
        for _ in range(100):
            net.step()
        self.assertEqual(len(inbox[2]), 1)
        raw, src = captured[0]
        before = len(net.sent)
        orig(raw, src)                                   # replay the same datagram
        orig(raw, src)
        self.assertEqual(len(inbox[2]), 1)
        for _ in range(20):
            net.step()
        self.assertGreater(len(net.sent), before)        # it was re-ACKed

    def test_retry_max_fails_channel_once_and_stops_sending(self):
        net = SimNet()
        nodes, _, failed, addrs = make_nodes(net, [1, 2])
        net.blackhole.add(addrs[2])
        nodes[1].send(2, MSG_GROUP_MESSAGE, {"text": "lost"})
        t_fail = None
        for _ in range(3000):
            net.step()
            if failed[1] and t_fail is None:
                t_fail = net.now
        self.assertEqual(failed[1], [2])                 # callback exactly once
        self.assertTrue(8.0 < t_fail < 11.0, t_fail)     # 0.2+0.4+0.8+1.6+3.2+3.2 = 9.4 s
        sends_after = [s for s in net.sent if s[0] > t_fail + 0.05 and s[1] == addrs[1]]
        self.assertEqual(sends_after, [])
        self.assertFalse(nodes[1].send(2, MSG_GROUP_MESSAGE, {"text": "again"}))
        # RETRY_MAX timeouts = RETRY_MAX - 1 retransmissions of the one message
        retrans = [s for s in net.sent if s[1] == addrs[1]]
        self.assertEqual(len(retrans), RETRY_MAX)

    def test_ping_is_not_retransmitted_or_sequenced(self):
        net = SimNet(loss=1.0)
        nodes, _, _, addrs = make_nodes(net, [1, 2])
        nodes[1].send(2, MSG_PING, {"sent_at_ms": 5}, reliable=False)
        for _ in range(500):
            net.step()
        self.assertEqual(len([s for s in net.sent if s[1] == addrs[1]]), 1)
        self.assertFalse(nodes[1].channels[2].inflight)

    def test_wrong_source_address_is_dropped(self):
        net = SimNet()
        nodes, inbox, _, addrs = make_nodes(net, [1, 2])
        nodes[1].send(2, MSG_GROUP_MESSAGE, {"text": "spoof"})
        raw = None
        orig = nodes[2].handle_datagram

        def grab(r, s):
            nonlocal raw
            raw = r
        nodes[2].handle_datagram = grab
        for _ in range(10):
            net.step()
        orig(raw, ("6.6.6.6", 1234))
        self.assertEqual(inbox[2], [])


class TestDiscovery(unittest.TestCase):
    def test_three_peers_discover_each_other_under_loss(self):
        net = SimNet(loss=0.10, jitter=0.03, seed=3)
        nodes, _, _, _ = make_nodes(net, [1, 2, 3])
        for t in nodes.values():
            t.start_discovery()
        for _ in range(3000):
            net.step()
            if all(t.discovery_complete() for t in nodes.values()):
                break
        for i, t in nodes.items():
            self.assertEqual(t.live_peers(), {1, 2, 3} - {i})

    def test_silent_peer_is_dropped_after_join_timeout(self):
        net = SimNet()
        nodes, _, _, addrs = make_nodes(net, [1, 2, 3])
        net.blackhole.add(addrs[3])
        for i in (1, 2):
            nodes[i].start_discovery()
        for _ in range(int((T_JOIN_TIMEOUT + 2) / 0.01)):
            net.step()
        self.assertEqual(nodes[1].live_peers(), {2})
        self.assertEqual(nodes[2].live_peers(), {1})

    def test_messages_arriving_before_handler_are_held_then_flushed_in_order(self):
        net = SimNet()
        addrs = {1: ("10.0.0.1", 5001), 2: ("10.0.0.2", 5002)}
        a = Transport(net.sock(addrs[1]), 1, SESSION, addrs, clock=lambda: net.now)
        b = Transport(net.sock(addrs[2]), 2, SESSION, addrs, clock=lambda: net.now)
        net.nodes[addrs[1]], net.nodes[addrs[2]] = a, b
        for i in range(3):
            a.send(2, MSG_GROUP_MESSAGE, {"text": str(i)})
        for _ in range(100):
            net.step()
        seen = []
        b.set_handler(lambda pid, t, p: seen.append(p["text"]))
        self.assertEqual(seen, ["0", "1", "2"])


class TestGameOverTransport(unittest.TestCase):
    def test_three_gamecores_finish_all_ages_over_a_lossy_network(self):
        from game_core import GameCore

        net = SimNet(loss=0.05, dup=0.05, jitter=0.03, seed=11)
        nodes, _, _, _ = make_nodes(net, [1, 2, 3])
        for t in nodes.values():
            t.start_discovery()
        for _ in range(3000):
            net.step()
            if all(t.discovery_complete() for t in nodes.values()):
                break
        self.assertTrue(all(t.discovery_complete() for t in nodes.values()))

        cores = {}
        for i, t in nodes.items():
            core = GameCore(i, sorted(t.live_peers() | {i}), t, clock=lambda: net.now,
                            log=lambda *a: None)
            t.set_handler(core.dispatch)
            t.on_channel_failed = core.channel_failed
            core.m.listeners.append(lambda pid, reason, tr=t: tr.close_channel(pid))
            cores[i] = core
        for core in cores.values():
            core.start()

        last_core_tick = [0.0]

        def drive():
            for core in cores.values():
                d = core.draft
                if d and d.phase == "CHOOSING" and d.hand:
                    core.submit_choice(d.hand[0], "DISCARD")
            if net.now - last_core_tick[0] >= 0.05:
                last_core_tick[0] = net.now
                for core in cores.values():
                    core.tick()

        for _ in range(200000):
            net.step(extra=drive)
            if all(c.draft and c.draft.phase == "DONE" for c in cores.values()):
                break

        for i, core in cores.items():
            self.assertIsNotNone(core.draft, f"peer {i} never left the ceremony")
            self.assertEqual(core.draft.phase, "DONE", f"peer {i} stuck at {core.draft.phase}")
            self.assertFalse(core.m.aborted)
            self.assertEqual(core.m.live, {1, 2, 3})


if __name__ == "__main__":
    unittest.main()
