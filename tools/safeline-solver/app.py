"""SafeLine(长亭雷池)挑战求解服务 —— 给 Home Assistant 集成用。

平台前面挂了 SafeLine WAF：任何请求都会先拿到 HTTP 468 的挑战页，
必须先跑完人机验证拿到 `sl-challenge-jwt` cookie 才能拿到真实数据。

这个服务在服务器上起一个 Chromium（可用 Xvfb 无头运行），用**裸 CDP**
（不启用 Debugger 域）驱动它跑一遍原生挑战页，然后把 cookie 交出来。

注意两个坑：
1. 绝不能用 Playwright 这类会挂 Debugger 域的驱动方式——challenge.js 里有
   `(function(){}).constructor("debugger")()` 的反调试计时检测，
   被检测到就会无限 reload（页面显示「当前环境正在被调试」）。
2. 用浏览器自身的 UA（微信内置 UA）去解，HA 端发请求时也要用同一个 UA。

接口：
  GET  /health  -> {"ok": true, "has_cookie": bool}
  GET  /cookies -> {"cookie": "sl-session=...; sl-challenge-jwt=..."}   （必要时先解挑战）
  POST /solve   -> 强制重新解一次，返回 cookie
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
import time
import urllib.request

import aiohttp
import websockets
from aiohttp import web

BASE = os.environ.get("WAF_TARGET_BASE", "https://dbwx.hlsywy.com")
UA = os.environ.get(
    "WAF_UA",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
    "MicroMessenger/8.0.44(0x18002c2b) NetType/WIFI Language/zh_CN",
)
CHROME = os.environ.get("CHROME_BIN", "/usr/bin/chromium")
CDP_PORT = int(os.environ.get("CDP_PORT", "9222"))
PROBE_URL = f"{BASE}/Web/MWeb/index.aspx?memid=208&openid=probe&operatorcode=ZCSSDB"
SOLVE_TIMEOUT = int(os.environ.get("SOLVE_TIMEOUT", "60"))

_log = None


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    if _log:
        _log.append(line)
        del _log[:-200]


class Browser:
    """保持一个 Chromium 常驻，用裸 CDP 导航 + 取 cookie。"""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.profile = tempfile.mkdtemp(prefix="safeline-prof")
        self.lock = asyncio.Lock()

    def start(self) -> None:
        if self.proc and self.proc.poll() is None:
            return
        env = dict(os.environ)
        env.setdefault("DISPLAY", ":99")
        args = [
            CHROME,
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={self.profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-blink-features=AutomationControlled",
            f"--user-agent={UA}",
            "--lang=zh-CN",
            "--disable-features=Translate,AcceptCHFrame",
            "about:blank",
        ]
        log(f"启动 Chromium: {CHROME}")
        self.proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        # 等 CDP 端口起来
        for _ in range(60):
            time.sleep(1)
            try:
                self._targets()
                log("Chromium CDP 已就绪")
                return
            except Exception:
                continue
        raise RuntimeError("Chromium 启动超时")

    def _targets(self) -> list:
        with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=5) as r:
            return json.loads(r.read().decode())

    async def _cdp(self, ws, mid, method, params=None):
        await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            raw = json.loads(await ws.recv())
            if raw.get("id") == mid:
                return raw.get("result", {})

    async def cookies(self) -> dict:
        """导航到受保护页面，等挑战通过后返回 cookie 字典。"""
        async with self.lock:
            self.start()
            target = None
            for _ in range(30):
                try:
                    for t in self._targets():
                        if t.get("type") == "page":
                            target = t
                            break
                except Exception:
                    pass
                if target:
                    break
                await asyncio.sleep(1)
            if not target:
                raise RuntimeError("找不到 Chromium 页面")

            jar: dict = {}
            async with websockets.connect(target["webSocketDebuggerUrl"],
                                          max_size=80 * 1024 * 1024) as ws:
                mid = 0

                async def cmd(method, params=None):
                    nonlocal mid
                    mid += 1
                    return await self._cdp(ws, mid, method, params)

                await cmd("Page.enable")
                await cmd("Page.navigate", {"url": PROBE_URL})
                deadline = time.time() + SOLVE_TIMEOUT
                ok = False
                while time.time() < deadline:
                    await asyncio.sleep(1)
                    res = await cmd("Storage.getCookies")
                    cookies = res.get("cookies", [])
                    jar = {c["name"]: c["value"] for c in cookies
                           if "hlsywy.com" in c.get("domain", "")}
                    # SafeLine 有两套放行凭据：
                    #   sl-challenge-jwt  —— 人机验证（challenge.js 换来的）
                    #   sl_jwt_session + sl_jwt_sign —— 已建立的会话
                    if any(k in jar for k in ("sl-challenge-jwt", "sl_jwt_session")):
                        ok = True
                        break
                if ok:
                    log("挑战通过，已拿到放行 cookie: "
                        + ",".join(k for k in jar if k.startswith("sl")))
                else:
                    log("挑战未通过，现有 cookie: " + ",".join(jar))
                return jar


browser = Browser()
_last = {"cookie": "", "time": 0.0}
# JWT 实际有效期不长（实测十分钟左右就会被 WAF 重新挑战），
# 所以缓存很短，而且每次返回前先拿真实请求验证一下。
CACHE_TTL = int(os.environ.get("CACHE_TTL", "120"))


async def _validate(cookie: str) -> bool:
    """用这个 cookie 真的打一次接口，看还会不会被挑战。"""
    if not cookie:
        return False
    headers = {"User-Agent": UA, "Cookie": cookie, "Referer": PROBE_URL}
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.get(PROBE_URL, headers=headers,
                                timeout=aiohttp.ClientTimeout(total=30)) as resp:
                body = await resp.text()
                return resp.status != 468 and ".safeline" not in body
    except (aiohttp.ClientError, TimeoutError) as err:
        log(f"验证 cookie 失败: {err}")
        return False


async def handle_cookies(request: web.Request) -> web.Response:
    cookie = _last["cookie"]
    fresh = time.time() - _last["time"] < CACHE_TTL
    if fresh and await _validate(cookie):
        return web.json_response({"cookie": cookie, "cached": True})
    try:
        jar = await browser.cookies()
    except Exception as exc:  # noqa: BLE001
        return web.json_response({"cookie": "", "error": str(exc)}, status=500)
    ck = "; ".join(f"{k}={v}" for k, v in jar.items())
    # 解出来的 cookie 还要真实请求验证一下，不行就再解一次
    if not await _validate(ck):
        jar = await browser.cookies()
        ck = "; ".join(f"{k}={v}" for k, v in jar.items())
    _last["cookie"] = ck
    _last["time"] = time.time()
    return web.json_response({"cookie": ck, "cached": False})


async def handle_solve(request: web.Request) -> web.Response:
    try:
        jar = await browser.cookies()
    except Exception as exc:  # noqa: BLE001
        return web.json_response({"cookie": "", "error": str(exc)}, status=500)
    ck = "; ".join(f"{k}={v}" for k, v in jar.items())
    _last["cookie"] = ck
    _last["time"] = time.time()
    return web.json_response({"cookie": ck, "cached": False})


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "has_cookie": bool(_last["cookie"])})


def main() -> None:
    app = web.Application()
    app.router.add_get("/health", handle_health)
    app.router.add_get("/cookies", handle_cookies)
    app.router.add_post("/solve", handle_solve)
    web.run_app(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8099")),
                print=None)


if __name__ == "__main__":
    main()
