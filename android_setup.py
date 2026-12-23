"""
Патчит flet-build-template IN PLACE (внутри flet_cli или в кэше cookiecutter),
поэтому `flet build apk` работает без каких-либо флагов.
Идемпотентен.
"""
import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NATIVE = ROOT / "android_native"
MARK = "soundcious-media"

PERMS = [
    "android.permission.FOREGROUND_SERVICE",
    "android.permission.FOREGROUND_SERVICE_MEDIA_PLAYBACK",
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.WAKE_LOCK",
]

SERVICE_XML = f"""
        <!-- {MARK} -->
        <service
            android:name=".MediaBridgeService"
            android:exported="false"
            android:stopWithTask="false"
            android:foregroundServiceType="mediaPlayback" />
        <receiver
            android:name="androidx.media.session.MediaButtonReceiver"
            android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MEDIA_BUTTON" />
            </intent-filter>
        </receiver>
"""


def candidate_roots():
    roots = []
    for mod in ("flet_cli", "flet"):
        try:
            m = __import__(mod)
            roots.append(Path(m.__file__).resolve().parent)
        except Exception:
            pass
    home = Path.home()
    roots += [home / ".cookiecutters", home / ".cookiecutter", home / ".flet", home / ".cache" / "flet"]
    for env in ("LOCALAPPDATA", "APPDATA"):
        v = os.getenv(env)
        if v:
            roots += [Path(v) / "flet", Path(v) / "flet-cli", Path(v) / "cookiecutters"]
    roots.append(ROOT / "android_template")
    roots.append(ROOT / "build" / "flutter" / "android")
    seen, out = set(), []
    for r in roots:
        if r.exists() and r not in seen:
            seen.add(r)
            out.append(r)
    return out


def find_templates():
    found = {}
    for root in candidate_roots():
        for kt in root.rglob("MainActivity.kt"):
            p = kt.resolve()
            main_dir = p.parent
            while main_dir.name != "main" and main_dir != main_dir.parent:
                main_dir = main_dir.parent
            if main_dir.name != "main":
                continue
            manifest = main_dir / "AndroidManifest.xml"
            app_dir = main_dir.parent.parent
            gradle = app_dir / "build.gradle.kts"
            if not gradle.exists():
                gradle = app_dir / "build.gradle"
            if manifest.exists() and gradle.exists():
                found[p] = (manifest, gradle)
    return found


def detect_package(main_kt: Path, gradle: Path) -> str:
    m = re.search(r"^package\s+(.+)$", main_kt.read_text(encoding="utf-8"), re.M)
    if m:
        return m.group(1).strip()
    g = re.search(r'namespace\s*=?\s*["\']([^"\']+)["\']', gradle.read_text(encoding="utf-8"))
    if g:
        return g.group(1).strip()
    sys.exit("[setup] не удалось определить package")


def write_kotlin(pkg: str, main_kt: Path):
    dst = main_kt.parent
    for name in ("MainActivity.kt", "MediaBridgeService.kt"):
        src = (NATIVE / name).read_text(encoding="utf-8").replace("__PACKAGE__", pkg)
        (dst / name).write_text(src, encoding="utf-8")
    res = main_kt.parent
    while res.name != "main" and res != res.parent:
        res = res.parent
    drawable = res / "res" / "drawable"
    drawable.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(NATIVE / "ic_media_note.xml", drawable / "ic_media_note.xml")


def patch_manifest(manifest: Path):
    txt = manifest.read_text(encoding="utf-8")
    if MARK in txt:
        return
    add = "".join(f'\n    <uses-permission android:name="{p}" />' for p in PERMS if p not in txt)
    txt = re.sub(r"(<manifest[^>]*>)", r"\1" + add, txt, count=1)
    txt = txt.replace("</application>", SERVICE_XML + "\n    </application>", 1)
    manifest.write_text(txt, encoding="utf-8")


def patch_gradle(gradle: Path):
    txt = gradle.read_text(encoding="utf-8")
    if MARK in txt:
        return
    kts = gradle.suffix == ".kts"
    dep = (lambda s: f'    implementation("{s}") // {MARK}') if kts else (lambda s: f"    implementation '{s}' // {MARK}")
    lines = "\n" + dep("androidx.media:media:1.7.0") + "\n" + dep("androidx.core:core-ktx:1.13.1") + "\n"
    m = re.search(r"dependencies\s*\{", txt)
    if m:
        txt = txt[:m.end()] + lines + txt[m.end():]
    else:
        txt += "\ndependencies {\n" + lines + "}\n"
    gradle.write_text(txt, encoding="utf-8")


def main():
    if not NATIVE.exists():
        sys.exit("[setup] нет папки android_native рядом со скриптом")
    templates = find_templates()
    if not templates:
        print("[setup] шаблон не найден. Сначала один раз запусти:  flet build apk")
        print("[setup] затем повтори:  python android_setup.py")
        print("[setup] искал в:")
        for r in candidate_roots():
            print("   ", r)
        sys.exit(1)
    for kt, (manifest, gradle) in templates.items():
        pkg = detect_package(kt, gradle)
        write_kotlin(pkg, kt)
        patch_manifest(manifest)
        patch_gradle(gradle)
        print(f"[setup] пропатчен: {kt.parent}  (package={pkg})")
    print("[setup] готово. собирай:  flet build apk")


if __name__ == "__main__":
    main()