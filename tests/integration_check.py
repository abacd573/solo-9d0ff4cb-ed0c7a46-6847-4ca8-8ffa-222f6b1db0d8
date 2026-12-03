"""端到端实测脚本：要求演练页(8080)与样例交换机(8001)已在运行。

覆盖：基线测速、回绕唯一解、回绕歧义、增量异常、断答（漏答占额度）、
设备重启、查询限额、联口速率协商（正常升档/按档限发/撤档后旧回执才到/
无共同档立即停发/旧档保留/停发计数器冻结/对端代号作废）。
全部通过网页/控制面真实接口驱动。

用法: python3 tests/integration_check.py
环境变量 APP_URL / SWITCH_URL 可覆盖默认地址。
"""
import json
import os
import time
import urllib.parse
import urllib.request

APP = os.environ.get("APP_URL", "http://localhost:8080")
SW = os.environ.get("SWITCH_URL", "http://localhost:8001")
MOD = 1 << 32

# 标准速率档位（bit/s）
T_100M = 100_000_000
T_1G = 1_000_000_000
T_2_5G = 2_500_000_000
T_10G = 10_000_000_000
T_25G = 25_000_000_000
ALL_TIERS = [T_100M, T_1G, T_2_5G, T_10G, T_25G]

failures = []


def http_json(method, url, body=None, timeout=8):
    data = headers = None
    if body is not None:
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def post_form(path, fields):
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(APP + path, data=data, method="POST")
    urllib.request.urlopen(req, timeout=10).read()  # 跟随 302 回首页


def app_state():
    return http_json("GET", APP + "/api/state")


def sw_state():
    return http_json("GET", SW + "/state")


def set_config(line_mbps, quota, interval, traffic_mbps=None):
    fields = {"line_rate_mbps": line_mbps, "quota_per_min": quota,
              "poll_interval_s": interval}
    if traffic_mbps is not None:
        fields["traffic_mbps"] = traffic_mbps
    post_form("/config", fields)


def set_negotiation(local_tiers, peer_tiers, delay_s=0):
    """通过演练页表单更新两端允许档并发起协商。"""
    fields = {"reply_delay_s": delay_s}
    for t in ALL_TIERS:
        fields["local_tier_%d" % t] = "on" if t in local_tiers else ""
        fields["peer_tier_%d" % t] = "on" if t in peer_tiers else ""
    post_form("/negotiation/config", fields)


def neg_state():
    return app_state()["neg"]


def wait_neg(desc, cond, timeout_s=12, poll_s=0.3):
    return wait_for(desc, cond, timeout_s, poll_s=poll_s)


def check(desc, ok, detail=""):
    print("%s %s %s" % ("PASS" if ok else "FAIL", desc, detail))
    if not ok:
        failures.append(desc)


def wait_for(desc, cond, timeout_s, poll_s=0.4):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if cond():
            check(desc, True)
            return True
        time.sleep(poll_s)
    check(desc, False, "（等待 %.0fs 超时）" % timeout_s)
    return False


def rate_ok(target=300e6, tol=0.10):
    s = app_state()
    r = s["last_rate_bps"]
    return (s["last_status"] == "ok" and r is not None
            and abs(r - target) / target < tol)


def main():
    print("== 0. 等待服务就绪 ==")
    wait_for("演练页可访问", lambda: app_state()["quota_limit"] > 0, 15)
    wait_for("样例交换机可访问", lambda: sw_state()["counter"] >= 0, 15)

    print("== 1. 基线测速（线速 1G，流量 300M，间隔 0.5s） ==")
    set_config(1000, 200, 0.5, traffic_mbps=300)
    wait_for("测得速率≈300Mbps", rate_ok, 10)
    s = app_state()
    check("速率数值在 ±10% 内", s["last_rate_bps"] is not None
          and abs(s["last_rate_bps"] - 300e6) / 300e6 < 0.10,
          "rate=%s" % s["last_rate_bps"])

    print("== 2. 回绕唯一解（计数器置到 2^32 附近，跨回绕后仍应唯一） ==")
    http_json("POST", SW + "/control/set_counter", {"value": MOD - 5_000_000})
    c0 = sw_state()["counter"]
    time.sleep(2.5)
    c1 = sw_state()["counter"]
    check("计数器确实跨过 2^32", c1 < c0, "before=%d after=%d" % (c0, c1))
    check("跨回绕后仍唯一解且速率≈300Mbps", rate_ok(),
          "rate=%s status=%s" % (app_state()["last_rate_bps"],
                                 app_state()["last_status"]))

    print("== 3. 回绕歧义（线速提到 100G，间隔 2s，上限≥2^32） ==")
    set_config(100000, 200, 2)
    wait_for("状态变为回绕歧义",
             lambda: app_state()["last_status"] == "ambiguous", 10)
    check("缺值原因提及回绕", "回绕" in app_state()["last_reason"],
          app_state()["last_reason"])

    print("== 4. 增量异常（线速 100M < 流量 300M） ==")
    set_config(100, 200, 0.5)
    wait_for("状态变为增量异常",
             lambda: app_state()["last_status"] == "impossible", 10)
    set_config(1000, 200, 0.5)
    wait_for("恢复线速后测速恢复", rate_ok, 10)

    print("== 5. 断答（不应答 5s，漏答照样占额度） ==")
    total_before = app_state()["attempts_total"]
    http_json("POST", SW + "/control/silent", {"seconds": 5})
    wait_for("状态变为设备未应答",
             lambda: app_state()["last_status"] == "timeout", 8)
    time.sleep(2)
    total_during = app_state()["attempts_total"]
    check("断答期间查询次数仍在累计（漏答占额度）",
          total_during > total_before,
          "total %d -> %d" % (total_before, total_during))
    wait_for("恢复应答后测速恢复", rate_ok, 15)

    print("== 6. 设备重启（经演练页注入） ==")
    boot0 = sw_state()["boot_id"]
    post_form("/inject/reboot", {})
    wait_for("检测到设备重启", lambda: any(
        h["status"] == "reboot" for h in app_state()["history"][-8:]), 10)
    boot1 = sw_state()["boot_id"]
    check("启动标识已更换", boot0 != boot1, "%s -> %s" % (boot0, boot1))
    wait_neg("重启后协商结果失效、链路停发",
             lambda: neg_state()["status"] == "stopped"
             and "重启" in (neg_state()["stop_reason"] or ""), 8)
    check("对端同步停发", sw_state()["effective_tier_bps"] is None)
    # 重新协商后重新建立基线并恢复测速
    post_form("/negotiation/restart", {})
    wait_neg("重新协商后恢复发送",
             lambda: neg_state()["status"] == "linked", 10)
    wait_for("重启后重新建立基线并恢复测速", rate_ok, 12)

    print("== 7. 查询限额（限额 4 次/分钟，间隔 0.5s） ==")
    set_config(1000, 4, 0.5)
    wait_for("额度耗尽后跳过轮询",
             lambda: app_state()["last_status"] == "quota", 15)
    used_a = app_state()["quota_used"]
    time.sleep(2)
    used_b = app_state()["quota_used"]
    check("跳过后已用额度不再增长（限额生效）", used_b <= used_a,
          "used %d -> %d（只减不增：旧记录滑出窗口，无新增消耗）" % (used_a, used_b))
    set_config(1000, 200, 0.5)
    # 限额恢复后轮询恢复；若重启等原因处于停发，先重新协商
    if neg_state()["status"] != "linked":
        post_form("/negotiation/restart", {})
        wait_neg("重新协商恢复发送", lambda: neg_state()["status"] == "linked", 10)
    wait_for("调高限额后恢复测速", rate_ok, 12)

    print("== 8. 协商：全档位协商成功，取最高共同档 25G ==")
    # 显式按全档位（无延迟）重新协商，不依赖服务启动时的初始状态
    set_negotiation(ALL_TIERS, ALL_TIERS, delay_s=0)
    wait_neg("全档位协商生效（linked）",
             lambda: neg_state()["status"] == "linked", 12)
    ns = neg_state()
    check("生效档为最高共同档 25G",
          ns["effective_tier_bps"] == T_25G, str(ns["effective_tier_bps"]))
    sw = sw_state()
    check("对端实际发送档同步为 25G",
          sw["effective_tier_bps"] == T_25G, str(sw["effective_tier_bps"]))

    print("== 9. 正常升档演练：两端档位 1G+10G → 重新协商升 10G ==")
    set_negotiation([T_1G, T_10G], [T_1G, T_10G])
    wait_neg("协商成功且生效档升到 10G",
             lambda: neg_state()["status"] == "linked"
             and neg_state()["effective_tier_bps"] == T_10G)
    check("测速线速上限已同步为 10G",
          abs(app_state()["config"]["line_rate_bps"] - T_10G) < 1,
          str(app_state()["config"]["line_rate_bps"]))
    check("对端按 10G 档限发",
          sw_state()["effective_tier_bps"] == T_10G)

    print("== 10. 生效档限发：业务流量 1000M 超过 100M 档，实测应被压到 ≈100M ==")
    set_negotiation([T_100M], [T_100M, T_1G])
    wait_neg("协商生效 100M",
             lambda: neg_state()["effective_tier_bps"] == T_100M)
    set_config(100, 200, 0.5, traffic_mbps=1000)
    wait_for("测得速率被限制在 ≈100Mbps",
             lambda: app_state()["last_status"] == "ok"
             and app_state()["last_rate_bps"] is not None
             and abs(app_state()["last_rate_bps"] - T_100M) / T_100M < 0.15,
             12)
    check("实测速率≈100Mbps（按生效档封顶）",
          abs(app_state()["last_rate_bps"] - T_100M) / T_100M < 0.15,
          "rate=%s" % app_state()["last_rate_bps"])

    print("== 11. 撤档后旧回执才到：旧代号回执作废，撤档立即停发，计数器冻结 ==")
    # 先在 10G 档稳定发送
    set_negotiation([T_1G, T_10G], [T_1G, T_10G])
    wait_neg("回到 10G 生效",
             lambda: neg_state()["effective_tier_bps"] == T_10G)
    time.sleep(1)
    gen_before = neg_state()["gen"]
    # 发起一次回执晚到 8 秒的协商（代号 gen_before+1，在对端排队挂起）
    set_negotiation([T_1G, T_10G], [T_1G, T_10G], delay_s=8)
    delayed_gen = neg_state()["gen"]
    check("晚到协商代号已 +1", delayed_gen == gen_before + 1,
          "%d -> %d" % (gen_before, delayed_gen))
    time.sleep(1.5)  # 对端正在 sleep 处理旧代号请求
    # 等待期间撤下在用的 10G：立即停发，代号再 +1；新协商也设晚到，
    # 使停发状态一直保持到旧回执到达之后，便于观察"旧回执不能复活链路"
    set_negotiation([T_1G], [T_1G, T_10G], delay_s=12)
    new_gen = neg_state()["gen"]
    check("撤档时代号再 +1（在途协商作废）", new_gen == delayed_gen + 1,
          "%d -> %d" % (delayed_gen, new_gen))
    wait_neg("撤档后立即停发（不等旧回执）",
             lambda: (not neg_state()["transmitting"])
             and neg_state()["effective_tier_bps"] is None, 6)
    check("停发原因注明本端撤下在用档", "撤下" in (neg_state()["stop_reason"] or ""),
          neg_state()["stop_reason"])
    check("对端同步停发", sw_state()["effective_tier_bps"] is None,
          str(sw_state()["effective_tier_bps"]))
    sent0 = sw_state()["sent_bytes"]
    time.sleep(2)
    sent1 = sw_state()["sent_bytes"]
    check("停发期间累计发送字节不增长", sent1 == sent0,
          "sent %d -> %d" % (sent0, sent1))
    # 等旧代号（delayed_gen）回执晚到（对端返回 superseded）
    wait_neg("协商历史出现旧回执作废记录",
             lambda: any(h["event"] == "neg_stale" and h["gen"] == delayed_gen
                         for h in app_state()["neg_history"]), 12)
    ns = neg_state()
    check("旧回执到达后仍停发（旧档位即便可用也不生效）",
          ns["transmitting"] is False and ns["effective_tier_bps"] is None,
          "%s %s" % (ns["status"], ns["effective_tier_label"]))
    check("最近生效代号不是被作废的旧代号",
          ns["last_applied_gen"] != delayed_gen,
          "applied=%s delayed=%d" % (ns["last_applied_gen"], delayed_gen))
    # 按最新设置立即重新协商（无延迟），恢复到新共同档 1G
    set_negotiation([T_1G], [T_1G, T_10G], delay_s=0)
    wait_neg("重新协商后按新共同档 1G 恢复发送",
             lambda: neg_state()["status"] == "linked"
             and neg_state()["effective_tier_bps"] == T_1G, 10)
    check("对端恢复发送且档位为 1G",
          sw_state()["effective_tier_bps"] == T_1G)

    print("== 12. 无共同档：立即停发 ==")
    # 给新协商也加延迟，确保停发状态不会在断言前被新回执解除
    set_negotiation([T_1G], [T_10G], delay_s=8)
    wait_neg("无共同档立即停发",
             lambda: neg_state()["transmitting"] is False, 6)
    check("停发原因注明无共同档", "没有共同" in (neg_state()["stop_reason"] or ""),
          neg_state()["stop_reason"])
    check("对端立即停发", sw_state()["effective_tier_bps"] is None)
    sent_c = sw_state()["sent_bytes"]
    time.sleep(1.5)
    check("无共同档停发期间计数器不增长",
          sw_state()["sent_bytes"] == sent_c)

    print("== 13. 旧档仍获两端支持：等回执期间继续按旧档发送，完成后升档 ==")
    set_negotiation([T_1G, T_10G], [T_1G, T_10G])
    wait_neg("先恢复 10G 生效",
             lambda: neg_state()["effective_tier_bps"] == T_10G)
    sent_a = sw_state()["sent_bytes"]
    set_negotiation([T_1G, T_10G, T_25G], [T_1G, T_10G, T_25G], delay_s=4)
    time.sleep(2)  # 回执未到
    ns = neg_state()
    check("等待回执期间保留旧档 10G 继续发送",
          ns["effective_tier_bps"] == T_10G and ns["status"] == "negotiating",
          "%s %s" % (ns["status"], ns["effective_tier_label"]))
    sent_b = sw_state()["sent_bytes"]
    check("保留旧档期间计数器仍在增长", sent_b > sent_a,
          "sent %d -> %d" % (sent_a, sent_b))
    wait_neg("延迟回执到达后升到最高共同档 25G",
             lambda: neg_state()["status"] == "linked"
             and neg_state()["effective_tier_bps"] == T_25G, 10)

    print("== 14. 对端侧代号判别：直接打对端的旧代号协商返回 superseded ==")
    latest_gen = neg_state()["gen"]
    stale = http_json("POST", SW + "/control/negotiate",
                      {"gen": latest_gen - 1, "local_tiers": [T_1G],
                       "reply_delay_s": 0})
    check("对端对旧代号请求回 superseded=true",
          stale.get("superseded") is True, str(stale))
    check("对端状态不被旧请求改动（仍 25G）",
          sw_state()["effective_tier_bps"] == T_25G)

    print("== 15. 恢复默认：全档位、无延迟、流量 300M，重新协商 ==")
    set_negotiation(ALL_TIERS, ALL_TIERS, delay_s=0)
    wait_neg("恢复后协商成功 25G",
             lambda: neg_state()["effective_tier_bps"] == T_25G)
    set_config(1000, 200, 0.5, traffic_mbps=300)
    wait_for("恢复后测速正常", rate_ok, 12)

    print()
    if failures:
        print("共 %d 项未通过: %s" % (len(failures), failures))
        raise SystemExit(1)
    print("全部实测通过。")


if __name__ == "__main__":
    main()
