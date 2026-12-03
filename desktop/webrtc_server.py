"""
Encrypted local-only WebRTC receiver running on a dedicated asyncio thread.
- Serves mobile pairing page over ephemeral TLS (HTTPS).
- Requires one-time 256-bit Bearer token in /offer header.
- Enforces single-device lock and rejects any non-LAN IP.
- Feeds transformed 1280x720 RGB24 frames into User-Only Shared Memory & GUI preview.
"""
from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from typing import Callable

import cv2
import numpy as np
from aiohttp import web
from aiortc import RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError

from security import SessionSecurity, is_local_address
from shm_bridge import FRAME_HEIGHT, FRAME_WIDTH, SharedMemoryBridge


def _resource_path(relative: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    return base / relative


def fit_frame(img: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    h, w = img.shape[:2]
    if w == target_w and h == target_h:
        return img
    scale = min(target_w / w, target_h / h)
    new_w, new_h = max(1, int(w * scale)), max(1, int(h * scale))
    resized = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
    canvas = np.zeros((target_h, target_w, 3), dtype=np.uint8)
    y_off = (target_h - new_h) // 2
    x_off = (target_w - new_w) // 2
    canvas[y_off : y_off + new_h, x_off : x_off + new_w] = resized
    return canvas


class SecureWebRTCServer:
    def __init__(
        self,
        security: SessionSecurity,
        shm: SharedMemoryBridge,
        port: int = 8443,
        on_frame: Callable[[np.ndarray], None] | None = None,
        on_status: Callable[[bool, str], None] | None = None,
    ) -> None:
        self.security = security
        self.shm = shm
        self.port = port
        self.on_frame = on_frame
        self.on_status = on_status

        self.flip_horizontal = False
        self.rotation_steps = 0  # 0, 1 (90°), 2 (180°), 3 (270°)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._runner: web.AppRunner | None = None
        self._active_pc: RTCPeerConnection | None = None
        self._stop_event: asyncio.Event | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._stop_event = asyncio.Event()
        try:
            self._loop.run_until_complete(self._serve())
        finally:
            self._loop.close()

    async def _serve(self) -> None:
        app = web.Application()
        app.router.add_get("/", self._handle_index)
        app.router.add_post("/offer", self._handle_offer)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()

        ssl_ctx = self.security.build_ssl_context()
        site = web.TCPSite(self._runner, host="0.0.0.0", port=self.port, ssl_context=ssl_ctx)
        await site.start()

        assert self._stop_event is not None
        await self._stop_event.wait()

        await self._close_active_pc()
        await self._runner.cleanup()

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        peer_ip = request.remote or ""
        if not is_local_address(peer_ip):
            return web.Response(status=403, text="Forbidden: local network only")
        html_path = _resource_path("web/index.html")
        resp = web.FileResponse(html_path)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    async def _handle_offer(self, request: web.Request) -> web.Response:
        peer_ip = request.remote or ""
        auth_header = request.headers.get("Authorization", "")
        token = auth_header[7:] if auth_header.startswith("Bearer ") else ""

        ok, reason = self.security.verify_and_lock(token, peer_ip)
        if not ok:
            return web.json_response({"error": reason}, status=401)

        try:
            params = await request.json()
            sdp_offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])
        except Exception:
            self.security.rotate_session_token()
            return web.json_response({"error": "Malformed SDP offer"}, status=400)

        await self._close_active_pc()
        pc = RTCPeerConnection()
        self._active_pc = pc

        @pc.on("connectionstatechange")
        async def on_state_change():
            state = pc.connectionState
            if state == "connected":
                if self.on_status:
                    self.on_status(True, f"Encrypted Live ({peer_ip})")
            elif state in ("failed", "closed", "disconnected"):
                await self._handle_disconnect(pc)

        @pc.on("track")
        def on_track(track):
            if track.kind == "video":
                asyncio.create_task(self._consume_video(track, pc))

        await pc.setRemoteDescription(sdp_offer)
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        return web.json_response(
            {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
        )

    async def _consume_video(self, track, pc: RTCPeerConnection) -> None:
        try:
            while self._active_pc is pc:
                try:
                    frame = await track.recv()
                except MediaStreamError:
                    break
                rgb = frame.to_ndarray(format="rgb24")

                if self.rotation_steps == 1:
                    rgb = cv2.rotate(rgb, cv2.ROTATE_90_CLOCKWISE)
                elif self.rotation_steps == 2:
                    rgb = cv2.rotate(rgb, cv2.ROTATE_180)
                elif self.rotation_steps == 3:
                    rgb = cv2.rotate(rgb, cv2.ROTATE_90_COUNTERCLOCKWISE)

                if self.flip_horizontal:
                    rgb = cv2.flip(rgb, 1)

                fitted = fit_frame(rgb, FRAME_WIDTH, FRAME_HEIGHT)
                self.shm.write_rgb_frame(fitted)
                if self.on_frame:
                    self.on_frame(fitted)
        finally:
            await self._handle_disconnect(pc)

    async def _handle_disconnect(self, pc: RTCPeerConnection) -> None:
        if self._active_pc is pc:
            self._active_pc = None
            self.shm.set_standby()
            self.security.rotate_session_token()
            try:
                await pc.close()
            except Exception:
                pass
            if self.on_status:
                self.on_status(False, "Standby — Scan QR to Pair")

    async def _close_active_pc(self) -> None:
        if self._active_pc is not None:
            pc = self._active_pc
            self._active_pc = None
            self.shm.set_standby()
            try:
                await pc.close()
            except Exception:
                pass

    def kill_switch(self) -> None:
        """Immediately terminate phone connection, wipe RAM buffer, and rotate QR token."""
        if self._loop and self._loop.is_running():
            async def _kill():
                await self._close_active_pc()
                self.security.rotate_session_token()
                if self.on_status:
                    self.on_status(False, "Disconnected — New QR Generated")
            asyncio.run_coroutine_threadsafe(_kill(), self._loop)

    def stop(self) -> None:
        if self._loop and self._loop.is_running() and self._stop_event:
            self._loop.call_soon_threadsafe(self._stop_event.set)
        if self._thread:
            self._thread.join(timeout=3.0)
