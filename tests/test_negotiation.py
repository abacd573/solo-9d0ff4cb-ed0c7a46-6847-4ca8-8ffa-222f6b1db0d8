"""NegotiationFSM 单元测试（标准库 unittest，无外部依赖）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from negotiation import (CANONICAL_TIERS, IDLE, LINKED, NEGOTIATING, STOPPED,
                         NegotiationFSM)

G_1G, G_10G, G_25G, M_100M, G_2_5G = (
    1_000_000_000, 10_000_000_000, 25_000_000_000,
    100_000_000, 2_500_000_000)


def start(fsm, gen, peer=None):
    fsm.request_sent(gen)
    return fsm.apply_reply(gen, peer if peer is not None else fsm.peer_tiers)


class TestBasicNegotiation(unittest.TestCase):
    def test_initial_state(self):
        fsm = NegotiationFSM()
        self.assertEqual(fsm.status, IDLE)
        self.assertIsNone(fsm.effective_tier)
        self.assertEqual(fsm.common_tiers(), CANONICAL_TIERS)

    def test_success_picks_highest_common(self):
        fsm = NegotiationFSM()
        fsm.configure({G_1G, G_10G}, {G_1G, G_10G, G_25G})
        self.assertEqual(fsm.gen, 1)
        self.assertEqual(start(fsm, 1), "linked")
        self.assertEqual(fsm.status, LINKED)
        self.assertEqual(fsm.effective_tier, G_10G)  # 最高共同档
        self.assertEqual(fsm.last_applied_gen, 1)

    def test_no_common_stops_immediately(self):
        fsm = NegotiationFSM()
        event = fsm.configure({G_1G}, {G_10G})
        self.assertEqual(event, "no_common")
        self.assertEqual(fsm.status, STOPPED)
        self.assertIsNone(fsm.effective_tier)
        self.assertIn("没有共同", fsm.stop_reason)
        # 即便误来一个回执也无共同档可生效
        self.assertEqual(fsm.apply_reply(1, {G_10G}), "stopped")

    def test_empty_tier_set_stops(self):
        fsm = NegotiationFSM()
        fsm.configure(set(), set(CANONICAL_TIERS))
        self.assertEqual(fsm.status, STOPPED)
        self.assertEqual(fsm.common_tiers(), [])

    def test_invalid_tier_rejected(self):
        fsm = NegotiationFSM()
        with self.assertRaises(ValueError):
            fsm.configure({12345}, set(CANONICAL_TIERS))


class TestStaleReply(unittest.TestCase):
    def test_stale_reply_never_takes_effect(self):
        fsm = NegotiationFSM()
        # 代号 1：1G+10G，协商成功 10G
        fsm.configure({G_1G, G_10G}, {G_1G, G_10G})
        self.assertEqual(start(fsm, 1), "linked")
        self.assertEqual(fsm.effective_tier, G_10G)
        # 值班员改配置（两端加开 25G），代号升到 2；旧档 10G 仍被支持，
        # 等待回执期间继续按 10G 发送
        fsm.configure({G_1G, G_10G, G_25G}, {G_1G, G_10G, G_25G})
        self.assertEqual(fsm.gen, 2)
        self.assertEqual(fsm.effective_tier, G_10G)
        # 代号 1 的旧回执晚到（其中 10G 仍在两端允许集里）→ 必须作废
        outcome = fsm.apply_reply(1, {G_1G, G_10G})
        self.assertEqual(outcome, "stale")
        self.assertEqual(fsm.effective_tier, G_10G)  # 未被旧回执改动
        self.assertEqual(fsm.last_applied_gen, 1)
        # 代号 2 的新回执到达 → 升到最高共同档 25G
        self.assertEqual(fsm.apply_reply(2, {G_1G, G_10G, G_25G}), "linked")
        self.assertEqual(fsm.effective_tier, G_25G)
        self.assertEqual(fsm.last_applied_gen, 2)

    def test_superseded_flag_treated_as_stale(self):
        fsm = NegotiationFSM()
        fsm.configure({G_1G}, {G_1G})
        fsm.request_sent(1)
        self.assertEqual(
            fsm.apply_reply(1, {G_1G}, superseded=True), "stale")
        self.assertNotEqual(fsm.status, LINKED)

    def test_late_reply_after_reconfigure_ignored_even_if_tier_valid(self):
        fsm = NegotiationFSM()
        fsm.configure({G_1G, G_10G}, {G_1G, G_10G})
        start(fsm, 1)
        # 新配置代号 2：本端只留 25G，对端没有 25G → 无共同，立即停发
        fsm.configure({G_25G}, {G_1G, G_10G})
        self.assertEqual(fsm.status, STOPPED)
        # 旧代号 1 的回执晚到，档位仍可用，但不能让链路复活
        self.assertEqual(fsm.apply_reply(1, {G_1G, G_10G}), "stale")
        self.assertEqual(fsm.status, STOPPED)
        self.assertIsNone(fsm.effective_tier)


class TestWithdrawAndKeepOld(unittest.TestCase):
    def _linked_at_10g(self, fsm):
        fsm.configure({G_1G, G_10G}, {G_1G, G_10G})
        start(fsm, 1)
        self.assertEqual(fsm.effective_tier, G_10G)

    def test_local_withdraw_active_tier_stops_immediately(self):
        fsm = NegotiationFSM()
        self._linked_at_10g(fsm)
        # 本端撤下在用的 10G（仍有共同档 1G）：立即停发，不等新协商
        event = fsm.configure({G_1G}, {G_1G, G_10G})
        self.assertEqual(event, "local_withdraw")
        self.assertEqual(fsm.status, STOPPED)
        self.assertIsNone(fsm.effective_tier)
        self.assertIn("本端撤下", fsm.stop_reason)

    def test_peer_withdraw_active_tier_stops_immediately(self):
        fsm = NegotiationFSM()
        self._linked_at_10g(fsm)
        event = fsm.configure({G_1G, G_10G}, {G_1G})
        self.assertEqual(event, "peer_withdraw")
        self.assertEqual(fsm.status, STOPPED)
        self.assertIn("对端撤下", fsm.stop_reason)

    def test_keep_old_tier_while_waiting_when_still_supported(self):
        fsm = NegotiationFSM()
        self._linked_at_10g(fsm)
        # 两端都保留 10G，仅调整其它档位：等待回执期间继续按 10G 发送
        event = fsm.configure({G_1G, G_10G, G_25G},
                              {G_1G, G_10G, G_25G})
        self.assertEqual(event, "keep_old")
        self.assertEqual(fsm.status, NEGOTIATING)
        self.assertEqual(fsm.effective_tier, G_10G)
        # 新协商完成后升到最高共同档 25G
        self.assertEqual(fsm.apply_reply(2, {G_1G, G_10G, G_25G}), "linked")
        self.assertEqual(fsm.effective_tier, G_25G)

    def test_waiting_state_when_no_previous_tier(self):
        fsm = NegotiationFSM()
        fsm.configure(set(), set())  # 无共同档，停发
        event = fsm.configure({G_1G}, {G_1G})  # 恢复共同档但尚无生效档
        self.assertEqual(event, "waiting")
        self.assertEqual(fsm.status, STOPPED)
        self.assertIsNone(fsm.effective_tier)
        self.assertEqual(fsm.apply_reply(2, {G_1G}), "linked")
        self.assertEqual(fsm.effective_tier, G_1G)

    def test_request_failed_keeps_old_tier(self):
        fsm = NegotiationFSM()
        self._linked_at_10g(fsm)
        fsm.configure({G_1G, G_10G}, {G_1G, G_10G})
        outcome = fsm.request_failed(2, "Timeout")
        self.assertEqual(outcome, "keep_old")
        self.assertEqual(fsm.effective_tier, G_10G)
        self.assertEqual(fsm.status, LINKED)

    def test_stale_failure_ignored(self):
        fsm = NegotiationFSM()
        self._linked_at_10g(fsm)
        self.assertEqual(fsm.request_failed(99, "Timeout"), "stale")
        self.assertEqual(fsm.effective_tier, G_10G)


if __name__ == "__main__":
    unittest.main()
