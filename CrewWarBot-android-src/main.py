"""
CrewWar Bot - Android front end (Kivy).

The automation engine is crewwar_bot.py, shared byte-for-byte with the Windows
app. This file is only the phone UI: it redirects the engine's config/cookie/log
paths to Android's private storage, then drives the same Game and Bot classes.

Trimmed-down build: start/stop, the limits worth changing on a phone, simple
tick-lists for targets and recipes, and a live log.
"""
import threading
import traceback

from kivy.app import App
from kivy.clock import Clock, mainthread
from kivy.core.window import Window
from kivy.metrics import dp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.checkbox import CheckBox
from kivy.uix.gridlayout import GridLayout
from kivy.uix.label import Label
from kivy.uix.scrollview import ScrollView
from kivy.uix.tabbedpanel import TabbedPanel, TabbedPanelItem
from kivy.uix.textinput import TextInput

import crewwar_bot as core

ANDROID = False
try:                                    # present only on a device
    from android import mActivity       # noqa: F401
    from jnius import autoclass         # noqa: F401
    ANDROID = True
except Exception:
    pass

PAD = dp(6)
ROW = dp(40)

# Settings shown on the phone. The rest keep the engine's defaults.
FIELDS = [
    ("max_attacks_per_round", "Max attacks / round"),
    ("min_power_pct", "Min target power %"),
    ("max_power_pct", "Max target power %"),
    ("min_target_gold", "Skip targets under X gold"),
    ("chi_reserve", "Chi reserve"),
    ("gold_floor", "Gold floor (keep low!)"),
    ("max_crafts_per_round", "Max crafts / round"),
]


def storage_dir(app):
    """A writable folder. The APK's own directory is read-only on Android."""
    from pathlib import Path
    p = Path(app.user_data_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


class UiQueue:
    """Stands in for the desktop app's queue; the engine only ever calls .put()."""

    def __init__(self, app):
        self.app = app

    def put(self, item):
        kind, data = item
        if kind == "alert":
            self.app.log(f"!! {data}")
        elif kind == "stopped":
            self.app.on_bot_stopped()


class TickList(BoxLayout):
    """A scrolling list of checkbox + label rows."""

    def __init__(self, on_toggle, **kw):
        super().__init__(orientation="vertical", **kw)
        self.on_toggle = on_toggle
        self.scroll = ScrollView()
        self.grid = GridLayout(cols=1, size_hint_y=None, spacing=dp(2))
        self.grid.bind(minimum_height=self.grid.setter("height"))
        self.scroll.add_widget(self.grid)
        self.add_widget(self.scroll)

    def set_rows(self, rows):
        """rows: list of (key, checked_or_None, text)."""
        self.grid.clear_widgets()
        if not rows:
            self.grid.add_widget(Label(text="Nothing loaded yet - press Refresh.",
                                       size_hint_y=None, height=ROW))
            return
        for key, checked, text in rows:
            row = BoxLayout(size_hint_y=None, height=ROW, spacing=PAD)
            if checked is None:
                row.add_widget(Label(text="-", size_hint_x=None, width=dp(40)))
            else:
                cb = CheckBox(active=bool(checked), size_hint_x=None, width=dp(40))
                cb.bind(active=lambda _w, val, k=key: self.on_toggle(k, val))
                row.add_widget(cb)
            row.add_widget(Label(text=text, halign="left", valign="middle",
                                 text_size=(Window.width - dp(70), ROW), shorten=True))
            self.grid.add_widget(row)


class CrewWarApp(App):
    title = "CrewWar Bot"

    # ---------- lifecycle ----------
    def build(self):
        d = storage_dir(self)
        core.APP_DIR = d                       # engine writes into private storage
        core.CONFIG_PATH = d / "config.json"
        core.COOKIE_PATH = d / "session.pkl"
        core.LOG_PATH = d / "bot.log"

        self.cfg = dict(core.DEFAULT_CONFIG)
        try:
            import json
            if core.CONFIG_PATH.exists():
                self.cfg.update(json.loads(core.CONFIG_PATH.read_text()))
        except Exception:
            pass
        self.cfg_lock = threading.Lock()
        self.game = None
        self.bot = None
        self.players = []
        self.recipes = []
        self.wstatus = None
        self.wakelock = None
        self.inputs = {}
        self.log_lines = []
        return self._ui()

    def on_stop(self):
        if self.bot and self.bot.is_alive():
            self.bot.stop()
        self._release_wakelock()
        self.save_cfg()

    # ---------- config ----------
    def cfg_get(self):
        with self.cfg_lock:
            return dict(self.cfg)

    def sync_from_inputs(self):
        with self.cfg_lock:
            for key, widget in self.inputs.items():
                txt = widget.text.strip()
                if key in ("username",):
                    self.cfg[key] = txt
                else:
                    try:
                        self.cfg[key] = int(txt or 0)
                    except ValueError:
                        pass
            self.cfg["pvp_enabled"] = bool(self.cb_pvp.active)
            self.cfg["craft_enabled"] = bool(self.cb_craft.active)

    def save_cfg(self):
        try:
            import json
            self.sync_from_inputs()
            core.CONFIG_PATH.write_text(json.dumps(self.cfg_get(), indent=2))
        except Exception:
            pass

    # ---------- logging ----------
    def log(self, msg):
        import time as _t
        line = f"[{_t.strftime('%H:%M:%S')}] {msg}"
        self._append(line)
        try:
            with core.LOG_PATH.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    @mainthread
    def _append(self, line):
        self.log_lines.append(line)
        del self.log_lines[:-400]
        self.log_label.text = "\n".join(self.log_lines)

    # ---------- UI ----------
    def _ui(self):
        tp = TabbedPanel(do_default_tab=False, tab_width=dp(95))
        tp.add_widget(self._tab("Run", self._run_tab()))
        tp.add_widget(self._tab("Targets", self._targets_tab()))
        tp.add_widget(self._tab("Craft", self._craft_tab()))
        tp.add_widget(self._tab("Log", self._log_tab()))
        return tp

    @staticmethod
    def _tab(name, content):
        item = TabbedPanelItem(text=name)
        item.add_widget(content)
        return item

    def _field(self, parent, key, label, password=False):
        parent.add_widget(Label(text=label, size_hint_y=None, height=ROW,
                                halign="left", valign="middle",
                                text_size=(Window.width * 0.5, ROW)))
        ti = TextInput(text=str(self.cfg.get(key, "")), multiline=False,
                       password=password, size_hint_y=None, height=ROW,
                       input_filter=None if password or key == "username" else "int")
        parent.add_widget(ti)
        if not password:
            self.inputs[key] = ti
        return ti

    def _run_tab(self):
        root = BoxLayout(orientation="vertical", padding=PAD, spacing=PAD)
        scroll = ScrollView()
        grid = GridLayout(cols=2, size_hint_y=None, spacing=PAD, padding=PAD)
        grid.bind(minimum_height=grid.setter("height"))

        self._field(grid, "username", "Character name")
        self.pw_input = self._field(grid, "password", "Password", password=True)

        grid.add_widget(Label(text="Run PvP", size_hint_y=None, height=ROW))
        self.cb_pvp = CheckBox(active=bool(self.cfg["pvp_enabled"]), size_hint_y=None, height=ROW)
        grid.add_widget(self.cb_pvp)
        grid.add_widget(Label(text="Run crafting", size_hint_y=None, height=ROW))
        self.cb_craft = CheckBox(active=bool(self.cfg["craft_enabled"]), size_hint_y=None, height=ROW)
        grid.add_widget(self.cb_craft)

        for key, label in FIELDS:
            self._field(grid, key, label)

        scroll.add_widget(grid)
        root.add_widget(scroll)

        bar = BoxLayout(size_hint_y=None, height=dp(52), spacing=PAD)
        self.btn_start = Button(text="Start")
        self.btn_start.bind(on_release=lambda *_: self.start_bot())
        self.btn_stop = Button(text="Stop", disabled=True)
        self.btn_stop.bind(on_release=lambda *_: self.stop_bot())
        bar.add_widget(self.btn_start)
        bar.add_widget(self.btn_stop)
        root.add_widget(bar)

        self.status_label = Label(text="Idle", size_hint_y=None, height=dp(26))
        root.add_widget(self.status_label)
        return root

    def _targets_tab(self):
        root = BoxLayout(orientation="vertical", padding=PAD, spacing=PAD)
        bar = BoxLayout(size_hint_y=None, height=dp(44), spacing=PAD)
        b = Button(text="Refresh rankings")
        b.bind(on_release=lambda *_: self.refresh_players())
        bar.add_widget(b)
        for txt, val in (("All", True), ("None", False)):
            btn = Button(text=txt, size_hint_x=None, width=dp(70))
            btn.bind(on_release=lambda _w, v=val: self.set_all_targets(v))
            bar.add_widget(btn)
        root.add_widget(bar)
        self.target_list = TickList(self.on_target_toggle)
        root.add_widget(self.target_list)
        return root

    def _craft_tab(self):
        root = BoxLayout(orientation="vertical", padding=PAD, spacing=PAD)
        bar = BoxLayout(size_hint_y=None, height=dp(44), spacing=PAD)
        b = Button(text="Refresh workshop")
        b.bind(on_release=lambda *_: self.refresh_recipes())
        bar.add_widget(b)
        btn = Button(text="None", size_hint_x=None, width=dp(70))
        btn.bind(on_release=lambda *_: self.set_all_recipes(False))
        bar.add_widget(btn)
        root.add_widget(bar)
        self.recipe_list = TickList(self.on_recipe_toggle)
        root.add_widget(self.recipe_list)
        return root

    def _log_tab(self):
        scroll = ScrollView()
        self.log_label = Label(text="", size_hint_y=None, halign="left", valign="top",
                               padding=(PAD, PAD))
        self.log_label.bind(
            width=lambda w, v: setattr(w, "text_size", (v, None)),
            texture_size=lambda w, v: setattr(w, "height", v[1]))
        scroll.add_widget(self.log_label)
        return scroll

    # ---------- tick handlers ----------
    def on_target_toggle(self, pid, checked):
        with self.cfg_lock:
            s = set(self.cfg["unchecked_targets"])
            s.discard(pid) if checked else s.add(pid)
            self.cfg["unchecked_targets"] = sorted(s)

    def on_recipe_toggle(self, rid, checked):
        with self.cfg_lock:
            s = set(self.cfg["craft_checked"])
            s.add(rid) if checked else s.discard(rid)
            self.cfg["craft_checked"] = sorted(s)

    def set_all_targets(self, value):
        with self.cfg_lock:
            me = self.cfg["username"].lower()
            self.cfg["unchecked_targets"] = ([] if value else
                                             sorted(p["id"] for p in self.players
                                                    if p["name"].lower() != me))
        self.fill_players(self.players)

    def set_all_recipes(self, value):
        with self.cfg_lock:
            self.cfg["craft_checked"] = (sorted(r["id"] for r in self.recipes
                                                if r["unlocked"]) if value else [])
        self.fill_recipes(self.recipes, self.wstatus)

    # ---------- network helpers ----------
    def make_game(self):
        self.sync_from_inputs()
        user = self.cfg_get()["username"]
        pw = self.pw_input.text
        if not user or not pw:
            self.log("Enter your character name and password first.")
            return None
        if self.game is None or self.game.username != user or self.game.password != pw:
            self.game = core.Game(user, pw, self.cfg_get, self.log)
        return self.game

    def _worker(self, fn):
        def run():
            try:
                fn()
            except core.CaptchaDetected as e:
                self.log(f"CAPTCHA / human check at {e}. Stopped.")
            except Exception as e:
                self.log(f"Error: {type(e).__name__}: {e}")
                traceback.print_exc()
        threading.Thread(target=run, daemon=True).start()

    def refresh_players(self):
        g = self.make_game()
        if g:
            self.log("Loading rankings...")
            self._worker(lambda: self._got_players(*g.rankings()))

    def _got_players(self, players, _status):
        self.players = players
        Clock.schedule_once(lambda _dt: self.fill_players(players), 0)

    def refresh_recipes(self):
        g = self.make_game()
        if g:
            self.log("Loading workshop...")

            def job():
                recipes, wstatus, running = g.workshop()
                if running and not recipes:
                    state = "has FINISHED and needs collecting" if running["finished"] else "is running"
                    self.log(f"{running['name'] or 'A craft'} {state} "
                             f"({running['done']}/{running['total']}). Recipe list hidden until then.")
                self.recipes, self.wstatus = recipes, wstatus
                Clock.schedule_once(lambda _dt: self.fill_recipes(recipes, wstatus), 0)
            self._worker(job)

    def fill_players(self, players):
        cfg = self.cfg_get()
        me = next((p for p in players if p["name"].lower() == cfg["username"].lower()), None)
        unchecked = set(cfg["unchecked_targets"])
        rows = []
        for p in players:
            is_me = bool(me and p["id"] == me["id"])
            pct = f"{100 * p['power'] / me['power']:.0f}%" if me and me["power"] else "?"
            rows.append((p["id"], None if is_me else p["id"] not in unchecked,
                         f"{p['rank']:>3}. {p['name']}  -  {p['power']:,} ({pct})"
                         + ("  [you]" if is_me else "")))
        self.target_list.set_rows(rows)
        self.log(f"{len(players)} players loaded.")

    def fill_recipes(self, recipes, wstatus):
        cfg = self.cfg_get()
        checked = set(cfg["craft_checked"])
        rows = []
        for r in recipes:
            n, why = core.craftable_amount(r, wstatus, cfg,
                                           int(cfg["craft_batch"].get(str(r["id"]), 1)))
            state = "locked" if not r["unlocked"] else (f"ready x{n}" if n > 0 else why)
            rows.append((r["id"], None if not r["unlocked"] else r["id"] in checked,
                         f"{r['name']}  -  {state}"))
        self.recipe_list.set_rows(rows)
        self.log(f"{len(recipes)} recipes loaded.")

    # ---------- wake lock ----------
    def _acquire_wakelock(self):
        if not ANDROID:
            return
        try:
            from jnius import autoclass
            PythonActivity = autoclass("org.kivy.android.PythonActivity")
            Context = autoclass("android.content.Context")
            PowerManager = autoclass("android.os.PowerManager")
            pm = PythonActivity.mActivity.getSystemService(Context.POWER_SERVICE)
            self.wakelock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "crewwar:bot")
            self.wakelock.acquire()
            self.log("Wake lock held - keep the app open and the phone charging.")
        except Exception as e:
            self.log(f"Couldn't take a wake lock ({e}); Android may pause the bot.")

    def _release_wakelock(self):
        try:
            if self.wakelock and self.wakelock.isHeld():
                self.wakelock.release()
        except Exception:
            pass
        self.wakelock = None

    # ---------- run control ----------
    def start_bot(self):
        g = self.make_game()
        if not g:
            return
        self.save_cfg()
        self._acquire_wakelock()
        self.bot = core.Bot(g, self.cfg_get, self.log, UiQueue(self))
        self.bot.start()
        self.btn_start.disabled = True
        self.btn_stop.disabled = False
        self.status_label.text = "Running"

    def stop_bot(self):
        if self.bot:
            self.bot.stop()
            self.status_label.text = "Stopping..."

    @mainthread
    def on_bot_stopped(self):
        self._release_wakelock()
        self.btn_start.disabled = False
        self.btn_stop.disabled = True
        self.status_label.text = "Idle"


if __name__ == "__main__":
    CrewWarApp().run()
