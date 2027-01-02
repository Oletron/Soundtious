import sys
import gc
import base64
import random
import asyncio
from pathlib import Path
import time
import math
import os
import json
import re

sys.path.insert(0, str(Path(__file__).resolve().parent))

import flet as ft
import flet_audio as fta
from flet_media_library import MediaLibrary
from metadatahelper import scan_music_folder, extract_bass_envelope, fetch_lyrics, has_cached_lyrics, resolve_missing_cover, guess_missing_artist
from media_bridge import MediaBridge

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
PLACEHOLDER_IMG = str(ASSETS_DIR / "placeholder.jpg")
GUESS_VERSION = 3

#lil settings
awaitLyric = [""]

def to_ms(val) -> int:
    if val is None:
        return 0
    if hasattr(val, "in_milliseconds"):
        return int(val.in_milliseconds)
    return int(val)

def format_time(ms: int) -> str:
    total_seconds = max(0, ms // 1000)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"

def resolve_android_folder(uri: str) -> str:
    if not uri or not uri.startswith("content://"):
        return uri
    try:
        from urllib.parse import unquote
        tail = uri
        if "/tree/" in tail:
            tail = tail.split("/tree/", 1)[1].split("/document/", 1)[0]
        elif "/document/" in tail:
            tail = tail.split("/document/", 1)[1]
        tail = unquote(tail)
        if ":" in tail:
            vol, rel = tail.split(":", 1)
            base = "/storage/emulated/0" if vol == "primary" else f"/storage/{vol}"
            return str(Path(base) / rel) if rel else base
    except Exception:
        pass
    return uri

async def ensure_android_audio_permission():
    try:
        import importlib
        _ap = importlib.import_module("android.permissions")
        request_permissions = _ap.request_permissions
        check_permission = _ap.check_permission
    except Exception:
        return
    perms = ["android.permission.READ_MEDIA_AUDIO", "android.permission.READ_EXTERNAL_STORAGE"]
    try:
        if any(check_permission(p) for p in perms):
            return
        request_permissions(perms)
        for _ in range(40):
            await asyncio.sleep(0.25)
            if any(check_permission(p) for p in perms):
                return
    except Exception:
        return

def main(page: ft.Page):
    page.title = "Soundcious"
    page.theme_mode = ft.ThemeMode.DARK
    page.padding = 0
    app_in_foreground = True
    cold_start = True

    def on_lifecycle_change(e: ft.AppLifecycleStateChangeEvent):
        nonlocal app_in_foreground, cold_start
        state_val = getattr(e.state, "value", str(e.state)).lower()
        app_in_foreground = state_val not in ("paused", "hidden", "detached")
        
        #не открываем хому
        if state_val == "resumed" and not cold_start:
            return
    
    page.on_app_lifecycle_state_change = on_lifecycle_change

    #android emu
    if page.platform in (ft.PagePlatform.WINDOWS, ft.PagePlatform.MACOS, ft.PagePlatform.LINUX):
        page.window.width = 380
        page.window.height = 800
        page.window.min_width = 360
        page.window.min_height = 720

    storage_dir = Path(os.getenv("FLET_APP_STORAGE_DATA") or Path(__file__).resolve().parent)
    storage_dir.mkdir(parents=True, exist_ok=True)
    prefs_file = storage_dir / "prefs.json"

    def load_prefs() -> dict:
        if prefs_file.exists():
            try:
                return json.loads(prefs_file.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def save_prefs():
        try:
            prefs_file.write_text(json.dumps(prefs, indent=2), encoding="utf-8")
        except Exception:
            pass

    prefs: dict = load_prefs()
    prefs.setdefault("artist_guesses", {})

    def scan_library(path):
        tracks = scan_music_folder(path)
        for t in tracks:
            rec = prefs["artist_guesses"].get(t["path"])
            if not rec:
                continue
            if rec.get("state") == "notfound" and rec.get("v", 1) < GUESS_VERSION:
                continue
            t["artist_guess_done"] = True
            if rec["state"] == "rejected":
                t["artist"] = "Unknown Artist"
                t["artist_guess_rejected"] = True
            elif rec["state"] != "notfound":
                t["artist"] = rec["name"]
                t["artist_guessed"] = rec["state"] == "pending"
        return tracks
    #гибрид
    DESKTOP_MUSIC = "D:/OLETRON/PythonProjects/SoundtiousTemp/Music"
    is_desktop = page.platform in (ft.PagePlatform.WINDOWS, ft.PagePlatform.MACOS, ft.PagePlatform.LINUX)
    saved_music = prefs.get("music_path", "")
    if is_desktop:
        music_path = saved_music or DESKTOP_MUSIC
    else:
        music_path = resolve_android_folder(saved_music)
    playlist = scan_library(music_path) if music_path and Path(music_path).exists() else []

    current_index = 0
    load_seq = 0
    carousel_lock = asyncio.Lock()
    drag_offset = 0.0
    is_snapping_back = False
    carousel_anim_until = 0.0
    is_track_loading = False
    is_playing = False
    should_play = False
    is_seeking = False
    track_duration_ms = 0

    #bouncey bounce
    bass_envelope: list[float] = []
    last_known_pos_ms = 0
    last_pos_perf_time = 0.0

    #lyrics
    lyrics_mode = False
    synced_lyrics: list[tuple[int, str]] = []
    current_lyric_idx = -1
    lyrics_request_id = 0

    now_playing_label = ft.Text(
        "NOW PLAYING",
        size=12,
        weight=ft.FontWeight.W_600,
        color="#8AFFFFFF",
        opacity=1.0,
        animate_opacity=ft.Animation(260, ft.AnimationCurve.EASE_OUT),
    )

    lyric_slot_a = ft.Text(
        "",
        size=17,
        weight=ft.FontWeight.W_800,
        color="#E6FFFFFF",
        text_align=ft.TextAlign.CENTER,
        max_lines=2,
        overflow=ft.TextOverflow.ELLIPSIS,
        offset=ft.Offset(0, 0),
        opacity=0.0,
        animate_offset=ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(220, ft.AnimationCurve.EASE_OUT),
    )
    lyric_slot_b = ft.Text(
        "",
        size=17,
        weight=ft.FontWeight.W_800,
        color="#E6FFFFFF",
        text_align=ft.TextAlign.CENTER,
        max_lines=2,
        overflow=ft.TextOverflow.ELLIPSIS,
        offset=ft.Offset(0, 1.2),
        opacity=0.0,
        animate_offset=ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(220, ft.AnimationCurve.EASE_OUT),
    )
    active_lyric_slot = "A"

    lyrics_spinner = ft.ProgressRing(
        width=18,
        height=18,
        stroke_width=2.5,
        color="#2595DB",
        visible=False,
    )

    header_slot = ft.Container(
        height=48,
        width=1000,
        alignment=ft.Alignment.CENTER,
        clip_behavior=ft.ClipBehavior.HARD_EDGE,
        padding=0,
        content=ft.Stack(
            expand=True,
            alignment=ft.Alignment.BOTTOM_CENTER,
            controls=[now_playing_label, lyric_slot_a, lyric_slot_b, lyrics_spinner],
        ),
    )

    async def set_lyric_line(new_text: str, instant: bool = False):
        nonlocal active_lyric_slot
        outgoing = lyric_slot_a if active_lyric_slot == "A" else lyric_slot_b
        incoming = lyric_slot_b if active_lyric_slot == "A" else lyric_slot_a
        active_lyric_slot = "B" if active_lyric_slot == "A" else "A"

        if instant or not lyrics_mode:
            outgoing.opacity = 0.0
            outgoing.offset = ft.Offset(0, -1.2)
            incoming.value = new_text
            incoming.offset = ft.Offset(0, 0)
            incoming.opacity = 0.92 if (lyrics_mode and new_text) else 0.0
            outgoing.update()
            incoming.update()
            return

        incoming.animate_offset = None
        incoming.animate_opacity = None
        incoming.value = new_text
        incoming.offset = ft.Offset(0, 1.15)
        incoming.opacity = 0.0
        incoming.update()
        await asyncio.sleep(0.016)

        outgoing.animate_offset = ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC)
        outgoing.animate_opacity = ft.Animation(200, ft.AnimationCurve.EASE_OUT)
        incoming.animate_offset = ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC)
        incoming.animate_opacity = ft.Animation(240, ft.AnimationCurve.EASE_OUT)

        outgoing.offset = ft.Offset(0, -1.15)
        outgoing.opacity = 0.0
        incoming.offset = ft.Offset(0, 0.0)
        incoming.opacity = 0.92 if new_text else 0.0
        outgoing.update()
        incoming.update()

    #storage_dir = Path(os.getenv("FLET_APP_STORAGE_DATA") or Path(__file__).resolve().parent)
    storage_dir.mkdir(parents=True, exist_ok=True)
    favs_file = storage_dir / "favorites.json"

    def load_favorites() -> set[str]:
        if favs_file.exists():
            try:
                return set(json.loads(favs_file.read_text(encoding="utf-8")))
            except Exception:
                return set()
        return set()

    def save_favorites():
        try:
            favs_file.write_text(json.dumps(list(favorites), ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            show_toast(f"uh tf it didnt save cuz {e}", ft.Icons.ERROR_OUTLINE_ROUNDED, "#FF6B6B")

    favorites: set[str] = load_favorites()
    toast_token = 0

    #prefs_file = storage_dir / "prefs.json"

    def load_prefs() -> dict:
        if prefs_file.exists():
            try:
                return json.loads(prefs_file.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    #prefs: dict = load_prefs()
    left_handed_mode: bool = prefs.get("left_handed", False)
    reactivity_enabled: bool = prefs.get("reactivity", True)

    toast_text = ft.Text(
        value="",
        size=13,
        weight=ft.FontWeight.W_600,
        color="#F5FFFFFF",
        max_lines=2,
        overflow=ft.TextOverflow.ELLIPSIS,
        text_align=ft.TextAlign.CENTER,
    )
    toast_icon = ft.Icon(ft.Icons.INFO_OUTLINE_ROUNDED, size=17, color="#2595DB")
    toast_pill = ft.Container(
        ignore_interactions=True,
        padding=ft.Padding.symmetric(horizontal=16, vertical=10),
        border_radius=24,
        bgcolor="#40000000",
        border=ft.Border.all(1, "#22FFFFFF"),
        blur=ft.Blur(14, 14, ft.BlurTileMode.CLAMP),
        shadow=ft.BoxShadow(blur_radius=18, color="#66000000", offset=ft.Offset(0, 4)),
        offset=ft.Offset(0, -2.5),
        animate_offset=ft.Animation(320, ft.AnimationCurve.EASE_OUT),
        content=ft.Row(
            tight=True,
            alignment=ft.MainAxisAlignment.CENTER,
            spacing=8,
            controls=[toast_icon, toast_text],
        ),
    )

    async def _toast_routine(message: str, icon_name, accent_hex: str):
        nonlocal toast_token
        toast_token += 1
        my_token = toast_token
        toast_text.value = message
        toast_icon.icon = icon_name
        toast_icon.color = accent_hex
        toast_pill.border = ft.Border.all(1, f"#55{accent_hex[1:]}")
        toast_pill.animate_offset = ft.Animation(320, ft.AnimationCurve.EASE_OUT)
        toast_pill.offset = ft.Offset(0, 0)
        toast_pill.update()
        hold_seconds = max(1.2, min(5.0, len(message) * 0.12))
        await asyncio.sleep(hold_seconds)
        if toast_token == my_token:
            toast_pill.animate_offset = ft.Animation(280, ft.AnimationCurve.EASE_IN)
            toast_pill.offset = ft.Offset(0, -2.5)
            toast_pill.update()

    def show_toast(message: str, icon_name=ft.Icons.INFO_OUTLINE_ROUNDED, accent_hex: str = "#2595DB"):
        page.run_task(_toast_routine, message, icon_name, accent_hex)

    def make_pressable(control: ft.Container, on_tap, scale_down: float = 0.97):
        if getattr(control, "animate_scale", None) is None:
            control.animate_scale = ft.Animation(90, ft.AnimationCurve.EASE_OUT)

        def _down(e):
            control.scale = scale_down
            try:
                control.update()
            except Exception:
                pass

        def _up(e):
            control.scale = 1.0
            try:
                control.update()
            except Exception:
                pass

        def _tap(e):
            result = on_tap(e)
            if asyncio.iscoroutine(result):
                async def _runner():
                    await result
                page.run_task(_runner)

        return ft.GestureDetector(
            content=control,
            on_tap_down=_down,
            on_tap_up=_up,
            on_tap_cancel=_up,
            on_tap=_tap,
        )

    bg_blur_image = ft.Image(
        src=PLACEHOLDER_IMG,
        fit=ft.BoxFit.COVER,
        opacity=0.78,
        expand=True,
        cache_width=240,
    )

    vignette_overlay = ft.Container(
        expand=True,
        gradient=ft.LinearGradient(
            begin=ft.Alignment.TOP_CENTER,
            end=ft.Alignment.BOTTOM_CENTER,
            colors=["#4D000000", "#990A0A0A", "#F2050505"],
        ),
    )

    glow_orb_blue = ft.Container(
        width=550,
        height=550,
        border_radius=225,
        opacity=0.0,
        offset=ft.Offset(-0.32, 0.56),
        scale=1.0,
        animate_opacity=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        animate_offset=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        animate_scale=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        gradient=ft.RadialGradient(
            center=ft.Alignment.CENTER,
            radius=0.42,
            stops=[0.0, 0.25, 0.65, 0.95],
            colors=["#88BFE8FF", "#662595DB", "#222595DB", "#002595DB"],
        ),
    )

    glow_orb_cyan = ft.Container(
        width=550,
        height=550,
        border_radius=225,
        opacity=0.0,
        offset=ft.Offset(0.32, 0.56),
        scale=1.0,
        animate_opacity=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        animate_offset=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        animate_scale=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        gradient=ft.RadialGradient(
            center=ft.Alignment.CENTER,
            radius=0.42,
            stops=[0.0, 0.25, 0.65, 0.95],
            colors=["#77E6FAFF", "#5568D8FF", "#1E68D8FF", "#0068D8FF"],
        ),
    )

    # ===== COVER CAROUSEL =====
    PEEK_OFFSET = 0.85
    PEEK_SCALE = 0.70
    PEEK_OPACITY = 0.45
    OFFSCREEN = 1.5
    TRANSITION_MS = 280

    def _make_cover_slot(slot_key: str):
        img = ft.Image(src=PLACEHOLDER_IMG, width=320, height=320,
                       fit=ft.BoxFit.COVER, border_radius=22, cache_width=420)
        return ft.Container(
            key=ft.ValueKey(slot_key),
            content=img,
            shadow=ft.BoxShadow(blur_radius=30, color="#88000000", offset=ft.Offset(0, 12)),
            offset=ft.Offset(0, 0),
            scale=1.0,
            rotate=ft.Rotate(0.0),
            opacity=1.0,
            animate_offset=ft.Animation(TRANSITION_MS, ft.AnimationCurve.EASE_OUT_CUBIC),
            animate_scale=ft.Animation(TRANSITION_MS, ft.AnimationCurve.EASE_OUT_CUBIC),
            animate_opacity=ft.Animation(TRANSITION_MS, ft.AnimationCurve.EASE_OUT),
            animate_rotation=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        )

    cover_left = _make_cover_slot("cover_left")
    cover_center = _make_cover_slot("cover_center")
    cover_right = _make_cover_slot("cover_right")

    cover_carousel = ft.Stack(
        width=380, height=380,
        alignment=ft.Alignment.CENTER,
        clip_behavior=ft.ClipBehavior.NONE,
        controls=[cover_left, cover_right, cover_center],
    )

    c_center, c_left, c_right = cover_center, cover_left, cover_right

    def restack_covers():
        cover_carousel.controls = [c_left, c_right, c_center]
        try:
            cover_carousel.update()
        except Exception:
            pass

    def apply_pos(obj, pos):
        if pos == "C":
            obj.offset = ft.Offset(0, 0)
            obj.scale = 1.0
            obj.opacity = 1.0
            obj.rotate = ft.Rotate(0.0)
        elif pos == "L":
            obj.offset = ft.Offset(-PEEK_OFFSET, 0)
            obj.scale = PEEK_SCALE
            obj.opacity = PEEK_OPACITY
            obj.rotate = ft.Rotate(0.0)
        elif pos == "R":
            obj.offset = ft.Offset(PEEK_OFFSET, 0)
            obj.scale = PEEK_SCALE
            obj.opacity = PEEK_OPACITY
            obj.rotate = ft.Rotate(0.0)
        elif pos == "OFFL":
            obj.offset = ft.Offset(-OFFSCREEN, 0)
            obj.scale = PEEK_SCALE
            obj.opacity = 0.0
            obj.rotate = ft.Rotate(0.0)
        elif pos == "OFFR":
            obj.offset = ft.Offset(OFFSCREEN, 0)
            obj.scale = PEEK_SCALE
            obj.opacity = 0.0
            obj.rotate = ft.Rotate(0.0)

    def set_slot_src(obj, idx):
        new_src = playlist[idx % len(playlist)].get("cover_path") or PLACEHOLDER_IMG
        if obj.content.src != new_src:
            obj.content.src = new_src

    def instant_layout(target):
        nonlocal c_center, c_left, c_right, carousel_anim_until
        carousel_anim_until = time.perf_counter() + 0.12
        c_center, c_left, c_right = cover_center, cover_left, cover_right
        for obj in (cover_left, cover_center, cover_right):
            obj.animate_offset = None
            obj.animate_scale = None
            obj.animate_opacity = None
        apply_pos(c_left, "L")
        set_slot_src(c_left, target - 1)
        apply_pos(c_center, "C")
        set_slot_src(c_center, target)
        apply_pos(c_right, "R")
        set_slot_src(c_right, target + 1)
        for obj in (cover_left, cover_center, cover_right):
            try:
                obj.update()
            except Exception:
                pass
            obj.animate_offset = ft.Animation(TRANSITION_MS, ft.AnimationCurve.EASE_OUT_CUBIC)
            obj.animate_scale = ft.Animation(TRANSITION_MS, ft.AnimationCurve.EASE_OUT_CUBIC)
            obj.animate_opacity = ft.Animation(TRANSITION_MS, ft.AnimationCurve.EASE_OUT)

    def refresh_slot_srcs():
        cur = current_index
        set_slot_src(c_left, cur - 1)
        set_slot_src(c_center, cur)
        set_slot_src(c_right, cur + 1)
        try:
            cover_left.update()
            cover_center.update()
            cover_right.update()
        except Exception:
            pass

    async def advance(direction, target):
        nonlocal c_center, c_left, c_right, carousel_anim_until
        carousel_anim_until = time.perf_counter() + (TRANSITION_MS / 1000.0) + 0.06
        anim = ft.Animation(TRANSITION_MS, ft.AnimationCurve.EASE_OUT_CUBIC)
        
        if direction > 0:
            cover_carousel.controls = [c_left, c_center, c_right]
        else:
            cover_carousel.controls = [c_right, c_center, c_left]
        try:
            cover_carousel.update()
        except Exception:
            pass

        if direction > 0:
            set_slot_src(c_right, target)
            set_slot_src(c_center, target - 1)
            c_center.animate_offset = anim
            c_center.animate_scale = anim
            c_center.animate_opacity = anim
            c_center.rotate = ft.Rotate(0.0)

            c_right.animate_offset = anim
            c_right.animate_scale = anim
            c_right.animate_opacity = anim
            c_right.rotate = ft.Rotate(0.0)

            c_center.offset = ft.Offset(-PEEK_OFFSET, 0)
            c_center.scale = PEEK_SCALE
            c_center.opacity = PEEK_OPACITY

            c_right.offset = ft.Offset(0, 0)
            c_right.scale = 1.0
            c_right.opacity = 1.0

            c_left.animate_offset = None
            c_left.animate_scale = None
            c_left.animate_opacity = None
            c_left.offset = ft.Offset(OFFSCREEN, 0)
            c_left.scale = PEEK_SCALE
            c_left.opacity = 0.0
            c_left.rotate = ft.Rotate(0.0)

            try:
                c_center.update()
                c_right.update()
                c_left.update()
            except Exception:
                pass

            await asyncio.sleep(0.016)

            set_slot_src(c_left, target + 1)
            c_left.offset = ft.Offset(PEEK_OFFSET, 0)
            c_left.scale = PEEK_SCALE
            c_left.opacity = PEEK_OPACITY
            try:
                c_left.update()
            except Exception:
                pass

            c_center, c_left, c_right = c_right, c_center, c_left

        else:
            set_slot_src(c_left, target)
            set_slot_src(c_center, target + 1)
            c_center.animate_offset = anim
            c_center.animate_scale = anim
            c_center.animate_opacity = anim
            c_center.rotate = ft.Rotate(0.0)

            c_left.animate_offset = anim
            c_left.animate_scale = anim
            c_left.animate_opacity = anim
            c_left.rotate = ft.Rotate(0.0)

            c_center.offset = ft.Offset(PEEK_OFFSET, 0)
            c_center.scale = PEEK_SCALE
            c_center.opacity = PEEK_OPACITY

            c_left.offset = ft.Offset(0, 0)
            c_left.scale = 1.0
            c_left.opacity = 1.0

            c_right.animate_offset = None
            c_right.animate_scale = None
            c_right.animate_opacity = None
            c_right.offset = ft.Offset(-OFFSCREEN, 0)
            c_right.scale = PEEK_SCALE
            c_right.opacity = 0.0
            c_right.rotate = ft.Rotate(0.0)

            try:
                c_center.update()
                c_left.update()
                c_right.update()
            except Exception:
                pass

            await asyncio.sleep(0.016)

            set_slot_src(c_right, target - 1)
            c_right.offset = ft.Offset(-PEEK_OFFSET, 0)
            c_right.scale = PEEK_SCALE
            c_right.opacity = PEEK_OPACITY
            try:
                c_right.update()
            except Exception:
                pass

            c_center, c_left, c_right = c_left, c_right, c_center

        for obj in (cover_left, cover_center, cover_right):
            obj.animate_offset = anim
            obj.animate_scale = anim
            obj.animate_opacity = anim

    title_slot_a = ft.Text(
        value="got nothin",
        size=32,
        weight=ft.FontWeight.W_800,
        max_lines=1,
        overflow=ft.TextOverflow.ELLIPSIS,
    )
    artist_slot_a = ft.Text(
        value="check your music folder path pls",
        size=12,
        color="#99FFFFFF",
        max_lines=1,
        overflow=ft.TextOverflow.ELLIPSIS,
    )
    artist_slot_a_gesture = ft.GestureDetector(
        content=artist_slot_a,
        on_tap=lambda _: show_toast(f"Artist: {artist_slot_a.value}", ft.Icons.PERSON_ROUNDED, "#2595DB"),
    )
    title_slot_b = ft.Text(
        value="",
        size=32,
        weight=ft.FontWeight.W_800,
        max_lines=1,
        overflow=ft.TextOverflow.ELLIPSIS,
    )
    artist_slot_b = ft.Text(
        value="",
        size=12,
        color="#99FFFFFF",
        max_lines=1,
        overflow=ft.TextOverflow.ELLIPSIS,
    )
    artist_slot_b_gesture = ft.GestureDetector(
        content=artist_slot_b,
        on_tap=lambda _: show_toast(f"Artist: {artist_slot_b.value}", ft.Icons.PERSON_ROUNDED, "#2595DB"),
    )
    
    def _make_artist_skeleton():
        return ft.Container(
            width=130, height=12, border_radius=6,
            bgcolor="#1EFFFFFF",
            alignment=ft.Alignment.CENTER_LEFT,
            clip_behavior=ft.ClipBehavior.HARD_EDGE,
            content=ft.Container(
                width=260, height=12,
                gradient=ft.LinearGradient(
                    begin=ft.Alignment.CENTER_LEFT,
                    end=ft.Alignment.CENTER_RIGHT,
                    stops=[0.35, 0.5, 0.65],
                    colors=["#00FFFFFF", "#38FFFFFF", "#00FFFFFF"],
                ),
                offset=ft.Offset(-1.0, 0),
            ),
        )

    artist_skeleton_a = _make_artist_skeleton()
    artist_skeleton_b = _make_artist_skeleton()

    def open_guess_sheet(e=None):
        nonlocal main_target_texts
        if not playlist:
            return
        trk = playlist[current_index]
        if not trk.get("artist_guessed"):
            return
        accent = trk["accent_color"]

        def decide(correct: bool):
            nonlocal main_target_texts
            rec = prefs["artist_guesses"].get(trk["path"]) or {"name": trk["artist"]}
            rec["v"] = GUESS_VERSION
            if correct:
                rec["name"] = trk["artist"]
                rec["state"] = "confirmed"
                trk["artist_guessed"] = False
                show_toast("aight bet", ft.Icons.VERIFIED_ROUNDED, accent)
            else:
                rec["state"] = "rejected"
                trk["artist"] = "Unknown Artist"
                trk["artist_guessed"] = False
                trk["artist_guess_rejected"] = True
                show_toast("#fairs", ft.Icons.UNDO_ROUNDED, "#FFB84D")
            prefs["artist_guesses"][trk["path"]] = rec
            save_prefs()
            page.pop_dialog()
            artist_slot_a.value = trk["artist"]
            artist_slot_b.value = trk["artist"]
            main_target_texts = (trk["title"], trk["artist"])
            sync_guess_ui()
            page.run_task(set_mini_texts, trk["title"], trk["artist"], True)
            if home_visible:
                refresh_home_view()
                home_screen_layer.update()
            page.update()

        guess_sheet = ft.BottomSheet(
            bgcolor="#F2101216",
            show_drag_handle=True,
            content=ft.Container(
                padding=ft.Padding.only(left=20, right=20, top=4, bottom=24),
                content=ft.Column(
                    tight=True,
                    spacing=14,
                    controls=[
                        ft.Row(spacing=8, controls=[
                            ft.Icon(ft.Icons.HELP_OUTLINE_ROUNDED, size=20, color=accent),
                            ft.Text("Artist is a mystery", size=18, weight=ft.FontWeight.W_800, color=accent),
                        ]),
                        ft.Text(f"«{trk['artist']}»?", size=15, weight=ft.FontWeight.W_700, color="#F5FFFFFF"),
                        ft.Text(
                            "yo this file is a lil cursed like the script assumes that it got the artist correct "
                            "yet theres no guarantee due to the file itself not stating an exact artist name, "
                            "sorry brochacho get your songs from better sources",
                            size=13, color="#B3FFFFFF",
                        ),
                        ft.Row(wrap=True, spacing=10, run_spacing=8, controls=[
                            ft.FilledButton("Correct Assumption", icon=ft.Icons.CHECK_ROUNDED, bgcolor=accent, on_click=lambda _: decide(True)),
                            ft.FilledButton("Incorrect Assumption", icon=ft.Icons.CLOSE_ROUNDED, bgcolor="#22FFFFFF", color="#FF9B9B", on_click=lambda _: decide(False)),
                        ]),
                    ],
                ),
            ),
        )
        page.show_dialog(guess_sheet)

    qmark_icon_a = ft.Icon(ft.Icons.HELP_OUTLINE_ROUNDED, size=14, color="#2595DB")
    qmark_icon_b = ft.Icon(ft.Icons.HELP_OUTLINE_ROUNDED, size=14, color="#2595DB")
    qmark_a = ft.GestureDetector(content=ft.Container(content=qmark_icon_a, padding=ft.Padding.only(left=2, right=6), tooltip="Artist is a guess"), on_tap=open_guess_sheet, visible=False)
    qmark_b = ft.GestureDetector(content=ft.Container(content=qmark_icon_b, padding=ft.Padding.only(left=2, right=6), tooltip="Artist is a guess"), on_tap=open_guess_sheet, visible=False)
    retry_a = ft.GestureDetector(content=ft.Container(content=ft.Icon(ft.Icons.AUTORENEW_ROUNDED, size=14, color="#99FFFFFF"), padding=ft.Padding.only(left=2, right=6), tooltip="Retry artist guess"), on_tap=lambda e: page.run_task(retry_artist_guess), visible=False)
    retry_b = ft.GestureDetector(content=ft.Container(content=ft.Icon(ft.Icons.AUTORENEW_ROUNDED, size=14, color="#99FFFFFF"), padding=ft.Padding.only(left=2, right=6), tooltip="Retry artist guess"), on_tap=lambda e: page.run_task(retry_artist_guess), visible=False)
    artist_row_a = ft.Row(spacing=5, tight=True, vertical_alignment=ft.CrossAxisAlignment.CENTER, controls=[artist_slot_a_gesture, qmark_a, retry_a])
    artist_row_b = ft.Row(spacing=5, tight=True, vertical_alignment=ft.CrossAxisAlignment.CENTER, controls=[artist_slot_b_gesture, qmark_b, retry_b])
    artist_line_a = ft.Container(height=18, alignment=ft.Alignment.CENTER_LEFT, content=artist_row_a)
    artist_line_b = ft.Container(height=18, alignment=ft.Alignment.CENTER_LEFT, content=artist_row_b)

    artist_shimmer_active = False

    def sync_guess_ui():
        nonlocal artist_shimmer_active
        if not playlist:
            artist_shimmer_active = False
            return
        trk = playlist[current_index]
        unknown = (trk.get("artist") or "").strip().lower() in ("", "unknown artist", "unknown")
        loading = unknown and not trk.get("artist_guess_done") and not trk.get("artist_guess_rejected")
        artist_shimmer_active = loading
        guessed = bool(trk.get("artist_guessed"))
        can_retry = unknown and not loading and not guessed and not trk.get("artist_guess_rejected")
        accent = trk["accent_color"]
        for line, row, sk, q, qi, r in (
            (artist_line_a, artist_row_a, artist_skeleton_a, qmark_a, qmark_icon_a, retry_a),
            (artist_line_b, artist_row_b, artist_skeleton_b, qmark_b, qmark_icon_b, retry_b),
        ):
            line.content = sk if loading else row
            q.visible = guessed and not loading
            r.visible = can_retry
            qi.color = accent
            try:
                line.update()
            except Exception:
                pass

    async def retry_artist_guess(e=None):
        if not playlist:
            return
        trk = playlist[current_index]
        if trk.get("artist_guessed") or trk.get("artist_guess_busy"):
            return
        prefs["artist_guesses"].pop(trk["path"], None)
        save_prefs()
        trk["artist_guess_done"] = False
        trk["artist_guess_rejected"] = False
        trk["artist"] = "Unknown Artist"
        artist_slot_a.value = "Unknown Artist"
        artist_slot_b.value = "Unknown Artist"
        sync_guess_ui()
        show_toast("sniffing around for the artist again", ft.Icons.SEARCH_ROUNDED, trk["accent_color"])
        await maybe_guess_artist(current_index, trk)

    async def artist_shimmer_loop():
        while True:
            if not artist_shimmer_active or not app_in_foreground:
                await asyncio.sleep(0.25)
                continue
            for sk in (artist_skeleton_a, artist_skeleton_b):
                band = sk.content
                band.animate_offset = None
                band.offset = ft.Offset(-1.0, 0)
                try:
                    sk.update()
                except Exception:
                    pass
            await asyncio.sleep(0.05)
            for sk in (artist_skeleton_a, artist_skeleton_b):
                band = sk.content
                band.animate_offset = ft.Animation(950, ft.AnimationCurve.EASE_IN_OUT)
                band.offset = ft.Offset(0.65, 0)
                try:
                    sk.update()
                except Exception:
                    pass
            await asyncio.sleep(1.7)

    text_slot_a = ft.Container(
        left=0, top=0, right=0, bottom=0,
        offset=ft.Offset(0, 0),
        opacity=1.0,
        animate_offset=ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(220, ft.AnimationCurve.EASE_OUT),
        content=ft.Column(
            tight=False,
            alignment=ft.MainAxisAlignment.CENTER,
            horizontal_alignment=ft.CrossAxisAlignment.START,
            spacing=2,
            controls=[title_slot_a, artist_line_a],
        ),
    )
    text_slot_b = ft.Container(
        left=0, top=0, right=0, bottom=0,
        offset=ft.Offset(1.15, 0),
        opacity=0.0,
        animate_offset=ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(220, ft.AnimationCurve.EASE_OUT),
        content=ft.Column(
            tight=False,
            alignment=ft.MainAxisAlignment.CENTER,
            horizontal_alignment=ft.CrossAxisAlignment.START,
            spacing=2,
            controls=[title_slot_b, artist_line_b],
        ),
    )
    track_text_slot = "A"
    main_target_texts = ("dawg you got nothin", "check your music folder path pls")
    text_anim_lock = asyncio.Lock()
    text_anim_seq = 0

    async def set_track_texts(new_title: str, new_artist: str, instant: bool = False, direction=0):
        nonlocal track_text_slot, main_target_texts, text_anim_seq
        if (new_title, new_artist) == main_target_texts:
            return
        main_target_texts = (new_title, new_artist)
        text_anim_seq += 1
        my_text_seq = text_anim_seq
        async with text_anim_lock:
            if my_text_seq != text_anim_seq:
                return
            outgoing = text_slot_a if track_text_slot == "A" else text_slot_b
            incoming = text_slot_b if track_text_slot == "A" else text_slot_a
            inc_title = title_slot_b if track_text_slot == "A" else title_slot_a
            inc_artist = artist_slot_b if track_text_slot == "A" else artist_slot_a
            in_start = 1.15 if direction >= 0 else -1.15
            out_end = -1.15 if direction >= 0 else 1.15
            if instant:
                outgoing.animate_offset = None
                outgoing.animate_opacity = None
                incoming.animate_offset = None
                incoming.animate_opacity = None
                inc_title.value = new_title
                inc_artist.value = new_artist
                incoming.offset = ft.Offset(0, 0)
                incoming.opacity = 1.0
                outgoing.offset = ft.Offset(out_end, 0)
                outgoing.opacity = 0.0
                track_text_slot = "B" if track_text_slot == "A" else "A"
                try:
                    outgoing.update()
                    incoming.update()
                except Exception:
                    pass
                outgoing.animate_offset = ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC)
                outgoing.animate_opacity = ft.Animation(220, ft.AnimationCurve.EASE_OUT)
                incoming.animate_offset = ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC)
                incoming.animate_opacity = ft.Animation(220, ft.AnimationCurve.EASE_OUT)
                return
            incoming.animate_offset = None
            incoming.animate_opacity = None
            inc_title.value = new_title
            inc_artist.value = new_artist
            incoming.offset = ft.Offset(in_start, 0)
            incoming.opacity = 0.0
            try:
                incoming.update()
            except Exception:
                pass
            await asyncio.sleep(0.016)
            incoming.animate_offset = ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC)
            incoming.animate_opacity = ft.Animation(220, ft.AnimationCurve.EASE_OUT)
            try:
                incoming.update()
            except Exception:
                pass
            await asyncio.sleep(0.016)
            incoming.offset = ft.Offset(0, 0)
            incoming.opacity = 1.0
            try:
                incoming.update()
            except Exception:
                pass
            await asyncio.sleep(0.06)
            outgoing.offset = ft.Offset(out_end, 0)
            outgoing.opacity = 0.0
            try:
                outgoing.update()
            except Exception:
                pass
            track_text_slot = "B" if track_text_slot == "A" else "A"

    HEART_VIEWBOX = "0 0 1024 1024"
    HEART_OUTLINE_PATH = "M128 560.426667l356.693333 297.244444 27.306667 22.755556 384-320V352.099556l-213.333333-213.333334-170.666667 170.666667-170.666667-170.666667-213.333333 213.333334v208.327111z m384 208.924444l-298.666667-248.888889v-133.006222l128-128 170.666667 170.666667 170.666667-170.666667 128 128v133.006222l-298.666667 248.888889z"
    HEART_FILLED_PATH = "M 128 560.427 L 484.693 857.671 L 512 880.427 L 896 560.427 L 896 352.1 L 682.667 138.766 L 512 309.433 L 341.333 138.766 L 128 352.1 L 128 560.427 Z"

    def make_heart(color: str, filled: bool, size: int = 32):
        d = HEART_FILLED_PATH
        if filled:
            body = f'<path d="{d}" fill="{color}" stroke="{color}" stroke-width="20" stroke-linejoin="round" stroke-linecap="round"/>'
        else:
            body = f'<path d="{d}" fill="none" stroke="{color}" stroke-width="60" stroke-linejoin="round" stroke-linecap="round"/>'
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{HEART_VIEWBOX}">{body}</svg>'
        b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
        return ft.Image(src=f"data:image/svg+xml;base64,{b64}", width=size, height=size)

    def toggle_favorite(e):
        if not playlist:
            return
        track = playlist[current_index]
        path = track["path"]
        accent = track["accent_color"]
        if path in favorites:
            favorites.remove(path)
            show_toast(f"'{track['title']}' unfavorited", ft.Icons.HEART_BROKEN_ROUNDED, accent)
        else:
            favorites.add(path)
            show_toast(f"'{track['title']}' favorited", ft.Icons.FAVORITE_ROUNDED, accent)
        save_favorites()
        sync_fav_icon()

    fav_inner = ft.Container(
        width=56, height=56, alignment=ft.Alignment.CENTER,
        tooltip="👍 haha sick song",
        content=make_heart("#CCFFFFFF", False, 32),
        scale=1.0, animate_scale=ft.Animation(90, ft.AnimationCurve.EASE_OUT),
    )

    def sync_fav_icon():
        if not playlist:
            return
        track = playlist[current_index]
        accent = track["accent_color"]
        is_fav = track["path"] in favorites
        fav_inner.content = make_heart(accent, is_fav, 32)
        try:
            fav_inner.update()
        except Exception:
            pass

    fav_btn = make_pressable(fav_inner, toggle_favorite, 0.94)

    async def load_current_lyrics():
        nonlocal synced_lyrics, current_lyric_idx, lyrics_request_id
        lyrics_request_id += 1
        my_req_id = lyrics_request_id
        synced_lyrics = []
        current_lyric_idx = -1
        if not playlist or not lyrics_mode:
            return
        track = playlist[current_index]
        accent = track["accent_color"]
        is_cached = has_cached_lyrics(track)
        if not is_cached:
            show_toast("searching for da lyrics", ft.Icons.LYRICS_ROUNDED, accent)
            await set_lyric_line("", instant=True)
            lyrics_spinner.color = accent
            lyrics_spinner.visible = True
            lyrics_spinner.update()
        lines, status = await asyncio.to_thread(fetch_lyrics, track)
        if lyrics_spinner.visible:
            lyrics_spinner.visible = False
            lyrics_spinner.update()
        if my_req_id != lyrics_request_id or not lyrics_mode:
            return
        if status == "OFFLINE":
            show_toast("turn on your damn wifi", ft.Icons.WIFI_OFF_ROUNDED, "#FF6B6B")
            await set_lyric_line("", instant=True)
            return
        if status == "TIMEOUT":
            show_toast("dumdum wifi, request timed out", ft.Icons.NETWORK_CHECK_ROUNDED, "#FFB84D")
            await set_lyric_line("", instant=True)
            return
        if status == "INVALID":
            show_toast("lyrics were found, yet invalid", ft.Icons.ERROR_OUTLINE_ROUNDED, "#FFB84D")
            await set_lyric_line("", instant=True)
            return
        if status == "NOT_FOUND" or not lines:
            show_toast("no lyrics found mb brochacho", ft.Icons.SEARCH_OFF_ROUNDED, accent)
            await set_lyric_line("", instant=True)
            return
        synced_lyrics = lines
        pos_ms = last_known_pos_ms
        if pos_ms < 1500 or pos_ms < synced_lyrics[0][0]:
            current_lyric_idx = -1
            await set_lyric_line("•••", instant=True)
        else:
            initial_idx = 0
            for idx, (ts_ms, _) in enumerate(synced_lyrics):
                if pos_ms >= ts_ms:
                    initial_idx = idx
                else:
                    break
            current_lyric_idx = initial_idx
            await set_lyric_line(synced_lyrics[initial_idx][1], instant=True)
        if full_lyrics_visible:
            build_full_lyrics_lines()
            try:
                full_lyrics_list.update()
            except Exception:
                pass
            await asyncio.sleep(0.06)
            await update_full_lyrics_highlight(scroll=True)

    async def toggle_lyrics(e):
        nonlocal lyrics_mode
        if not playlist:
            return
        lyrics_mode = not lyrics_mode
        accent = playlist[current_index]["accent_color"]
        if lyrics_mode:
            lyrics_btn.icon = ft.Icons.LYRICS_ROUNDED
            lyrics_btn.icon_color = accent
            now_playing_label.opacity = 0.0
            lyrics_btn.update()
            now_playing_label.update()
            await set_lyric_line("•••", instant=True)
            await load_current_lyrics()
        else:
            lyrics_btn.icon = ft.Icons.LYRICS_OUTLINED
            lyrics_btn.icon_color = "#CCFFFFFF"
            lyric_slot_a.opacity = 0.0
            lyric_slot_b.opacity = 0.0
            now_playing_label.opacity = 1.0
            lyrics_btn.update()
            lyric_slot_a.update()
            lyric_slot_b.update()
            now_playing_label.update()

    elapsed_text = ft.Text(value="0:00", size=12, color="#B3FFFFFF")
    total_text = ft.Text(value="0:00", size=12, color="#B3FFFFFF")

    def on_seek_start(e):
        nonlocal is_seeking
        is_seeking = True

    def on_seek_change(e):
        if track_duration_ms > 0:
            preview_ms = int((e.control.value / 100) * track_duration_ms)
            elapsed_text.value = format_time(preview_ms)
            elapsed_text.update()

    async def on_seek_end(e):
        nonlocal is_seeking, track_duration_ms, last_known_pos_ms, last_pos_perf_time, current_lyric_idx
        is_seeking = False
        if track_duration_ms <= 0:
            track_duration_ms = to_ms(await audio_player.get_duration())
            total_text.value = format_time(track_duration_ms)
            total_text.update()
        if track_duration_ms > 0:
            target_ms = int((e.control.value / 100) * track_duration_ms)
            last_known_pos_ms = target_ms
            last_pos_perf_time = time.perf_counter()
            elapsed_text.value = format_time(target_ms)
            elapsed_text.update()
            await audio_player.seek(ft.Duration(milliseconds=target_ms))
            if lyrics_mode and synced_lyrics:
                if target_ms < 1500 or target_ms < synced_lyrics[0][0]:
                    current_lyric_idx = -1
                    await set_lyric_line("•••", instant=True)

    progress_slider = ft.Slider(
        min=0, max=100, value=0,
        active_color="#1DB954",
        inactive_color="#3DFFFFFF",
        on_change_start=on_seek_start,
        on_change=on_seek_change,
        on_change_end=on_seek_end,
    )

    progress_section = ft.Column(
        spacing=0,
        controls=[
            progress_slider,
            ft.Container(
                padding=ft.Padding.symmetric(horizontal=20),
                content=ft.Row(
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    controls=[elapsed_text, total_text],
                ),
            ),
        ],
    )

    async def toggle_play(e):
        nonlocal is_playing, should_play
        if not playlist:
            return
        if is_playing:
            should_play = False
            await audio_player.pause()
        else:
            should_play = True
            if progress_slider.value > 0:
                await audio_player.resume()
            else:
                await audio_player.play()

    def on_duration_change(e):
        nonlocal track_duration_ms
        track_duration_ms = to_ms(e.duration)
        total_text.value = format_time(track_duration_ms)
        total_text.update()
        bridge.publish_duration(track_duration_ms)

    async def on_position_change(e):
        nonlocal track_duration_ms, last_known_pos_ms, last_pos_perf_time
        if track_duration_ms <= 0:
            track_duration_ms = to_ms(await audio_player.get_duration())
            if track_duration_ms > 0:
                total_text.value = format_time(track_duration_ms)
                total_text.update()
        pos_ms = to_ms(e.position)
        last_known_pos_ms = pos_ms
        last_pos_perf_time = time.perf_counter()
        bridge.publish_state(is_playing, pos_ms, track_duration_ms)

        if not is_seeking and track_duration_ms > 0:
            progress_slider.value = min(100.0, max(0.0, (pos_ms / track_duration_ms) * 100))
            elapsed_text.value = format_time(pos_ms)
            progress_slider.update()
            elapsed_text.update()

    async def on_state_change(e):
        nonlocal is_playing, should_play
        state_str = str(e.state).lower()
        if "playing" in state_str:
            is_playing = True
            set_play_visual_state(True)
        else:
            is_playing = False
            set_play_visual_state(False)
            glow_orb_blue.opacity = 0.0
            glow_orb_cyan.opacity = 0.0
            glow_orb_blue.update()
            glow_orb_cyan.update()
            lyrics_bg_pulse.opacity = 0.0
            try:
                lyrics_bg_pulse.update()
            except Exception:
                pass

            if time.perf_counter() >= carousel_anim_until:
                c_center.scale = 1.0
                c_center.rotate = ft.Rotate(0.0)
                c_center.offset = ft.Offset(0, 0)
                c_center.update()
                bg_blur_image.opacity = 0.8
                bg_blur_image.update()
            if "completed" in state_str:
                if is_track_loading:
                    return
                should_play = True
                await load_track(current_index + 1, auto_play=should_play, direction=1)
                return
        bridge.publish_state(is_playing, last_known_pos_ms, track_duration_ms, force=True)
        if not is_track_loading:
            sync_mini_player(update_text=False)
        play_squircle.update()

    glow_phase = 0.0
    sm_scale = 1.0
    sm_jx = 0.0
    sm_jy = 0.0
    sm_tilt = 0.0
    sm_blur_op = 0.55
    sm_glow_scale = 1.0
    sm_glow_op_blue = 0.0
    sm_glow_op_cyan = 0.0
    sm_home_scale_blue = 1.0
    sm_home_op_blue = 0.0
    sm_home_scale_cyan = 1.0
    sm_home_op_cyan = 0.0
    sm_lyrics_bg_op = 0.0
    sm_lyrics_energy = 0.0

    async def bass_visualizer_loop():
        nonlocal glow_phase, current_lyric_idx, sm_scale, sm_jx, sm_jy, sm_tilt, sm_blur_op
        nonlocal sm_glow_scale, sm_glow_op_blue, sm_glow_op_cyan, sm_home_scale_blue, sm_home_op_blue, sm_home_scale_cyan, sm_home_op_cyan
        nonlocal sm_lyrics_bg_op, sm_lyrics_energy
        while True:
            if (not is_playing or not app_in_foreground or drag_offset != 0.0
                    or is_snapping_back or time.perf_counter() < carousel_anim_until):
                await asyncio.sleep(0.06)
                continue
            await asyncio.sleep(0.033)
            if (drag_offset != 0.0 or is_snapping_back
                    or time.perf_counter() < carousel_anim_until):
                continue
            elapsed_since_tick = int((time.perf_counter() - last_pos_perf_time) * 1000)
            current_ms = last_known_pos_ms + elapsed_since_tick

            if lyrics_mode and synced_lyrics:
                if current_ms < 1500 or current_ms < synced_lyrics[0][0]:
                    if current_lyric_idx != -1:
                        current_lyric_idx = -1
                        page.run_task(set_lyric_line, awaitLyric[0], True)
                        page.run_task(_sync_full_lyrics_highlight)
                else:
                    new_idx = -1
                    for idx, (ts_ms, _) in enumerate(synced_lyrics):
                        if current_ms >= ts_ms:
                            new_idx = idx
                        else:
                            break
                    if new_idx != current_lyric_idx and 0 <= new_idx < len(synced_lyrics):
                        current_lyric_idx = new_idx
                        page.run_task(set_lyric_line, synced_lyrics[new_idx][1], False)
                        page.run_task(_sync_full_lyrics_highlight)

            if reactivity_enabled and bass_envelope and is_playing:
                bucket = current_ms // 50
                if 0 <= bucket < len(bass_envelope):
                    energy = bass_envelope[bucket]
                    tgt_scale = 1.0 + (energy * 0.085)
                    if energy > 0.3:
                        tgt_jx = random.uniform(-0.02, 0.02) * energy
                        tgt_jy = random.uniform(-0.02, 0.02) * energy
                        tgt_tilt = random.uniform(-0.04, 0.04) * energy
                    else:
                        tgt_jx, tgt_jy, tgt_tilt = 0.0, 0.0, 0.0
                    sm_scale += (tgt_scale - sm_scale) * 0.6
                    sm_jx += (tgt_jx - sm_jx) * 0.65
                    sm_jy += (tgt_jy - sm_jy) * 0.65
                    sm_tilt += (tgt_tilt - sm_tilt) * 0.65
                    sm_blur_op += (min(0.95, 0.62 + (energy * 0.35)) - sm_blur_op) * 0.50
                    tgt_g_scale = 1.0 + (energy * 0.25)
                    tgt_g_op_blue = min(0.85, 0.40 + (energy * 0.40))
                    tgt_g_op_cyan = min(0.80, 0.35 + (energy * 0.40))
                    sm_glow_scale += (tgt_g_scale - sm_glow_scale) * 0.6
                    sm_glow_op_blue += (tgt_g_op_blue - sm_glow_op_blue) * 0.6
                    sm_glow_op_cyan += (tgt_g_op_cyan - sm_glow_op_cyan) * 0.6
                    sm_lyrics_energy += (energy - sm_lyrics_energy) * 0.4
                    tgt_lyr_op = min(0.75, 0.15 + sm_lyrics_energy * 0.65)
                    sm_lyrics_bg_op += (tgt_lyr_op - sm_lyrics_bg_op) * 0.20
                    if full_lyrics_visible:
                        lyrics_bg_pulse.opacity = sm_lyrics_bg_op
                        try:
                            lyrics_bg_pulse.update()
                        except Exception:
                            pass
                    
                    glow_phase += 0.06
                    swing_x = math.sin(glow_phase) * 0.45

                    if not home_visible:
                        c_center.scale = sm_scale
                        c_center.offset = ft.Offset(sm_jx, sm_jy)
                        c_center.rotate = ft.Rotate(sm_tilt)
                        glow_orb_blue.offset = ft.Offset(swing_x, 0.56)
                        glow_orb_blue.scale = sm_glow_scale
                        glow_orb_blue.opacity = sm_glow_op_blue
                        glow_orb_cyan.offset = ft.Offset(-swing_x, 0.56)
                        glow_orb_cyan.scale = sm_glow_scale
                        glow_orb_cyan.opacity = sm_glow_op_cyan
                        c_center.update()
                        glow_orb_blue.update()
                        glow_orb_cyan.update()
                    else:
                        #a
                        tgt_h_scale_blue = 1.0 + (energy * 0.3)
                        tgt_h_op_blue = min(0.95, 0.45 + (energy * 0.50))
                        tgt_h_scale_cyan = 1.0 + (energy * 0.28)
                        tgt_h_op_cyan = min(0.90, 0.40 + (energy * 0.48))
                        sm_home_scale_blue += (tgt_h_scale_blue - sm_home_scale_blue) * 0.6
                        sm_home_op_blue += (tgt_h_op_blue - sm_home_op_blue) * 0.6
                        sm_home_scale_cyan += (tgt_h_scale_cyan - sm_home_scale_cyan) * 0.6
                        sm_home_op_cyan += (tgt_h_op_cyan - sm_home_op_cyan) * 0.6
                        home_pulse_blue.scale = sm_home_scale_blue
                        home_pulse_blue.opacity = sm_home_op_blue
                        home_pulse_cyan.scale = sm_home_scale_cyan
                        home_pulse_cyan.opacity = sm_home_op_cyan
                        home_pulse_blue.update()
                        home_pulse_cyan.update()

    audio_player = fta.Audio(
        autoplay=False,
        release_mode=fta.ReleaseMode.STOP,
        context=fta.AudioContext(focus=fta.AudioFocus.GAIN),
        on_duration_change=on_duration_change,
        on_position_change=on_position_change,
        on_state_change=on_state_change,
    )
    page.services.append(audio_player)

    media_lib = MediaLibrary()
    page.services.append(media_lib)

    file_picker = ft.FilePicker()
    page.update()

    async def pick_folder(e=None):
        if not is_desktop:
            try:
                status = await media_lib.request_permissions(["audio"])
                ok = getattr(status, "all_granted", False) or getattr(status, "any_limited", False)
                if not ok:
                    show_toast("dawg accept the prompt", ft.Icons.LOCK_OUTLINE_ROUNDED, "#FF6B6B")
                    return
            except Exception as ex:
                print(f"[MEDIA_LIB] permission error: {ex}")
        selected = await file_picker.get_directory_path()
        if not selected:
            return
        if not is_desktop:
            selected = resolve_android_folder(selected)
        await _load_folder(selected)

    async def _load_folder(selected_path):
        nonlocal playlist, music_path
        if not is_desktop:
            await ensure_android_audio_permission()
        try:
            new_playlist = await asyncio.to_thread(scan_library, selected_path)
        except Exception as ex:
            show_toast(f"uh oh stinky error {str(ex)[:50]}", ft.Icons.ERROR_OUTLINE_ROUNDED, "#FF6B6B")
            return
        if not new_playlist:
            show_toast("u have nothinn", ft.Icons.MUSIC_OFF_ROUNDED, "#FFB84D")
            return
        music_path = selected_path
        prefs["music_path"] = selected_path
        save_prefs()
        playlist = new_playlist
        page.run_task(load_track, 0, False, True)
        page.run_task(background_cover_fetcher)
        show_toast(f"loaded {len(playlist)} sigma tracks", ft.Icons.MUSIC_NOTE_ROUNDED, "#2595DB")
        if home_visible:
            refresh_home_view()
            home_screen_layer.update()
        page.update()

    async def load_track(index: int, auto_play: bool = True, instant_text: bool = False, direction=None):
        nonlocal current_index, track_duration_ms, bass_envelope, synced_lyrics, current_lyric_idx, last_known_pos_ms, is_track_loading, load_seq
        if not playlist:
            return
        load_seq += 1
        my_load_seq = load_seq
        is_track_loading = True
        gc.collect()
        target_index = index % len(playlist)
        target_track = playlist[target_index]
        current_index = target_index
        track = target_track
        track_duration_ms = 0
        last_known_pos_ms = 0
        synced_lyrics = []
        current_lyric_idx = -1
        bass_envelope = []
        if full_lyrics_visible:
            page.run_task(close_full_lyrics)
        progress_slider.value = 0
        elapsed_text.value = "0:00"
        total_text.value = "0:00"

        audio_player.src = track["path"]
        audio_player.autoplay = auto_play
        async with carousel_lock:
            if my_load_seq != load_seq:
                return
            if direction in (1, -1):
                await advance(direction, target_index)
            else:
                instant_layout(target_index)
        if my_load_seq != load_seq:
            return

        cover_src = track.get("cover_path") or PLACEHOLDER_IMG
        bg_blur_image.src = cover_src
        vinyl_inner_cover.src = cover_src
        accent = track["accent_color"]
        tint = track["bg_tint"]
        progress_slider.active_color = accent
        play_squircle.bgcolor = accent
        vignette_overlay.gradient.colors = [f"#66{tint[1:]}", "#990A0A0A", "#F2050505"]

        lyrics_bg_pulse.gradient.colors = [
            f"#CC{accent[1:]}",
            f"#55{accent[1:]}",
            f"#00{accent[1:]}",
        ]
        
        #queue_glass_inner.border = ft.Border.all(1, f"#55{accent[1:]}")
        #home_glass_inner.border = ft.Border.all(1, f"#55{accent[1:]}")
        thumb_dock.border = ft.Border.all(1, get_border_color(accent))
        sync_fav_icon()
        sync_mini_player(update_text=False)
        sync_guess_ui()

        if lyrics_mode:
            lyrics_btn.icon_color = accent
            page.run_task(load_current_lyrics)
        page.update()

        await set_track_texts(track["title"], track["artist"], instant=instant_text, direction=direction or 0)
        if instant_text or not home_visible:
            await set_mini_texts(track["title"], track["artist"], instant=True)
        else:
            await set_mini_texts(track["title"], track["artist"], instant=False)

        is_track_loading = False

        bridge.publish_track(track, track_duration_ms)
        bridge.publish_state(auto_play, 0, track_duration_ms, force=True)
        if auto_play:
            await audio_player.play()
        else:
            await audio_player.pause()

        async def _load_bass_env():
            nonlocal bass_envelope
            env = await asyncio.to_thread(extract_bass_envelope, track["path"])
            if my_load_seq == load_seq:
                bass_envelope = env

        page.run_task(_load_bass_env)

    bridge = MediaBridge()

    async def _media_command(action, msg):
        nonlocal last_known_pos_ms, last_pos_perf_time
        if action == "play":
            if not is_playing:
                await toggle_play(None)
        elif action == "pause":
            if is_playing:
                await toggle_play(None)
        elif action == "next":
            await load_track(current_index + 1, auto_play=True, direction=1)
        elif action == "prev":
            await load_track(current_index - 1, auto_play=True, direction=-1)
        elif action == "seek":
            pos = int(msg.get("position", 0))
            last_known_pos_ms = pos
            last_pos_perf_time = time.perf_counter()
            elapsed_text.value = format_time(pos)
            elapsed_text.update()
            if track_duration_ms > 0:
                progress_slider.value = min(100.0, max(0.0, pos / track_duration_ms * 100))
                progress_slider.update()
            await audio_player.seek(ft.Duration(milliseconds=pos))
        elif action == "stop":
            bridge.shutdown()
    bridge.attach(page, _media_command)

    def on_drag_start(e):
        nonlocal drag_offset, is_snapping_back
        is_snapping_back = False
        drag_offset = 0.0
        c_center.animate_offset = None
        c_left.animate_offset = None
        c_right.animate_offset = None

    def on_drag_update(e: ft.DragUpdateEvent):
        nonlocal drag_offset
        delta = getattr(e, "primary_delta", None)
        if delta is None:
            delta = getattr(e, "delta_x", None)
        if delta is None:
            ld = getattr(e, "local_delta", None)
            if ld is not None:
                delta = getattr(ld, "x", None)
        if delta is None:
            gd = getattr(e, "global_delta", None)
            if gd is not None:
                delta = getattr(gd, "x", None)
        if delta is not None:
            drag_offset += delta
            raw = drag_offset / 300
            max_stretch = 0.40
            damped = max_stretch * math.tanh(raw / max_stretch)
            c_center.offset = ft.Offset(damped, 0)
            c_center.update()
            c_left.offset = ft.Offset(-PEEK_OFFSET + damped * 0.5, 0)
            c_right.offset = ft.Offset(PEEK_OFFSET + damped * 0.5, 0)
            c_left.update()
            c_right.update()

    async def on_drag_end(e: ft.DragEndEvent):
        nonlocal drag_offset, is_snapping_back
        threshold = 70
        switch_target = None
        direction = 0
        if drag_offset < -threshold:
            switch_target = current_index + 1
            direction = 1
        elif drag_offset > threshold:
            switch_target = current_index - 1
            direction = -1
        if switch_target is None:
            vel = getattr(e, "primary_velocity", None)
            if vel is None:
                v = getattr(e, "velocity", None)
                if v is None:
                    v = getattr(e, "local_velocity", None)
                vel = getattr(v, "x", None) if v is not None else None
            if vel is not None and abs(vel) > 700:
                if vel < 0:
                    switch_target = current_index + 1
                    direction = 1
                else:
                    switch_target = current_index - 1
                    direction = -1
        drag_offset = 0.0
        if switch_target is not None:
            is_snapping_back = False
            await load_track(switch_target, auto_play=should_play, direction=direction)
        else:
            is_snapping_back = True
            anim = ft.Animation(220, ft.AnimationCurve.EASE_OUT_CUBIC)
            for obj in (c_center, c_left, c_right):
                obj.animate_offset = anim
                obj.animate_scale = anim
                obj.animate_opacity = anim
            apply_pos(c_center, "C")
            apply_pos(c_left, "L")
            apply_pos(c_right, "R")
            c_center.update()
            c_left.update()
            c_right.update()
            await asyncio.sleep(0.23)
            is_snapping_back = False

    swipe_detector = ft.GestureDetector(
        content=cover_carousel,
        on_horizontal_drag_start=on_drag_start,
        on_horizontal_drag_update=on_drag_update,
        on_horizontal_drag_end=on_drag_end,
    )

    lyrics_btn = ft.IconButton(
        icon=ft.Icons.LYRICS_OUTLINED,
        icon_size=19,
        icon_color="#CCFFFFFF",
        tooltip="Lyrics",
        on_click=toggle_lyrics,
    )

    similar_btn = ft.IconButton(
        icon=ft.Icons.AUTO_AWESOME_OUTLINED,
        icon_size=19,
        icon_color="#CCFFFFFF",
        tooltip="Similar",
    )

    action_pill = ft.Container(
        width=132,
        padding=ft.Padding.symmetric(horizontal=10, vertical=2),
        border_radius=24,
        bgcolor="#14FFFFFF",
        border=ft.Border.all(1, "#22FFFFFF"),
        content=ft.Row(
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            controls=[lyrics_btn, similar_btn],
        ),
    )

    play_arrow_layer = ft.Container(
        alignment=ft.Alignment.CENTER,
        scale=1.0,
        opacity=1.0,
        rotate=ft.Rotate(0.0),
        animate_scale=ft.Animation(180, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(140, ft.AnimationCurve.EASE_OUT),
        animate_rotation=ft.Animation(180, ft.AnimationCurve.EASE_OUT_CUBIC),
        content=ft.Icon(ft.Icons.PLAY_ARROW_ROUNDED, size=36, color="#0A0A0A"),
    )

    pause_bars_layer = ft.Container(
        alignment=ft.Alignment.CENTER,
        scale=0.35,
        opacity=0.0,
        rotate=ft.Rotate(-0.35),
        animate_scale=ft.Animation(180, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(140, ft.AnimationCurve.EASE_OUT),
        animate_rotation=ft.Animation(180, ft.AnimationCurve.EASE_OUT_CUBIC),
        content=ft.Icon(ft.Icons.PAUSE_ROUNDED, size=36, color="#0A0A0A"),
    )

    def set_play_visual_state(playing: bool):
        if playing:
            play_arrow_layer.scale = 0.35
            play_arrow_layer.opacity = 0.0
            play_arrow_layer.rotate = ft.Rotate(0.35)
            pause_bars_layer.scale = 1.0
            pause_bars_layer.opacity = 1.0
            pause_bars_layer.rotate = ft.Rotate(0.0)
        else:
            pause_bars_layer.scale = 0.35
            pause_bars_layer.opacity = 0.0
            pause_bars_layer.rotate = ft.Rotate(-0.35)
            play_arrow_layer.scale = 1.0
            play_arrow_layer.opacity = 1.0
            play_arrow_layer.rotate = ft.Rotate(0.0)

    play_squircle = ft.Container(
        width=64, height=64,
        border_radius=22,
        bgcolor="#2595DB",
        alignment=ft.Alignment.CENTER,
        scale=1.0,
        animate_scale=ft.Animation(90, ft.AnimationCurve.EASE_OUT),
        content=ft.Stack(
            alignment=ft.Alignment.CENTER,
            controls=[play_arrow_layer, pause_bars_layer],
        ),
    )

    play_squircle_btn = make_pressable(play_squircle, toggle_play, 0.94)

    controls_block = ft.Container(
        margin=ft.Margin.only(top=-18),
        content=ft.Column(
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=10,
            controls=[
                ft.Row(
                    alignment=ft.MainAxisAlignment.CENTER,
                    spacing=24,
                    controls=[
                        ft.IconButton(
                            ft.Icons.SKIP_PREVIOUS_ROUNDED,
                            icon_size=34,
                            icon_color="#E6FFFFFF",
                            on_click=lambda _: page.run_task(load_track, current_index - 1, should_play, False, -1),
                        ),
                        play_squircle_btn,
                        ft.IconButton(
                            ft.Icons.SKIP_NEXT_ROUNDED,
                            icon_size=34,
                            icon_color="#E6FFFFFF",
                            on_click=lambda _: page.run_task(load_track, current_index + 1, should_play, False, 1),
                        ),
                    ],
                ),
                action_pill,
            ],
        ),
    )

    title_header_row = ft.Container(
        expand=True,
        padding=ft.Padding.only(left=12, right=8, top=0, bottom=0),
        content=ft.Row(
            spacing=0,
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[
                ft.Container(
                    expand=True,
                    height=72,
                    clip_behavior=ft.ClipBehavior.HARD_EDGE,
                    content=ft.Stack(
                        fit=ft.StackFit.EXPAND,
                        alignment=ft.Alignment.CENTER_LEFT,
                        controls=[text_slot_a, text_slot_b],
                    ),
                ),
                ft.Container(
                    content=fav_btn,
                ),
            ],
        ),
    )

    bottom_player_cluster = ft.Container(
        margin=ft.Margin.only(top=4),
        content=ft.Column(
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=6,
            controls=[
                title_header_row,
                ft.Container(
                    margin=ft.Margin.only(top=-6),
                    content=progress_section,
                ),
                controls_block,
            ],
        ),
    )

    def make_glass_squircle(icon_name, tooltip_text: str, on_tap):
        inner = ft.Container(
            width=40, height=40,
            border_radius=14,
            bgcolor="#66101216",
            blur=ft.Blur(18, 18, ft.BlurTileMode.CLAMP),
            shadow=ft.BoxShadow(blur_radius=16, color="#88000000", offset=ft.Offset(0, 4)),
            alignment=ft.Alignment.CENTER,
            tooltip=tooltip_text,
            scale=1.0,
            animate_scale=ft.Animation(90, ft.AnimationCurve.EASE_OUT),
            content=ft.Icon(icon_name, size=20, color="#F2FFFFFF"),
        )
        return make_pressable(inner, on_tap, 0.97), inner
    
    def make_thumb_btn(icon_name, tooltip_text: str, on_tap):
        inner = ft.Container(
            width=44, height=44,
            border_radius=12,
            alignment=ft.Alignment.CENTER,
            tooltip=tooltip_text,
            scale=1.0,
            animate_scale=ft.Animation(90, ft.AnimationCurve.EASE_OUT),
            content=ft.Icon(icon_name, size=22, color="#FFFFFF"),
        )
        return make_pressable(inner, on_tap, 0.97), inner
    
    def get_border_color(accent_hex: str) -> str:
        hex_color = accent_hex.lstrip("#")
        r = int(hex_color[0:2], 16)
        g = int(hex_color[2:4], 16)
        b = int(hex_color[4:6], 16)
        brightness = (r * 299 + g * 587 + b * 114) / 1000
        if brightness > 128:
            return "#33FFFFFF"
        return "#33FFFFFF"
    
    home_visible = False
    home_carousel_row = ft.Row(spacing=14, scroll=ft.ScrollMode.HIDDEN)

    home_favorites_col = ft.Column(spacing=10)
    home_fav_count = ft.Text(
        "0 tracks",
        size=12,
        color="#8AFFFFFF",
        scale=1.0,
        animate_scale=ft.Animation(180, ft.AnimationCurve.EASE_OUT_CUBIC),
    )
    home_fav_initialized = False
    fav_count_token = 0

    async def pulse_home_fav_count():
        nonlocal fav_count_token
        fav_count_token += 1
        tok = fav_count_token
        home_fav_count.scale = 1.18
        try:
            home_fav_count.update()
        except Exception:
            pass
        await asyncio.sleep(0.09)
        if fav_count_token == tok:
            home_fav_count.scale = 1.0
            try:
                home_fav_count.update()
            except Exception:
                pass

    home_pulse_blue = ft.Container(
        width=550, height=550, border_radius=225,
        opacity=0.0,
        offset=ft.Offset(-0.22, -0.25),
        scale=1.0,
        animate_opacity=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        animate_offset=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        animate_scale=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        gradient=ft.RadialGradient(
            center=ft.Alignment.CENTER,
            radius=0.48,
            stops=[0.0, 0.35, 0.75, 1.0],
            colors=["#992595DB", "#552595DB", "#1F2595DB", "#002595DB"],
        ),
    )

    home_pulse_cyan = ft.Container(
        width=550, height=550, border_radius=225,
        opacity=0.0,
        offset=ft.Offset(0.25, 0.28),
        scale=1.0,
        animate_opacity=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        animate_offset=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        animate_scale=ft.Animation(50, ft.AnimationCurve.EASE_OUT),
        gradient=ft.RadialGradient(
            center=ft.Alignment.CENTER,
            radius=0.48,
            stops=[0.0, 0.35, 0.75, 1.0],
            colors=["#8868D8FF", "#4868D8FF", "#1A68D8FF", "#0068D8FF"],
        ),
    )

    def make_header_glass_btn(icon_name, tooltip_text: str, on_tap, size: int = 40):
        icon_size = 18 if size <= 36 else 20
        br = 12 if size <= 36 else 14
        inner = ft.Container(
            width=size, height=size,
            border_radius=br,
            bgcolor="#55141820",
            border=ft.Border.all(1, "#38FFFFFF"),
            alignment=ft.Alignment.CENTER,
            tooltip=tooltip_text,
            scale=1.0,
            animate_scale=ft.Animation(90, ft.AnimationCurve.EASE_OUT),
            content=ft.Icon(icon_name, size=icon_size, color="#F2FFFFFF"),
        )
        return make_pressable(inner, on_tap, 0.97)

    refresh_icon_container = ft.Container(
        width=34, height=34,
        border_radius=12,
        bgcolor="#55141820",
        border=ft.Border.all(1, "#38FFFFFF"),
        alignment=ft.Alignment.CENTER,
        tooltip="Refresh",
        scale=1.0,
        animate_scale=ft.Animation(90, ft.AnimationCurve.EASE_OUT),
        animate_rotation=ft.Animation(400, ft.AnimationCurve.EASE_OUT),
        content=ft.Icon(ft.Icons.REFRESH_ROUNDED, size=18, color="#F2FFFFFF"),
    )
    refresh_btn = make_pressable(refresh_icon_container, lambda e: page.run_task(manual_refresh), 0.97)
    
    mini_art = ft.Image(
        src=PLACEHOLDER_IMG,
        width=44, height=44,
        fit=ft.BoxFit.COVER,
        border_radius=12,
        cache_width=110,
    )

    mini_title_a = ft.Text("No Track", size=14, weight=ft.FontWeight.W_700, color="#F5FFFFFF", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
    mini_artist_a = ft.Text("", size=12, color="#8AFFFFFF", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
    mini_title_b = ft.Text("", size=14, weight=ft.FontWeight.W_700, color="#F5FFFFFF", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
    mini_artist_b = ft.Text("", size=12, color="#8AFFFFFF", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)

    mini_text_slot_a = ft.Container(
        left=0, top=0, right=0, bottom=0,
        alignment=ft.Alignment.CENTER_LEFT,
        offset=ft.Offset(0, 0),
        opacity=1.0,
        animate_offset=ft.Animation(220, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(180, ft.AnimationCurve.EASE_OUT),
        content=ft.Column(tight=True, spacing=1, controls=[mini_title_a, mini_artist_a]),
    )

    mini_text_slot_b = ft.Container(
        left=0, top=0, right=0, bottom=0,
        alignment=ft.Alignment.CENTER_LEFT,
        offset=ft.Offset(1.15, 0),
        opacity=0.0,
        animate_offset=ft.Animation(220, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(180, ft.AnimationCurve.EASE_OUT),
        content=ft.Column(tight=True, spacing=1, controls=[mini_title_b, mini_artist_b]),
    )

    mini_text_slot = "A"
    mini_target_texts = ("No Track", "")
    mini_text_initialized = False

    async def set_mini_texts(new_title: str, new_artist: str, instant: bool = False):
        nonlocal mini_text_slot, mini_target_texts, mini_text_initialized
        if (new_title, new_artist) == mini_target_texts:
            return
        if not mini_text_initialized:
            instant = True
            mini_text_initialized = True
        outgoing = mini_text_slot_a if mini_text_slot == "A" else mini_text_slot_b
        incoming = mini_text_slot_b if mini_text_slot == "A" else mini_text_slot_a
        inc_title = mini_title_b if mini_text_slot == "A" else mini_title_a
        inc_artist = mini_artist_b if mini_text_slot == "A" else mini_artist_a

        if instant:
            mini_target_texts = (new_title, new_artist)
            outgoing.animate_offset = None
            outgoing.animate_opacity = None
            incoming.animate_offset = None
            incoming.animate_opacity = None
            inc_title.value = new_title
            inc_artist.value = new_artist
            incoming.offset = ft.Offset(0, 0)
            incoming.opacity = 1.0
            outgoing.offset = ft.Offset(-1.15, 0)
            outgoing.opacity = 0.0
            mini_text_slot = "B" if mini_text_slot == "A" else "A"
            try:
                outgoing.update()
                incoming.update()
            except Exception:
                pass
            outgoing.animate_offset = ft.Animation(220, ft.AnimationCurve.EASE_OUT_CUBIC)
            outgoing.animate_opacity = ft.Animation(180, ft.AnimationCurve.EASE_OUT)
            incoming.animate_offset = ft.Animation(220, ft.AnimationCurve.EASE_OUT_CUBIC)
            incoming.animate_opacity = ft.Animation(180, ft.AnimationCurve.EASE_OUT)
            return

        mini_target_texts = (new_title, new_artist)
        incoming.animate_offset = None
        incoming.animate_opacity = None
        inc_title.value = new_title
        inc_artist.value = new_artist
        incoming.offset = ft.Offset(1.15, 0)
        incoming.opacity = 0.0
        try:
            incoming.update()
        except Exception:
            pass
        await asyncio.sleep(0.016)
        incoming.animate_offset = ft.Animation(220, ft.AnimationCurve.EASE_OUT_CUBIC)
        incoming.animate_opacity = ft.Animation(180, ft.AnimationCurve.EASE_OUT)
        try:
            incoming.update()
        except Exception:
            pass
        await asyncio.sleep(0.016)
        incoming.offset = ft.Offset(0, 0)
        incoming.opacity = 1.0
        try:
            incoming.update()
        except Exception:
            pass
        await asyncio.sleep(0.05)
        outgoing.offset = ft.Offset(-1.15, 0)
        outgoing.opacity = 0.0
        try:
            outgoing.update()
        except Exception:
            pass
        mini_text_slot = "B" if mini_text_slot == "A" else "A"

    mini_play_icon = ft.Icon(ft.Icons.PLAY_ARROW_ROUNDED, size=24, color="#0A0A0A")
    mini_play_btn = ft.Container(
        width=38, height=38,
        border_radius=13,
        bgcolor="#2595DB",
        alignment=ft.Alignment.CENTER,
        on_click=toggle_play,
        content=mini_play_icon,
    )

    mini_player_card = ft.Container(
        padding=ft.Padding.symmetric(horizontal=12, vertical=8),
        border_radius=20,
        bgcolor="#CC12141A",
        border=ft.Border.all(1, "#38FFFFFF"),
        shadow=ft.BoxShadow(blur_radius=22, color="#AA000000", offset=ft.Offset(0, 6)),
        scale=1.0,
        animate_scale=ft.Animation(90, ft.AnimationCurve.EASE_OUT),
        content=ft.Row(
            spacing=12,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[
                mini_art,
                ft.Container(
                    expand=True,
                    height=38,
                    clip_behavior=ft.ClipBehavior.HARD_EDGE,
                    content=ft.Stack(
                        expand=True,
                        alignment=ft.Alignment.CENTER_LEFT,
                        controls=[mini_text_slot_a, mini_text_slot_b],
                    ),
                ),
                mini_play_btn,
                ft.IconButton(
                    icon=ft.Icons.SKIP_NEXT_ROUNDED,
                    icon_size=24,
                    icon_color="#E6FFFFFF",
                    on_click=lambda _: page.run_task(load_track, current_index + 1, should_play, False, 1),
                ),
            ],
        ),
    )

    mini_player_bar = make_pressable(mini_player_card, lambda e: page.run_task(close_home_view), 0.97)

    mini_player_shell = ft.Container(
        scale=0.92,
        opacity=0.0,
        animate_scale=ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(220, ft.AnimationCurve.EASE_OUT),
        content=mini_player_bar,
    )

    def sync_mini_player(update_text=True):
        if not playlist:
            return
        trk = playlist[current_index]
        accent = trk["accent_color"]
        mini_art.src = trk.get("cover_path") or PLACEHOLDER_IMG
        mini_play_btn.bgcolor = accent
        mini_play_icon.icon = ft.Icons.PAUSE_ROUNDED if is_playing else ft.Icons.PLAY_ARROW_ROUNDED
        mini_player_card.border = ft.Border.all(1, f"#55{accent[1:]}")
        if update_text and not is_track_loading:
            if (trk["title"], trk["artist"]) != mini_target_texts:
                page.run_task(set_mini_texts, trk["title"], trk["artist"], False)
        try:
            mini_player_card.update()
        except Exception:
            pass

    async def play_or_return(target_idx: int):
        await close_home_view()
        if target_idx == current_index:
            if not is_playing:
                await toggle_play(None)
        else:
            direction = 1 if target_idx > current_index else -1
            await load_track(target_idx, auto_play=True, direction=direction)

    def open_settings_dialog(e):
        nonlocal left_handed_mode, reactivity_enabled
        accent = playlist[current_index]["accent_color"] if playlist else "#2595DB"

        def on_toggle_handed(ev):
            nonlocal left_handed_mode
            left_handed_mode = ev.control.value
            prefs["left_handed"] = left_handed_mode
            save_prefs()
            apply_thumb_dock_side()
            thumb_dock.update()

        def on_toggle_reactivity(ev):
            nonlocal reactivity_enabled
            reactivity_enabled = ev.control.value
            prefs["reactivity"] = reactivity_enabled
            save_prefs()
            if not reactivity_enabled:
                c_center.scale = 1.0
                c_center.rotate = ft.Rotate(0.0)
                c_center.offset = ft.Offset(0, 0)
                glow_orb_blue.opacity = 0.0
                glow_orb_cyan.opacity = 0.0
                home_pulse_blue.opacity = 0.0
                home_pulse_cyan.opacity = 0.0
                page.update()

        def on_change_folder(ev):
            page.pop_dialog()
            page.run_task(pick_folder)

        settings_sheet = ft.BottomSheet(
            bgcolor="#F2101216",
            show_drag_handle=True,
            content=ft.Container(
                padding=ft.Padding.only(left=20, right=20, top=4, bottom=24),
                content=ft.Column(
                    tight=True,
                    spacing=14,
                    controls=[
                        ft.Text("Preferences & Credits", size=18, weight=ft.FontWeight.W_800, color=accent),
                        ft.Container(
                            padding=12,
                            border_radius=14,
                            bgcolor="#0DFFFFFF",
                            border=ft.Border.all(1, f"#33{accent[1:]}"),
                            content=ft.Column(
                                spacing=8,
                                controls=[
                                    ft.Row(
                                        spacing=8,
                                        controls=[
                                            ft.Icon(ft.Icons.FOLDER_ROUNDED, size=18, color=accent),
                                            ft.Text("Папка с музыкой", size=13, weight=ft.FontWeight.W_700, color="#F5FFFFFF"),
                                        ],
                                    ),
                                    ft.Text(
                                        music_path or "не выбрана",
                                        size=11,
                                        color="#8AFFFFFF",
                                        max_lines=2,
                                        overflow=ft.TextOverflow.ELLIPSIS,
                                    ),
                                    ft.FilledButton(
                                        "Сменить папку",
                                        icon=ft.Icons.DRIVE_FOLDER_UPLOAD_ROUNDED,
                                        bgcolor=accent,
                                        on_click=on_change_folder,
                                    ),
                                ],
                            ),
                        ),
                        ft.Switch(label="Left-handed thumb dock", value=left_handed_mode, active_color=accent, on_change=on_toggle_handed),
                        ft.Switch(label="Vocal/bass cover shake & bottom glow", value=reactivity_enabled, active_color=accent, on_change=on_toggle_reactivity),
                        ft.Divider(height=1, color="#1FFFFFFF"),
                        ft.Container(
                            padding=12,
                            border_radius=14,
                            bgcolor="#0DFFFFFF",
                            border=ft.Border.all(1, "#14FFFFFF"),
                            content=ft.Column(
                                spacing=4,
                                controls=[
                                    ft.Text("• Synced Lyrics: LRCLIB (lrclib.net) & local .lrc files", size=12, color="#B3FFFFFF"),
                                    ft.Text("• Cover Art Fallback: iTunes & Deezer Search APIs", size=12, color="#B3FFFFFF"),
                                    ft.Text("• Built with Python, Flet, Mutagen, Pillow & Miniaudio", size=12, color="#8AFFFFFF"),
                                ],
                            ),
                        ),
                    ],
                ),
            ),
        )
        page.show_dialog(settings_sheet)

    def build_skeleton_card(width: int, height: int, radius: int = 20):
        return ft.Container(
            width=width, height=height,
            border_radius=radius,
            bgcolor="#14FFFFFF",
            border=ft.Border.all(1, "#1FFFFFFF"),
            padding=14,
            alignment=ft.Alignment.BOTTOM_LEFT,
            content=ft.Column(
                tight=True,
                spacing=6,
                controls=[
                    ft.Container(width=width * 0.65, height=14, border_radius=7, bgcolor="#24FFFFFF"),
                    ft.Container(width=width * 0.42, height=10, border_radius=5, bgcolor="#18FFFFFF"),
                ],
            ),
        )

    def build_skeleton_tile():
        return ft.Container(
            padding=ft.Padding.symmetric(horizontal=12, vertical=10),
            border_radius=16,
            bgcolor="#10FFFFFF",
            border=ft.Border.all(1, "#18FFFFFF"),
            content=ft.Row(
                spacing=12,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Container(width=48, height=48, border_radius=12, bgcolor="#1EFFFFFF"),
                    ft.Column(
                        expand=True,
                        spacing=6,
                        controls=[
                            ft.Container(width=140, height=13, border_radius=6, bgcolor="#22FFFFFF"),
                            ft.Container(width=90, height=10, border_radius=5, bgcolor="#16FFFFFF"),
                        ],
                    ),
                    ft.Container(width=22, height=22, border_radius=11, bgcolor="#18FFFFFF"),
                ],
            ),
        )

    def refresh_home_view():
        nonlocal home_fav_initialized
        accent = playlist[current_index]["accent_color"] if playlist else "#2595DB"
        folder_pick_block.visible = not playlist
        sync_mini_player(update_text=True)
        carousel_cards = []
        for idx, trk in enumerate(playlist):
            is_cur = (idx == current_index)
            async def _select_card(ev, target_idx=idx):
                await play_or_return(target_idx)
            card = ft.Container(
                width=205, height=240,
                border_radius=22,
                border=ft.Border.all(1, "#1FFFFFFF"),
                clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
                shadow=ft.BoxShadow(
                    blur_radius=8,
                    color=f"#22{accent[1:]}" if is_cur else "#22000000",
                    offset=ft.Offset(0, 2),
                ),
                scale=1.0,
                animate_scale=ft.Animation(90, ft.AnimationCurve.EASE_OUT),
                content=ft.Stack(
                    fit=ft.StackFit.EXPAND,
                    clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
                    controls=[
                        ft.Image(
                            src=trk.get("cover_path") or PLACEHOLDER_IMG,
                            fit=ft.BoxFit.COVER,
                            border_radius=22,
                            cache_width=260,
                            expand=True,
                        ),
                        ft.Container(
                            border_radius=22,
                            expand=True,
                            gradient=ft.LinearGradient(
                                begin=ft.Alignment.TOP_CENTER,
                                end=ft.Alignment.BOTTOM_CENTER,
                                stops=[0.0, 0.55, 1.0],
                                colors=["#00000000", "#44000000", "#FF08090C"],
                            ),
                        ),
                        ft.Container(
                            padding=14,
                            alignment=ft.Alignment.BOTTOM_LEFT,
                            content=ft.Column(
                                tight=True,
                                spacing=2,
                                controls=[
                                    ft.Text(trk["title"], size=23, weight=ft.FontWeight.W_800, color="#FFFFFFFF", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                                    ft.Text(trk["artist"], size=11, color="#B3FFFFFF", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                                ],
                            ),
                        ),
                    ],
                ),
            )
            carousel_cards.append(make_pressable(card, _select_card, 0.97))
        home_carousel_row.controls = carousel_cards
        fav_tracks = [(i, t) for i, t in enumerate(playlist) if t["path"] in favorites]
        new_fav_text = f"{len(fav_tracks)} liked"
        if home_fav_count.value != new_fav_text:
            home_fav_count.value = new_fav_text
            if home_fav_initialized:
                page.run_task(pulse_home_fav_count)
            else:
                home_fav_initialized = True
        if not fav_tracks:
            home_favorites_col.controls = [
                ft.Container(
                    padding=18,
                    border_radius=16,
                    bgcolor="#10FFFFFF",
                    border=ft.Border.all(1, "#1AFFFFFF"),
                    alignment=ft.Alignment.CENTER,
                    content=ft.Text("No favorites yet вЂ” tap the heart on any song to pin it here.", size=12, color="#8AFFFFFF", text_align=ft.TextAlign.CENTER),
                )
            ]
        else:
            tiles = []
            for idx, trk in fav_tracks:
                async def _play_fav(ev, target_idx=idx):
                    await play_or_return(target_idx)
                tile = ft.Container(
                    padding=ft.Padding.symmetric(horizontal=12, vertical=10),
                    border_radius=16,
                    bgcolor="#12FFFFFF",
                    border=ft.Border.all(1, "#1FFFFFFF"),
                    scale=1.0,
                    animate_scale=ft.Animation(90, ft.AnimationCurve.EASE_OUT),
                    content=ft.Row(
                        spacing=12,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[
                            ft.Image(src=trk.get("cover_path") or PLACEHOLDER_IMG, width=48, height=48, fit=ft.BoxFit.COVER, border_radius=12, cache_width=110),
                            ft.Column(
                                expand=True,
                                spacing=2,
                                controls=[
                                    ft.Text(trk["title"], size=14, weight=ft.FontWeight.W_700, color="#F5FFFFFF", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                                    ft.Text(trk["artist"], size=12, color="#8AFFFFFF", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                                ],
                            ),
                            ft.Icon(ft.Icons.PLAY_ARROW_ROUNDED, size=25, color="#2595DB"),
                        ],
                    ),
                )
                tiles.append(make_pressable(tile, _play_fav, 0.97))
            home_favorites_col.controls = tiles

    refresh_busy = False
    refresh_spin_angle = 0.0

    async def _spin_refresh_icon():
        nonlocal refresh_spin_angle
        start = refresh_spin_angle
        refresh_icon_container.animate_rotation = None
        steps = 24
        for i in range(1, steps + 1):
            t = i / steps
            eased = 1 - (1 - t) ** 3
            refresh_icon_container.rotate = ft.Rotate(start + 6.283185307179586 * eased)
            try:
                refresh_icon_container.update()
            except Exception:
                pass
            await asyncio.sleep(0.016)
        refresh_spin_angle = start + 6.283185307179586

    async def manual_refresh(e=None):
        nonlocal refresh_busy, playlist, current_index
        if refresh_busy:
            return
        refresh_busy = True
        page.run_task(_spin_refresh_icon)
        home_carousel_row.controls = [build_skeleton_card(205, 240, 22) for _ in range(3)]
        home_favorites_col.controls = [build_skeleton_tile() for _ in range(3)]
        home_screen_layer.update()
        await asyncio.sleep(0.1)
        try:
            accent = playlist[current_index]["accent_color"] if playlist else "#2595DB"
            if music_path and Path(music_path).exists():
                if not is_desktop:
                    await ensure_android_audio_permission()
                old_path = playlist[current_index]["path"] if playlist else None
                try:
                    new_playlist = await asyncio.to_thread(scan_library, music_path)
                except Exception as ex:
                    show_toast(f"uh oh stinky error {str(ex)[:50]}", ft.Icons.ERROR_OUTLINE_ROUNDED, "#FF6B6B")
                    return
                if new_playlist:
                    playlist = new_playlist
                    if old_path:
                        for i, t in enumerate(playlist):
                            if t["path"] == old_path:
                                current_index = i
                                break
                        else:
                            current_index = min(current_index, len(playlist) - 1)
                    else:
                        current_index = 0
                        page.run_task(load_track, 0, False, True)
                    page.run_task(background_cover_fetcher)
                    show_toast(f"refreshed: {len(playlist)} sigma tracks", ft.Icons.REFRESH_ROUNDED, accent)
                else:
                    show_toast("u have nothinn", ft.Icons.MUSIC_OFF_ROUNDED, "#FFB84D")
            refresh_home_view()
            home_screen_layer.update()
        finally:
            refresh_busy = False

    folder_pick_block = ft.Container(
        visible=not playlist,
        alignment=ft.Alignment.CENTER,
        padding=20,
        content=ft.FilledButton(
            "Выбрать папку с музыкой",
            icon=ft.Icons.FOLDER_OPEN_ROUNDED,
            bgcolor="#2595DB",
            on_click=pick_folder,
        ),
    )
    #a
    home_screen_layer = ft.Stack(
        expand=True,
        fit=ft.StackFit.EXPAND,
        visible=False,
        opacity=0.0,
        animate_opacity=ft.Animation(240, ft.AnimationCurve.EASE_OUT),
        controls=[
            ft.Container(expand=True, bgcolor="#B808090C", blur=ft.Blur(26, 26, ft.BlurTileMode.CLAMP)),
            ft.Container(
                expand=True,
                clip_behavior=ft.ClipBehavior.HARD_EDGE,
                alignment=ft.Alignment.CENTER,
                content=ft.Stack(alignment=ft.Alignment.CENTER, controls=[home_pulse_blue, home_pulse_cyan]),
            ),
            ft.SafeArea(
                expand=True,
                content=ft.Container(
                    padding=ft.Padding.only(top=12, bottom=14),
                    content=ft.Column(
                        spacing=8,
                        controls=[
                            ft.Container(
                                padding=ft.Padding.only(left=20, right=20),
                                content=ft.Row(
                                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                    controls=[
                                        ft.Column(
                                            spacing=0,
                                            controls=[
                                                ft.Text("Soundcious", size=30, weight=ft.FontWeight.W_800, color="#F5FFFFFF"),
                                                ft.Text("Your Library", size=12, color="#99FFFFFF"),
                                            ],
                                        ),
                                        ft.Row(
                                            spacing=8,
                                            vertical_alignment=ft.CrossAxisAlignment.START,
                                            controls=[
                                                refresh_btn,
                                                make_header_glass_btn(ft.Icons.TUNE_ROUNDED, "Preferences & Credits", open_settings_dialog, 34),
                                                make_header_glass_btn(ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED, "Back to Player", lambda _: page.run_task(close_home_view), 44),
                                            ],
                                        ),
                                    ],
                                ),
                            ),
                            ft.Container(
                                height=245,
                                margin=ft.Margin.only(top=11, bottom=9),
                                content=home_carousel_row,
                            ),
                            ft.Container(
                                padding=ft.Padding.only(left=20, right=20),
                                content=ft.Column(
                                    spacing=8,
                                    controls=[
                                        folder_pick_block,
                                        ft.Row(
                                            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                            controls=[
                                                ft.Row(
                                                    spacing=6,
                                                    controls=[
                                                        ft.Icon(ft.Icons.FAVORITE_ROUNDED, size=18, color="#2595DB"),
                                                        ft.Text("Favorites", size=17, weight=ft.FontWeight.W_800, color="#F5FFFFFF"),
                                                    ],
                                                ),
                                                home_fav_count,
                                            ],
                                        ),
                                    ],
                                ),
                            ),
                            ft.Container(
                                expand=True,
                                padding=ft.Padding.only(left=20, right=20),
                                content=ft.Column(
                                    expand=True,
                                    spacing=0,
                                    controls=[
                                        ft.ShaderMask(
                                            expand=True,
                                            blend_mode=ft.BlendMode.DST_IN,
                                            shader=ft.LinearGradient(
                                                begin=ft.Alignment.TOP_CENTER,
                                                end=ft.Alignment.BOTTOM_CENTER,
                                                colors=[
                                                    ft.Colors.TRANSPARENT,
                                                    ft.Colors.BLACK,
                                                    ft.Colors.BLACK,
                                                    ft.Colors.TRANSPARENT,
                                                ],
                                                stops=[0.0, 0.06, 0.86, 1.0],
                                            ),
                                            content=ft.Column(
                                                expand=True,
                                                scroll=ft.ScrollMode.HIDDEN,
                                                controls=[home_favorites_col],
                                            ),
                                        ),
                                        mini_player_shell,
                                    ],
                                ),
                            ),
                        ],
                    ),
                ),
            ),
        ],
    )

    async def open_home_view(e=None):
        nonlocal home_visible, cold_start
        sync_mini_player(update_text=True)
        home_carousel_row.controls = [build_skeleton_card(205, 240, 22) for _ in range(3)]
        home_favorites_col.controls = [build_skeleton_tile() for _ in range(3)]
        home_visible = True
        home_screen_layer.visible = True
        if is_playing and reactivity_enabled:
            home_pulse_blue.opacity = 0.55
            home_pulse_cyan.opacity = 0.50
        home_screen_layer.update()
        await asyncio.sleep(0.016)
        home_screen_layer.opacity = 1.0
        mini_player_shell.opacity = 1.0
        mini_player_shell.scale = 1.0
        home_screen_layer.update()
        
        delay = 0.7 if cold_start else 0.16
        cold_start = False
        
        await asyncio.sleep(delay)
        refresh_home_view()
        home_screen_layer.update()

    async def close_home_view(e=None):
        nonlocal home_visible
        home_visible = False
        mini_player_shell.opacity = 0.0
        mini_player_shell.scale = 0.92
        home_screen_layer.opacity = 0.0
        home_screen_layer.update()
        await asyncio.sleep(0.24)
        if not home_visible:
            home_screen_layer.visible = False
            home_pulse_blue.opacity = 0.0
            home_pulse_cyan.opacity = 0.0
            home_carousel_row.controls.clear()
            home_favorites_col.controls.clear()
            home_screen_layer.update()

    # ===== FULL LYRICS VIEW =====
    full_lyrics_visible = False
    full_lyrics_lines: list[ft.Container] = []
    full_lyrics_texts: list[ft.Text] = []
    full_lyrics_active_idx = -1
    full_lyrics_scrolled_idx = -1
    full_lyrics_last_user_scroll = 0.0
    full_lyrics_programmatic_until = 0.0
    FULL_LYRIC_BASE_SIZE = 21.0
    FULL_LYRIC_ACTIVE_MAX_SIZE = 22.5   # было 22.5 — 7% рост реже пересекает границу переноса
    FULL_LYRIC_LINE_H = 44  # fallback only

    full_lyrics_subtitle = ft.Text(
        "",
        size=12,
        color="#99FFFFFF",
        max_lines=1,
        overflow=ft.TextOverflow.ELLIPSIS,
    )

    def on_full_lyrics_scroll(e=None):
        nonlocal full_lyrics_last_user_scroll, full_lyrics_scrolled_idx
        if time.perf_counter() < full_lyrics_programmatic_until:
            return
        full_lyrics_last_user_scroll = time.perf_counter()
        full_lyrics_scrolled_idx = -1  # force absolute scroll next time

    full_lyrics_list = ft.Column(
        spacing=10,
        controls=[],
        scroll=ft.ScrollMode.HIDDEN,
        on_scroll=on_full_lyrics_scroll,
        expand=True,
    )
    full_lyrics_list_wrap = ft.Container(
        expand=True,
        padding=ft.Padding.symmetric(horizontal=4, vertical=10),
        content=full_lyrics_list,
    )

    # ===== FULL LYRICS VINYL =====
    VINYL_SIZE = 500
    VINYL_COVER_SIZE = 150

    vinyl_inner_cover = ft.Image(
        src=PLACEHOLDER_IMG,
        width=VINYL_COVER_SIZE,
        height=VINYL_COVER_SIZE,
        fit=ft.BoxFit.COVER,
        border_radius=VINYL_COVER_SIZE // 2,
        cache_width=300,
    )

    vinyl_cover_overlay = ft.Container(
        width=VINYL_COVER_SIZE,
        height=VINYL_COVER_SIZE,
        border_radius=VINYL_COVER_SIZE // 2,
        bgcolor="#BF000000",   # затемнение обложки (~75% чёрного)
    )

    vinyl_spindle = ft.Container(
        width=16,
        height=16,
        border_radius=8,
        bgcolor="#040404",
        border=ft.Border.all(2, "#30FFFFFF"),
    )

    def _vinyl_ring(inset, alpha):
        size = VINYL_SIZE - inset
        return ft.Container(
            width=size,
            height=size,
            border_radius=size // 2,
            border=ft.Border.all(1, f"#{alpha}FFFFFF"),
        )

    vinyl_sheen = ft.Container(
        width=VINYL_SIZE,
        height=VINYL_SIZE,
        border_radius=VINYL_SIZE // 2,
        gradient=ft.LinearGradient(
            begin=ft.Alignment.TOP_LEFT,
            end=ft.Alignment.BOTTOM_RIGHT,
            stops=[0.0, 0.40, 0.47, 0.53, 0.60, 1.0],
            colors=["#00FFFFFF", "#00FFFFFF", "#14FFFFFF", "#1EFFFFFF", "#00FFFFFF", "#00FFFFFF"],
        ),
    )

    vinyl_disc = ft.Container(
        width=VINYL_SIZE,
        height=VINYL_SIZE,
        border_radius=VINYL_SIZE // 2,
        bgcolor="#0B0B10",
        border=ft.Border.all(2, "#2CFFFFFF"),
        shadow=ft.BoxShadow(blur_radius=56, color="#EE000000", offset=ft.Offset(-12, 14)),
        alignment=ft.Alignment.CENTER,
        rotate=ft.Rotate(0.0),
        gradient=ft.RadialGradient(
            center=ft.Alignment.CENTER,
            radius=0.52,
            stops=[0.0, 0.26, 0.30, 0.34, 0.58, 0.62, 0.92, 1.0],
            colors=["#050507", "#050507", "#1A1A20", "#06060A", "#06060A", "#14141A", "#050508", "#020203"],
        ),
        content=ft.Stack(
            alignment=ft.Alignment.CENTER,
            controls=[
                _vinyl_ring(44, "20"),
                _vinyl_ring(90, "18"),
                _vinyl_ring(140, "16"),
                _vinyl_ring(196, "14"),
                _vinyl_ring(250, "12"),
                ft.Container(
                    width=VINYL_COVER_SIZE + 28,
                    height=VINYL_COVER_SIZE + 28,
                    border_radius=(VINYL_COVER_SIZE + 28) // 2,
                    bgcolor="#06060A",
                    border=ft.Border.all(2, "#36FFFFFF"),
                    alignment=ft.Alignment.CENTER,
                    content=ft.Stack(
                        alignment=ft.Alignment.CENTER,
                        controls=[vinyl_inner_cover, vinyl_cover_overlay],
                    ),
                ),
                vinyl_sheen,
                vinyl_spindle,
            ],
        ),
    )

    vinyl_layer = ft.Container(
        right=-150,
        top=150,
        opacity=0.96,
        content=vinyl_disc,
    )

    lyrics_bg_pulse = ft.Container(
        expand=True,
        opacity=0.0,
        ignore_interactions=True,
        gradient=ft.RadialGradient(
            center=ft.Alignment.CENTER,
            radius=1.1,
            stops=[0.0, 0.45, 1.0],
            colors=["#CCFFFFFF", "#55FFFFFF", "#00FFFFFF"],
        ),
    )

    vinyl_angle = 0.0

    async def vinyl_rotation_loop():
        nonlocal vinyl_angle
        while True:
            await asyncio.sleep(0.033)
            if not full_lyrics_visible or not is_playing:
                continue
            target_top = max(0, ((page.height or 800) - VINYL_SIZE) // 2)
            if vinyl_layer.top != target_top:
                vinyl_layer.top = target_top
                try:
                    vinyl_layer.update()
                except Exception:
                    pass
            vinyl_angle += 0.028
            if vinyl_angle > 2 * math.pi:
                vinyl_angle -= 2 * math.pi
            vinyl_disc.rotate = ft.Rotate(vinyl_angle)
            try:
                vinyl_disc.update()
            except Exception:
                pass

    page.run_task(vinyl_rotation_loop)

    def _full_lyric_line_duration(i: int) -> int:
        if 0 <= i < len(synced_lyrics):
            if i + 1 < len(synced_lyrics):
                dur = synced_lyrics[i + 1][0] - synced_lyrics[i][0]
                return max(700, min(dur, 12000))
        return 4000

    def _dim_full_lyric_line(i: int, animated: bool = True):
        if not (0 <= i < len(full_lyrics_texts)):
            return
        t = full_lyrics_texts[i]
        t.size = FULL_LYRIC_BASE_SIZE
        t.animate_opacity = ft.Animation(240, ft.AnimationCurve.EASE_OUT) if animated else None
        t.opacity = 0.42
        try:
            t.update()
        except Exception:
            pass

    async def _animate_line_size(i: int, target_text: ft.Text):
        if full_lyrics_active_idx != i:
            return
        dur_ms = _full_lyric_line_duration(i)
        dur_s = max(0.7, dur_ms / 1000.0)
        start_size = FULL_LYRIC_BASE_SIZE
        end_size = FULL_LYRIC_ACTIVE_MAX_SIZE
        start_t = time.perf_counter()
        norm = 1.0 - 2.0 ** (-10.0)  # normalize so p=1 lands exactly at 1.0
        while True:
            if full_lyrics_active_idx != i or not full_lyrics_visible:
                return
            elapsed = time.perf_counter() - start_t
            if elapsed >= dur_s:
                target_text.size = end_size
                try:
                    target_text.update()
                except Exception:
                    pass
                return
            p = elapsed / dur_s
            eased = (1.0 - 2.0 ** (-10.0 * p)) / norm  # Expo ease-out: instant-ish start, long tail
            target_text.size = start_size + (end_size - start_size) * eased
            try:
                target_text.update()
            except Exception:
                pass
            await asyncio.sleep(0.025)

    async def activate_full_lyric_line(i: int):
        nonlocal full_lyrics_active_idx
        if not (0 <= i < len(full_lyrics_texts)):
            return
        if full_lyrics_active_idx == i:
            return
        prev = full_lyrics_active_idx
        full_lyrics_active_idx = i
        if 0 <= prev < len(full_lyrics_texts):
            _dim_full_lyric_line(prev, animated=True)
        t = full_lyrics_texts[i]
        t.size = FULL_LYRIC_BASE_SIZE
        t.animate_opacity = ft.Animation(240, ft.AnimationCurve.EASE_OUT)
        t.opacity = 1.0
        try:
            t.update()
        except Exception:
            pass
        page.run_task(_animate_line_size, i, t)

    def _normalize_lyric_color(hex_str: str) -> str:
        try:
            if not hex_str:
                return "#FFFFFFFF"
            h = hex_str.lstrip("#")
            if len(h) < 6:
                return "#FFFFFFFF"
            r = int(h[0:2], 16)
            g = int(h[2:4], 16)
            b = int(h[4:6], 16)
        except Exception:
            return "#FFFFFFFF"
        lum = (0.299 * r + 0.587 * g + 0.114 * b) / 255.0
        if lum < 0.08:
            return "#FFFFFFFF"
        target = 0.80
        if lum >= target:
            return f"#FF{r:02X}{g:02X}{b:02X}"
        t = (target - lum) / (1.0 - lum)
        nr = int(round(r + (255 - r) * t))
        ng = int(round(g + (255 - g) * t))
        nb = int(round(b + (255 - b) * t))
        return f"#FF{nr:02X}{ng:02X}{nb:02X}"
    
    def build_full_lyrics_lines():
        nonlocal full_lyrics_active_idx, full_lyrics_scrolled_idx
        full_lyrics_lines.clear()
        full_lyrics_texts.clear()
        full_lyrics_list.controls.clear()
        full_lyrics_active_idx = -1
        full_lyrics_scrolled_idx = -1
        if not synced_lyrics:
            full_lyrics_list.controls.append(
                ft.Container(
                    padding=ft.Padding.symmetric(vertical=24),
                    alignment=ft.Alignment.CENTER,
                    content=ft.Text(
                        "no lyrics yet brochacho",
                        size=14,
                        color="#8AFFFFFF",
                        text_align=ft.TextAlign.CENTER,
                    ),
                )
            )
            return
        accent_raw = "#FFFFFFFF"
        if playlist:
            accent_raw = playlist[current_index].get("accent_color") or "#FFFFFFFF"
        lyric_color = _normalize_lyric_color(accent_raw)

        for i, (ts_ms, text) in enumerate(synced_lyrics):
            t = ft.Text(
                value=text or "•••",
                size=FULL_LYRIC_BASE_SIZE,
                weight=ft.FontWeight.W_700,
                color=lyric_color,
                text_align=ft.TextAlign.LEFT,
                opacity=0.42,
                animate_opacity=ft.Animation(240, ft.AnimationCurve.EASE_OUT),
            )
            c = ft.Container(
                key=ft.ScrollKey(f"full_lyric_{i}"),
                padding=ft.Padding.symmetric(horizontal=4, vertical=4),
                content=t,
            )
            full_lyrics_lines.append(c)
            full_lyrics_texts.append(t)
            full_lyrics_list.controls.append(c)

    async def _correct_scroll_to_active(animated: bool = True):
        nonlocal full_lyrics_programmatic_until, full_lyrics_scrolled_idx
        if not full_lyrics_visible:
            return
        if not (0 <= current_lyric_idx < len(full_lyrics_lines)):
            return
        now = time.perf_counter()
        if full_lyrics_last_user_scroll and (now - full_lyrics_last_user_scroll) < 3.0:
            return
        if full_lyrics_scrolled_idx == current_lyric_idx:
            return  # уже спозиционировано, не дёргаем
        anchor_idx = max(0, current_lyric_idx - 1)  # 1 строка контекста сверху
        dur = 360 if animated else 0
        full_lyrics_programmatic_until = now + (dur / 1000.0) + 0.8
        try:
            res = full_lyrics_list.scroll_to(
                scroll_key=full_lyrics_lines[anchor_idx].key,
                duration=dur,
                curve=ft.AnimationCurve.EASE_OUT_QUINT,
            )
            if asyncio.iscoroutine(res):
                await res
            full_lyrics_scrolled_idx = current_lyric_idx
        except Exception:
            pass

    async def update_full_lyrics_highlight(scroll: bool = True):
        nonlocal full_lyrics_active_idx
        if not full_lyrics_texts:
            return
        if 0 <= current_lyric_idx < len(full_lyrics_texts):
            await activate_full_lyric_line(current_lyric_idx)
            if scroll:
                await _correct_scroll_to_active(animated=True)
        else:
            prev = full_lyrics_active_idx
            full_lyrics_active_idx = -1
            if 0 <= prev < len(full_lyrics_texts):
                _dim_full_lyric_line(prev, animated=True)

    async def _sync_full_lyrics_highlight():
        if full_lyrics_visible:
            await update_full_lyrics_highlight(scroll=True)

    full_lyrics_layer = ft.Stack(
        expand=True,
        fit=ft.StackFit.EXPAND,
        visible=False,
        opacity=0.0,
        animate_opacity=ft.Animation(240, ft.AnimationCurve.EASE_OUT),
        controls=[
            ft.Container(expand=True, bgcolor="#CC08090C", blur=ft.Blur(26, 26, ft.BlurTileMode.CLAMP)),
            vinyl_layer,
            lyrics_bg_pulse,
            ft.SafeArea(
                expand=True,
                content=ft.Container(
                    padding=ft.Padding.only(left=20, right=20, top=12, bottom=14),
                    content=ft.Column(
                        spacing=12,
                        controls=[
                            ft.Row(
                                spacing=12,
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                controls=[
                                    ft.Column(
                                        expand=True,
                                        spacing=0,
                                        controls=[
                                            ft.Text("Lyrics", size=26, weight=ft.FontWeight.W_800, color="#F5FFFFFF"),
                                            full_lyrics_subtitle,
                                        ],
                                    ),
                                    make_header_glass_btn(ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED, "Back", lambda _: page.run_task(close_full_lyrics), 44),
                                ],
                            ),
                            full_lyrics_list_wrap,
                        ],
                    ),
                ),
            ),
        ],
    )

    async def open_full_lyrics(e=None):
        nonlocal full_lyrics_visible, full_lyrics_last_user_scroll, full_lyrics_programmatic_until, sm_lyrics_bg_op        
        if not playlist or not synced_lyrics:
            return
        trk = playlist[current_index]
        full_lyrics_subtitle.value = f"{trk['title']} by {trk['artist']}"
        full_lyrics_last_user_scroll = 0.0
        full_lyrics_programmatic_until = 0.0
        build_full_lyrics_lines()
        full_lyrics_visible = True
        full_lyrics_layer.visible = True
        full_lyrics_layer.update()
        sm_lyrics_bg_op = 0.0
        
        lyrics_bg_pulse.opacity = 0.0
        try:
            lyrics_bg_pulse.update()
        except Exception:
            pass
        await asyncio.sleep(0.016)
        full_lyrics_layer.opacity = 1.0
        full_lyrics_layer.update()
        await asyncio.sleep(0.18)
        if 0 <= current_lyric_idx < len(full_lyrics_texts):
            await activate_full_lyric_line(current_lyric_idx)
        await _correct_scroll_to_active(animated=False)

    async def close_full_lyrics(e=None):
        nonlocal full_lyrics_visible
        full_lyrics_visible = False
        full_lyrics_layer.opacity = 0.0
        full_lyrics_layer.update()
        await asyncio.sleep(0.24)
        if not full_lyrics_visible:
            full_lyrics_layer.visible = False
            full_lyrics_list.controls.clear()
            full_lyrics_lines.clear()
            full_lyrics_texts.clear()
            full_lyrics_layer.update()

    def on_header_tap(e=None):
        if not lyrics_mode:
            return
        if not synced_lyrics:
            show_toast("lyrics not ready brochacho", ft.Icons.LYRICS_ROUNDED, "#FFB84D")
            return
        page.run_task(open_full_lyrics)

    async def full_lyrics_autoscroll_loop():
        # reactive: re-measure every 350ms, correct if active line drifted from target
        while True:
            await asyncio.sleep(0.35)
            if not full_lyrics_visible or not synced_lyrics:
                continue
            if full_lyrics_last_user_scroll and (time.perf_counter() - full_lyrics_last_user_scroll) < 3.0:
                continue
            await _correct_scroll_to_active(animated=True)

    page.run_task(full_lyrics_autoscroll_loop)

    def open_queue_sheet(e):
        if not playlist:
            show_toast("i have nothiin", ft.Icons.QUEUE_MUSIC_ROUNDED, "#2595DB")
            return
        active_accent = playlist[current_index]["accent_color"]
        queue_items = []
        for idx, trk in enumerate(playlist):
            is_current = (idx == current_index)
            thumb_src = trk.get("cover_path") or PLACEHOLDER_IMG
            async def _pick_track(ev, target_idx=idx):
                page.pop_dialog()
                if target_idx == current_index:
                    if not is_playing:
                        await toggle_play(None)
                else:
                    direction = 1 if target_idx > current_index else -1
                    await load_track(target_idx, auto_play=True, direction=direction)
            item = ft.Container(
                padding=ft.Padding.symmetric(horizontal=12, vertical=8),
                border_radius=14,
                bgcolor=f"#22{active_accent[1:]}" if is_current else "#0DFFFFFF",
                border=ft.Border.all(1, f"#55{active_accent[1:]}" if is_current else "#14FFFFFF"),
                scale=1.0,
                animate_scale=ft.Animation(90, ft.AnimationCurve.EASE_OUT),
                content=ft.Row(
                    spacing=12,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.Image(src=thumb_src, width=44, height=44, fit=ft.BoxFit.COVER, border_radius=10, cache_width=88),
                        ft.Column(
                            expand=True,
                            spacing=2,
                            controls=[
                                ft.Text(trk["title"], size=14, weight=ft.FontWeight.W_700 if is_current else ft.FontWeight.W_600, color=active_accent if is_current else "#F2FFFFFF", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                                ft.Text(trk["artist"], size=12, color="#8AFFFFFF", max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                            ],
                        ),
                        ft.Icon(ft.Icons.GRAPHIC_EQ_ROUNDED if is_current else ft.Icons.PLAY_ARROW_ROUNDED, size=20, color=active_accent if is_current else "#66FFFFFF"),
                    ],
                ),
            )
            queue_items.append(make_pressable(item, _pick_track, 0.97))
        queue_sheet = ft.BottomSheet(
            bgcolor="#F0101216",
            show_drag_handle=True,
            content=ft.Container(
                height=440,
                padding=ft.Padding.only(left=20, right=20, top=4, bottom=16),
                content=ft.Column(
                    spacing=10,
                    controls=[
                        ft.Row(
                            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                            controls=[
                                ft.Text("Up Next", size=18, weight=ft.FontWeight.W_800, color="#F5FFFFFF"),
                                ft.Text(f"{len(playlist)} tracks", size=12, color="#8AFFFFFF"),
                            ],
                        ),
                        ft.Column(expand=True, scroll=ft.ScrollMode.HIDDEN, spacing=8, controls=queue_items),
                    ],
                ),
            ),
        )
        page.show_dialog(queue_sheet)

    queue_glass_btn, queue_glass_inner = make_thumb_btn(ft.Icons.QUEUE_MUSIC_ROUNDED, "Queue", open_queue_sheet)
    home_glass_btn, home_glass_inner = make_thumb_btn(ft.Icons.HOME_ROUNDED, "Home", open_home_view)

    thumb_dock = ft.Container(
        right=14, top=265 + 18,
        padding=ft.Padding.symmetric(horizontal=1, vertical=5),
        border_radius=24,
        bgcolor="#1A000000",
        border=ft.Border.all(1, "#1AFFFFFF"),
        blur=ft.Blur(6, 6, ft.BlurTileMode.CLAMP),
        shadow=ft.BoxShadow(blur_radius=10, color="#44000000", offset=ft.Offset(0, 3)),
        content=ft.Column(spacing=4, controls=[queue_glass_btn, home_glass_btn]),
    )

    def on_double_tap_home(e):
        page.run_task(open_home_view)

    home_tap_zone = ft.Container(
        left=14, top=150, width=70, height=320,
        content=ft.GestureDetector(
            on_double_tap=on_double_tap_home,
            content=ft.Container(expand=True),
        ),
    )

    def apply_thumb_dock_side():
        if left_handed_mode:
            thumb_dock.left = 14
            thumb_dock.right = None
            home_tap_zone.left = None
            home_tap_zone.right = 14
        else:
            thumb_dock.right = 14
            thumb_dock.left = None
            home_tap_zone.left = 14
            home_tap_zone.right = None
        home_tap_zone.height = 200
        home_tap_zone.top = 150
        try:
            home_tap_zone.update()
        except Exception:
            pass

    background_stack = ft.Stack(
        expand=True,
        fit=ft.StackFit.EXPAND,
        controls=[
            bg_blur_image,
            ft.Container(expand=True, blur=ft.Blur(6, 6, ft.BlurTileMode.CLAMP)),
            vignette_overlay,
            ft.Container(
                expand=True,
                clip_behavior=ft.ClipBehavior.HARD_EDGE,
                alignment=ft.Alignment.BOTTOM_CENTER,
                content=ft.Stack(alignment=ft.Alignment.BOTTOM_CENTER, controls=[glow_orb_blue, glow_orb_cyan]),
            ),
            ft.SafeArea(
                expand=True,
                content=ft.Container(
                    padding=ft.Padding.only(left=24, right=24, top=16, bottom=28),
                    content=ft.Column(
                        alignment=ft.MainAxisAlignment.CENTER,
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                        spacing=0,
                        controls=[
                            ft.Container(
                                margin=ft.Margin.only(bottom=-12),
                                content=ft.GestureDetector(
                                    content=header_slot,
                                    on_tap=on_header_tap,
                                ),
                            ),
                            swipe_detector,
                            ft.Container(content=bottom_player_cluster, margin=ft.Margin.only(top=-10)),
                        ],
                    ),
                ),
            ),
            home_tap_zone,
            thumb_dock,
            home_screen_layer,
            full_lyrics_layer,
            ft.Container(
                top=14, left=20, right=20,
                alignment=ft.Alignment.TOP_CENTER,
                ignore_interactions=True,
                content=toast_pill,
            ),
        ],
    )

    async def maybe_guess_artist(idx, trk):
        nonlocal main_target_texts
        rec = prefs["artist_guesses"].get(trk["path"])
        if rec and rec.get("state") == "notfound" and rec.get("v", 1) < GUESS_VERSION:
            prefs["artist_guesses"].pop(trk["path"], None)
            trk["artist_guess_done"] = False
            rec = None
        if rec:
            trk["artist_guess_done"] = True
            if rec["state"] == "rejected":
                trk["artist"] = "Unknown Artist"
                trk["artist_guess_rejected"] = True
                trk["artist_guessed"] = False
            elif rec["state"] == "notfound":
                trk["artist_guessed"] = False
            else:
                trk["artist"] = rec["name"]
                trk["artist_guessed"] = rec["state"] == "pending"
            if idx == current_index:
                sync_guess_ui()
            return
        a = (trk.get("artist") or "").strip().lower()
        if a and a not in ("unknown artist", "unknown"):
            trk["artist_guess_done"] = True
            return
        if trk.get("artist_guess_done"):
            return
        guessed = await asyncio.to_thread(guess_missing_artist, trk)
        trk["artist_guess_done"] = True
        if not guessed:
            prefs["artist_guesses"][trk["path"]] = {"name": "", "state": "notfound", "v": GUESS_VERSION}
            save_prefs()
            if idx == current_index:
                sync_guess_ui()
            return
        trk["artist"] = guessed
        trk["artist_guessed"] = True
        prefs["artist_guesses"][trk["path"]] = {"name": guessed, "state": "pending", "v": GUESS_VERSION}
        save_prefs()
        if idx == current_index:
            artist_slot_a.value = guessed
            artist_slot_b.value = guessed
            main_target_texts = (trk["title"], guessed)
            sync_guess_ui()
            page.run_task(set_mini_texts, trk["title"], guessed, True)
            if lyrics_mode:
                page.run_task(load_current_lyrics)
            show_toast(f"guessing artist: {guessed}", ft.Icons.HELP_OUTLINE_ROUNDED, trk["accent_color"])
            page.update()
        elif home_visible:
            refresh_home_view()
            home_screen_layer.update()

    async def background_cover_fetcher():
        if not playlist:
            return
        order = [current_index] + [i for i in range(len(playlist)) if i != current_index]
        for idx in order:
            trk = playlist[idx]
            await maybe_guess_artist(idx, trk)
            if trk.get("needs_online_cover"):
                updated = await asyncio.to_thread(resolve_missing_cover, trk)
                if updated and idx == current_index:
                    refresh_slot_srcs()
                    bridge.publish_art(trk.get("cover_path"))
                    cover_src = trk.get("cover_path") or PLACEHOLDER_IMG
                    bg_blur_image.src = cover_src
                    accent = trk["accent_color"]
                    tint = trk["bg_tint"]
                    progress_slider.active_color = accent
                    play_squircle.bgcolor = accent
                    vignette_overlay.gradient.colors = [f"#66{tint[1:]}", "#990A0A0A", "#F2050505"]
                    thumb_dock.border = ft.Border.all(1, get_border_color(accent))
                    sync_fav_icon()
                    sync_mini_player(update_text=False)
                    page.update()
                elif updated and home_visible:
                    refresh_home_view()
                    home_screen_layer.update()

    async def _android_startup_rescan():
        nonlocal playlist
        await ensure_android_audio_permission()
        if playlist or not music_path or not Path(music_path).exists():
            return
        try:
            playlist = await asyncio.to_thread(scan_library, music_path)
        except Exception:
            return
        if playlist:
            page.run_task(load_track, 0, False, True)
            page.run_task(background_cover_fetcher)
            if home_visible:
                refresh_home_view()
                home_screen_layer.update()

    page.add(background_stack)
    page.run_task(bass_visualizer_loop)
    page.run_task(artist_shimmer_loop)
    if playlist:
        page.run_task(load_track, 0, False, True)
        page.run_task(background_cover_fetcher)
    elif not is_desktop and music_path:
        page.run_task(_android_startup_rescan)
    #Холодный старт
    page.run_task(open_home_view)

ft.run(main)