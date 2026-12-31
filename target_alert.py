"""
target_alert.py —— 杠杆 ETF 止盈提醒（主程序）

  1. 每隔几秒查一次主账户的成交
  2. 发现新买入 → 屏幕右上角弹出小窗，输入正股目标价
  3. 用官方昨收价算出 ETF 止盈价，自动复制，并推送到手机
  4. 盯正股价格：
       第一次到价 → 强提醒（手机紧急提醒每 30 秒重复 + 电脑红色小窗持续响），
                    手机点通知或电脑点“我知道了”，两边一起停
       之后反复触及 → 轻提醒（不响铃），价格先离开一点再回来才算，且有冷却时间
  5. 多个目标价：到了第一目标，点“加下一个目标”（或从菜单栏添加）→ 换算新的止盈价；
     已经到过的目标停止提醒，但保留记录（作为移动止损的参考价）
  6. 卖出且不再持有 → 自动停止盯这只
  7. 交易时间（加州 6:30–13:00）阻止 Mac 自动睡眠（屏幕可以熄灭）

安装开机自启：  bash install.sh   （之后不用再手动运行）
手动运行：      python3 target_alert.py
模拟买入：      python3 target_alert.py --test SNDQ
演示提醒效果：  python3 target_alert.py --demo SNDQ 80
演示开仓止损：  python3 target_alert.py --demo-stop SNDQ
测试自动识别：  python3 target_alert.py --identify ANTD ANTU NVDQ SNDK
停止：          在终端按 Control + C
"""

import asyncio
import math
import fcntl
import importlib.util
import json
import os
import queue
import re
import secrets
import signal
import ssl
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tkinter import ttk
from zoneinfo import ZoneInfo

import rh

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
DATA.mkdir(exist_ok=True)
CONFIG_FILE = HERE / "config.json"
LEARNED_FILE = DATA / "etf_learned.json"   # 你确认过的新 ETF
TARGETS_FILE = DATA / "targets.json"       # 当前设置的目标价
UI_FILE = DATA / "ui.json"                 # 小窗位置
NTFY_FILE = DATA / "ntfy_topic.txt"        # 手机“我知道了”用的私人频道
STATUS_FILE = DATA / "status.json"         # 运行状态（菜单栏读取）
CMD_DIR = DATA / "commands"                # 菜单栏发来的指令
LOCK_FILE = DATA / "app.lock"
LOG_FILE = DATA / "log.txt"
OPENS_FILE = DATA / "opens.json"           # 每天开盘价（6:30 后第一笔常规成交）


# ---------- 小工具 ----------

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    tmp.replace(path)


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


CONFIG = load_json(CONFIG_FILE, {})


def cfg(key, default):
    return CONFIG.get(key, default)


# 用 Mac 系统自带的证书验证 HTTPS（不然 python.org 版 Python 会报 CERTIFICATE_VERIFY_FAILED）
try:
    import truststore
    SSL_CTX = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
except Exception:
    SSL_CTX = None


def http_get(url: str, timeout=15) -> str:
    with urllib.request.urlopen(url, timeout=timeout, context=SSL_CTX) as r:
        return r.read().decode("utf-8", "replace")


# ---------- ETF 对照与换算 ----------

def etf_info(symbol: str):
    """查对照表：返回 (正股, 倍数)，没有就返回 None。"""
    table = {**cfg("etf_map", {}), **load_json(LEARNED_FILE, {})}
    e = table.get(symbol)
    if e:
        return e["underlying"].upper(), float(e["leverage"])
    return None


def lev_text(lev: float) -> str:
    if lev == 1:
        return "正股"
    return f"{abs(lev):g}倍{'做多' if lev > 0 else '做空'}"


def calc_etf_target(u_target: float, u_prev: float, etf_prev: float, lev: float) -> float:
    """杠杆 ETF 每天按收盘重置，所以用昨收做基准：
       ETF 目标价 = ETF 昨收 × [1 + 倍数 × (正股目标价 ÷ 正股昨收 − 1)]"""
    return etf_prev * (1 + lev * (u_target / u_prev - 1))


def etf_price_for(u_target: float, rec: dict) -> float:
    """实际挂单用的 ETF 止盈价 = 理论价 × 实时偏差。
    理论价按昨收换算；实时偏差 = ETF 现价 ÷ 按正股现价算出的理论 ETF 价，
    用来修正 ETF 的折价/溢价（比如新上市、规模小的 ETF 常常比理论价低一点）。"""
    theo = calc_etf_target(u_target, rec["u_prev"], rec["etf_prev"], rec["lev"])
    return theo * float(rec.get("adj") or 1.0)


def live_adj(e_q: dict, u_q: dict, u_prev: float, etf_prev: float, lev: float):
    """算实时偏差。两边成交时间差超过 60 秒、或偏差大于 5%（多半是数据问题）就返回 None。"""
    pe, te = rh.latest_price(e_q or {})
    pu, tu = rh.latest_price(u_q or {})
    if not (pe and pu and te and tu and u_prev and etf_prev):
        return None
    if abs((te - tu).total_seconds()) > 60:
        return None
    theo = calc_etf_target(pu, u_prev, etf_prev, lev)
    if theo <= 0:
        return None
    r = pe / theo
    return r if abs(r - 1) <= 0.05 else None


def adj_text(rec: dict) -> str:
    a = float(rec.get("adj") or 1.0)
    return "" if abs(a - 1) < 0.001 else f"已按实时偏差 {(a - 1) * 100:+.1f}% 修正"


def sanity_problem(sym, und, lev, u_target, u_prev, etf_prev):
    """换算结果明显不合理时返回原因（比如正股代码填成了 ETF 自己、目标价离昨收太远）。"""
    if lev != 1 and und == sym:
        return f"{sym} 对应的正股填成了它自己"
    if not u_prev or not etf_prev:
        return "查不到昨收价"
    move = u_target / u_prev - 1
    limit = float(cfg("max_target_move_percent", 40))
    if abs(move) * 100 > limit:
        return f"目标价 {u_target:g} 离 {und} 昨收 {u_prev:.2f} 有 {move * 100:+.0f}%，超过 {limit:g}%"
    if calc_etf_target(u_target, u_prev, etf_prev, lev) <= 0:
        return "算出来的 ETF 价格小于 0"
    return None


LEV_RE = re.compile(r"(\d(?:\.\d+)?)\s*[xX]\b")
SHORT_WORDS = ("short", "bear", "inverse")
FILLER = {"direxion", "daily", "tradr", "defiance", "proshares", "graniteshares", "leverage", "shares",
          "t-rex", "rex", "target", "etf", "etfs", "trust", "fund", "long", "short", "bull", "bear",
          "inverse", "leveraged", "ultra", "ultrashort", "ultrapro", "single", "stock", "the", "of", "on", "and",
          "investor", "microsectors", "kraneshares", "tuttle", "capital", "management", "daily"}


def find_items(res):
    """不管搜索结果是什么结构，把里面所有 (代码, 名字) 挑出来。"""
    out = []

    def walk(o):
        if isinstance(o, dict):
            sym = o.get("symbol") or o.get("ticker")
            name = o.get("name") or o.get("simple_name") or o.get("title") or o.get("description")
            if isinstance(sym, str) and isinstance(name, str):
                out.append((sym.upper(), name))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str) and o[:1] in "[{":
            try:
                walk(json.loads(o))
            except Exception:
                pass
    walk(res)
    return out


def parse_etf_name(name: str, symbol: str):
    """从 ETF 全称里读出：倍数（做空为负）、正股代码（如果写了）、公司名（如果没写代码）。
    没有倍数 → 返回 (None, None, None)，说明是正股或普通 ETF。"""
    words = re.findall(r"[A-Za-z][A-Za-z.&-]*", name)
    low = [w.lower() for w in words]
    m = LEV_RE.search(name)
    if m:
        lev = float(m.group(1))
    elif "ultrapro" in low:               # ProShares 的叫法：UltraPro = 3 倍，Ultra / UltraShort = 2 倍
        lev = 3.0
    elif "ultra" in low or "ultrashort" in low:
        lev = 2.0
    else:
        return None, None, None
    if any(w in SHORT_WORDS or w == "ultrashort" for w in low):
        lev = -lev
    ticker = None
    for w in words:
        if re.fullmatch(r"[A-Z]{1,5}", w) and w not in ("ETF", "X", "II", "USD", "ADR") and w != symbol:
            ticker = w
            break
    company = " ".join(w for w in words if w.lower() not in FILLER and not re.fullmatch(r"\d*[xX]", w))
    return lev, ticker, company or None


def pick_underlying(items, company: str, etf_symbol: str):
    """从按公司名搜到的结果里挑正股：名字里有公司名、不是杠杆产品、也不是 ETF 自己。"""
    key = company.split()[0].lower()
    for sym, name in items:
        n = name.lower()
        if sym == etf_symbol or LEV_RE.search(name) or " etf" in n or "fund" in n or "ultra" in n:
            continue
        if key in n:
            return sym
    return None


def touched(price: float, target: float, lev: float) -> bool:
    """做多：涨到目标价算到；做空：跌到目标价算到。"""
    return price >= target if lev > 0 else price <= target


# ---------- 目标价文件（界面和后台都会读写，加锁） ----------
#
# 每只持仓一条记录，里面可以有多个目标价（levels）：
#   {"underlying": "SNDK", "lev": -2, "u_prev": .., "etf_prev": .., "close_date": ..,
#    "levels": [{"u_target": 80, "etf_target": 29.44, "first_done": true, "retired": true, ...},
#               {"u_target": 75, "etf_target": 31.96, "first_done": false, ...}]}
#   first_done：已经到过（强提醒响过）
#   retired：   不再提醒，只保留记录（加了下一个目标后，到过的目标就变成这样）

_targets_lock = threading.Lock()


def new_level(u_target: float, t: dict, last_price=None) -> dict:
    return {
        "u_target": u_target,
        "etf_target": round(etf_price_for(u_target, t), 2),
        "first_done": bool(last_price) and touched(last_price, u_target, t["lev"]),
        "away": False, "last_soft": 0, "retired": False,
        "set_at": datetime.now().isoformat(timespec="seconds"),
    }


def normalize(t: dict) -> dict:
    """兼容旧版本（只有一个目标价）的记录。"""
    if "levels" not in t and "u_target" in t:
        t["levels"] = [{
            "u_target": t.pop("u_target"), "etf_target": t.pop("etf_target", 0),
            "first_done": t.pop("first_done", False), "away": t.pop("away", False),
            "last_soft": t.pop("last_soft", 0), "retired": False,
        }]
    t.setdefault("levels", [])
    return t


def get_targets() -> dict:
    with _targets_lock:
        return {k: normalize(v) for k, v in load_json(TARGETS_FILE, {}).items()}


def set_target(sym: str, data: dict) -> None:
    with _targets_lock:
        t = load_json(TARGETS_FILE, {})
        t[sym] = data
        save_json(TARGETS_FILE, t)


def modify_target(sym: str, fn):
    """在锁里修改一只持仓的记录：fn(记录) 直接改它，返回值原样返回。"""
    with _targets_lock:
        t = load_json(TARGETS_FILE, {})
        if sym not in t:
            return None
        rec = normalize(t[sym])
        result = fn(rec)
        save_json(TARGETS_FILE, t)
        return result


def update_level(sym: str, i: int, **changes) -> None:
    def fn(rec):
        if 0 <= i < len(rec["levels"]):
            rec["levels"][i].update(changes)
    modify_target(sym, fn)


def remove_target(sym: str) -> None:
    with _targets_lock:
        t = load_json(TARGETS_FILE, {})
        if t.pop(sym, None) is not None:
            save_json(TARGETS_FILE, t)


def add_level(sym: str, u_target: float, last_price=None):
    """加一个新目标：到过的旧目标停止提醒（保留记录），返回显示用的信息。"""
    def fn(rec):
        reached = [l for l in rec["levels"] if l.get("first_done")]
        for l in reached:
            l["retired"] = True
        lvl = new_level(u_target, rec, last_price)
        rec["levels"].append(lvl)
        stop = reached[-1] if reached else None
        stop_info = None
        if stop:
            s_etf, s_u, buf = stop_ref(stop, rec)
            stop_info = {"u": stop["u_target"], "etf": stop["etf_target"],
                         "stop_etf": s_etf, "stop_u": s_u, "buf": buf}
            stop_info["locked"], stop_info["locked_ok"] = locked_advice(stop, rec)
            stop_info["rr"] = reward_risk(stop, lvl["etf_target"], rec)
            stop_info["run"], stop_info["run_bad"], stop_info["run_limit"] = run_space(stop, rec)
            stop_info["verdict"] = overall_verdict(stop_info)
        return {
            "sym": rec.get("symbol", sym), "und": rec["underlying"], "lev": rec["lev"],
            "u_target": u_target, "etf_target": lvl["etf_target"], "already": lvl["first_done"],
            "price": last_price, "n": len(rec["levels"]),
            "stop": stop_info,
            "u_prev": rec["u_prev"], "etf_prev": rec["etf_prev"],
        }
    return modify_target(sym, fn)


def set_last_level(sym: str, u_target: float, last_price=None):
    """修改最新的那个目标价。"""
    def fn(rec):
        if not rec["levels"]:
            rec["levels"].append(new_level(u_target, rec, last_price))
        else:
            rec["levels"][-1] = new_level(u_target, rec, last_price)
        return rec["levels"][-1]
    return modify_target(sym, fn)


def stop_ref(level: dict, rec: dict):
    """移动止损参考价：到过的目标对应的 ETF 价格，再往下留一点缓冲。
    缓冲按正股算（默认 1%），再乘以杠杆倍数：2 倍 ETF 就是往下 2%，3 倍就是 3%。
    第一目标的 ETF 价格是按实时偏差修正过的，所以止损价也跟着实时偏差变。
    不管做多还是做空正股，我们手里拿的都是 ETF 多头，所以止损一律在 ETF 价格下方。
    返回 (ETF 止损价, 大约对应的正股价格, ETF 上的缓冲百分比)。"""
    buf = float(cfg("trail_buffer_percent", 1.0)) * abs(rec["lev"])
    etf = round(level["etf_target"] * (1 - buf / 100), 2)
    theo = etf / float(rec.get("adj") or 1.0)
    u = rec["u_prev"] * (1 + (theo / rec["etf_prev"] - 1) / rec["lev"])
    return etf, u, buf


def pt_now():
    return datetime.now(ZoneInfo("America/Los_Angeles"))


def today_open(und: str):
    """今天记下的开盘价；没有就返回 None。"""
    return load_json(OPENS_FILE, {}).get(pt_now().date().isoformat(), {}).get(und)


def minutes_since_open(ts=None) -> float:
    pt = datetime.fromtimestamp(ts, ZoneInfo("America/Los_Angeles")) if ts else pt_now()
    return (pt - pt.replace(hour=6, minute=30, second=0, microsecond=0)).total_seconds() / 60


def make_plan(rec: dict, u_open, u_entry, buy_ts=None, force_open=False):
    """计划入场价 = 分时图第一个价格往我的方向 1%（相对昨收的百分比，比如 +2.56% → +1.56%）。
    做多正股往上、做空正股往下。
    只用于开盘后 30 分钟内的买入；算出来的止损如果不在亏损那一边（盘中晚些时候买会这样），
    或者没有开盘价，就用买入时的正股价。"""
    d = 1 if rec["lev"] > 0 else -1
    off = float(cfg("entry_offset_percent", 1.0))
    sp = float(cfg("stop_percent", 1.5))
    early = force_open or minutes_since_open(buy_ts) <= float(cfg("open_plan_minutes", 30))
    if u_open and rec.get("u_prev") and early:
        plan = rec["u_prev"] * (1 + (u_open / rec["u_prev"] - 1) + d * off / 100)
        stop = plan * (1 - d * sp / 100)
        if not u_entry or (stop < u_entry if d > 0 else stop > u_entry):
            return plan, "open"
    if u_entry:
        return float(u_entry), "entry"
    return None, None


def initial_stop(rec: dict):
    """开仓止损：计划入场价反向 1.5%（程序盯正股提醒）；
    保护单 = ETF 止损价再往下 0.5%（按 ETF 算，挂在 Robinhood，防滑点）。"""
    plan = rec.get("plan_u")
    if not plan:
        return None
    d = 1 if rec["lev"] > 0 else -1
    sp = float(cfg("stop_percent", 1.5))
    ex = float(cfg("protect_extra_percent", 0.5))
    stop_u = plan * (1 - d * sp / 100)
    stop_etf = etf_price_for(stop_u, rec)
    # 保护单：在 ETF 止损价的基础上，ETF 再往下 0.5%（按 ETF 算，不是正股），专门防滑点
    prot_etf = stop_etf * (1 - ex / 100)
    theo = prot_etf / float(rec.get("adj") or 1.0)
    prot_u = rec["u_prev"] * (1 + (theo / rec["etf_prev"] - 1) / rec["lev"])
    return {"kind": "initial", "plan": plan, "basis": rec.get("plan_basis"),
            "u": stop_u, "etf": round(stop_etf, 2),
            "protect_u": prot_u, "protect_etf": round(prot_etf, 2),
            "pct": sp, "extra": ex}


def active_stop(rec: dict):
    """现在生效的止损：到过第一目标后用移动止损，没到过用开仓止损。"""
    reached = [l for l in rec.get("levels", []) if l.get("first_done")]
    if reached:
        etf, u, buf = stop_ref(reached[-1], rec)
        return {"kind": "trail", "u": u, "etf": etf, "buf": buf}
    return initial_stop(rec)


def stop_hit(price: float, stop_u: float, lev: float) -> bool:
    return price <= stop_u if lev > 0 else price >= stop_u


def locked_advice(level: dict, rec: dict):
    """到了某个目标：移动止损能锁定多少利润？不到门槛（默认 1%）就建议在这里平仓。
    返回 (文字, 是否值得继续拿) ；不知道入场价时返回 (None, None)。"""
    avg = float(rec.get("avg") or 0)
    if avg <= 0:
        return None, None
    stop_etf, _, _ = stop_ref(level, rec)
    locked = (stop_etf / avg - 1) * 100
    need = float(cfg("min_locked_profit_percent", 1.0))
    if locked >= need:
        return f"移动止损 {stop_etf:.2f} 可锁定 {locked:+.1f}%（入场 {avg:.2f}），可以挂止损看下一个目标", True
    return f"移动止损 {stop_etf:.2f} 只能锁定 {locked:+.1f}%（入场 {avg:.2f}，不到 {need:g}%），建议在这里平仓", False


def reward_risk(prev: dict, new_etf: float, rec: dict):
    """等下一个目标值不值得：多赚（到下一个目标）÷ 少赚（回撤到移动止损）。"""
    stop_etf, _, _ = stop_ref(prev, rec)
    gain = new_etf - prev["etf_target"]
    loss = prev["etf_target"] - stop_etf
    if loss <= 0:
        return None
    ratio = gain / loss
    need = float(cfg("min_reward_risk", 2.0))
    if ratio >= need:
        verdict, level = "值得等", "good"
    elif ratio >= 1:
        verdict, level = "一般，可以等但性价比不高", "ok"
    else:
        verdict, level = "不值得等", "bad"
    return {"ratio": ratio, "gain_pct": gain / prev["etf_target"] * 100,
            "loss_pct": loss / prev["etf_target"] * 100, "verdict": verdict, "level": level, "need": need}


def run_space(level: dict, rec: dict):
    """已走空间：正股从我入场时的价格到这个目标，已经走了多少 %。
    走得太多（默认 ≥ 5%），说明这一段已经吃得差不多了、动能可能在衰竭，就不再博下一段。
    返回 (百分比, 是否太多, 门槛)；没有入场时的正股价就返回 (None, None, 门槛)。"""
    limit = float(cfg("max_run_percent", 5.0))
    u_entry = float(rec.get("u_entry") or 0)
    if u_entry <= 0:
        return None, None, limit
    run = abs(level["u_target"] / u_entry - 1) * 100
    return run, run >= limit, limit


VERDICT = {"good": "🟢 值得等", "ok": "🟡 可以等", "bad": "🔴 不值得等"}


def overall_verdict(stop_info: dict) -> str:
    """把“能锁住多少利润”和“盈亏比”合成一个结论，取更差的那个。"""
    order = ["bad", "ok", "good"]
    if stop_info.get("run_bad"):
        return "bad"
    levels = []
    if stop_info.get("locked_ok") is not None:
        levels.append("good" if stop_info["locked_ok"] else "bad")
    if stop_info.get("rr"):
        levels.append(stop_info["rr"]["level"])
    if not levels:
        return ""
    return min(levels, key=order.index)


def bad_reasons(st: dict) -> list:
    """红灯的原因，一条一句话。"""
    out = []
    if st.get("run_bad"):
        out.append(f"已经走了 {st['run']:.1f}%（≥ {st['run_limit']:g}%），动能可能在衰竭")
    if st.get("locked_ok") is False:
        out.append("移动止损锁不住 1% 的利润")
    rr = st.get("rr")
    if rr and rr["level"] == "bad":
        out.append(f"盈亏比只有 {rr['ratio']:.1f}，不到 1")
    return out


def levels_text(rec: dict) -> str:
    return "/".join(f"{l['u_target']:g}{'✓' if l.get('first_done') else ''}" for l in rec["levels"])


# ---------- 推送 ----------

def bark(title: str, body: str, **extra) -> None:
    """推送到 iPhone 的 Bark App（后台发送，不卡界面）。"""
    url = cfg("bark_url", "")
    if not url:
        return
    payload = {"title": title, "body": body, "group": "止盈提醒", **extra}

    def send():
        try:
            req = urllib.request.Request(
                url.rstrip("/"),
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            urllib.request.urlopen(req, timeout=10, context=SSL_CTX).read()
        except Exception as e:
            log(f"Bark 推送失败：{e}")

    threading.Thread(target=send, daemon=True).start()


def mac_notify(title: str, body: str) -> None:
    """Mac 右上角的系统通知，不响铃，几秒后自己消失。"""
    t = title.replace('"', "'")
    b = body.replace('"', "'")
    try:
        subprocess.Popen(["osascript", "-e", f'display notification "{b}" with title "{t}"'])
    except Exception:
        pass


def play_sound(name: str = "Glass") -> None:
    try:
        subprocess.Popen(["afplay", f"/System/Library/Sounds/{name}.aiff"])
    except Exception:
        pass


def ntfy_topic() -> str:
    if NTFY_FILE.exists():
        return NTFY_FILE.read_text().strip()
    topic = "tgt-" + secrets.token_hex(8)       # 随机名字，别人猜不到
    NTFY_FILE.write_text(topic)
    return topic


NTFY_TOPIC = ntfy_topic()
ACK_URL = f"https://ntfy.sh/{NTFY_TOPIC}/publish?message=ack"


# ---------- 不让 macOS 把程序“打盹”（App Nap）----------

_activity = None


def disable_app_nap() -> None:
    """程序在后台没有窗口时，macOS 会把它降速，导致盯价变慢甚至停住。这里声明“我在干活”。
    （不影响 Mac 自己睡眠：交易时间以外照样会睡）"""
    global _activity
    try:
        from Foundation import NSProcessInfo
        NSActivityUserInitiatedAllowingIdleSystemSleep = 0x00EFFFFF
        _activity = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
            NSActivityUserInitiatedAllowingIdleSystemSleep, "盯盘提醒")
    except Exception as e:
        log(f"提示：没能关闭 App Nap（{e!r}）")


# ---------- 交易时段阻止 Mac 睡眠 ----------

def watchdog(worker):
    """后台卡住（比如断网后重连卡死）超过 4 分钟没更新状态，就退出程序，
    launchd 会在几秒内自动重新启动它。"""
    time.sleep(120)
    while True:
        last = getattr(worker, "last_alive", None) or time.time()
        if time.time() - last > cfg("watchdog_seconds", 240):
            log(f"后台已经 {int(time.time() - last)} 秒没有响应，自动重启程序")
            os._exit(3)
        time.sleep(15)


def keep_awake_loop():
    # 你的交易时间（加州时间），可以在 config.json 的 keep_awake_pt 里改
    start_s, end_s = cfg("keep_awake_pt", ["06:30", "13:00"])
    start = tuple(int(x) for x in start_s.split(":"))
    end = tuple(int(x) for x in end_s.split(":"))
    proc = None
    while True:
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
        on = now.weekday() < 5 and start <= (now.hour, now.minute) < end
        running = proc is not None and proc.poll() is None
        if on and not running:
            # -i：阻止系统睡眠，但允许屏幕熄灭；-w：本程序退出时自动解除
            proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            log(f"交易时间（{start_s}–{end_s}）：已阻止 Mac 自动睡眠（屏幕仍可熄灭）")
        elif not on and running:
            proc.terminate()
            proc = None
            log("交易时间结束：恢复 Mac 正常睡眠")
        time.sleep(30)


# ---------- 演示模式：模拟一段价格走势 ----------

def demo_price(target: float, lev: float, elapsed: float) -> float:
    """x 表示相对目标价“超过了多少”：正数 = 已碰到，负数 = 还没到。"""
    path = [(0, -0.010), (12, 0.0005), (20, 0.0005), (30, -0.006),   # 接近→碰到（强提醒）→离开
            (38, 0.0003), (44, 0.0003), (52, -0.005),                # 又碰到（轻提醒）→离开
            (58, 0.0002), (64, 0.0002), (75, -0.004)]                # 再碰到（冷却中，不提醒）→离开
    x = path[-1][1]
    for (t0, x0), (t1, x1) in zip(path, path[1:]):
        if t0 <= elapsed < t1:
            x = x0 + (x1 - x0) * (elapsed - t0) / (t1 - t0)
            break
    s = 1 if lev > 0 else -1
    return target * (1 + s * x)


# ---------- 后台：连接 Robinhood，查订单、盯价格 ----------

class Worker(threading.Thread):
    def __init__(self, events: queue.Queue, test_symbol=None, demo=None):
        super().__init__(daemon=True)
        self.events = events            # 发给界面的消息
        self.test_symbol = test_symbol
        self.demo = demo                # (代码, 正股目标价)
        self.demo_start = None
        self.demo_target = None
        self.stop_demo = None
        self.loop = None
        self.requests = None            # 界面发回来的请求
        self.pending = []
        self.account = cfg("account_number", None)
        self.seen = set()
        self.start_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.search_arg = None
        self.adj_hist = {}
        self.last_recal = {}
        self.open_keys_logged = None
        self.saw_first_minute = False
        self.alerts = {}                # 正在响的强提醒
        self.connected = False
        self.prices = {}
        self.ntfy_since = int(time.time())

    # 界面线程调用：把请求交给后台
    def request(self, item) -> None:
        if self.loop and self.requests:
            self.loop.call_soon_threadsafe(self.requests.put_nowait, item)
        else:
            self.pending.append(item)

    def run(self):
        asyncio.run(self.main())

    async def main(self):
        self.loop = asyncio.get_running_loop()
        self.requests = asyncio.Queue()
        for item in self.pending:
            self.requests.put_nowait(item)
        if self.test_symbol:
            self.requests.put_nowait(("test", self.test_symbol))
        if self.demo:
            self.requests.put_nowait(("demo",) + self.demo)
        while True:
            try:
                async with rh.Robinhood() as r:
                    self.rh = r
                    if not self.account:
                        self.account = await self.find_main_account()
                    log(f"已连接 Robinhood，监控主账户（尾号 {self.account[-4:]}）")
                    self.connected = True
                    self.write_status()
                    async with asyncio.TaskGroup() as tg:
                        tg.create_task(self.handle_requests())
                        if self.test_symbol:
                            pass        # 测试模式只弹窗；盯价交给后台正在运行的程序
                        elif self.demo:
                            tg.create_task(self.watch_prices())
                            tg.create_task(self.poll_ntfy())
                        else:
                            tg.create_task(self.poll_orders())
                            tg.create_task(self.capture_opens())
                            tg.create_task(self.watch_prices())
                            tg.create_task(self.poll_ntfy())
                            tg.create_task(self.poll_commands())
            except Exception as e:
                self.connected = False
                self.write_status()
                log(f"连接出错：{e!r}，10 秒后重连")
                await asyncio.sleep(10)

    async def find_main_account(self) -> str:
        data = await self.rh.call("get_accounts")
        accts = data.get("data", {}).get("accounts", [])
        main = [a for a in accts if a.get("is_default")] or \
               [a for a in accts if not a.get("agentic_allowed")]
        if not main:
            raise RuntimeError("没找到主账户")
        return main[0]["account_number"]

    # ----- 查成交：买入弹窗，卖出停止盯盘 -----
    async def poll_orders(self):
        while True:
            data = await self.rh.call("get_equity_orders", {
                "account_number": self.account,
                "states": ["filled", "partially_filled"],
                "updated_at_gte": self.start_iso,
                "limit": 30,
            })
            orders = data.get("data", {}).get("orders", [])
            for o in reversed(orders):          # 从旧到新处理
                if o["id"] in self.seen:
                    continue
                self.seen.add(o["id"])
                sym = o["symbol"]
                avg = float(o.get("average_price") or o.get("price") or 0)
                if o.get("side") == "buy":
                    log(f"发现买入：{sym} 均价 {avg:.2f}")
                    await self.on_buy(sym, avg, float(o.get("cumulative_quantity") or 0))
                elif o.get("side") in ("sell", "sell_short"):
                    log(f"发现卖出：{sym} 均价 {avg:.2f}")
                    await self.on_sell(sym, avg)
            await asyncio.sleep(cfg("poll_orders_seconds", 5))

    async def on_sell(self, sym: str, avg: float):
        t = get_targets().get(sym)
        if not t or t.get("demo"):
            return
        if await self.still_holding(sym):
            log(f"{sym} 还有持仓（部分卖出），继续盯")
            return
        remove_target(sym)
        self.clear_alerts(sym)
        msg = f"卖出均价 {avg:.2f}，已停止盯 {t['underlying']}"
        log(f"{sym} 已平仓，{msg}")
        bark(f"{sym} 已平仓", msg)
        mac_notify(f"{sym} 已平仓", msg)

    async def still_holding(self, sym: str) -> bool:
        try:
            data = await self.rh.call("get_equity_positions", {"account_number": self.account})
        except Exception as e:
            log(f"查持仓失败（{e!r}），按已平仓处理")
            return False
        positions = (data.get("data") or {}).get("positions")
        if isinstance(positions, list):
            for p in positions:
                if p.get("symbol") == sym:
                    try:
                        return float(p.get("quantity") or 0) > 0
                    except ValueError:
                        return True
            return False
        return False

    # ----- 界面发来的请求 -----
    async def handle_requests(self):
        while True:
            item = await self.requests.get()
            try:
                kind = item[0]
                if kind == "buy":               # 界面确认了新 ETF 之后，重新处理这笔买入
                    _, sym, avg, qty = item
                    await self.on_buy(sym, avg, qty)
                elif kind == "test":
                    sym = item[1]
                    q = await rh.get_quotes(self.rh, [sym])
                    price, _ = rh.latest_price(q.get(sym, {}))
                    log(f"测试模式：模拟买入 {sym}")
                    await self.on_buy(sym, price or 0, 0)
                elif kind == "demo" and item[1] == "stop":
                    await self.start_stop_demo(item[2])
                elif kind == "demo":
                    await self.start_demo(item[1], item[2])
                elif kind == "ack":
                    self.ack_all("电脑")
                elif kind == "add":             # 红窗里点了“加下一个目标”
                    self.do_add(item[1], item[2])
            except Exception as e:
                log(f"处理请求出错：{e!r}")

    def last_price(self, key: str):
        t = get_targets().get(key)
        if not t:
            return None
        if t.get("demo") and self.demo_start is not None and t["levels"]:
            return demo_price(self.demo_target, t["lev"], time.time() - self.demo_start)
        return self.prices.get(t["underlying"])

    def do_add(self, key: str, u_target: float):
        t = get_targets().get(key)
        if t:
            problem = sanity_problem(t.get("symbol", key), t["underlying"], t["lev"], u_target, t["u_prev"], t["etf_prev"])
            if problem:
                log(f"加目标 {u_target:g} 没通过检查：{problem}")
                mac_notify(f"{key} 没加上目标 {u_target:g}", problem)
                return
        info = add_level(key, u_target, self.last_price(key))
        if not info:
            log(f"加目标失败：没有在盯 {key}")
            return
        st = info["stop"]
        detail = f"{info['und']} 到 {u_target:g} → {info['sym']} 止盈价 {info['etf_target']:.2f}"
        push = ""
        if st:
            detail += f"；移动止损 {st['stop_etf']:.2f}（第一目标 {st['etf']:.2f} 下方 {st['buf']:g}%，约 {info['und']} {st['stop_u']:.2f}）"
            if st.get("locked"):
                detail += f"；{st['locked']}"
            if st.get("rr"):
                rr = st["rr"]
                detail += f"；盈亏比 {rr['ratio']:.1f}（多赚 +{rr['gain_pct']:.1f}% / 少赚 −{rr['loss_pct']:.1f}%）"
            if st.get("run") is not None:
                detail += f"；已走空间 {st['run']:.1f}%（门槛 {st['run_limit']:g}%）"
            else:
                detail += "；不知道入场时的正股价，跳过已走空间检查"
            if st.get("verdict") == "bad":
                push = (f"{VERDICT['bad']}\n建议在 {info['und']} {st['u']:g}（{info['sym']} {st['etf']:.2f}）平仓\n"
                        + "；".join(bad_reasons(st)))
            else:
                push = (f"{VERDICT.get(st.get('verdict'), '')}\n"
                        f"新止盈 {info['sym']} {info['etf_target']:.2f}（{info['und']} {u_target:g}）\n"
                        f"新止损 {info['sym']} {st['stop_etf']:.2f}（{info['und']} 约 {st['stop_u']:.2f}）").strip()
        log(f"目标{info['n']}：{detail}")
        bark(f"{info['sym']} 下一个目标", push or detail)
        self.events.put(("added", info))

    async def on_buy(self, symbol: str, avg: float, qty: float):
        info = etf_info(symbol)
        if not info:
            # 第一次见到这个代码：自动识别 → 是正股就不管；是杠杆 ETF 就找到正股和多空
            found = await self.identify(symbol)
            if found and found.get("kind") == "stock":
                log(f"{symbol} 是正股（{found.get('name', '')}），不用换算，不处理")
                return
            if found and found.get("underlying"):
                learned = load_json(LEARNED_FILE, {})
                learned[symbol] = {"underlying": found["underlying"], "leverage": found["lev"]}
                save_json(LEARNED_FILE, learned)
                log(f"自动识别：{symbol} = {found['underlying']} {lev_text(found['lev'])}（{found['name']}）")
                info = found["underlying"], found["lev"]
            else:
                self.events.put(("ask_etf", {"symbol": symbol, "avg": avg, "qty": qty, "guess": found}))
                return
        underlying, lev = info
        syms = list(dict.fromkeys([symbol, underlying]))
        quotes = await rh.get_quotes(self.rh, syms)
        e_q, u_q = quotes.get(symbol), quotes.get(underlying)
        if not e_q or not u_q:
            log(f"查不到 {symbol}/{underlying} 的报价，跳过")
            return
        u_price, _ = rh.latest_price(u_q)
        u_prev0, e_prev0 = rh.official_prev_close(u_q), rh.official_prev_close(e_q)
        adj = live_adj(e_q, u_q, u_prev0, e_prev0, lev)
        log(f"{symbol} 实时偏差：{'%+.2f%%' % ((adj - 1) * 100) if adj else '暂时算不出，按理论价'}")
        self.events.put(("buy", {
            "symbol": symbol, "avg": avg, "qty": qty,
            "underlying": underlying, "lev": lev,
            "u_price": u_price, "adj": adj or 1.0, "u_open": today_open(underlying), "t_buy": time.time(),
            "u_prev": rh.official_prev_close(u_q),
            "etf_prev": rh.official_prev_close(e_q),
            "u_close_date": (u_q.get("close") or {}).get("date"),
            "etf_close_date": (e_q.get("close") or {}).get("date"),
        }))

    async def search(self, query: str):
        """调用 Robinhood 的 search，返回 [(代码, 名字)]。"""
        if self.search_arg is None:
            tools = await self.rh.session.list_tools()
            for t in tools.tools:
                if t.name == "search":
                    schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
                    props = schema.get("properties", {})
                    req = schema.get("required") or list(props)
                    self.search_arg = req[0] if req else "query"
        res = await self.rh.call("search", {self.search_arg or "query": query})
        return find_items(res), json.dumps(res, ensure_ascii=False)

    async def identify(self, symbol: str):
        """第一次见到的代码：
        1) 查全称，名字里没有“2X / 3X”这类倍数 → 当作正股，返回 {"kind": "stock"}
        2) 有倍数 → Bear / Short / Inverse 是做空，否则做多
        3) 找正股：名字里直接写了代码（如 2X Long NVDA）就用它；
           只写了公司名（如 Direxion Daily Anthropic Bear 2X）就再搜公司名，挑出那只正股
        4) 用行情确认这只正股真的存在
        找不全就返回已知的部分（交给确认窗），出错返回 None。"""
        try:
            items, raw = await self.search(symbol)
        except Exception as e:
            log(f"自动识别 {symbol} 失败：{e!r}")
            return None
        name = next((n for s_, n in items if s_ == symbol), None)
        if not name:
            log(f"自动识别 {symbol}：搜索结果里没找到它的全称（{raw[:300]}）")
            return None
        lev, ticker, company = parse_etf_name(name, symbol)
        if lev is None:
            return {"kind": "stock", "name": name}
        found = {"underlying": "", "lev": lev, "name": name}
        if not ticker and company:
            try:
                cands, _ = await self.search(company)
            except Exception as e:
                log(f"按公司名 {company} 搜正股失败：{e!r}")
                cands = []
            ticker = pick_underlying(cands, company, symbol)
        if ticker:
            try:
                q = await rh.get_quotes(self.rh, [ticker])
            except Exception:
                q = {}
            if q.get(ticker):
                found["underlying"] = ticker
            else:
                log(f"自动识别 {symbol}：猜的正股 {ticker} 查不到行情")
        return found

    # ----- 演示模式 -----
    async def start_demo(self, sym: str, u_target: float):
        info = etf_info(sym)
        if not info:
            log(f"演示模式需要对照表里已有的代码，{sym} 不在表里")
            return
        und, lev = info
        q = await rh.get_quotes(self.rh, list(dict.fromkeys([sym, und])))
        rec = {"symbol": sym, "underlying": und, "lev": lev,
               "u_prev": rh.official_prev_close(q[und]),
               "etf_prev": rh.official_prev_close(q[sym]),
               "avg": rh.latest_price(q[sym])[0] or 0, "demo": True}
        rec["levels"] = [new_level(u_target, rec)]
        set_target(sym + "-演示", rec)
        self.demo_target = u_target
        self.demo_start = time.time()
        log(f"演示开始：模拟 {und} 走向 {u_target:g}，大约 12 秒后第一次碰到")

    async def start_stop_demo(self, sym: str):
        """v2.3 演示：模拟“开盘 +2.5% → 计划在 +1.5% 做空 → 买晚了在 +0.5% 成交”，
        然后正股反弹：先差一点碰到止损（不提醒），再碰到止损（强提醒）。只是演示，不会下单、不影响真实持仓。"""
        info = etf_info(sym)
        if not info:
            log(f"演示模式需要对照表里已有的代码，{sym} 不在表里")
            return
        und, lev = info
        q = await rh.get_quotes(self.rh, list(dict.fromkeys([sym, und])))
        u_prev, e_prev = rh.official_prev_close(q[und]), rh.official_prev_close(q[sym])
        d = 1 if lev > 0 else -1                       # 交易方向（正股）：做多 +1，做空 -1
        u_open = u_prev * (1 - d * 0.025)               # 开盘逆着我跳 2.5%
        fill = u_prev * (1 - d * 0.005)                 # 买晚了：比计划差 1%
        rec = {"u_prev": u_prev, "etf_prev": e_prev, "lev": lev}
        plan = rec["u_prev"] * (1 + (u_open / rec["u_prev"] - 1) + d * cfg("entry_offset_percent", 1.0) / 100)
        stop = plan * (1 - d * cfg("stop_percent", 1.5) / 100)
        self.demo_target = None
        self.stop_demo = {"fill": fill, "plan": plan, "stop": stop, "d": d,
                          "old": fill * (1 - d * 0.015), "old_said": False}
        self.demo_start = None
        log(f"演示开始：{und} 昨收 {u_prev:.2f}，模拟开盘 {u_open:.2f}（{(u_open / u_prev - 1) * 100:+.1f}%），"
            f"计划入场 {plan:.2f}，买晚了在 {fill:.2f} 成交。输入任意一个止盈目标价，回车后开始模拟走势")
        self.events.put(("buy", {
            "symbol": sym, "avg": round(calc_etf_target(fill, u_prev, e_prev, lev), 2), "qty": 0,
            "underlying": und, "lev": lev, "u_price": fill, "adj": 1.0, "u_open": u_open,
            "u_prev": u_prev, "etf_prev": e_prev, "demo": True,
            "u_close_date": None, "etf_close_date": None}))

    def stop_demo_price(self, elapsed: float) -> float:
        """演示走势：成交价 → 差 0.1% 碰到止损 → 回落 → 越过止损。"""
        sd = self.stop_demo
        near = sd["stop"] * (1 + sd["d"] * 0.001)        # 离止损还差 0.1%
        back = sd["plan"]
        beyond = sd["stop"] * (1 - sd["d"] * 0.003)      # 越过止损 0.3%
        pts = [(0, sd["fill"]), (14, near), (22, back), (34, beyond), (80, beyond)]
        for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
            if elapsed <= t1:
                k = (elapsed - t0) / (t1 - t0)
                return p0 + (p1 - p0) * (0.5 - 0.5 * math.cos(math.pi * k))
        return beyond

    # ----- 盯价格 -----
    async def capture_opens(self):
        """记“分时图第一个价格”：每个交易日 6:30:00–6:31:00（美西）这一分钟里的最后一笔常规成交，
        也就是分时图第一分钟的价格。不用日 K 的开盘价（开盘集合竞价那一笔，可能差很多）。
        程序在第一分钟里没在看（比如 6:35 才启动），就不记，止损改用买入价算。"""
        first_min = {}
        while True:
            await asyncio.sleep(2)
            pt = pt_now()
            if pt.weekday() >= 5 or not ((6, 29) <= (pt.hour, pt.minute) < (6, 33)):
                if pt.hour < 6:
                    first_min, self.saw_first_minute = {}, False
                continue
            day = pt.date().isoformat()
            opens = load_json(OPENS_FILE, {})
            today = opens.get(day, {})
            unds = {v["underlying"] for v in cfg("etf_map", {}).values()}
            unds |= {v["underlying"] for v in load_json(LEARNED_FILE, {}).values()}
            unds |= {t["underlying"] for t in get_targets().values() if not t.get("demo")}
            missing = sorted(u for u in unds if u not in today)
            if not missing:
                continue
            try:
                quotes = await rh.get_quotes(self.rh, missing)
            except Exception as e:
                log(f"记开盘价时查行情失败：{e!r}")
                continue
            t0 = pt.replace(hour=6, minute=30, second=0, microsecond=0)
            t1 = pt.replace(hour=6, minute=31, second=0, microsecond=0)
            new = {}
            for u, q in quotes.items():
                qq = q.get("quote") or {}
                p, t = qq.get("last_trade_price"), rh._parse_time(qq.get("venue_last_trade_time"))
                if not (p and t):
                    continue
                if t0 <= t < t1:
                    first_min[u] = float(p)            # 第一分钟里最新的一笔，分钟结束时就是分时图第一个点
                elif t >= t1 and u in first_min:
                    new[u] = first_min.pop(u)
            if pt >= t1.replace(second=20):            # 第一分钟一笔都没成交的，用 6:31 之后第一笔
                for u, q in quotes.items():
                    if u not in new and u not in today and u not in first_min:
                        qq = q.get("quote") or {}
                        t = rh._parse_time(qq.get("venue_last_trade_time"))
                        if qq.get("last_trade_price") and t and t1 <= t < t1.replace(minute=32) and self.saw_first_minute:
                            new[u] = float(qq["last_trade_price"])
            if pt < t1:
                self.saw_first_minute = True
            if new:
                today.update(new)
                opens = {k: v for k, v in opens.items() if k >= (pt.date() - timedelta(days=10)).isoformat()}
                opens[day] = today
                save_json(OPENS_FILE, opens)
                log("记下分时图第一个价格：" + "，".join(f"{u} {p:g}" for u, p in sorted(new.items())))
                self.replan_today(new)

    def replan_today(self, new_opens: dict):
        """开盘第一分钟里就买了（那时开盘价还没记好）：记好以后，把止损改成按开盘价算，并提醒我。"""
        for key, t in get_targets().items():
            if t.get("demo") or t.get("plan_basis") == "open" or t["underlying"] not in new_opens:
                continue
            if not t.get("created") or minutes_since_open(t["created"]) > float(cfg("open_plan_minutes", 30)):
                continue
            plan, basis = make_plan(t, new_opens[t["underlying"]], t.get("u_entry"), t["created"])
            if basis != "open":
                continue
            modify_target(key, lambda r: r.update(plan_u=plan, plan_basis="open"))
            st = initial_stop(get_targets()[key])
            sym, und = t.get("symbol", key), t["underlying"]
            msg = (f"计划入场 {plan:.2f}（分时图第一个价格往交易方向 1%）\n"
                   f"止损 {und} {st['u']:.2f}（程序提醒）\n保护单 {sym} {st['protect_etf']:.2f}")
            log(f"{sym} 止损已按开盘价更新：" + msg.replace("\n", "；"))
            bark(f"{sym} 止损已更新，记得改保护单", msg)
            mac_notify(f"{sym} 保护单改为 {st['protect_etf']:.2f}", msg.replace("\n", "；"))

    async def watch_prices(self):
        last_beat = 0
        while True:
            if not self.demo and time.time() - last_beat > 600:
                last_beat = time.time()
                n = len([t for t in get_targets().values() if not t.get("demo")])
                log(f"运行中，正在盯 {n} 只")
            await asyncio.sleep(cfg("poll_quotes_seconds", 3))
            self.repeat_strong_alerts()
            if not self.demo:
                self.write_status()
            targets = get_targets()
            # 演示程序只管演示的目标；正式程序不碰演示的目标
            targets = {k: v for k, v in targets.items() if bool(v.get("demo")) == bool(self.demo)}
            if not targets:
                continue
            real = {k: t for k, t in targets.items() if not t.get("demo")}
            quotes = {}
            if real:
                syms = sorted({t["underlying"] for t in real.values()} | set(real))
                try:
                    quotes = await rh.get_quotes(self.rh, syms)
                except Exception as e:
                    log(f"查行情失败：{e!r}")
                    continue
            for key, t in targets.items():
                if t.get("demo"):
                    if self.demo_start is None:
                        if not self.stop_demo:
                            continue
                        self.demo_start = time.time()      # 止损演示：输入目标价、开始盯以后才开始走
                        log(f"[演示] 止损在 {t['underlying']} {active_stop(t)['u']:.2f}，开始模拟走势")
                    elapsed = time.time() - self.demo_start
                    if elapsed > (50 if self.stop_demo else 80):
                        remove_target(key)
                        self.demo_start = None
                        self.stop_demo = None
                        log("演示结束，按 Control + C 退出")
                        continue
                    if self.stop_demo:
                        price = self.stop_demo_price(elapsed)
                        st = active_stop(t)
                        gap = (st["u"] / price - 1) * 100 * (1 if t["lev"] < 0 else -1)
                        log(f"[演示] {t['underlying']} 模拟价 {price:.2f}（离止损 {st['u']:.2f} 还差 {gap:+.2f}%）")
                        sd = self.stop_demo
                        if not sd["old_said"] and stop_hit(price, sd["old"], t["lev"]):
                            sd["old_said"] = True
                            log(f"[演示] ↑ 如果还用旧办法（从成交价算 ETF −3%，约 {t['underlying']} {sd['old']:.2f}），"
                                f"到这里就已经被扫掉了；新止损还没碰到")
                    else:
                        price = demo_price(self.demo_target, t["lev"], elapsed)
                        log(f"[演示] {t['underlying']} 模拟价 {price:.2f}")
                else:
                    u_q = quotes.get(t["underlying"])
                    if not u_q:
                        continue
                    price, _ = rh.latest_price(u_q)
                    if price is None:
                        continue
                    self.prices[t["underlying"]] = price
                    self.maybe_new_day(key, t, quotes)
                    self.maybe_recalibrate(key, get_targets().get(key, t), quotes)
                self.check_target(key, get_targets().get(key, t), price)
                self.check_stop(key, get_targets().get(key, t), price)

    def maybe_recalibrate(self, sym: str, t: dict, quotes: dict):
        """盯盘时持续测实时偏差（最近 20 次取中位数，过滤买卖价差的跳动）。
        还没到的目标，修正后的止盈价变化超过 0.3%（且至少 1 分钱）就提醒我改挂单，10 分钟最多提醒一次。"""
        pt = datetime.now(ZoneInfo("America/Los_Angeles"))
        if pt.weekday() >= 5 or not ((6, 30) <= (pt.hour, pt.minute) < (13, 0)):
            return                      # 只在常规交易时段测，盘前盘后成交稀，偏差不准
        a = live_adj(quotes.get(sym), quotes.get(t["underlying"]), t["u_prev"], t["etf_prev"], t["lev"])
        if not a:
            return
        hist = self.adj_hist.setdefault(sym, [])
        hist.append(a)
        del hist[:-20]
        if len(hist) < 5:
            return
        med = sorted(hist)[len(hist) // 2]
        now = time.time()
        if now - self.last_recal.get(sym, 0) < cfg("recalibrate_cooldown_seconds", 600):
            return
        trial = dict(t, adj=med)
        need = float(cfg("recalibrate_percent", 0.3)) / 100
        und = t["underlying"]

        def moved(old, new):
            return abs(new - old) >= max(0.01, old * need)

        changes = []              # (说明, 旧价, 新价)
        pending = [l for l in t["levels"] if not (l.get("first_done") or l.get("retired"))]
        for l in pending:
            new = round(etf_price_for(l["u_target"], trial), 2)
            if moved(l["etf_target"], new):
                changes.append((f"止盈 {und} {l['u_target']:g}", l["etf_target"], new))
        # 已经在博下一段（有到过的目标、也有还没到的目标）：移动止损也跟着实时偏差变
        reached = [l for l in t["levels"] if l.get("first_done")]
        if reached and pending:
            anchor = reached[-1]
            old_stop = stop_ref(anchor, t)[0]
            new_anchor = dict(anchor, etf_target=round(etf_price_for(anchor["u_target"], trial), 2))
            new_stop = stop_ref(new_anchor, trial)[0]
            if moved(old_stop, new_stop):
                changes.append(("止损", old_stop, new_stop))
        if not reached:
            st0, st1 = initial_stop(t), initial_stop(trial)
            if st0 and st1 and moved(st0["protect_etf"], st1["protect_etf"]):
                changes.append(("保护单", st0["protect_etf"], st1["protect_etf"]))
        if not changes:
            return
        self.last_recal[sym] = now

        def fn(rec):
            rec["adj"] = med
            for l in rec["levels"]:
                l["etf_target"] = round(etf_price_for(l["u_target"], rec), 2)
        modify_target(sym, fn)
        lines = [f"{name}：{old:.2f} → {new:.2f}" for name, old, new in changes]
        msg = f"实时偏差变成 {(med - 1) * 100:+.1f}%，建议改挂单：" + "；".join(lines)
        log(f"{sym} {msg}")
        title = f"{sym} 建议改挂单：" + "，".join(f"{n.split()[0]} {new:.2f}" for n, _, new in changes)
        bark(title, msg, level="passive")
        mac_notify(title, msg)

    def maybe_new_day(self, sym: str, t: dict, quotes: dict):
        """隔夜持仓：新交易日昨收变了，重新算所有目标的 ETF 价格。"""
        e_q, u_q = quotes.get(sym), quotes.get(t["underlying"])
        if not e_q or not u_q:
            return
        new_date = (e_q.get("close") or {}).get("date")
        if not new_date or new_date == t.get("close_date"):
            return
        u_prev, etf_prev = rh.official_prev_close(u_q), rh.official_prev_close(e_q)
        if not u_prev or not etf_prev:
            return
        first_time = t.get("close_date") is None
        changes = []

        def fn(rec):
            rec.update(u_prev=u_prev, etf_prev=etf_prev, close_date=new_date)
            a = live_adj(e_q, u_q, u_prev, etf_prev, rec["lev"])
            rec["adj"] = a or 1.0
            for l in rec["levels"]:
                old = l["etf_target"]
                l["etf_target"] = round(etf_price_for(l["u_target"], rec), 2)
                if abs(l["etf_target"] - old) >= 0.01:
                    changes.append(f"{rec['underlying']} {l['u_target']:g}：{old:.2f} → {l['etf_target']:.2f}")
        modify_target(sym, fn)
        if not first_time and changes:
            msg = "新交易日，昨收变了，记得改挂单：\n" + "\n".join(changes)
            log(msg.replace("：\n", "：").replace("\n", "；"))
            bark(f"{sym} 止盈价已更新", msg)
            mac_notify(f"{sym} 止盈价已更新", "；".join(changes))

    def check_target(self, key: str, t: dict, price: float):
        lev, und = t["lev"], t["underlying"]
        sym = t.get("symbol", key)
        s = 1 if lev > 0 else -1
        now = time.time()
        for i, l in enumerate(t["levels"]):
            if l.get("retired"):
                continue
            target = l["u_target"]
            if touched(price, target, lev):
                if not l.get("first_done"):
                    update_level(key, i, first_done=True, away=False)
                    self.strong_alert(key, i, sym, t, l, price)
                elif l.get("away"):
                    if now - l.get("last_soft", 0) >= cfg("soft_cooldown_seconds", 120):
                        update_level(key, i, away=False, last_soft=now)
                        title = f"{und} 又碰到 {target:g}"
                        body = f"现价 {price:.2f} · {sym} 止盈价 {l['etf_target']:.2f}"
                        log(f"轻提醒：{title}，{body}")
                        bark(title, body, level="passive")
                        mac_notify(title, body)
                    else:
                        update_level(key, i, away=False)
                        log(f"{und} 又碰到 {target:g}，但在冷却时间内，不提醒")
            elif s * (target - price) >= target * cfg("rearm_percent", 0.3) / 100:
                if l.get("first_done") and not l.get("away"):
                    update_level(key, i, away=True)

    def check_stop(self, key: str, t: dict, price: float):
        """盯正股：碰到止损价就强提醒我手动平仓。每个止损价只强提醒一次。"""
        if not t:
            return
        st = active_stop(t)
        if not st:
            return
        tag = f"{st['kind']}-{st['u']:.4f}"
        if t.get("stop_alerted") == tag or not stop_hit(price, st["u"], t["lev"]):
            return
        modify_target(key, lambda r: r.__setitem__("stop_alerted", tag))
        sym, und = t.get("symbol", key), t["underlying"]
        name = "移动止损" if st["kind"] == "trail" else "止损"
        title = f"⚠️ {name}：{und} 到 {st['u']:.2f} 了"
        body = f"建议平仓 {sym}（约 {st['etf']:.2f}）· 现价 {und} {price:.2f}\n点这条通知 = 我知道了"
        aid = f"{key}-stop-{int(time.time())}"
        self.alerts[aid] = {"key": key, "title": title, "body": body, "started": time.time(), "next": 0}
        self.ntfy_since = int(time.time()) - 5
        log(f"止损提醒：{title}（{sym} 约 {st['etf']:.2f}）")
        self.events.put(("alert", {"id": aid, "key": key, "sym": sym, "und": und, "stop": True,
                                   "title": title, "line": f"建议平仓 {sym}（约 {st['etf']:.2f}）",
                                   "target": st["u"], "etf_target": st["etf"], "price": price,
                                   "label": "", "advice": None, "advice_ok": None}))
        self.repeat_strong_alerts()

    # ----- 强提醒：重复推送，直到“我知道了” -----
    def strong_alert(self, key: str, i: int, sym: str, t: dict, l: dict, price: float):
        und, target = t["underlying"], l["u_target"]
        n = len(t["levels"])
        label = f"目标{i + 1}" if n > 1 else ""
        title = f"🎯 {und} 到 {target:g} 了" + (f"（{label}）" if label else "")
        body = f"{sym} 止盈价 {l['etf_target']:.2f} · 现价 {price:.2f}\n点这条通知 = 我知道了"
        advice, advice_ok = None, None      # 到价时只提醒，不给建议；建议在加下一个目标之后给
        aid = f"{key}-{i}-{int(time.time())}"
        self.alerts[aid] = {"key": key, "title": title, "body": body,
                            "started": time.time(), "next": 0}
        self.ntfy_since = int(time.time()) - 5
        log(f"强提醒：{title}（{sym} 止盈价 {l['etf_target']:.2f}）")
        self.events.put(("alert", {"id": aid, "key": key, "sym": sym, "und": und, "target": target,
                                   "etf_target": l["etf_target"], "price": price, "label": label,
                                   "advice": advice, "advice_ok": advice_ok}))
        self.repeat_strong_alerts()

    def repeat_strong_alerts(self):
        now = time.time()
        max_minutes = cfg("strong_alert_max_minutes", 10)
        for aid, a in list(self.alerts.items()):
            if now - a["started"] > max_minutes * 60:
                log(f"强提醒已响 {max_minutes} 分钟没人理，自动停止")
                self.alerts.pop(aid)
                self.events.put(("alert_off", aid))
                continue
            if now >= a["next"]:
                bark(a["title"], a["body"], level="critical", volume=8,
                     sound="alarm", call="1", url=ACK_URL)
                a["next"] = now + cfg("strong_repeat_seconds", 30)

    def ack_all(self, source: str):
        if not self.alerts:
            return
        log(f"已确认（{source}），停止强提醒")
        for aid in list(self.alerts):
            self.events.put(("alert_off", aid))
        self.alerts.clear()

    def clear_alerts(self, key: str):
        for aid, a in list(self.alerts.items()):
            if a["key"] == key:
                self.alerts.pop(aid)
                self.events.put(("alert_off", aid))

    # ----- 运行状态（给菜单栏看） -----
    def write_status(self):
        if self.test_symbol or self.demo:
            return
        self.last_alive = time.time()
        try:
            save_json(STATUS_FILE, {"connected": self.connected, "updated": time.time(),
                                    "prices": self.prices, "alerting": bool(self.alerts)})
        except Exception:
            pass

    # ----- 菜单栏发来的指令 -----
    async def poll_commands(self):
        CMD_DIR.mkdir(exist_ok=True)
        while True:
            await asyncio.sleep(1)
            for f in sorted(CMD_DIR.glob("*.json")):
                cmd = load_json(f, {})
                try:
                    f.unlink()
                except FileNotFoundError:
                    continue
                try:
                    self.apply_command(cmd)
                except Exception as e:
                    log(f"执行菜单指令出错：{e!r}")

    def apply_command(self, cmd: dict):
        kind, sym = cmd.get("cmd"), cmd.get("sym")
        if kind == "add" and sym in get_targets():
            self.do_add(sym, float(cmd["u_target"]))
        elif kind == "set" and sym in get_targets():
            u_target = float(cmd["u_target"])
            t = get_targets()[sym]
            lvl = set_last_level(sym, u_target, self.prices.get(t["underlying"]))
            msg = f"{t['underlying']} 目标 {u_target:g} → {sym} 止盈价 {lvl['etf_target']:.2f}"
            problem = sanity_problem(sym, t["underlying"], t["lev"], u_target, t["u_prev"], t["etf_prev"])
            log(f"菜单栏修改：{msg}" + (f"（⚠️ {problem}）" if problem else ""))
            bark(f"{sym} 止盈价改为 {lvl['etf_target']:.2f}", msg)
            self.events.put(("set_done", {"sym": sym, "und": t["underlying"], "u_target": u_target,
                                          "etf_target": lvl["etf_target"], "adj": t.get("adj", 1.0),
                                          "theo": calc_etf_target(u_target, t["u_prev"], t["etf_prev"], t["lev"]),
                                          "problem": problem}))
        elif kind == "remove" and sym:
            remove_target(sym)
            self.clear_alerts(sym)
            log(f"菜单栏：停止盯 {sym}")
        elif kind == "ack":
            self.ack_all("菜单栏")
        elif kind == "quit":
            log("菜单栏：退出程序")
            self.events.put(("quit", None))

    # ----- 手机点了通知：从 ntfy 频道收到“ack” -----
    async def poll_ntfy(self):
        while True:
            await asyncio.sleep(3)
            if not self.alerts:
                continue
            url = f"https://ntfy.sh/{NTFY_TOPIC}/json?poll=1&since={self.ntfy_since}"
            try:
                text = await asyncio.to_thread(http_get, url)
            except Exception as e:
                log(f"查询手机确认失败：{e!r}")
                continue
            for line in text.splitlines():
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if m.get("event") == "message" and "ack" in (m.get("message") or ""):
                    self.ntfy_since = int(m.get("time", time.time())) + 1
                    self.ack_all("手机")
                    break


# ---------- 界面：屏幕右上角的小窗 ----------

WIDTH = 300


class App:
    def __init__(self, worker: Worker, events: queue.Queue):
        self.worker = worker
        self.events = events
        self.root = tk.Tk()
        self.root.withdraw()            # 主窗口不显示，只显示小弹窗
        self.waiting = []               # 排队等着弹的输入窗口
        self.win = None                 # 当前的输入窗口
        self.alert_wins = {}            # 正在响的强提醒窗口
        self.root.after(200, self.pump)
        self.root.after(2500, self.ring)

    # 每 0.2 秒看一眼后台有没有新消息
    def pump(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "alert":
                    self.show_alert(data)
                elif kind == "alert_off":
                    w = self.alert_wins.pop(data, None)
                    if w:
                        w.destroy()
                elif kind == "copy":
                    self.copy(data)
                elif kind == "quit":
                    self.root.quit()
                elif kind in ("added", "set_done"):   # 新目标 / 改目标的结果优先显示
                    self.close()
                    self.waiting.insert(0, (kind, data))
                else:
                    self.waiting.append((kind, data))
        except queue.Empty:
            pass
        if self.win is None and self.waiting:
            kind, data = self.waiting.pop(0)
            if kind == "buy":
                self.show_buy(data)
            elif kind == "ask_etf":
                self.show_ask_etf(data)
            elif kind == "add_input":
                self.show_add_input(data)
            elif kind == "added":
                self.show_added(data)
            elif kind == "set_done":
                self.show_set_done(data)
        self.root.after(200, self.pump)

    # 强提醒期间，每 2.5 秒响一次
    def ring(self):
        if self.alert_wins:
            play_sound(cfg("alert_sound", "Sosumi"))
        self.root.after(2500, self.ring)

    def copy(self, text: str):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def position(self, w):
        pos = load_json(UI_FILE, {})
        x = pos.get("x", w.winfo_screenwidth() - WIDTH - 30)
        y = pos.get("y", 60)
        w.geometry(f"+{x}+{y}")

    # ----- 通用：建一个小窗 -----
    def new_window(self, title: str, sound: bool = True):
        w = tk.Toplevel(self.root)
        w.title(title)
        w.resizable(False, False)
        w.attributes("-topmost", True)
        self.position(w)
        w.protocol("WM_DELETE_WINDOW", self.close)

        def remember(e):
            if e.widget is w:
                save_json(UI_FILE, {"x": w.winfo_x(), "y": w.winfo_y()})
        w.bind("<Configure>", remember)
        self.win = w
        frame = ttk.Frame(w, padding=12)
        frame.pack(fill="both", expand=True)
        w.after(50, lambda: (w.lift(), w.focus_force()))
        if sound:
            play_sound("Glass")
        return frame

    def close(self):
        if self.win:
            self.win.destroy()
            self.win = None

    @staticmethod
    def label(parent, text, size=12, bold=False, color=None):
        font = ("Helvetica", size, "bold" if bold else "normal")
        l = ttk.Label(parent, text=text, font=font, wraplength=WIDTH - 24, justify="left")
        if color:
            l.configure(foreground=color)
        l.pack(anchor="w", pady=1)
        return l

    def price_entry(self, f, text, initial=""):
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(8, 4))
        ttk.Label(row, text=text).pack(side="left")
        entry = ttk.Entry(row, width=10)
        entry.pack(side="left", padx=6)
        if initial:
            entry.insert(0, initial)
        entry.focus_set()
        err = self.label(f, "", 11, color="#d33")

        def value():
            try:
                v = float(entry.get().strip())
                assert v > 0
                return v
            except Exception:
                err.configure(text="请输入一个价格，比如 80")
                return None
        return value

    # ----- 强提醒：红色小窗 -----
    def show_alert(self, d: dict):
        w = tk.Toplevel(self.root)
        w.title("到价提醒")
        w.resizable(False, False)
        w.attributes("-topmost", True)
        self.position(w)
        bg = "#c62828"
        w.configure(bg=bg)
        f = tk.Frame(w, bg=bg, padx=14, pady=12)
        f.pack(fill="both", expand=True)
        if d.get("stop"):
            title, line = d["title"], d["line"]
        else:
            title = f"🎯 {d['und']} 到 {d['target']:g} 了" + (f"（{d['label']}）" if d['label'] else "")
            line = f"{d['sym']} 止盈价 {d['etf_target']:.2f}"
        tk.Label(f, text=title, font=("Helvetica", 18, "bold"), fg="white", bg=bg).pack(anchor="w")
        tk.Label(f, text=line, font=("Helvetica", 13), fg="white", bg=bg).pack(anchor="w", pady=(2, 6))
        if d.get("advice"):
            box = tk.Frame(f, bg="white", padx=10, pady=4)
            box.pack(anchor="w", pady=(0, 8))
            tk.Label(box, text="🟢 可以继续拿" if d["advice_ok"] else "🔴 建议平仓",
                     font=("Helvetica", 15, "bold"), fg="#222", bg="white").pack(anchor="w")

        def ack():
            self.worker.request(("ack",))
            w2 = self.alert_wins.pop(d["id"], None)
            if w2:
                w2.destroy()

        def next_target():
            ack()
            self.close()
            self.waiting.insert(0, ("add_input", d))

        btns = tk.Frame(f, bg=bg)
        btns.pack(anchor="w")
        tk.Button(btns, text="我知道了", command=ack, font=("Helvetica", 13)).pack(side="left")
        if not d.get("stop"):
            tk.Button(btns, text="加下一个目标", command=next_target, font=("Helvetica", 13)).pack(side="left", padx=8)
        w.protocol("WM_DELETE_WINDOW", ack)
        w.bind("<Return>", lambda _: ack())
        self.alert_wins[d["id"]] = w
        w.after(50, w.lift)
        play_sound(cfg("alert_sound", "Sosumi"))

    # ----- 加下一个目标：输入 -----
    def show_add_input(self, d: dict):
        key = d["key"]
        t = get_targets().get(key)
        if not t:
            return
        sym, und = t.get("symbol", key), t["underlying"]
        f = self.new_window(f"{sym} 下一个目标", sound=False)
        self.label(f, f"{sym} 加下一个目标", 14, bold=True)
        price = load_json(STATUS_FILE, {}).get("prices", {}).get(und) or d.get("price")
        self.label(f, f"{und} {lev_text(t['lev'])}" + (f" · 现价 {price:.2f}" if price else ""), 11, color="gray")
        for l in t["levels"]:
            mark = "已到" if l.get("first_done") else "盯盘中"
            self.label(f, f"{und} {l['u_target']:g} → {sym} {l['etf_target']:.2f}（{mark}）", 11, color="gray")
        value = self.price_entry(f, f"下一个 {und} 目标价")

        def submit(_=None):
            v = value()
            if v is None:
                return
            self.close()
            self.worker.request(("add", key, v))

        btns = ttk.Frame(f)
        btns.pack(fill="x", pady=(4, 0))
        ttk.Button(btns, text="计算", command=submit).pack(side="left")
        ttk.Button(btns, text="取消", command=self.close).pack(side="left", padx=6)
        self.win.bind("<Return>", submit)
        self.win.bind("<Escape>", lambda _: self.close())

    # ----- 加下一个目标：结果 -----
    def show_added(self, d: dict):
        sym, und = d["sym"], d["und"]
        st = d.get("stop")
        bad = bool(st and st.get("verdict") == "bad")
        f = self.new_window(f"{sym} 下一个目标", sound=False)
        if st and st.get("verdict"):
            self.label(f, VERDICT[st["verdict"]], 18, bold=True)
        if bad:
            self.label(f, f"建议在这里平仓（{und} {st['u']:g} · {sym} {st['etf']:.2f}）", 13, bold=True)
            for why in bad_reasons(st):
                self.label(f, why, 11, color="gray")
        else:
            self.label(f, f"新止盈价  {sym} {d['etf_target']:.2f}", 16, bold=True)
            self.label(f, f"{und} 到 {d['u_target']:g} 时 · 已复制", 11, color="gray")
            if st:
                self.label(f, f"新止损价  {sym} {st['stop_etf']:.2f}", 16, bold=True)
                self.label(f, f"第一目标 {st['etf']:.2f} 往下 {st['buf']:g}% · 约 {und} {st['stop_u']:.2f}",
                           11, color="gray")
        if d.get("already"):
            self.label(f, f"⚠️ {und} 已经过了 {d['u_target']:g}，确认没填反？", 11, color="#d33")
        if not bad:
            self.copy(f"{d['etf_target']:.2f}")
        btns = ttk.Frame(f)
        btns.pack(fill="x", pady=(6, 0))
        ttk.Button(btns, text="关闭", command=self.close).pack(side="left")
        if st and not bad:
            ttk.Button(btns, text="复制止损价",
                       command=lambda: self.copy(f"{st['stop_etf']:.2f}")).pack(side="left", padx=6)
        self.win.bind("<Return>", lambda _: self.close())
        self.win.bind("<Escape>", lambda _: self.close())

    # ----- 发现买入：输入正股目标价 -----
    def show_buy(self, d: dict):
        sym, und, lev = d["symbol"], d["underlying"], d["lev"]
        f = self.new_window(f"买入 {sym}")
        self.label(f, f"买入 {sym}  均价 {d['avg']:.2f}", 14, bold=True)
        if lev == 1:
            self.label(f, f"正股，现价 {d['u_price'] or 0:.2f}", 11, color="gray")
        else:
            self.label(f, f"对应 {und} · {lev_text(lev)} · 现价 {d['u_price'] or 0:.2f}", 11, color="gray")

        old = get_targets().get(sym)
        initial = ""
        if old and old["levels"]:
            last = old["levels"][-1]["u_target"]
            initial = f"{last:g}"
            self.label(f, f"已有目标价 {levels_text(old)}，直接回车保持不变", 11, color="gray")
        value = self.price_entry(f, f"{und} 目标价", initial)

        def submit(_=None):
            v = value()
            if v is not None:
                self.show_result(d, v)

        btns = ttk.Frame(f)
        btns.pack(fill="x", pady=(4, 0))
        ttk.Button(btns, text="计算", command=submit).pack(side="left")
        ttk.Button(btns, text="跳过", command=self.close).pack(side="left", padx=6)
        self.win.bind("<Return>", submit)
        self.win.bind("<Escape>", lambda _: self.close())

    # ----- 显示 ETF 止盈价 -----
    def show_result(self, d: dict, u_target: float):
        sym, und, lev = d["symbol"], d["underlying"], d["lev"]
        key = sym + "-演示" if d.get("demo") else sym       # 演示用单独的记录，不碰真实持仓
        up = d.get("u_price")
        old = get_targets().get(key)

        # 安全检查：结果不合理就不开始盯，让我改
        problem = sanity_problem(sym, und, lev, u_target, d["u_prev"], d["etf_prev"])
        if problem:
            log(f"{sym} 目标 {u_target:g} 没通过检查：{problem}")
            self.show_bad_input(d, problem)
            return

        if old and d.get("qty"):
            # 加仓：入场价按加权平均更新
            def upd(rec):
                q0, q1 = float(rec.get("qty") or 0), float(d["qty"])
                a0, a1 = float(rec.get("avg") or 0), float(d["avg"])
                if q0 > 0 and a0 > 0:
                    rec["avg"] = round((a0 * q0 + a1 * q1) / (q0 + q1), 4)
                else:
                    rec["avg"] = a1
                ue0, ue1 = float(rec.get("u_entry") or 0), float(up or 0)
                if q0 > 0 and ue0 > 0 and ue1 > 0:
                    rec["u_entry"] = round((ue0 * q0 + ue1 * q1) / (q0 + q1), 4)
                elif ue1 > 0:
                    rec["u_entry"] = ue1
                rec["qty"] = q0 + q1
                if d.get("adj"):
                    rec["adj"] = d["adj"]
            modify_target(key, upd)

        if old and old["levels"] and old["levels"][-1]["u_target"] == u_target:
            etf_t = old["levels"][-1]["etf_target"]        # 加仓、目标没变：什么都不动
            already = False
        elif old and old["levels"]:
            lvl = set_last_level(key, u_target, up)        # 加仓、改了目标：只改最新的那个
            etf_t, already = lvl["etf_target"], lvl["first_done"]
        else:
            rec = {"underlying": und, "lev": lev, "u_prev": d["u_prev"], "etf_prev": d["etf_prev"],
                   "adj": d.get("adj", 1.0),
                   "avg": d["avg"], "qty": d.get("qty", 0), "close_date": d.get("etf_close_date"),
                   "u_entry": up}
            rec["created"] = d.get("t_buy") or time.time()
            rec["plan_u"], rec["plan_basis"] = make_plan(rec, d.get("u_open"), up, rec["created"],
                                                         force_open=bool(d.get("demo")))
            lvl = new_level(u_target, rec, up)
            rec["levels"] = [lvl]
            if d.get("demo"):
                rec.update(demo=True, symbol=sym)
            set_target(key, rec)
            etf_t, already = lvl["etf_target"], lvl["first_done"]

        self.close()
        f = self.new_window(f"{sym} 止盈价", sound=False)
        self.label(f, f"{sym} 止盈价  {etf_t:.2f}", 18, bold=True)
        self.label(f, f"{und} 到 {u_target:g} 时 · 已复制", 11, color="gray")
        a = float(d.get("adj") or 1.0)
        if abs(a - 1) >= 0.001:
            theo = calc_etf_target(u_target, d["u_prev"], d["etf_prev"], lev)
            self.label(f, f"理论 {theo:.2f}，按实时偏差 {(a - 1) * 100:+.1f}% 修正", 11, color="gray")

        st = initial_stop(get_targets().get(key) or {}) if get_targets().get(key) else None
        if st and not get_targets()[key]["levels"][0].get("first_done"):
            how = (f"计划入场 {st['plan']:.2f}（分时第一个价往{'上' if lev > 0 else '下'} {cfg('entry_offset_percent', 1.0):g}%）"
                   if st["basis"] == "open" else f"买入时 {und} {st['plan']:.2f}（开盘 30 分钟后买入或没记到开盘价）")
            self.label(f, f"止损  {und} {st['u']:.2f} · 到了程序提醒你", 13, bold=True)
            self.label(f, f"{how} 反向 {st['pct']:g}%", 11, color="gray")
            self.label(f, f"保护单  {sym} {st['protect_etf']:.2f}（约 {und} {st['protect_u']:.2f}）", 13, bold=True)
            self.label(f, f"ETF 止损价 {st['etf']:.2f} 再往下 {st['extra']:g}%，挂在 Robinhood 防滑点", 11, color="gray")
            if up and stop_hit(up, st["u"], lev):
                self.label(f, f"⚠️ {und} 现价 {up:.2f} 已经过了止损价", 11, color="#d33")

        warnings = []
        if already:
            warnings.append(f"{und} 已经过了 {u_target:g}，确认没填反？")
        if d.get("u_close_date") and d.get("etf_close_date") and d["u_close_date"] != d["etf_close_date"]:
            warnings.append("两个昨收不是同一天的，结果可能不准")
        for w in warnings:
            self.label(f, "⚠️ " + w, 11, color="#d33")

        self.copy(f"{etf_t:.2f}")

        btns = ttk.Frame(f)
        btns.pack(fill="x", pady=(6, 0))
        ttk.Button(btns, text="关闭", command=self.close).pack(side="left")
        if st:
            ttk.Button(btns, text="复制保护单价",
                       command=lambda: self.copy(f"{st['protect_etf']:.2f}")).pack(side="left", padx=6)
        self.win.bind("<Return>", lambda _: self.close())
        self.win.bind("<Escape>", lambda _: self.close())

        extra = (f"\n止损 {und} {st['u']:.2f}（程序提醒）\n保护单 {sym} {st['protect_etf']:.2f}" if st else "")
        bark(f"{sym} 止盈价 {etf_t:.2f}",
             f"{und} 到 {u_target:g} 时（{lev_text(lev)}）{extra}")
        log(f"{sym} 止盈价 {etf_t:.2f}（{und} 目标 {u_target:g}），开始盯价"
            + (f"；计划入场 {st['plan']:.2f}（{'开盘' if st['basis'] == 'open' else '买入价'}），"
               f"止损 {und} {st['u']:.2f}，保护单 {sym} {st['protect_etf']:.2f}" if st else ""))

    # ----- 菜单栏“修改最新目标价”的结果 -----
    def show_set_done(self, d: dict):
        f = self.new_window(f"{d['sym']} 新止盈价", sound=False)
        self.label(f, f"{d['sym']} 止盈价  {d['etf_target']:.2f}", 18, bold=True)
        self.label(f, f"{d['und']} 到 {d['u_target']:g} 时 · 已复制", 11, color="gray")
        a = float(d.get("adj") or 1.0)
        if abs(a - 1) >= 0.001:
            self.label(f, f"理论 {d['theo']:.2f}，按实时偏差 {(a - 1) * 100:+.1f}% 修正", 11, color="gray")
        if d.get("problem"):
            self.label(f, "⚠️ " + d["problem"], 11, color="#d33")
        self.copy(f"{d['etf_target']:.2f}")
        btns = ttk.Frame(f)
        btns.pack(fill="x", pady=(6, 0))
        ttk.Button(btns, text="关闭", command=self.close).pack(side="left")
        self.win.bind("<Return>", lambda _: self.close())
        self.win.bind("<Escape>", lambda _: self.close())

    # ----- 换算结果不合理：提示并让我改 -----
    def show_bad_input(self, d: dict, problem: str):
        sym = d["symbol"]
        self.close()
        f = self.new_window(f"{sym} 请检查")
        self.label(f, "⚠️ 没开始盯，请检查", 14, bold=True, color="#d33")
        self.label(f, problem, 11)

        def retry():
            self.close()
            self.show_buy(d)

        def reset_und():
            learned = load_json(LEARNED_FILE, {})
            learned.pop(sym, None)
            save_json(LEARNED_FILE, learned)
            log(f"已忘记 {sym} 的对应关系，重新确认")
            self.close()
            self.worker.request(("buy", sym, d["avg"], d["qty"]))

        btns = ttk.Frame(f)
        btns.pack(fill="x", pady=(6, 0))
        ttk.Button(btns, text="重新输入目标价", command=retry).pack(side="left")
        ttk.Button(btns, text="改对应正股", command=reset_und).pack(side="left", padx=6)
        ttk.Button(btns, text="关闭", command=self.close).pack(side="left")
        self.win.bind("<Escape>", lambda _: self.close())

    # ----- 新代码：确认对应哪只正股 -----
    def show_ask_etf(self, d: dict):
        sym, g = d["symbol"], d.get("guess")
        f = self.new_window(f"新代码 {sym}")
        self.label(f, f"买入 {sym}（第一次见到）", 14, bold=True)
        if g:
            self.label(f, f"我判断是：{g['underlying']} {lev_text(g['lev'])}", 11)
            self.label(f, f"依据：{g['name']}", 10, color="gray")
        else:
            self.label(f, "没认出来，请告诉我它对应哪只正股", 11)

        row1 = ttk.Frame(f)
        row1.pack(fill="x", pady=(8, 2))
        ttk.Label(row1, text="正股代码").pack(side="left")
        und = ttk.Entry(row1, width=8)
        und.pack(side="left", padx=6)
        if g and g.get("underlying"):
            und.insert(0, g["underlying"])
        und.focus_set()
        err = self.label(f, "", 11, color="#d33")

        choices = ["+2 做多", "-2 做空", "+3 做多", "-3 做空", "1 本身就是正股"]
        values = [2, -2, 3, -3, 1]
        row2 = ttk.Frame(f)
        row2.pack(fill="x", pady=2)
        ttk.Label(row2, text="倍数").pack(side="left")
        box = ttk.Combobox(row2, values=choices, state="readonly", width=14)
        box.pack(side="left", padx=6)
        default = values.index(g["lev"]) if g and g["lev"] in values else 0
        box.current(default)

        def confirm(_=None):
            u = und.get().strip().upper()
            lev = values[box.current()]
            if not u:
                err.config(text="请填正股代码")
                return
            if u == sym and lev != 1:
                err.config(text=f"正股代码不能是 {sym} 自己，请填它跟踪的那只股票")
                return
            learned = load_json(LEARNED_FILE, {})
            learned[sym] = {"underlying": u, "leverage": lev}
            save_json(LEARNED_FILE, learned)
            log(f"记住了：{sym} = {u} {lev_text(lev)}")
            self.close()
            self.worker.request(("buy", sym, d["avg"], d["qty"]))

        btns = ttk.Frame(f)
        btns.pack(fill="x", pady=(6, 0))
        ttk.Button(btns, text="确认", command=confirm).pack(side="left")
        ttk.Button(btns, text="跳过", command=self.close).pack(side="left", padx=6)
        self.win.bind("<Return>", confirm)
        self.win.bind("<Escape>", lambda _: self.close())


async def identify_test(syms):
    w = Worker(queue.Queue())
    async with rh.Robinhood() as r:
        w.rh = r
        print("\n========== 自动识别测试（不保存、不盯价）==========")
        for sym in syms:
            known = etf_info(sym)
            if known:
                print(f"{sym:6} 对照表里已有：对应 {known[0]} · {lev_text(known[1])}")
            try:
                f = await w.identify(sym)
            except Exception as e:
                print(f"{sym:6} ❌ 出错：{e!r}")
                continue
            if f is None:
                print(f"{sym:6} ❌ 没识别出来（详细原因看运行日志最后几行）")
            elif f.get("kind") == "stock":
                print(f"{sym:6} ✅ 正股，不处理（{f['name']}）")
            elif f.get("underlying"):
                print(f"{sym:6} ✅ 杠杆 ETF：对应 {f['underlying']} · {lev_text(f['lev'])}（{f['name']}）")
            else:
                print(f"{sym:6} ⚠️ 认出是{lev_text(f['lev'])}，但没找到正股（{f['name']}），实盘会弹确认窗")
        print("==================================================\n")


def main():
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 2_000_000:
            LOG_FILE.write_text("")
    except Exception:
        pass
    args = sys.argv[1:]
    if "--identify" in args:           # 只测试“自动识别”，不弹窗、不保存、不盯价
        syms = [a.upper() for a in args[args.index("--identify") + 1:]] or ["ANTD"]
        asyncio.run(identify_test(syms))
        return
    test = demo = None
    if "--test" in args:
        i = args.index("--test")
        test = args[i + 1].upper() if i + 1 < len(args) else "SNDQ"
    if "--demo" in args:
        i = args.index("--demo")
        try:
            demo = (args[i + 1].upper(), float(args[i + 2]))
        except (IndexError, ValueError):
            print("用法：python3 target_alert.py --demo SNDQ 80")
            return
    if "--demo-stop" in args:
        i = args.index("--demo-stop")
        demo = ("stop", args[i + 1].upper() if i + 1 < len(args) else "SNDQ")
    if not cfg("bark_url", ""):
        log("提示：config.json 里没有 bark_url，手机收不到推送")

    # 只允许运行一个（避免后台一个、终端一个，重复弹窗）
    lock = open(LOCK_FILE, "a")
    if not (test or demo):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("程序已经在后台运行了，不用再开。（看屏幕顶部菜单栏的 🎯 图标）")
            return

    events = queue.Queue()
    worker = Worker(events, test, demo)
    worker.start()
    threading.Thread(target=keep_awake_loop, daemon=True).start()
    if not test and not demo:
        threading.Thread(target=watchdog, args=(worker,), daemon=True).start()
    app = App(worker, events)
    signal.signal(signal.SIGINT, lambda *_: app.root.quit())
    signal.signal(signal.SIGTERM, lambda *_: app.root.quit())

    menubar = {"proc": None}
    if not (test or demo):
        disable_app_nap()
        if importlib.util.find_spec("rumps"):
            def keep_menubar():
                # 菜单栏图标万一自己退出了，自动重新打开
                while True:
                    p = subprocess.Popen([sys.executable, str(HERE / "menubar.py"), str(os.getpid())])
                    menubar["proc"] = p
                    code = p.wait()
                    log(f"菜单栏图标退出了（代码 {code}），5 秒后重新打开")
                    time.sleep(5)
            threading.Thread(target=keep_menubar, daemon=True).start()
        else:
            log("提示：没装 rumps，菜单栏图标不会显示（python3 -m pip install rumps）")

    log("程序已启动。停止请按 Control + C")
    try:
        app.root.mainloop()
    except KeyboardInterrupt:
        pass
    if menubar["proc"]:
        menubar["proc"].terminate()
    log("已停止")


if __name__ == "__main__":
    main()
