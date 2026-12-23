"""
Soundcious media bridge.
Android: localhost JSON-lines TCP server <-> Kotlin MediaBridgeService.
Desktop: полный no-op — воспроизведение и UI не меняются.
"""
import asyncio
import json
import time

PORTS = (47653, 47654, 47655, 47656, 47657)


class MediaBridge:
    def __init__(self):
        self.enabled = False
        self._writer = None
        self._server = None
        self._on_command = None
        self._last_state_push = 0.0
        self._art_path = None
        self._meta = None

    def attach(self, page, on_command):
        self._on_command = on_command
        try:
            import flet as ft
            self.enabled = page.platform == ft.PagePlatform.ANDROID
        except Exception:
            self.enabled = False
        if self.enabled:
            page.run_task(self._serve)

    async def _serve(self):
        for port in PORTS:
            try:
                self._server = await asyncio.start_server(self._client, "127.0.0.1", port)
                break
            except OSError:
                continue
        if self._server is None:
            self.enabled = False
            return
        async with self._server:
            await self._server.serve_forever()

    async def _client(self, reader, writer):
        self._writer = writer
        self._send({"cmd": "hello"})
        if self._meta:
            self._send(self._meta)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8"))
                except Exception:
                    continue
                if msg.get("cmd") == "command" and self._on_command:
                    result = self._on_command(msg.get("action"), msg)
                    if asyncio.iscoroutine(result):
                        asyncio.create_task(result)
        except Exception:
            pass
        finally:
            if self._writer is writer:
                self._writer = None
            try:
                writer.close()
            except Exception:
                pass

    def _send(self, obj):
        w = self._writer
        if w is None:
            return
        try:
            w.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        except Exception:
            self._writer = None

    # ---- public API (no-op на desktop) ----

    def publish_track(self, track, duration_ms=0):
        if not self.enabled or not track:
            return
        self._meta = {
            "cmd": "metadata",
            "title": track.get("title", ""),
            "artist": track.get("artist", ""),
            "art": track.get("cover_path") or "",
            "duration": int(duration_ms or 0),
        }
        self._art_path = self._meta["art"]
        self._send(self._meta)

    def publish_art(self, path):
        """updateCurrentArt: обновляет обложку уведомления без перезагрузки источника."""
        if not self.enabled or not path or path == self._art_path:
            return
        self._art_path = path
        if self._meta:
            self._meta["art"] = path
        self._send({"cmd": "art", "path": path})

    def publish_duration(self, duration_ms):
        if not self.enabled:
            return
        if self._meta:
            self._meta["duration"] = int(duration_ms or 0)
        self._send({"cmd": "duration", "duration": int(duration_ms or 0)})

    def publish_state(self, playing, position_ms, duration_ms=0, force=False):
        if not self.enabled:
            return
        now = time.monotonic()
        if not force and now - self._last_state_push < 0.4:
            return
        self._last_state_push = now
        self._send({
            "cmd": "state",
            "playing": bool(playing),
            "position": int(position_ms or 0),
            "duration": int(duration_ms or 0),
        })

    def shutdown(self):
        if not self.enabled:
            return
        self._send({"cmd": "shutdown"})