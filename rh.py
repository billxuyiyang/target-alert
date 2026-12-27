"""
rh.py —— 连接 Robinhood 官方接口（MCP），只读数据，不会下单。

第一次运行会自动打开浏览器让你登录 Robinhood 授权，
授权信息保存在 data/robinhood_auth.json，以后不用再登录。

单独测试：  python3 rh.py SNDK SNDQ SNXX
"""

import asyncio
import json
import os
import sys
import threading
import webbrowser
from contextlib import AsyncExitStack
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)

SERVER_URL = "https://agent.robinhood.com/mcp/trading"
HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"
AUTH_FILE = DATA_DIR / "robinhood_auth.json"
CALLBACK_PORT = 8765
REDIRECT_URI = f"http://127.0.0.1:{CALLBACK_PORT}/callback"

# 程序只会用到这些只读工具。其他工具（下单、撤单等）一律拒绝调用。
ALLOWED_TOOLS = {
    "get_accounts",
    "get_equity_quotes",
    "get_equity_orders",
    "get_equity_positions",
    "search",
}


# ---------- 授权信息保存在本地文件 ----------

class FileTokenStorage:
    def _load(self) -> dict:
        if AUTH_FILE.exists():
            try:
                return json.loads(AUTH_FILE.read_text())
            except Exception:
                return {}
        return {}

    def _save(self, data: dict) -> None:
        DATA_DIR.mkdir(exist_ok=True)
        AUTH_FILE.write_text(json.dumps(data, indent=2))
        os.chmod(AUTH_FILE, 0o600)  # 只有你自己能读

    async def get_tokens(self):
        t = self._load().get("tokens")
        return OAuthToken.model_validate(t) if t else None

    async def set_tokens(self, tokens) -> None:
        data = self._load()
        data["tokens"] = tokens.model_dump(mode="json", exclude_none=True)
        self._save(data)

    async def get_client_info(self):
        c = self._load().get("client_info")
        return OAuthClientInformationFull.model_validate(c) if c else None

    async def set_client_info(self, client_info) -> None:
        data = self._load()
        data["client_info"] = client_info.model_dump(mode="json", exclude_none=True)
        self._save(data)


# ---------- 登录时接收浏览器跳回来的授权码 ----------

class CallbackCatcher:
    def __init__(self):
        self.params = {}
        self.done = threading.Event()
        self.server = None

    def start(self):
        if self.server:
            return
        catcher = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlparse(self.path)
                if url.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                q = parse_qs(url.query)
                catcher.params = {k: v[0] for k, v in q.items()}
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write("<h2>授权完成，可以关掉这个页面，回到终端。</h2>".encode("utf-8"))
                catcher.done.set()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", CALLBACK_PORT), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


_catcher = CallbackCatcher()


async def _open_browser(auth_url: str) -> None:
    _catcher.start()
    print("\n需要登录 Robinhood 授权，正在打开浏览器……")
    print("如果浏览器没有自动打开，请手动复制下面的链接到浏览器：")
    print(auth_url, "\n")
    webbrowser.open(auth_url)


async def _wait_for_callback() -> AuthorizationCodeResult:
    ok = await asyncio.to_thread(_catcher.done.wait, 600)
    _catcher.stop()
    if not ok:
        raise RuntimeError("10 分钟内没有完成授权，请重新运行。")
    p = _catcher.params
    if "error" in p:
        raise RuntimeError(f"授权失败：{p.get('error')} {p.get('error_description', '')}")
    print("授权成功！")
    return AuthorizationCodeResult(code=p["code"], state=p.get("state"), iss=p.get("iss"))


# ---------- 对外使用的连接类 ----------

class Robinhood:
    """用法：
        async with Robinhood() as rh:
            data = await rh.call("get_equity_quotes", {"symbols": ["SNDK"]})
    """

    async def __aenter__(self):
        self._stack = AsyncExitStack()
        auth = OAuthClientProvider(
            server_url=SERVER_URL,
            client_metadata=OAuthClientMetadata(
                client_name="target-alert 止盈提醒（只读）",
                redirect_uris=[REDIRECT_URI],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                token_endpoint_auth_method="none",
            ),
            storage=FileTokenStorage(),
            redirect_handler=_open_browser,
            callback_handler=_wait_for_callback,
        )
        try:
            # 断网时连接可能一直卡住：最多等 45 秒，超时就报错，让主程序过一会儿再连
            async with asyncio.timeout(45):
                http = create_mcp_http_client(auth=auth)
                await self._stack.enter_async_context(http)
                read, write = await self._stack.enter_async_context(
                    streamable_http_client(SERVER_URL, http_client=http)
                )
                self.session = await self._stack.enter_async_context(ClientSession(read, write))
                await self.session.initialize()
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *exc):
        # 关闭旧连接最多等 10 秒，卡住就不管它了
        try:
            async with asyncio.timeout(10):
                await self._stack.aclose()
        except BaseException:
            pass

    async def call(self, tool: str, args: dict | None = None) -> dict:
        if tool not in ALLOWED_TOOLS:
            raise PermissionError(f"安全限制：程序不允许调用 {tool}")
        # 最多等 30 秒，卡住就报错，让主程序自动重连
        result = await asyncio.wait_for(self.session.call_tool(tool, args or {}), timeout=30)
        text = ""
        for c in getattr(result, "content", None) or []:
            if getattr(c, "type", "") == "text":
                text += c.text
        if getattr(result, "isError", False):
            raise RuntimeError(f"{tool} 出错：{text[:500]}")
        data = getattr(result, "structuredContent", None)
        if data:
            return data
        return json.loads(text) if text else {}


# ---------- 行情小工具 ----------

def _parse_time(s: str | None):
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    # 去掉超过 6 位的小数秒（Python 只认 6 位）
    if "." in s:
        head, tail = s.split(".", 1)
        n = 0
        while n < len(tail) and tail[n].isdigit():
            n += 1
        frac, tz = tail[:n], tail[n:]
        s = f"{head}.{frac[:6]}{tz}"
    return datetime.fromisoformat(s)


def latest_price(entry: dict):
    """从 get_equity_quotes 的一条结果里取最新价，返回 (价格, 时间)。
    常规时段和夜盘各有一个价格，哪个时间更新用哪个。"""
    q = entry.get("quote") or {}
    candidates = []
    for p_key, t_key in (("last_trade_price", "venue_last_trade_time"),
                         ("last_non_reg_trade_price", "venue_last_non_reg_trade_time")):
        p, t = q.get(p_key), _parse_time(q.get(t_key))
        if p and t:
            candidates.append((t, float(p)))
    if not candidates:
        return None, None
    t, p = max(candidates)
    return p, t


def official_prev_close(entry: dict):
    """上一个交易日的官方收盘价。官方数据缺失时退回 previous_close。"""
    close = entry.get("close") or {}
    if close.get("price"):
        return float(close["price"])
    q = entry.get("quote") or {}
    return float(q["previous_close"]) if q.get("previous_close") else None


async def get_quotes(rh: Robinhood, symbols: list[str]) -> dict:
    data = await rh.call("get_equity_quotes", {"symbols": symbols})
    return {r["symbol"]: r for r in data.get("data", {}).get("results", [])}


# ---------- 单独运行时：打印行情，测试连接 ----------

async def _demo(symbols):
    async with Robinhood() as rh:
        quotes = await get_quotes(rh, symbols)
        print(f"\n{'代码':<8}{'最新价':>10}{'昨收':>10}   最新成交时间（本地）")
        for s in symbols:
            e = quotes.get(s)
            if not e:
                print(f"{s:<8}  没查到")
                continue
            price, t = latest_price(e)
            prev = official_prev_close(e)
            t_str = t.astimezone().strftime("%m-%d %H:%M:%S") if t else "-"
            print(f"{s:<8}{price or 0:>10.2f}{prev or 0:>10.2f}   {t_str}")
        print("\n连接正常 ✅")


if __name__ == "__main__":
    syms = [s.upper() for s in sys.argv[1:]] or ["SNDK", "SNDQ", "SNXX"]
    asyncio.run(_demo(syms))
