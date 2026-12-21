[app]
title = CrewWar Bot
package.name = crewwarbot
package.domain = org.crewwar

source.dir = .
source.include_exts = py
version = 0.1.0

# kivy pulls in its own deps; the rest are what crewwar_bot.py imports.
# keyring is deliberately absent - the engine wraps that import in try/except.
requirements = python3,kivy==2.3.0,requests,urllib3,idna,chardet,charset-normalizer,certifi,beautifulsoup4,soupsieve

orientation = portrait
fullscreen = 0

# INTERNET to reach the game; WAKE_LOCK so Android does not doze the loop.
android.permissions = INTERNET,ACCESS_NETWORK_STATE,WAKE_LOCK

android.api = 34
android.minapi = 24
android.archs = arm64-v8a
android.allow_backup = False

# Debug builds are signed with the throwaway debug key, which is all we need
# to sideload. Do not publish this.
[buildozer]
log_level = 2
warn_on_root = 1
