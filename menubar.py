"""
menubar.py —— 屏幕顶部菜单栏的 🎯 图标（由 target_alert.py 自动启动，不用单独运行）

  · 图标旁边显示正在盯的股票，比如 🎯 SNDQ→80
  · 点开可以修改目标价、停止盯某一只、查看运行日志、退出程序
  · 后台连接中断时显示 ⚠️
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import rumps

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
TARGETS_FILE = DATA / "targets.json"
STATUS_FILE = DATA / "status.json"
CMD_DIR = DATA / "commands"
LOG_FILE = DATA / "log.txt"


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def send(cmd: dict) -> None:
    """把指令交给主程序（写一个小文件，主程序每秒检查一次）。"""
    CMD_DIR.mkdir(parents=True, exist_ok=True)
    f = CMD_DIR / f"{time.time_ns()}.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(cmd, ensure_ascii=False))
    tmp.replace(f)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def normalize(t: dict) -> dict:
    """兼容旧版本（只有一个目标价）的记录。"""
    if "levels" not in t and "u_target" in t:
        t["levels"] = [{"u_target": t["u_target"], "etf_target": t.get("etf_target", 0),
                        "first_done": t.get("first_done", False), "retired": False}]
    t.setdefault("levels", [])
    return t


def levels_text(t: dict) -> str:
    return "/".join(f"{l['u_target']:g}{'✓' if l.get('first_done') else ''}" for l in t["levels"])


def lev_text(lev: float) -> str:
    if lev == 1:
        return "正股"
    return f"{abs(lev):g}倍{'做多' if lev > 0 else '做空'}"


class Bar(rumps.App):
    def __init__(self, parent_pid: int):
        super().__init__("🎯", quit_button=None)
        self.parent_pid = parent_pid
        self.sig = None
        self.hidden_dock = False
        self.timer = rumps.Timer(self.refresh, 2)
        self.timer.start()

    def refresh(self, _):
        if not self.hidden_dock:          # 不在程序坞里显示图标，也不让系统把它“打盹”
            try:
                from AppKit import NSApp
                from Foundation import NSProcessInfo
                NSApp.setActivationPolicy_(1)
                self.activity = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(0x00EFFFFF, "菜单栏")
            except Exception as e:
                print(f"菜单栏设置失败：{e!r}", flush=True)
            self.hidden_dock = True
        if self.parent_pid and not alive(self.parent_pid):
            rumps.quit_application()
            return

        targets = {k: normalize(v) for k, v in load_json(TARGETS_FILE, {}).items() if not v.get("demo")}
        status = load_json(STATUS_FILE, {})
        ok = bool(status.get("connected")) and time.time() - status.get("updated", 0) < 30
        alerting = bool(status.get("alerting"))

        title = "🎯"
        if targets:
            title += " " + "  ".join(f"{k}→{levels_text(v)}" for k, v in targets.items())
        if alerting:
            title = "🔴" + title[1:]
        if not ok:
            title += " ⚠️"
        self.title = title

        sig = json.dumps([targets, ok, alerting], sort_keys=True)
        if sig != self.sig:
            self.sig = sig
            self.rebuild(targets, ok, alerting)

    def rebuild(self, targets: dict, ok: bool, alerting: bool):
        self.menu.clear()
        items = [rumps.MenuItem("状态：正常运行，自动监控中" if ok else "状态：连接中断，正在自动重连……")]
        if alerting:
            items.append(rumps.MenuItem("🔴 正在强提醒：点这里 = 我知道了", callback=lambda _: send({"cmd": "ack"})))
        items.append(rumps.separator)
        if not targets:
            items.append(rumps.MenuItem("暂时没有在盯的股票"))
            items.append(rumps.MenuItem("（在 Robinhood 买入后会自动弹窗）"))
        for sym, t in targets.items():
            levels = t["levels"]
            active = [l for l in levels if not l.get("retired")]
            head = active[-1] if active else (levels[-1] if levels else None)
            if head:
                m = rumps.MenuItem(f"{sym}：{t['underlying']} {levels_text(t)} · 止盈价 {head['etf_target']:.2f}")
            else:
                m = rumps.MenuItem(f"{sym}")
            m.add(rumps.MenuItem(f"{lev_text(t['lev'])} · 基准昨收 {t['underlying']} {t['u_prev']:.2f} / {sym} {t['etf_prev']:.2f}"))
            m.add(rumps.separator)
            for i, l in enumerate(levels):
                if l.get("retired"):
                    buf = float(load_json(HERE / "config.json", {}).get("trail_buffer_percent", 0.5)) * abs(t["lev"])
                    stop = l["etf_target"] * (1 - buf / 100)
                    state = f"✓已到 · 移动止损参考 {stop:.2f}（下方 {buf:g}%）"
                elif l.get("first_done"):
                    state = "✓已到"
                else:
                    state = "盯盘中"
                m.add(rumps.MenuItem(f"目标{i + 1}  {t['underlying']} {l['u_target']:g} → {sym} {l['etf_target']:.2f}  {state}"))
            m.add(rumps.separator)
            m.add(rumps.MenuItem("添加目标价……", callback=lambda _, s=sym: self.add_target(s)))
            m.add(rumps.MenuItem("修改最新目标价……", callback=lambda _, s=sym: self.edit(s)))
            m.add(rumps.MenuItem("停止盯这只", callback=lambda _, s=sym: self.remove(s)))
            items.append(m)
        items += [
            rumps.separator,
            rumps.MenuItem("查看运行日志", callback=self.open_log),
            rumps.MenuItem("退出程序", callback=self.quit_all),
        ]
        self.menu = items

    def ask_price(self, title: str, message: str, default: str = ""):
        r = rumps.Window(message=message, title=title, default_text=default,
                         ok="确定", cancel="取消", dimensions=(160, 24)).run()
        if not r.clicked:
            return None
        try:
            v = float(r.text.strip())
            assert v > 0
            return v
        except Exception:
            rumps.alert("没成功", "请输入一个价格，比如 80")
            return None

    def add_target(self, sym: str):
        t = load_json(TARGETS_FILE, {}).get(sym)
        if not t:
            return
        t = normalize(t)
        lines = "\n".join(f"目标{i + 1}：{t['underlying']} {l['u_target']:g} → {sym} {l['etf_target']:.2f}"
                          for i, l in enumerate(t["levels"]))
        v = self.ask_price("添加目标价", f"{sym}（{t['underlying']} {lev_text(t['lev'])}）\n{lines}\n\n"
                           f"输入下一个 {t['underlying']} 目标价：\n（已经到过的目标会停止提醒，保留记录）")
        if v:
            send({"cmd": "add", "sym": sym, "u_target": v})

    def edit(self, sym: str):
        t = load_json(TARGETS_FILE, {}).get(sym)
        if not t:
            return
        t = normalize(t)
        last = t["levels"][-1]["u_target"] if t["levels"] else ""
        v = self.ask_price("修改最新目标价", f"{sym}（{t['underlying']} {lev_text(t['lev'])}）\n"
                           f"输入新的 {t['underlying']} 目标价：", f"{last:g}" if last else "")
        if v:
            send({"cmd": "set", "sym": sym, "u_target": v})

    def remove(self, sym: str):
        if rumps.alert("停止盯这只？", f"不再提醒 {sym} 的目标价。", ok="停止", cancel="取消") == 1:
            send({"cmd": "remove", "sym": sym})

    def open_log(self, _):
        subprocess.Popen(["open", "-e", str(LOG_FILE)])

    def quit_all(self, _):
        if rumps.alert("退出止盈提醒？", "退出后不会再识别买入、也不会到价提醒。\n下次开机会自动启动；想马上重新打开，双击文件夹里的「启动.command」。",
                       ok="退出", cancel="取消") == 1:
            send({"cmd": "quit"})


if __name__ == "__main__":
    pid = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    print("菜单栏图标启动", flush=True)
    Bar(pid).run()
