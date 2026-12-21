# CrewWar Bot — Android APK

A trimmed-down phone build of the CrewWar bot. The automation engine
(`crewwar_bot.py`) is the **same file** as the Windows app — only the interface
differs, so fixes to parsing or safety apply to both.

> I wrote this without being able to compile or run it. Expect the first build to
> need a fix or two. The logs will say what, and they're saved as an artifact on
> every failed run.

---

## Build it with GitHub Actions (no Linux needed)

1. Create a repository on GitHub. **Private is fine and recommended.**
2. Upload these files, keeping the folder structure:

   ```
   main.py
   crewwar_bot.py
   buildozer.spec
   .github/workflows/build-apk.yml
   ```

   Drag-and-drop in the browser works, but it flattens folders — so create
   `.github/workflows/` using *Add file → Create new file* and typing
   `.github/workflows/build-apk.yml` as the filename.
3. The build starts on push. Watch it under the **Actions** tab.
4. First run takes **30–45 minutes** — it downloads the Android SDK and NDK and
   compiles Python for ARM. Later runs are much faster thanks to the cache.
5. When it's green, open the run and download the **CrewWarBot-apk** artifact.
   Unzip it to get the `.apk`.

**If it fails:** download the **build-logs** artifact from the same run and send it
to me. Don't bother reading it yourself — buildozer logs are enormous and the real
error is usually one line buried deep.

## Install it

Transfer the APK to your phone and tap it. Android will ask you to allow
installing unknown apps for whichever app you used (Files, Chrome, Drive); that
prompt is normal for anything not from the Play Store.

This is a **debug-signed** build, which is all you need to sideload. It can't be
published to the Play Store, which is fine — a game bot would be rejected anyway.

## What it does and doesn't do

**Has:** login, start/stop, PvP and crafting toggles, the limits worth changing on
a phone, tick-lists for targets and recipes, and the live log.

**Doesn't have:** per-recipe batch sizes, the delay tuning, the advanced overrides,
and the Windows Credential Manager password storage. Those keep the engine's
defaults; change them on the desktop app if you need to.

### The big limitation

**The bot runs while the app is open.** It takes a partial wake lock so the screen
can go off, but it is *not* an Android foreground service, so the system may stop
it once the app has been in the background for a while.

To get the best out of it:

- Keep the phone **plugged in**.
- Exempt the app from battery optimisation: *Settings → Apps → CrewWar Bot →
  Battery → Unrestricted*.
- Leave the app in the foreground, or at least recently used.

If you want it genuinely running in the background all day, that needs a proper
foreground service with a permanent notification. It's a sensible next step once
this first build works — but it's also the fiddliest part of python-for-android,
so it isn't worth attempting until the simple version is confirmed good.

Honestly: an always-on PC or a Raspberry Pi is a better host for a 30-minute
polling loop than a phone. The APK is most useful as a convenient controller.

## Config and data

Settings, the session cookie and the log live in the app's private storage, wiped
when you uninstall. Your password is **not** saved on Android — you type it each
time you start the app.

## If the app crashes on the phone

Plug in the phone, enable USB debugging, and run `adb logcat | grep python` from a
PC. Python tracebacks show up there. Send me the traceback.

## Files

```
main.py                        Kivy phone UI (this build only)
crewwar_bot.py                 the engine, shared with the Windows app
buildozer.spec                 Android build config
.github/workflows/build-apk.yml   cloud build
```
