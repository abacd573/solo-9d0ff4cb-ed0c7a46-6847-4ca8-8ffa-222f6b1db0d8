"""本地样例交换机：32 位字节计数器 + 上联口速率协商模拟器。

- 后台线程按设定流量速率递增 32 位计数器（mod 2^32 回绕）；
  **实际发送速率按协商生效档封顶**，停发期间计数器不增长。
- /counter 返回当前计数、启动标识、运行时长（模拟网管查询面）；
- /control/* 为带外控制面，除既有的重启/不应答/流量/置计数器外，新增：
    negotiate     协商请求（可注入回执延迟；按协商代号做新旧判别）
    effective     网管侧下发的生效档/停发（对端按此限发）
    peer_tiers    网管侧同步本端允许档（用于撤档立即停发的双重保险）
"""
import threading
import time
import uuid

from flask import Flask, jsonify, request

MODULUS = 1 << 32
TICK_S = 0.05

# 与演练页共用的标准速率档位（bit/s），从高到低
CANONICAL_TIERS = [
    25_000_000_000,
    10_000_000_000,
    2_500_000_000,
    1_000_000_000,
    100_000_000,
]
TIER_SET = set(CANONICAL_TIERS)

app = Flask(__name__)
lock = threading.Lock()

sim = {
    "counter": 0.0,                      # 浮点累计值，返回时取整
    "sent_bytes": 0.0,                   # 累计实际发送字节（不回绕，便于核对停发）
    "traffic_bps": 200_000_000.0,        # 模拟端口流量（业务期望速率）
    "boot_id": uuid.uuid4().hex[:8],
    "boot_mono": time.monotonic(),
    "silent_until": 0.0,                 # 此 monotonic 时刻之前 /counter 不应答
    "last_tick": time.monotonic(),
    # ---- 协商相关（对端视角）----
    "allowed_tiers": set(CANONICAL_TIERS),   # 对端允许的速率档位
    "effective_tier": None,                  # 当前生效档（bit/s），None=停发
    "stop_reason": "尚未协商，端口停发",
    "last_gen": 0,                            # 最近一次见到的协商代号
    "last_negotiation": None,                 # 最近一次协商结果摘要
}


def _check_tiers(values):
    tiers = set(int(v) for v in values)
    if not tiers <= TIER_SET:
        raise ValueError("包含非标准速率档位: %r" % sorted(tiers - TIER_SET))
    return tiers


def _stop(reason):
    """调用方须持锁。"""
    sim["effective_tier"] = None
    sim["stop_reason"] = reason


def ticker():
    while True:
        time.sleep(TICK_S)
        with lock:
            now = time.monotonic()
            dt = now - sim["last_tick"]
            sim["last_tick"] = now
            tier = sim["effective_tier"]
            if tier is None:
                continue  # 停发期间计数器不增长
            # 实际发送速率 = min(业务流量, 生效档位)，按生效档封顶
            bps = min(sim["traffic_bps"], float(tier))
            nbytes = bps / 8.0 * dt
            sim["counter"] = (sim["counter"] + nbytes) % MODULUS
            sim["sent_bytes"] += nbytes


def silent_remaining():
    return max(0.0, sim["silent_until"] - time.monotonic())


def _fmt_tier(bps):
    if bps is None:
        return "—"
    return ("%gG" % (bps / 1e9)) if bps >= 1e9 else ("%gM" % (bps / 1e6))


# ---------------------------------------------------------------- 查询面

@app.get("/counter")
def counter():
    remaining = silent_remaining()
    if remaining > 0:
        # 模拟设备不应答：挂起连接，让网管侧超时（协商面不受影响）
        time.sleep(min(remaining + 5, 60))
        return jsonify({"error": "unresponsive"}), 503
    with lock:
        return jsonify({
            "counter": int(sim["counter"]),
            "boot_id": sim["boot_id"],
            "uptime_s": round(time.monotonic() - sim["boot_mono"], 2),
            "traffic_bps": sim["traffic_bps"],
        })


# ---------------------------------------------------------------- 协商面

@app.post("/control/negotiate")
def negotiate():
    """协商请求：携带协商代号、本端允许档与回执延迟，返回对端共同档。

    对端只认最新代号：若请求代号小于已见过的最新代号，延迟后仍返回
    superseded=true，且不改动对端任何状态（旧回执里的档位不能生效）。
    """
    data = request.get_json(silent=True) or request.form
    try:
        gen = int(data.get("gen"))
        local_tiers = _check_tiers(data.get("local_tiers") or [])
        delay = float(data.get("reply_delay_s", 0) or 0)
    except (TypeError, ValueError) as exc:
        return jsonify({"error": "参数无效: %s" % exc}), 400
    delay = min(max(delay, 0.0), 60.0)

    with lock:
        latest = sim["last_gen"]
        if gen < latest:
            stale = True
            common = []
        else:
            stale = False
            sim["last_gen"] = gen
            common = sorted(sim["allowed_tiers"] & local_tiers, reverse=True)
            sim["last_negotiation"] = {
                "gen": gen,
                "at": time.strftime("%H:%M:%S"),
                "common": common,
                "superseded": False,
            }
        peer_tiers = sorted(sim["allowed_tiers"], reverse=True)

    # 延迟放在锁外模拟回执晚到；期间值班员可发起更新代号的新协商
    if delay:
        time.sleep(delay)

    return jsonify({
        "gen": gen,
        "superseded": stale,
        "common_tiers": common,
        "peer_tiers": peer_tiers,
        "reply_delay_s": delay,
    })


@app.post("/control/effective")
def set_effective():
    """网管侧下发协商结果：生效档（按此限发）或停发。"""
    data = request.get_json(silent=True) or request.form
    raw = data.get("tier_bps")
    reason = data.get("reason") or "协商生效，按该档位限发"
    with lock:
        if raw in (None, "", "null"):
            _stop(str(reason))
            return jsonify({"effective_tier_bps": None,
                            "stop_reason": sim["stop_reason"]})
        try:
            tier = int(float(raw))
        except (TypeError, ValueError):
            return jsonify({"error": "tier_bps 无效"}), 400
        if tier not in TIER_SET:
            return jsonify({"error": "非标准速率档位"}), 400
        if tier not in sim["allowed_tiers"]:
            return jsonify({"error": "该档位已被对端撤下，拒绝生效"}), 409
        sim["effective_tier"] = tier
        sim["stop_reason"] = None
        return jsonify({"effective_tier_bps": tier,
                        "effective_tier_label": _fmt_tier(tier)})


@app.post("/control/peer_tiers")
def set_peer_tiers():
    """同步本端（网管侧）允许档；若生效档不在新共同档内，对端立即停发。"""
    data = request.get_json(silent=True) or request.form
    try:
        local_tiers = _check_tiers(data.get("local_tiers") or [])
    except (TypeError, ValueError) as exc:
        return jsonify({"error": "参数无效: %s" % exc}), 400
    with lock:
        common = sim["allowed_tiers"] & local_tiers
        tier = sim["effective_tier"]
        stopped = False
        if not common:
            _stop("两端没有共同速率档，对端立即停发")
            stopped = True
        elif tier is not None and tier not in common:
            if tier not in local_tiers:
                _stop("本端撤下正在使用的档位（%s），对端立即停发"
                      % _fmt_tier(tier))
            else:
                _stop("对端撤下正在使用的档位（%s），对端立即停发"
                      % _fmt_tier(tier))
            stopped = True
        return jsonify({"common_tiers": sorted(common, reverse=True),
                        "stopped": stopped,
                        "effective_tier_bps": sim["effective_tier"],
                        "stop_reason": sim["stop_reason"]})


# ---------------------------------------------------------------- 原有控制面

@app.post("/control/traffic")
def set_traffic():
    data = request.get_json(silent=True) or request.form
    try:
        tbps = float(data.get("traffic_bps"))
    except (TypeError, ValueError):
        return jsonify({"error": "traffic_bps 无效"}), 400
    if not 0 <= tbps <= 1e13:
        return jsonify({"error": "traffic_bps 超出范围"}), 400
    with lock:
        sim["traffic_bps"] = tbps
    return jsonify({"traffic_bps": tbps})


@app.post("/control/reboot")
def reboot():
    with lock:
        sim["counter"] = 0.0
        sim["boot_id"] = uuid.uuid4().hex[:8]
        sim["boot_mono"] = time.monotonic()
        sim["last_tick"] = time.monotonic()
        sim["silent_until"] = 0.0  # 重启后恢复应答
        # 重启后协商状态失效：回到停发，等待网管侧重新协商
        _stop("设备重启，协商结果失效，等待重新协商")
        sim["last_gen"] = 0
        sim["last_negotiation"] = None
    return jsonify({"boot_id": sim["boot_id"]})


@app.post("/control/silent")
def silent():
    data = request.get_json(silent=True) or request.form
    try:
        seconds = float(data.get("seconds", 30))
    except (TypeError, ValueError):
        return jsonify({"error": "seconds 无效"}), 400
    seconds = min(max(seconds, 1), 600)
    with lock:
        sim["silent_until"] = time.monotonic() + seconds
    return jsonify({"silent_seconds": seconds})


@app.post("/control/resume")
def resume():
    with lock:
        sim["silent_until"] = 0.0
    return jsonify({"ok": True})


@app.post("/control/set_counter")
def set_counter():
    """演练辅助：直接把计数器置为指定值（用于构造接近回绕的场景）。"""
    data = request.get_json(silent=True) or request.form
    try:
        value = int(data.get("value"))
    except (TypeError, ValueError):
        return jsonify({"error": "value 无效"}), 400
    with lock:
        sim["counter"] = float(value % MODULUS)
    return jsonify({"counter": value % MODULUS})


@app.get("/state")
def state():
    with lock:
        return jsonify({
            "counter": int(sim["counter"]),
            "sent_bytes": int(sim["sent_bytes"]),
            "traffic_bps": sim["traffic_bps"],
            "boot_id": sim["boot_id"],
            "uptime_s": round(time.monotonic() - sim["boot_mono"], 2),
            "silent_remaining_s": round(silent_remaining(), 1),
            "allowed_tiers": sorted(sim["allowed_tiers"], reverse=True),
            "effective_tier_bps": sim["effective_tier"],
            "effective_tier_label": _fmt_tier(sim["effective_tier"]),
            "stop_reason": sim["stop_reason"],
            "last_gen": sim["last_gen"],
            "last_negotiation": sim["last_negotiation"],
        })


if __name__ == "__main__":
    threading.Thread(target=ticker, daemon=True).start()
    app.run(host="0.0.0.0", port=8001, threaded=True)
