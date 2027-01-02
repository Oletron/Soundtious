import io
import re
import json
import base64
import gc
import hashlib
import urllib.parse
import urllib.request
from pathlib import Path
from PIL import Image
from mutagen import File
from mutagen.flac import FLAC
from mutagen.mp4 import MP4
import socket

import numpy as np
import soundfile as sf

SUPPORTED_EXTENSIONS = {".mp3", ".flac", ".m4a", ".ogg", ".wav"}

_RU_TO_LAT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
BASE_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
}

_COVERS_CACHE_ROOT: Path | None = None
_LYRICS_CACHE_ROOT: Path | None = None

def set_cache_roots(covers_root: Path | str, lyrics_root: Path | str) -> None:
    """Позволяет задать глобальные корни кэша (на Android — app storage)."""
    global _COVERS_CACHE_ROOT, _LYRICS_CACHE_ROOT
    _COVERS_CACHE_ROOT = Path(covers_root)
    _LYRICS_CACHE_ROOT = Path(lyrics_root)
    _COVERS_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    _LYRICS_CACHE_ROOT.mkdir(parents=True, exist_ok=True)

def _covers_dir_for(file_path: Path) -> Path:
    if _COVERS_CACHE_ROOT is not None:
        _COVERS_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        return _COVERS_CACHE_ROOT
    d = file_path.parent / ".covers_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d

def _lyrics_dir_for(file_path: Path) -> Path:
    if _LYRICS_CACHE_ROOT is not None:
        _LYRICS_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        return _LYRICS_CACHE_ROOT
    d = file_path.parent / ".lyrics_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d

def _to_latin(text: str) -> str:
    return text.lower().translate(_RU_TO_LAT).replace("&", " ").strip()

def scan_music_folder(folder_path: str) -> list[dict]:
    """Scans a directory recursively and extracts metadata for supported audio files."""
    tracks = []
    root = Path(folder_path)
    if not root.exists():
        return tracks

    for file_path in root.rglob("*"):
        if file_path.suffix.lower() in SUPPORTED_EXTENSIONS:
            tracks.append(extract_track_info(file_path))
    return tracks

def _extract_embedded_bytes(audio, file_path: Path) -> bytes | None:
    """Checks all ID3 APIC/PIC variants, FLAC/MP4 tags, and local folder cover images."""
    if audio is not None and getattr(audio, "tags", None):
        if hasattr(audio.tags, "getall"):
            apics = audio.tags.getall("APIC")
            if apics:
                return apics[0].data
            pics = audio.tags.getall("PIC")
            if pics:
                return pics[0].data

        for key, tag in audio.tags.items():
            if key.startswith(("APIC", "PIC")) and hasattr(tag, "data"):
                return tag.data

        if isinstance(audio, MP4) and audio.tags.get("covr"):
            return bytes(audio.tags["covr"][0])

    if isinstance(audio, FLAC) or getattr(audio, "pictures", None):
        if audio.pictures:
            return audio.pictures[0].data

    for name in ("cover.jpg", "cover.png", "folder.jpg", "album.jpg"):
        candidate = file_path.parent / name
        if candidate.exists():
            return candidate.read_bytes()

    return None

def _norm_words(text: str) -> set[str]:
    return set(re.findall(r"[a-zа-яё0-9]+", text.lower()))

def _matches_query(query: str, artist: str, title: str) -> bool:
    q_words = _norm_words(query)
    if not q_words:
        return False
    at_words = _norm_words(f"{artist} {title}")
    if not at_words:
        return False
    meaningful = {w for w in q_words if len(w) > 2}
    if not meaningful:
        meaningful = q_words
    return bool(meaningful & at_words)

def _fetch_genius_cover(query: str, headers: dict) -> bytes | None:
    """Genius public search endpoint -> song_art_image_url (often the true single cover)."""
    try:
        encoded = urllib.parse.quote(query)
        url = f"https://genius.com/api/search/multi?q={encoded}"
        req = urllib.request.Request(
            url,
            headers={
                **headers,
                "Accept": "application/json",
                "Referer": "https://genius.com/",
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        sections = data.get("response", {}).get("sections", [])
        for sec in sections:
            if sec.get("type") != "song":
                continue
            for hit in sec.get("hits", []):
                res = hit.get("result") or {}
                title = res.get("title") or ""
                artist = (res.get("primary_artist") or {}).get("name") or ""
                if not _matches_query(query, artist, title):
                    continue
                img_url = res.get("song_art_image_url") or res.get("header_image_url")
                if img_url:
                    img_req = urllib.request.Request(
                        img_url,
                        headers={
                            **headers,
                            "Referer": "https://genius.com/",
                            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                        },
                    )
                    with urllib.request.urlopen(img_req, timeout=8) as img:
                        raw = img.read()
                        if raw and len(raw) > 2000:
                            return raw
    except Exception:
        pass
    return None

def _fetch_itunes_cover(query: str, clean_artist: str, headers: dict) -> bytes | None:
    """Queries Apple's iTunes Search API with Cyrillic-aware language and storefront."""
    junk_words = ("karaoke", "instrumental", "tribute", "originally performed", "ringtone", "cover version")
    ca_lat = _to_latin(clean_artist) if clean_artist else ""

    has_cyrillic = any("\u0400" <= c <= "\u04ff" for c in query)
    storefronts = ("ru", "us") if has_cyrillic else ("us", "ru")

    for storefront in storefronts:
        try:
            params_dict = {
                "term": query,
                "media": "music",
                "entity": "song",
                "country": storefront,
                "limit": 10,
            }
            if storefront == "ru":
                params_dict["lang"] = "ru_ru"

            params = urllib.parse.urlencode(params_dict)
            url = urllib.parse.urlunparse(("https", "itunes.apple.com", "/search", "", params, ""))
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            for item in data.get("results", []):
                t_name = item.get("trackName", "")
                a_name = item.get("artistName", "")
                c_name = item.get("collectionName", "")
                meta = f"{t_name} {a_name} {c_name}".lower()
                if any(bad in meta for bad in junk_words):
                    continue

                ra = a_name
                ra_lat = _to_latin(ra)
                if ca_lat:
                    if ca_lat not in ra_lat and ra_lat not in ca_lat:
                        if clean_artist.lower() not in ra.lower() and ra.lower() not in clean_artist.lower():
                            continue

                if not _matches_query(query, a_name, t_name):
                    continue

                if item.get("artworkUrl100"):
                    hi_res = item["artworkUrl100"].replace("100x100bb", "600x600bb")
                    with urllib.request.urlopen(urllib.request.Request(hi_res, headers=headers), timeout=6) as img:
                        return img.read()
        except Exception:
            continue
    return None

def _fetch_yandex_cover(query: str, headers: dict) -> bytes | None:
    """Queries Yandex Music's official API (api.music.yandex.net) for CIS/Russian releases."""
    try:
        search_url = "https://api.music.yandex.net/search"
        params = urllib.parse.urlencode({"text": query, "type": "track", "page": 0})
        req = urllib.request.Request(
            f"{search_url}?{params}",
            headers={**headers, "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        tracks = data.get("result", {}).get("tracks", {}).get("results", [])
        for track in tracks[:8]:
            t_title = track.get("title") or ""
            t_artists = ", ".join(a.get("name", "") for a in (track.get("artists") or []))
            if not _matches_query(query, t_artists, t_title):
                continue

            cover_uri = track.get("coverUri")
            if not cover_uri:
                albums = track.get("albums") or []
                if albums:
                    cover_uri = albums[0].get("coverUri")

            if cover_uri:
                img_url = "https://" + cover_uri.replace("%%", "600x600")
                img_req = urllib.request.Request(img_url, headers=headers)
                with urllib.request.urlopen(img_req, timeout=6) as img:
                    raw = img.read()
                    if raw and len(raw) > 2000:
                        return raw
    except Exception:
        pass
    return None

def _fetch_deezer_cover(query: str, headers: dict) -> bytes | None:
    """Queries Deezer's public API, which handles Cyrillic queries natively."""
    try:
        params = urllib.parse.urlencode({"q": query, "limit": 5})
        url = f"https://api.deezer.com/search?{params}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        for track in data.get("data", []):
            t_title = track.get("title", "")
            t_artist = (track.get("artist") or {}).get("name", "")
            if not _matches_query(query, t_artist, t_title):
                continue
            album = track.get("album", {})
            cover_url = album.get("cover_xl") or album.get("cover_big")
            if cover_url:
                with urllib.request.urlopen(urllib.request.Request(cover_url, headers=headers), timeout=6) as img:
                    raw = img.read()
                    if raw and len(raw) > 2000:
                        return raw
    except Exception:
        pass
    return None

def fetch_online_cover(artist: str, title: str, cache_dir: Path) -> bytes | None:
    """Fetches official album art with smart provider priority (Genius for single covers)."""
    clean_title = re.sub(r"^\d+[\s\.\-_]+", "", title).strip()
    clean_title = re.sub(r"[\(\[].*?[\)\]]", "", clean_title).replace("&", " ")
    clean_title = re.sub(r"\s+", " ", clean_title).strip()
    clean_artist = "" if artist == "Unknown Artist" else artist.split(",")[0].split("&")[0].strip()
    query = f"{clean_artist} {clean_title}".strip()
    if not query:
        return None

    headers = dict(BASE_HEADERS)
    has_cyrillic = any("\u0400" <= c <= "\u04ff" for c in query)
    raw_img = None

    if has_cyrillic:
        raw_img = _fetch_yandex_cover(query, headers)
        if not raw_img:
            raw_img = _fetch_genius_cover(query, headers)
        if not raw_img:
            raw_img = _fetch_itunes_cover(query, clean_artist, headers)
        if not raw_img:
            raw_img = _fetch_itunes_cover(_to_latin(query), _to_latin(clean_artist), headers)
        if not raw_img:
            raw_img = _fetch_deezer_cover(query, headers)
    else:
        # Для латиницы первым идёт Genius (там часто именно обложка сингла, а не альбома)
        raw_img = _fetch_genius_cover(query, headers)
        if not raw_img:
            raw_img = _fetch_itunes_cover(query, clean_artist, headers)
        if not raw_img:
            raw_img = _fetch_deezer_cover(query, headers)
        if not raw_img:
            raw_img = _fetch_yandex_cover(query, headers)

    return raw_img

def extract_track_info(file_path: Path) -> dict:
    """Instant offline metadata + cached cover extraction so app launches in <0.3s."""
    audio = File(file_path)
    title = file_path.stem
    artist = "Unknown Artist"
    album = "Unknown Album"

    if " - " in title:
        parts = title.split(" - ", 1)
        artist, title = parts[0].strip(), parts[1].strip()

    if audio is not None and getattr(audio, "tags", None):
        if hasattr(audio.tags, "get"):
            if "TIT2" in audio.tags:
                title = str(audio.tags["TIT2"])
            if "TPE1" in audio.tags:
                artist = str(audio.tags["TPE1"])
            if "TALB" in audio.tags:
                album = str(audio.tags["TALB"])

        if isinstance(audio, FLAC) or hasattr(audio, "pictures"):
            title = audio.get("title", [title])[0]
            artist = audio.get("artist", [artist])[0]
            album = audio.get("album", [album])[0]
        elif isinstance(audio, MP4):
            title = audio.tags.get("\xa9nam", [title])[0]
            artist = audio.tags.get("\xa9ART", [artist])[0]
            album = audio.tags.get("\xa9alb", [album])[0]

    cache_dir = _covers_dir_for(file_path)
    base_key = hashlib.md5(f"{artist}-{title}".lower().encode("utf-8")).hexdigest()
    # v3 — чтобы не подхватить старый закэшированный Views с башней
    online_cache_path = cache_dir / f"online_v3_{base_key}.jpg"
    embedded_cache_path = cache_dir / f"embedded_{base_key}.jpg"

    cover_bytes = None
    needs_online_cover = False
    final_cover_path = None

    if online_cache_path.exists():
        cover_bytes = online_cache_path.read_bytes()
        final_cover_path = str(online_cache_path)
    else:
        cover_bytes = _extract_embedded_bytes(audio, file_path)
        if cover_bytes:
            embedded_cache_path.write_bytes(cover_bytes)
            final_cover_path = str(embedded_cache_path)
        needs_online_cover = True

    accent_hex, bg_tint_hex = get_dynamic_colors(cover_bytes)
    del cover_bytes

    return {
        "path": str(file_path),
        "title": title,
        "artist": artist,
        "album": album,
        "cover_path": final_cover_path,
        "needs_online_cover": needs_online_cover,
        "accent_color": accent_hex,
        "bg_tint": bg_tint_hex,
    }

def resolve_missing_cover(track: dict) -> bool:
    """Fetches missing cover art in a background thread after UI boot."""
    if not track.get("needs_online_cover"):
        return False
    file_path = Path(track["path"])
    cache_dir = _covers_dir_for(file_path)
    raw_img = fetch_online_cover(track["artist"], track["title"], cache_dir)
    track["needs_online_cover"] = False
    if raw_img:
        base_key = hashlib.md5(f"{track['artist']}-{track['title']}".lower().encode("utf-8")).hexdigest()
        final_path = cache_dir / f"online_v3_{base_key}.jpg"
        final_path.write_bytes(raw_img)
        accent_hex, bg_tint_hex = get_dynamic_colors(raw_img)
        track["cover_path"] = str(final_path)
        track["accent_color"] = accent_hex
        track["bg_tint"] = bg_tint_hex
        del raw_img
        return True
    return False

def get_dynamic_colors(image_bytes: bytes | None) -> tuple[str, str]:
    """Returns (accent_hex, dark_tint_hex) from album cover bytes."""
    default_accent = "#2595DB"
    default_tint = "#121212"

    if not image_bytes:
        return default_accent, default_tint

    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        img.thumbnail((64, 64))

        paletted = img.quantize(colors=5, method=Image.Quantize.FASTOCTREE)
        palette = paletted.getpalette()
        color_counts = sorted(paletted.getcolors(), reverse=True)

        best_accent = None
        for count, idx in color_counts:
            r, g, b = palette[idx * 3 : idx * 3 + 3]
            brightness = (r * 299 + g * 587 + b * 114) / 1000
            if 50 < brightness < 210:
                best_accent = (r, g, b)
                break

        if not best_accent:
            r, g, b = palette[0:3]
            best_accent = (r, g, b)

        accent_hex = f"#{best_accent[0]:02x}{best_accent[1]:02x}{best_accent[2]:02x}"
        tint_hex = f"#{int(best_accent[0]*0.25):02x}{int(best_accent[1]*0.25):02x}{int(best_accent[2]*0.25):02x}"
        
        img.close()
        return accent_hex, tint_hex

    except Exception:
        return default_accent, default_tint

def extract_bass_envelope(file_path: str, step_ms: int = 50) -> list[float]:
    try:
        samples, sr = sf.read(file_path, dtype='float32', always_2d=False)
        if len(samples.shape) > 1:
            samples = samples.mean(axis=1)
        if sr != 11025:
            ratio = 11025 / sr
            new_len = int(len(samples) * ratio)
            indices = np.linspace(0, len(samples) - 1, new_len).astype(int)
            samples = samples[indices]

        if len(samples) == 0:
            return []

        lp_150 = np.convolve(samples, np.ones(74, dtype=np.float32) / 74.0, mode="same")

        lp_3400 = np.convolve(samples, np.ones(3, dtype=np.float32) / 3.0, mode="same")
        lp_300 = np.convolve(samples, np.ones(37, dtype=np.float32) / 37.0, mode="same")
        vocal_band = lp_3400 - lp_300

        chunk_size = int(11025 * (step_ms / 1000.0))
        num_chunks = len(samples) // chunk_size
        if num_chunks == 0:
            return []

        bass_chunks = lp_150[: num_chunks * chunk_size].reshape(num_chunks, chunk_size)
        vocal_chunks = vocal_band[: num_chunks * chunk_size].reshape(num_chunks, chunk_size)

        bass_rms = np.sqrt(np.mean(bass_chunks ** 2, axis=1))
        vocal_rms = np.sqrt(np.mean(vocal_chunks ** 2, axis=1))

        bass_base = np.convolve(bass_rms, np.ones(12, dtype=np.float32) / 12.0, mode="same")
        vocal_base = np.convolve(vocal_rms, np.ones(10, dtype=np.float32) / 10.0, mode="same")

        bass_punch = np.maximum(0.0, bass_rms - bass_base * 0.75)
        vocal_punch = np.maximum(0.0, vocal_rms - vocal_base * 0.65)

        bass_peak = np.percentile(bass_punch, 98) or 1e-6
        vocal_peak = np.percentile(vocal_punch, 98) or 1e-6

        bass_norm = np.clip(bass_punch / bass_peak, 0.0, 1.0)
        vocal_norm = np.clip(vocal_punch / vocal_peak, 0.0, 1.0)

        combined = np.clip((vocal_norm * 1.0) + (bass_norm * 0.5), 0.0, 1.25) / 1.25
        snappy = (combined ** 1.6).tolist()
        del samples, lp_150, lp_3400, lp_300, vocal_band, bass_chunks, vocal_chunks
        gc.collect()
        return snappy

    except Exception as e:
        print(f"[Bass Envelope] Skipped for {file_path}: {e}")
        return []

def parse_lrc(lrc_text: str) -> list[tuple[int, str]]:
    """Parses '[mm:ss.xx] Line text' into sorted (ms, text) tuples, skipping NetEase metadata credits."""
    lines = []
    pattern = re.compile(r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\](.*)")
    credit_prefixes = ("作词", "作曲", "编曲", "制作", "混音", "母带", "录音", "监制", "出品")

    for raw_line in lrc_text.splitlines():
        match = pattern.match(raw_line.strip())
        if match:
            mins = int(match.group(1))
            secs = int(match.group(2))
            frac = match.group(3) or "0"
            ms_part = int(frac.ljust(3, "0")[:3])
            total_ms = (mins * 60 + secs) * 1000 + ms_part
            text = match.group(4).strip()
            if not text:
                continue
            if any(text.startswith(p) for p in credit_prefixes) or (total_ms < 15000 and (" : " in text or "：" in text)):
                continue
            lines.append((total_ms, text))
    lines.sort(key=lambda x: x[0])
    return lines


def _fetch_netease_lrc(query: str, headers: dict) -> str | None:
    """Fast backup synced-lyrics lookup via NetEase public search + lyric API."""
    search_url = urllib.parse.urlunparse(("https", "music." + "163.com", "/api/search/get", "", "", ""))
    post_data = urllib.parse.urlencode({"s": query, "type": 1, "limit": 1}).encode("utf-8")
    req = urllib.request.Request(search_url, data=post_data, headers={**headers, "Referer": "https://163.com"})
    with urllib.request.urlopen(req, timeout=6) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    songs = data.get("result", {}).get("songs", [])
    if not songs:
        return None
    song_id = songs[0]["id"]

    lrc_params = urllib.parse.urlencode({"id": song_id, "lv": 1, "tv": -1})
    lrc_url = urllib.parse.urlunparse(("https", "music." + "163.com", "/api/song/lyric", "", lrc_params, ""))
    lrc_req = urllib.request.Request(lrc_url, headers={**headers, "Referer": "https://163.com"})
    with urllib.request.urlopen(lrc_req, timeout=6) as resp:
        lrc_data = json.loads(resp.read().decode("utf-8"))

    return lrc_data.get("lrc", {}).get("lyric")

def has_cached_lyrics(track: dict) -> bool:
    file_path = Path(track["path"])
    lrc_file = file_path.with_suffix(".lrc")
    cache_dir = _lyrics_dir_for(file_path)
    cache_key = hashlib.md5(f"{track['artist']}-{track['title']}".lower().encode("utf-8")).hexdigest()
    cached_lrc = cache_dir / f"{cache_key}.lrc"
    return lrc_file.exists() or cached_lrc.exists()

def fetch_lyrics(track: dict) -> tuple[list[tuple[int, str]], str]:
    """
    Returns (synced_lines, status):
      status: 'OK', 'INVALID', 'NOT_FOUND', 'OFFLINE', or 'TIMEOUT'
    """
    file_path = Path(track["path"])

    lrc_file = file_path.with_suffix(".lrc")
    cache_dir = _lyrics_dir_for(file_path)
    cache_key = hashlib.md5(f"{track['artist']}-{track['title']}".lower().encode("utf-8")).hexdigest()
    cached_lrc = cache_dir / f"{cache_key}.lrc"

    for candidate in (lrc_file, cached_lrc):
        if candidate.exists():
            raw_lrc = candidate.read_text(encoding="utf-8", errors="ignore").strip()
            if raw_lrc:
                parsed = parse_lrc(raw_lrc)
                return (parsed, "OK") if parsed else ([], "INVALID")
            
    clean_title = re.sub(r"^\d+[\s\.\-_]+", "", track["title"]).strip()
    clean_title = re.sub(r"[\(\[].*?[\)\]]", "", clean_title).replace("&", " ")
    clean_title = re.sub(r"\s+", " ", clean_title).strip()
    artist = "" if track["artist"] == "Unknown Artist" else track["artist"].split(",")[0].split("&")[0].strip()
    
    queries = []
    full_query = f"{artist} {clean_title}".strip()
    if full_query:
        queries.append(full_query)
    
    short_title = clean_title.split()[0] if clean_title else ""
    short_query = f"{artist} {short_title}".strip()
    if short_title and short_query not in queries:
        queries.append(short_query)

    headers = dict(BASE_HEADERS)
    timed_out = False
    plain_lyrics_fallback = None

    try:
        exact_params = urllib.parse.urlencode({"artist_name": artist, "track_name": track["title"]})
        exact_url = f"https://lrclib.net/api/get?{exact_params}"
        req = urllib.request.Request(exact_url, headers=headers)
        with urllib.request.urlopen(req, timeout=4) as resp:
            item = json.loads(resp.read().decode("utf-8"))
            if item.get("syncedLyrics"):
                parsed = parse_lrc(item["syncedLyrics"])
                if parsed:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    cached_lrc.write_text(item["syncedLyrics"], encoding="utf-8")
                    return parsed, "OK"
            if item.get("plainLyrics"):
                plain_lyrics_fallback = item["plainLyrics"]
    except Exception:
        pass

    if not plain_lyrics_fallback:
        for q in queries:
            lrclib_queries = [q]
            if any("\u0400" <= c <= "\u04ff" for c in q):
                lat_q = _to_latin(q)
                if lat_q and lat_q not in lrclib_queries:
                    lrclib_queries.append(lat_q)

            for lq in lrclib_queries:
                try:
                    encoded_query = urllib.parse.quote(lq, safe="")
                    url = f"https://lrclib.net/api/search?q={encoded_query}"
                    req = urllib.request.Request(url, headers=headers)
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        results = json.loads(resp.read().decode("utf-8"))

                    if isinstance(results, list):
                        for item in results:
                            if item.get("syncedLyrics"):
                                parsed = parse_lrc(item["syncedLyrics"])
                                if parsed:
                                    cache_dir.mkdir(parents=True, exist_ok=True)
                                    cached_lrc.write_text(item["syncedLyrics"], encoding="utf-8")
                                    return parsed, "OK"
                            if item.get("plainLyrics") and not plain_lyrics_fallback:
                                plain_lyrics_fallback = item["plainLyrics"]
                except (socket.timeout, TimeoutError):
                    timed_out = True
                except Exception:
                    pass

    if not plain_lyrics_fallback:
        for q in queries:
            ne_queries = [q]
            if any("\u0400" <= c <= "\u04ff" for c in q):
                lat_q = _to_latin(q)
                if lat_q and lat_q not in ne_queries:
                    ne_queries.append(lat_q)

            for nq in ne_queries:
                try:
                    ne_lrc = _fetch_netease_lrc(nq, headers)
                    timed_out = False
                    if ne_lrc:
                        parsed = parse_lrc(ne_lrc)
                        if parsed:
                            cache_dir.mkdir(parents=True, exist_ok=True)
                            cached_lrc.write_text(ne_lrc, encoding="utf-8")
                            return parsed, "OK"
                        if not plain_lyrics_fallback:
                            plain_lyrics_fallback = ne_lrc
                except (socket.timeout, TimeoutError):
                    pass
                except Exception:
                    pass

    if not plain_lyrics_fallback:
        for q in queries:
            try:
                params = urllib.parse.urlencode({"q": q})
                textyl_url = f"https://api.textyl.co/api/lyrics?{params}"
                req = urllib.request.Request(textyl_url, headers=headers)
                with urllib.request.urlopen(req, timeout=4) as resp:
                    textyl_data = json.loads(resp.read().decode("utf-8"))
                if isinstance(textyl_data, list) and textyl_data:
                    parsed = []
                    for item in textyl_data:
                        sec = item.get("seconds", 0)
                        lyr = item.get("lyrics", "").strip()
                        if lyr:
                            parsed.append((int(sec * 1000), lyr))
                    if parsed:
                        return parsed, "OK"
            except Exception:
                pass

    if plain_lyrics_fallback:
        return [], "INVALID"

    if timed_out:
        return [], "TIMEOUT"
    return [], "NOT_FOUND"

def _norm_meta(text: str) -> str:
    text = (text or "").lower()
    text = re.sub(r"[\(\[].*?[\)\]]", " ", text)
    text = re.sub(r"[^a-zа-яё0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _primary_artist_key(name: str) -> str:
    raw = (name or "").lower()
    part = re.split(r",|&|\bfeat\.?\b|\bft\.?\b|\bx\b", raw)[0].strip()
    if not part:
        part = raw
    if any("\u0400" <= c <= "\u04ff" for c in part):
        part = _to_latin(part)
    return _norm_meta(part)


_GUESS_JUNK_RE = re.compile(
    r"\b(karaoke|instrumental|tribute|originally performed|cover version|ringtone|"
    r"slowed|sped up|speed up|reverb|nightcore|8d|remix|cover|live)\b",
    re.IGNORECASE,
)


def guess_missing_artist(track: dict) -> str | None:
    """Догадка по названию: голосуют iTunes (RU+US), Deezer и Yandex.
    Голос каждого совпадения весит по рангу выдачи (оригинал обычно выше каверов),
    на источник+запрос берётся лучший ранг артиста (чтобы кавер-версии не множили голоса).
    Для кириллицы Yandex — основной источник, iTunes вторичен (оригиналов РФ там мало).
    Принимаем единственного кандидата или лидера с весом >=2 и перевесом >=1.5x
    над ближайшим преследователем (абсолютная доля не годится: каверы размывают её)."""
    artist = (track.get("artist") or "").strip().lower()
    if artist and artist not in ("unknown artist", "unknown"):
        return None
    title = track.get("title") or ""
    clean = re.sub(r"^\d+[\s.\-_]+", "", title).strip()
    clean = re.sub(r"[\(\[].*?[\)\]]", "", clean)
    clean = re.sub(r"\b(feat|ft)\.?\s.*$", "", clean, flags=re.IGNORECASE)
    clean = clean.replace("&", " ")
    clean = re.sub(r"\s+", " ", clean).strip()
    target = _norm_meta(clean)
    if len(target) < 3 or target.isdigit():
        return None

    headers = dict(BASE_HEADERS)
    queries = [clean]
    if any("\u0400" <= c <= "\u04ff" for c in clean):
        lat = _to_latin(clean)
        if lat and lat not in queries:
            queries.append(lat)

    votes: dict[str, float] = {}
    names: dict[str, dict[str, float]] = {}

    def consider(a_name: str, t_name: str, rank: int, base: float, local: dict):
        if not a_name or _norm_meta(t_name) != target:
            return
        meta = f"{t_name} {a_name}"
        if any(m.lower() not in target for m in _GUESS_JUNK_RE.findall(meta)):
            return
        key = _primary_artist_key(a_name)
        if not key or key in ("various artists", "unknown artist", "unknown"):
            return
        weight = base / (1 + rank)
        prev = local.get(key)
        if prev is None or weight > prev[0]:
            local[key] = (weight, a_name)

    def merge(local: dict):
        for key, (weight, a_name) in local.items():
            votes[key] = votes.get(key, 0.0) + weight
            bucket = names.setdefault(key, {})
            bucket[a_name] = bucket.get(a_name, 0.0) + weight

    def lead() -> tuple[float, float]:
        ordered = sorted(votes.values(), reverse=True)
        top = ordered[0] if ordered else 0.0
        second = ordered[1] if len(ordered) > 1 else 0.0
        return top, second

    for q in queries:
        has_cyr = any("\u0400" <= c <= "\u04ff" for c in q)
        itunes_base = 0.5 if has_cyr else 1.0
        for country, lang in ((("ru", "ru_ru"), ("us", None)) if has_cyr else (("us", None),)):
            local: dict = {}
            try:
                params = {"term": q, "media": "music", "entity": "song", "limit": 25, "country": country}
                if lang:
                    params["lang"] = lang
                url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(params)
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                for rank, item in enumerate(data.get("results", [])):
                    consider(item.get("artistName") or "", item.get("trackName") or "", rank, itunes_base, local)
            except Exception:
                pass
            merge(local)
        local = {}
        try:
            params = urllib.parse.urlencode({"q": f'track:"{q}"', "limit": 30})
            req = urllib.request.Request(f"https://api.deezer.com/search?{params}", headers=headers)
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for rank, item in enumerate(data.get("data", [])):
                consider((item.get("artist") or {}).get("name") or "", item.get("title") or "", rank, 1.0, local)
        except Exception:
            pass
        merge(local)
        local = {}
        try:
            params = urllib.parse.urlencode({"text": q, "type": "track", "page": 0})
            req = urllib.request.Request(
                f"https://api.music.yandex.net/search?{params}",
                headers={**headers, "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            tracks = ((data.get("result") or {}).get("tracks") or {}).get("results") or []
            yandex_base = 2.0 if has_cyr else 1.0
            for rank, t in enumerate(tracks[:12]):
                a_list = t.get("artists") or []
                if a_list:
                    consider(a_list[0].get("name") or "", t.get("title") or "", rank, yandex_base, local)
        except Exception:
            pass
        merge(local)
        top, second = lead()
        if top >= 2 and top >= 2 * second:
            break

    if not votes:
        return None
    winner = max(votes, key=votes.get)
    w = votes[winner]
    _, second = lead()
    if len(votes) == 1 or (w >= 2 and w >= 1.5 * second):
        bucket = names[winner]
        return max(bucket, key=bucket.get)
    return None