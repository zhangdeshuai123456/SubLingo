"""SubLingo 本地服务：WebSocket 字幕流 + HTTP 状态接口。

所有接口仅绑定 127.0.0.1，不对外网暴露。
"""
import asyncio
import json
import logging
import os
import time
import urllib.request

from aiohttp import web, WSMsgType

from . import config as C
from .audio import list_capture_devices
from .engine import SubLingoEngine
from .runtime_config import get_config
from .translator import invalidate_terms_cache

log = logging.getLogger("sublingo.server")


def _list_ollama_models() -> list[str]:
    """读取本地 Ollama 已安装的模型名列表；Ollama 未启动时返回空列表。"""
    try:
        req = urllib.request.Request(C.OLLAMA_TAGS_URL, method="GET")
        with urllib.request.urlopen(req, timeout=1.5) as r:
            data = json.load(r)
        names = []
        for item in (data.get("models") or []):
            name = str(item.get("name") or item.get("model") or "").strip()
            if name:
                names.append(name)
        return sorted(set(names), key=str.lower)
    except Exception as e:
        log.debug("读取 Ollama 模型列表失败: %s", str(e)[:120])
        return []


class SubLingoServer:
    def __init__(self):
        self.cfg = get_config()
        self.engine = SubLingoEngine(emit=self._emit)
        self.clients: set[web.WebSocketResponse] = set()
        self.recent: list[dict] = []       # 最近事件缓存（新客户端接入时补发）
        self.recent_max = 20
        self._loop = None
        # 配置变更 → 广播给所有客户端（含悬浮窗），并同步到引擎
        self.cfg.subscribe(self._on_config_changed)

    def _on_config_changed(self, changed: dict, full: dict):
        log.info("配置变更: %s", changed)
        self._emit({"type": "config", "config": full, "changed": changed})

    def _emit(self, ev: dict):
        """引擎线程调用：把事件投递到 asyncio 事件循环。"""
        ev.setdefault("at", time.time())
        self.recent.append(ev)
        if len(self.recent) > self.recent_max:
            self.recent.pop(0)
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self._broadcast(ev), self._loop)

    async def _broadcast(self, ev: dict):
        if not self.clients:
            return
        payload = json.dumps(ev, ensure_ascii=False)
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send_str(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def ws_captions(self, request):
        """WebSocket 字幕流端点。"""
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        self.clients.add(ws)
        log.info("客户端接入，当前 %d 个", len(self.clients))
        # 补发最近事件
        for ev in self.recent[-5:]:
            try:
                await ws.send_str(json.dumps(ev, ensure_ascii=False))
            except Exception:
                break
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and msg.data == "ping":
                    await ws.send_str(json.dumps({"type": "pong", "at": time.time()}))
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            self.clients.discard(ws)
            log.info("客户端断开，当前 %d 个", len(self.clients))
        return ws

    def _capture_snapshot(self):
        try:
            return self.engine.capture.state_snapshot()
        except Exception:
            return {}

    async def api_status(self, request):
        tr = self.engine.translator
        return web.json_response({
            "running": self.engine.running,
            "device": self.engine.capture.device_name,
            "audio": self._capture_snapshot(),
            "model": self.engine.asr.model_name if self.engine.asr else None,
            "translate": {
                "enabled": bool(tr),
                "model": (tr.model if tr else None),
                "target": self.cfg.get("target_lang", C.TARGET_LANG) if tr else None,
                "warm": tr.warm if tr else False,
                "queued": tr.q.qsize() if tr else 0,
                "dropped": tr._dropped if tr else 0,
            },
            "clients": len(self.clients),
            "recent": self.recent[-10:],
        })

    async def api_start(self, request):
        if not self.engine.running:
            self.engine.start()
            await asyncio.sleep(0.2)
        return await self.api_status(request)

    async def api_stop(self, request):
        self.engine.stop()
        return await self.api_status(request)

    async def api_config_get(self, request):
        options = self.cfg.options()
        try:
            options["audio_devices"] = list_capture_devices()
        except Exception as e:
            log.warning("枚举音频设备失败: %s", str(e)[:120])
            options["audio_devices"] = []
        options["translate_models"] = _list_ollama_models()
        return web.json_response({"config": self.cfg.all(), "options": options})

    async def api_audio_devices(self, request):
        """刷新可选采集设备列表（不修改当前配置）。"""
        try:
            devices = list_capture_devices()
        except Exception as e:
            log.warning("枚举音频设备失败: %s", str(e)[:120])
            devices = []
        return web.json_response({
            "devices": devices,
            "capture": self._capture_snapshot(),
        })

    async def api_config_post(self, request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "无效的 JSON"}, status=400)
        result = self.cfg.update(body)
        return web.json_response({"config": result, "ok": True})

    async def api_terms_get(self, request):
        try:
            content = ""
            if os.path.isfile(C.TERMS_FILE):
                with open(C.TERMS_FILE, "r", encoding="utf-8") as f:
                    content = f.read()
            return web.json_response({"content": content})
        except Exception as e:
            return web.json_response({"error": str(e)}, status=500)

    async def api_terms_post(self, request):
        try:
            body = await request.json()
            content = body.get("content", "")
            os.makedirs(os.path.dirname(C.TERMS_FILE), exist_ok=True)
            with open(C.TERMS_FILE, "w", encoding="utf-8") as f:
                f.write(content)
            invalidate_terms_cache()
            self._emit({"type": "terms_updated"})
            return web.json_response({"ok": True})
        except Exception as e:
            return web.json_response({"error": str(e)}, status=500)

    async def index(self, request):
        """Web 控制台主页。"""
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html")
        if not os.path.isfile(path):
            return web.Response(text="<h3>控制台页面缺失</h3>", content_type="text/html")
        return web.FileResponse(path)

    async def run(self):
        self._loop = asyncio.get_running_loop()
        app = web.Application()
        app.router.add_get("/", self.index)
        app.router.add_get("/captions", self.ws_captions)
        app.router.add_get("/api/status", self.api_status)
        app.router.add_post("/api/start", self.api_start)
        app.router.add_post("/api/stop", self.api_stop)
        app.router.add_get("/api/config", self.api_config_get)
        app.router.add_post("/api/config", self.api_config_post)
        app.router.add_get("/api/audio/devices", self.api_audio_devices)
        app.router.add_get("/api/terms", self.api_terms_get)
        app.router.add_post("/api/terms", self.api_terms_post)
        app.router.add_static("/static", os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "static"), show_index=False)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, C.WS_HOST, C.WS_PORT)
        await site.start()
        log.info("SubLingo 服务已启动: http://%s:%d", C.WS_HOST, C.WS_PORT)
        self.engine.start()
        try:
            await asyncio.Event().wait()
        finally:
            self.engine.stop()
            await runner.cleanup()
