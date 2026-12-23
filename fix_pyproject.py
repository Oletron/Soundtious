with open(r'D:\Soundcious\pyproject.toml', 'w', encoding='utf-8') as f:
    f.write('''[project]
name = "soundcious"
version = "0.1.0"
description = "Local music player"
requires-python = ">=3.10"
dependencies = [
    "flet>=1.1.4",
    "flet_audio",
    "certifi",
]

[tool.flet.android]
min_sdk_version = 26

[tool.flet.android.permission]
"android.permission.READ_MEDIA_AUDIO" = true
"android.permission.READ_EXTERNAL_STORAGE" = true
"android.permission.WAKE_LOCK" = true
"android.permission.FOREGROUND_SERVICE" = true
"android.permission.FOREGROUND_SERVICE_MEDIA_PLAYBACK" = true
"android.permission.POST_NOTIFICATIONS" = true
''')
print('pyproject.toml fixed')
