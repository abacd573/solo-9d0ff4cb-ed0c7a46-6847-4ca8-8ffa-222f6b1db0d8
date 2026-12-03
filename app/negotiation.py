"""上联口速率协商的纯逻辑状态机（不依赖 Flask/线程，便于单测）。

演练模型：本端（演练页/网管侧）与对端（样例交换机）各自维护一份"允许的
速率档位"集合。一次协商由本端发起，携带单调递增的协商代号 gen；对端返回
共同档后，本端取**最高共同档**作为生效档。

关键规则（对应演练要求）：

1. 值班员随时可改两端配置。每次改配置都把 gen 加一，**只有按最新设置
   发起的协商（代号等于当前 gen）才能生效**；晚到的旧代号回执一律忽略，
   即便其中档位仍可用也不能生效。
2. 两端允许集合**没有共同档** → 立即停发。
3. 任一端**撤下正在使用的档位** → 立即停发（等不到新协商完成）。
4. 旧生效档仍被两端支持时，等待回执期间可继续按旧档发送（也允许短暂
   停发）；本状态机选择保留旧档继续发送。
5. 协商回执到达且代号有效时，取最高共同档升/降档生效；无共同档则停发。
"""

# 两端共用的标准速率档位（bit/s），从高到低
CANONICAL_TIERS = [
    25_000_000_000,
    10_000_000_000,
    2_500_000_000,
    1_000_000_000,
    100_000_000,
]

# 状态
IDLE = "idle"                # 尚未发起过协商
NEGOTIATING = "negotiating"  # 已发起，等待回执
LINKED = "linked"            # 有生效档位，正在发送
STOPPED = "stopped"          # 停发

# 停发原因（文案直接给页面展示；测试按关键字断言）
STOP_NO_COMMON = "两端没有共同速率档，已立即停发"
STOP_LOCAL_WITHDRAW = "本端撤下正在使用的档位（%s），已立即停发"
STOP_PEER_WITHDRAW = "对端撤下正在使用的档位（%s），已立即停发"
STOP_WAITING = "尚无生效档位，等待协商完成（短暂停发）"
STOP_REPLY_NO_COMMON = "协商回执显示两端没有共同速率档，已停发"

STATUS_LABELS = {
    IDLE: "待协商",
    NEGOTIATING: "协商中",
    LINKED: "协商成功·发送中",
    STOPPED: "停发",
}


def fmt_tier(bps):
    """档位速率的简短展示文案。"""
    if bps is None:
        return "—"
    if bps >= 1e9:
        return "%gG" % (bps / 1e9)
    return "%gM" % (bps / 1e6)


def validate_tiers(tiers):
    """校验档位集合：必须是标准档位的子集（允许空集，表示不允许任何档）。"""
    bad = [t for t in tiers if t not in CANONICAL_TIERS]
    if bad:
        raise ValueError("非标准速率档位: %r" % (bad,))
    return set(tiers)


class NegotiationFSM:
    """本端协商状态机。所有方法均为同步纯内存操作，由外层加锁调用。"""

    def __init__(self, all_tiers=None):
        all_tiers = list(CANONICAL_TIERS if all_tiers is None else all_tiers)
        self.gen = 0
        self.status = IDLE
        self.local_tiers = set(all_tiers)
        self.peer_tiers = set(all_tiers)
        self.effective_tier = None   # 当前生效档（bit/s）；None 表示停发
        self.stop_reason = None
        self.last_applied_gen = None  # 最近一次成功生效的协商代号
        self.last_event = "初始化，尚未发起协商"

    # ------------------------------------------------------------ 查询
    def common_tiers(self, peer_tiers=None):
        """两端共同档，按速率从高到低返回。"""
        peer = self.peer_tiers if peer_tiers is None else set(peer_tiers)
        return sorted(self.local_tiers & peer, reverse=True)

    def snapshot(self):
        return {
            "gen": self.gen,
            "status": self.status,
            "status_label": STATUS_LABELS[self.status],
            "transmitting": self.effective_tier is not None,
            "local_tiers": sorted(self.local_tiers, reverse=True),
            "peer_tiers": sorted(self.peer_tiers, reverse=True),
            "common_tiers": self.common_tiers(),
            "effective_tier_bps": self.effective_tier,
            "effective_tier_label": fmt_tier(self.effective_tier),
            "stop_reason": self.stop_reason,
            "last_applied_gen": self.last_applied_gen,
            "last_event": self.last_event,
        }

    def _stop(self, reason):
        self.status = STOPPED
        self.effective_tier = None
        self.stop_reason = reason

    # ------------------------------------------------------------ 事件
    def configure(self, local_tiers, peer_tiers):
        """值班员改配置：代号加一，按新集合立即判定停发/保留旧档。

        返回事件类型，供外层写历史与通知交换机：
            "no_common" / "local_withdraw" / "peer_withdraw"
            / "keep_old" / "waiting"
        """
        local = validate_tiers(local_tiers)
        peer = validate_tiers(peer_tiers)
        self.gen += 1
        self.local_tiers = local
        self.peer_tiers = peer
        common = self.common_tiers()

        if not common:
            self._stop(STOP_NO_COMMON)
            self.last_event = "配置更新（代号 %d）：%s" % (self.gen, STOP_NO_COMMON)
            return "no_common"

        if self.effective_tier is not None and self.effective_tier not in common:
            # 正在使用的档位被某一端撤下：立即停发，不等协商
            if self.effective_tier not in local:
                reason = STOP_LOCAL_WITHDRAW % fmt_tier(self.effective_tier)
                event = "local_withdraw"
            else:
                reason = STOP_PEER_WITHDRAW % fmt_tier(self.effective_tier)
                event = "peer_withdraw"
            self._stop(reason)
            self.last_event = "配置更新（代号 %d）：%s" % (self.gen, reason)
            return event

        if self.effective_tier is None:
            # 此前停发/未通：新协商完成前短暂停发
            self.status = STOPPED
            self.stop_reason = STOP_WAITING
            self.last_event = "配置更新（代号 %d）：%s" % (self.gen, STOP_WAITING)
            return "waiting"

        # 旧档仍获两端支持：保留旧档继续发送，直到新协商完成
        self.status = NEGOTIATING
        self.stop_reason = None
        self.last_event = ("配置更新（代号 %d）：等待新协商回执期间，"
                           "继续按旧档 %s 发送" % (self.gen, fmt_tier(self.effective_tier)))
        return "keep_old"

    def request_sent(self, gen):
        """协商请求已发出（gen 应为当前代号）。"""
        if gen != self.gen:
            raise ValueError("过期代号 %d 的请求不应被标记发出（当前 %d）"
                             % (gen, self.gen))
        self.status = NEGOTIATING
        self.last_event = "已按代号 %d 发起协商，等待对端回执" % gen

    def apply_reply(self, gen, reply_peer_tiers, superseded=False):
        """处理协商回执。返回 "linked" / "stopped" / "stale"。

        代号过期或对端已声明作废 → stale，状态（含旧档/停发）保持不变。
        """
        if superseded or gen != self.gen:
            self.last_event = ("代号 %d 的协商回执晚到/已作废（当前代号 %d），"
                               "其中档位即便仍可用也不生效" % (gen, self.gen))
            return "stale"
        peer = validate_tiers(reply_peer_tiers)
        common = sorted(self.local_tiers & peer, reverse=True)
        if not common:
            self._stop(STOP_REPLY_NO_COMMON)
            self.last_event = "代号 %d 协商完成：%s" % (gen, STOP_REPLY_NO_COMMON)
            return "stopped"
        tier = common[0]  # 最高共同档
        self.effective_tier = tier
        self.status = LINKED
        self.stop_reason = None
        self.last_applied_gen = gen
        self.last_event = ("代号 %d 协商完成：最高共同档 %s 生效"
                           % (gen, fmt_tier(tier)))
        return "linked"

    def request_failed(self, gen, detail):
        """协商请求失败（超时/对端不可达）：旧档保留，无旧档则停发等待。"""
        if gen != self.gen:
            self.last_event = "代号 %d 的失败回执已过期，忽略" % gen
            return "stale"
        if self.effective_tier is not None:
            self.status = LINKED
            self.stop_reason = None
            self.last_event = ("代号 %d 协商请求失败（%s），继续按旧档 %s 发送"
                               % (gen, detail, fmt_tier(self.effective_tier)))
            return "keep_old"
        self._stop(STOP_WAITING)
        self.last_event = "代号 %d 协商请求失败（%s）：%s" % (gen, detail, STOP_WAITING)
        return "stopped"
