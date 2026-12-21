"""
CrewWar helper - PvP + crafting automation with a Windows GUI (Tkinter).

Run:      python crewwar_bot.py
Build:    build_exe.bat   (PyInstaller, produces dist\\CrewWarBot.exe)

What it does each round (the game's 30-minute timer is read from the page):
  1. Logs in (re-uses the saved session cookie, re-logs in if it expires)
  2. PvP: attacks the targets you left CHECKED on the "PvP targets" tab
  3. Crafting: crafts the recipes you left CHECKED on the "Workshop" tab
  4. Sleeps until the next round

Safety rails: per-round caps, gold floor, chi reserve, stop on CAPTCHA,
randomized delays, stop button, no credentials in config.json.
"""
import copy
import json
import pickle
import queue
import random
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

try:
    import keyring  # optional: stores the password in Windows Credential Manager
except ImportError:
    keyring = None

BASE = "https://crewwar.com/"
APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
COOKIE_PATH = APP_DIR / "session.pkl"
LOG_PATH = APP_DIR / "bot.log"
KEYRING_SERVICE = "crewwar-bot"
CAPTCHA_RE = re.compile(r"captcha|are you (a )?human|verify you are", re.I)

DEFAULT_CONFIG = {
    "username": "",
    "remember_password": False,
    "pvp_enabled": True,
    "craft_enabled": True,
    "min_power_pct": 0,          # target power must be >= this % of yours
    "max_power_pct": 150,        # ... and <= this % of yours
    "max_attacks_per_round": 10,
    "min_target_gold": 0,        # skip targets carrying less gold on hand than this
    "chi_reserve": 0,            # never spend chi below this
    "gold_floor": 0,             # crafting never takes gold below this (0 = no floor)
    "max_crafts_per_round": 20,  # total craft attempts per round
    "stop_if_bag_full": False,   # off: output lands only on collect, and most items stack
    "delay_min": 1.5,
    "delay_max": 4.0,
    "unchecked_targets": [],     # player ids you unticked
    "craft_checked": [],         # recipe ids you ticked
    "craft_batch": {},           # recipe id -> batch size (1-5)
    # Advanced overrides (leave blank to auto-detect from the pages)
    "login_url": "",
    "pvp_stop_regex": r"not enough chi|no attacks? (left|remaining)|attack limit|already attacked",
}


# --------------------------------------------------------------------------
# Parsing helpers (pure functions, easy to test)
# --------------------------------------------------------------------------
def num(s):
    digits = re.sub(r"[^\d]", "", s or "")
    return int(digits) if digits else 0


def _txt(soup, sel):
    el = soup.select_one(sel)
    return el.get_text(strip=True) if el else None


def parse_status(html):
    """Header status bar: gold, chi, backpack, seconds to next round, token."""
    soup = BeautifulSoup(html, "html.parser")
    if not soup.select_one("[data-game-status]"):
        return None

    def pair(sel):
        a, _, b = (_txt(soup, sel) or "0 / 0").partition("/")
        return num(a), num(b or a)

    chi, chi_max = pair("[data-status-chi]")
    bag, bag_max = pair("[data-goods-count]")
    tok = soup.select_one("input[name=token]") or soup.select_one("input[name=game_form_token]")
    return {
        "level": num(_txt(soup, "[data-status-level]")),
        "exp": num(_txt(soup, "[data-status-exp]")),
        "gold": num(_txt(soup, "[data-status-gold]")),
        "chi": chi, "chi_max": chi_max,
        "bag": bag, "bag_max": bag_max,
        "secs_to_round": int(soup.select_one("[data-game-status]").get("data-next-turn", 900)),
        "token": tok["value"] if tok else "",
    }


def parse_rankings(html):
    soup = BeautifulSoup(html, "html.parser")
    players = []
    for li in soup.select("ol.rankings-board > li"):
        a = li.select_one("a.rank-entry")
        if not a:
            continue
        m = re.search(r"[?&]id=(\d+)", a["href"])
        if not m:
            continue
        players.append({
            "id": int(m.group(1)),
            "name": li.select_one(".rank-name").get_text(strip=True),
            "power": num(li.select_one(".rank-score").get_text()),
            "rank": num(li.select_one(".rank-position").get_text()),
        })
    return players


def form_payload(form):
    """All the values a browser would submit for this form (except the submit button)."""
    data = {}
    for el in form.select("input, select, textarea"):
        name = el.get("name")
        if not name:
            continue
        typ = (el.get("type") or "").lower()
        if el.name == "select":
            opt = el.select_one("option[selected]") or el.select_one("option")
            data[name] = opt.get("value", "") if opt else ""
        elif typ in ("submit", "button", "image", "file"):
            continue
        elif typ in ("checkbox", "radio"):
            if el.has_attr("checked"):
                data[name] = el.get("value", "on")
        elif el.name == "textarea":
            data[name] = el.get_text()
        else:
            data[name] = el.get("value", "")
    return data


def parse_workshop(html):
    soup = BeautifulSoup(html, "html.parser")
    recipes = []
    for art in soup.select("article.wilderness-activity[id^=recipe-]"):
        rid = int(art["id"].split("-", 1)[1])
        name = art.select_one("h3").get_text(strip=True)
        first_p = art.find("p")
        unlocked = bool(first_p and first_p.get_text(strip=True).lower().startswith("unlocked"))
        m = re.search(r"(\d+)s\s*·\s*(\d+)\s*gold\s*·\s*(\d+)\s*Chi", art.get_text(" ", strip=True))
        secs, gold, chi = (int(x) for x in m.groups()) if m else (0, 0, 0)
        mats = [{"name": s["data-name"], "owned": int(s["data-owned"]), "per": int(s["data-per-unit"])}
                for s in art.select("strong[data-workshop-material]")]
        out = art.select_one("span[data-workshop-output]")
        output = (f"{out.get_text(strip=True)} x {out.parent.get_text(' ', strip=True).split('×', 1)[-1].strip()}"
                  if out else "")
        rec = {"id": rid, "name": name, "unlocked": unlocked, "secs": secs, "gold": gold,
               "chi": chi, "materials": mats, "output": output,
               "payload": None, "limit": 1, "tool_id": None, "tool": "", "post_to": None}
        form = art.select_one("form[data-workshop-batch]")
        if form:
            rec["payload"] = form_payload(form)
            att = form.select_one("input[name=attempts]")
            if att:
                rec["limit"] = int(att.get("data-limit") or att.get("max") or 1)
            opt = form.select_one("select[name=tool_id] option")
            if opt:
                rec["tool_id"] = opt.get("value")
                rec["tool"] = opt.get_text(strip=True)
            rec["post_to"] = form.get("action") or "pages/professions/workshop.php"
            rec["secs"] = int(form.get("data-duration") or rec["secs"])
        recipes.append(rec)
    return recipes


def parse_production(html):
    """While a craft runs, the workshop replaces the recipe list with a progress panel.
    Returns None when no job is on the page."""
    soup = BeautifulSoup(html, "html.parser")
    main = soup.select_one("main") or soup
    text = main.get_text(" ", strip=True)
    m = re.search(r"(\d+)\s*/\s*(\d+)\s*attempts? completed", text, re.I)
    if not m:
        return None
    job = {"done": int(m.group(1)), "total": int(m.group(2)), "wait": 10,
           "finished": False, "collect": None, "any_form": None, "name": ""}
    for h in main.select("h2, h3"):
        t = h.get_text(strip=True)
        if t and not re.match(r"consumables|workshop|blacksmith", t, re.I):
            job["name"] = t
            break
    waits = [int(x) for x in re.findall(r"(?:Next attempt in|finish in about)\s*(\d+)\s*s", text, re.I)]
    if waits:
        job["wait"] = max(waits)
    job["finished"] = job["done"] >= job["total"] or (waits and max(waits) == 0)

    def action_of(f, force=None):
        data = form_payload(f)
        btn = f.select_one("button[name], input[type=submit][name]")
        if btn:
            data[btn["name"]] = btn.get("value", "")
        if force:
            data["action"] = force
        return (f.get("method", "post").upper(),
                urljoin(BASE, f.get("action") or "pages/professions/workshop.php"), data)

    for f in main.select("form"):
        labels = " ".join((b.get("value", "") + " " + b.get_text(" "))
                          for b in f.select("button, input[type=submit]"))
        if re.search(r"collect|claim|finish", labels, re.I):
            job["collect"] = action_of(f)
            job["finished"] = True
            break
        if job["any_form"] is None and not re.search(r"consume|use\b", labels, re.I):
            job["any_form"] = action_of(f, force="collect")   # fallback: reuse its tokens
    return job


def job_name_or(_action):
    return "production"


COLLECTED_RE = re.compile(r"Activity collected\.?\s*(?:([\d,]+)\s*profession EXP earned)?", re.I)


def find_attack_action(html, page_url):
    """Find the Attack form/link on a player's profile page. Returns (method, url, data) or None."""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one("main") or soup
    for f in root.select("form"):
        action = f.get("action", "")
        labels = " ".join((b.get("value", "") + " " + b.get_text(" ") + " " + b.get("aria-label", ""))
                          for b in f.select("button, input[type=submit]"))
        if "attack" in (action + " " + labels).lower() and "attack-log" not in action:
            data = form_payload(f)
            btn = f.select_one("button[name], input[type=submit][name]")
            if btn:
                data[btn["name"]] = btn.get("value", "")
            return (f.get("method", "post").upper(), urljoin(BASE, action), data)
    for a in root.select("a[href]"):
        if "attack" in a.get_text(" ").lower() and "attack-log" not in a["href"]:
            return ("GET", urljoin(BASE, a["href"]), {})
    return None


def parse_profile(html):
    """Facts from a player's profile page: gold on hand, power, attacks left, chi per attack."""
    soup = BeautifulSoup(html, "html.parser")
    info = {"gold": None, "power": None, "left": None, "max": None, "chi_cost": None}
    for div in soup.select("dl.crew-facts > div"):
        dt, dd = div.find("dt"), div.find("dd")
        if not dt or not dd:
            continue
        label = dt.get_text(strip=True).lower()
        if label == "gold on hand":
            info["gold"] = num(dd.get_text())
        elif label == "total power":
            info["power"] = num(dd.get_text())
    reason = soup.select_one(".pvp-attack-reason")
    if reason:
        t = reason.get_text(" ", strip=True)
        m = re.search(r"(\d+)\s*/\s*(\d+)\s*attacks?\s*left", t, re.I)
        if m:
            info["left"], info["max"] = int(m.group(1)), int(m.group(2))
        m = re.search(r"([\d,]+)\s*Chi per attack", t, re.I)
        if m:
            info["chi_cost"] = num(m.group(1))
    return info


# --------------------------------------------------------------------------
# Game client
# --------------------------------------------------------------------------
class CaptchaDetected(Exception):
    pass


class LoginFailed(Exception):
    pass


class Game:
    def __init__(self, username, password, cfg_get, log):
        self.username, self.password = username, password
        self.cfg_get, self.log = cfg_get, log
        self.lock = threading.RLock()
        self.s = requests.Session()
        self.s.headers["User-Agent"] = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
        if COOKIE_PATH.exists():
            try:
                self.s.cookies.update(pickle.loads(COOKIE_PATH.read_bytes()))
            except Exception:
                pass

    def pause(self):
        c = self.cfg_get()
        time.sleep(random.uniform(float(c["delay_min"]), max(float(c["delay_min"]), float(c["delay_max"]))))

    def request(self, method, path, **kw):
        url = urljoin(BASE, path)
        with self.lock:
            r = None
            for attempt in range(3):
                r = self.s.request(method, url, timeout=25, **kw)
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(10 * (attempt + 1))
                    continue
                break
        if CAPTCHA_RE.search(r.text):
            raise CaptchaDetected(url)
        return r

    @staticmethod
    def logged_in(html):
        return "data-game-status" in html

    def login(self):
        self.log("Logging in...")
        with self.lock:
            self.s.cookies.clear()
            cfg = self.cfg_get()
            candidates = ([cfg["login_url"]] if cfg["login_url"] else []) + [
                "login.php", "index.php", "pages/account/login.php"]
            for path in candidates:
                r = self.request("GET", path)
                soup = BeautifulSoup(r.text, "html.parser")
                pw = soup.select_one("input[type=password]")
                if not pw:
                    continue
                form = pw.find_parent("form")
                data = form_payload(form)
                user = (form.select_one("input[type=text], input[type=email]")
                        or form.select_one("input:not([type])"))
                if not user or not user.get("name") or not pw.get("name"):
                    continue
                data[user["name"]] = self.username
                data[pw["name"]] = self.password
                r2 = self.request("POST", urljoin(BASE, form.get("action") or path), data=data)
                ok = self.logged_in(r2.text) or self.logged_in(self.request("GET", "rankings.php").text)
                if ok:
                    COOKIE_PATH.write_bytes(pickle.dumps(self.s.cookies))
                    self.log("Login OK.")
                    return
            raise LoginFailed("Could not log in. Check username/password, or set the login page "
                              "URL under Settings > Advanced.")

    def page(self, path):
        r = self.request("GET", path)
        if not self.logged_in(r.text):
            self.login()
            r = self.request("GET", path)
            if not self.logged_in(r.text):
                raise LoginFailed("Still not logged in after login attempt.")
        return r.text

    # ---- PvP -----------------------------------------------------------
    def rankings(self):
        html = self.page("rankings.php?category=character&metric=power")
        return parse_rankings(html), parse_status(html)

    def attack(self, target, cfg, chi_now):
        """Open the profile, check the numbers, then press Attack. Returns a dict with 'kind':
        'done' | 'skip' | 'stop'."""
        path = f"pages/character/profile.php?id={target['id']}"
        html = self.page(path)
        info = parse_profile(html)
        if info["left"] == 0:
            return {"kind": "skip", "msg": "no attacks left against this player this round", "none_left": True}
        gold_min = int(cfg["min_target_gold"])
        if gold_min and info["gold"] is not None and info["gold"] < gold_min:
            return {"kind": "skip", "msg": f"only {info['gold']:,} gold on hand (min {gold_min:,})"}
        if info["chi_cost"] and chi_now - info["chi_cost"] < int(cfg["chi_reserve"]):
            return {"kind": "stop", "msg": f"PvP: attack costs {info['chi_cost']} chi, which would go below "
                                           f"your reserve ({cfg['chi_reserve']}). Stopping PvP for this round."}
        act = find_attack_action(html, urljoin(BASE, path))
        if not act:
            return {"kind": "skip", "msg": "no Attack button on their profile (can't attack them right now?)"}
        method, url, data = act
        self.pause()
        r = self.request(method, url, **({"data": data} if method == "POST" else {"params": data}))
        soup = BeautifulSoup(r.text, "html.parser")
        text = (soup.select_one("main") or soup).get_text(" ", strip=True)
        return {"kind": "done", "msg": text[:220], "status": parse_status(r.text), "info": info}

    # ---- Crafting ------------------------------------------------------
    def workshop(self):
        html = self.page("pages/professions/workshop.php")
        return parse_workshop(html), parse_status(html), parse_production(html)

    def collect(self, action):
        """action is the (method, url, data) tuple from a job's 'collect' or 'any_form'."""
        method, url, data = action
        r = self.request(method, url, **({"data": data} if method == "POST" else {"params": data}))
        soup = BeautifulSoup(r.text, "html.parser")
        return (soup.select_one("main") or soup).get_text(" ", strip=True)[:220]

    def start_craft(self, rec, attempts):
        data = dict(rec["payload"])
        data.update({"tool_id": rec["tool_id"], "attempts": str(attempts), "action": "start"})
        r = self.request("POST", rec["post_to"], data=data)
        soup = BeautifulSoup(r.text, "html.parser")
        main = soup.select_one("main")
        return (main or soup).get_text(" ", strip=True)[:220], parse_production(r.text)


def craftable_amount(rec, status, cfg, batch):
    """How many attempts can be started right now, and what is holding it back.
    Returns (count, reason). count 0 means skip; reason names the single tightest
    limit, so the log can say which one instead of listing every possibility."""
    if not status:
        return 0, "no status on the page"
    if not rec["unlocked"]:
        return 0, "recipe is locked"
    if not rec["payload"] or not rec["tool_id"]:
        return 0, "no craft form or no tool for it"
    if cfg["stop_if_bag_full"] and status["bag"] >= status["bag_max"]:
        return 0, f"backpack full ({status['bag']}/{status['bag_max']}), and that check is switched on"

    n, why = min(batch, rec["limit"]), f"batch size {min(batch, rec['limit'])}"
    for m in rec["materials"]:
        k = m["owned"] // max(m["per"], 1)
        if k < n:
            n, why = k, f"{m['name']} - {m['owned']} owned, {m['per']} per unit"
    if rec["gold"]:
        floor = int(cfg["gold_floor"])
        k = (status["gold"] - floor) // rec["gold"]
        if k < n:
            n, why = k, (f"GOLD FLOOR {floor:,} - you have {status['gold']:,} gold and this "
                         f"costs {rec['gold']}; lower the floor on the settings tab")
    if rec["chi"]:
        res = int(cfg["chi_reserve"])
        k = (status["chi"] - res) // rec["chi"]
        if k < n:
            n, why = k, (f"CHI RESERVE {res:,} - you have {status['chi']:,} chi and this "
                         f"costs {rec['chi']}")
    return max(n, 0), why


# --------------------------------------------------------------------------
# Bot worker
# --------------------------------------------------------------------------
class Bot(threading.Thread):
    def __init__(self, game, cfg_get, log, ui_q):
        super().__init__(daemon=True)
        self.game, self.cfg_get, self.log, self.ui_q = game, cfg_get, log, ui_q
        self.stop_evt = threading.Event()

    def stop(self):
        self.stop_evt.set()

    def sleep(self, secs):
        return self.stop_evt.wait(secs)

    def run(self):
        self.log("Bot started.")
        while not self.stop_evt.is_set():
            wait = 120
            try:
                cfg = self.cfg_get()
                if cfg["pvp_enabled"]:
                    self.pvp_phase(cfg)
                if cfg["craft_enabled"] and not self.stop_evt.is_set():
                    self.craft_phase(self.cfg_get())
                _, status = self.game.rankings()
                if status:
                    wait = status["secs_to_round"] + random.randint(5, 20)
                    self.log(f"Round done. Gold {status['gold']:,}, chi {status['chi']:,}. "
                             f"Next round in {status['secs_to_round'] // 60}m {status['secs_to_round'] % 60}s.")
            except CaptchaDetected as e:
                self.log(f"CAPTCHA / human check detected at {e}. Bot stopped - solve it in your browser.")
                self.ui_q.put(("alert", "CAPTCHA detected. The bot has stopped."))
                break
            except LoginFailed as e:
                self.log(f"LOGIN FAILED: {e}")
                self.ui_q.put(("alert", f"Login failed: {e}"))
                break
            except requests.RequestException as e:
                self.log(f"Network error: {e}. Retrying in 60s.")
                wait = 60
            except Exception as e:  # keep the bot alive but visible
                self.log(f"Unexpected error: {type(e).__name__}: {e}. Retrying in 120s.")
            if self.sleep(wait):
                break
        self.log("Bot stopped.")
        self.ui_q.put(("stopped", None))

    # ---- PvP ------------------------------------------------------------
    def pvp_phase(self, cfg):
        players, status = self.game.rankings()
        if not status:
            return
        me = next((p for p in players if p["name"].lower() == cfg["username"].lower()), None)
        skip = set(cfg["unchecked_targets"])
        targets = []
        for p in players:
            if p["id"] in skip or (me and p["id"] == me["id"]):
                continue
            if me and me["power"]:
                pct = 100 * p["power"] / me["power"]
                if not (cfg["min_power_pct"] <= pct <= cfg["max_power_pct"]):
                    continue
            targets.append(p)
        self.log(f"PvP: {len(targets)} eligible targets, cap {cfg['max_attacks_per_round']} attacks.")
        stop_re = re.compile(cfg["pvp_stop_regex"], re.I) if cfg["pvp_stop_regex"] else None
        done, zero_streak = 0, 0
        for t in targets:
            if done >= int(cfg["max_attacks_per_round"]) or self.stop_evt.is_set():
                break
            self.game.pause()
            try:
                res = self.game.attack(t, cfg, status["chi"])
            except RuntimeError as e:
                self.log(f"PvP: {e}")
                break
            if res["kind"] == "stop":
                self.log(res["msg"])
                break
            if res["kind"] == "skip":
                self.log(f"Skipped {t['name']}: {res['msg']}")
                zero_streak = zero_streak + 1 if res.get("none_left") else 0
                if zero_streak >= 2:
                    self.log("PvP: no attacks left on several players in a row - looks like the round's "
                             "attack limit is used up. Stopping PvP until next round.")
                    break
                continue
            done += 1
            zero_streak = 0
            gold_txt = f", they carried {res['info']['gold']:,} gold" if res["info"]["gold"] is not None else ""
            self.log(f"Attacked {t['name']} (power {t['power']}{gold_txt}): {res['msg']}")
            if res["status"]:
                status = res["status"]
            if stop_re and stop_re.search(res["msg"]):
                self.log("PvP: game says no more attacks available this round.")
                break
        self.log(f"PvP phase finished ({done} attacks).")

    # ---- Crafting -------------------------------------------------------
    def wait_out_job(self, job):
        """Sit through a running craft and collect it once. Costs are taken when production
        starts; items and profession EXP arrive on collect. False = stop crafting this round.

        The panel disappearing is the signal that collect worked - the confirmation wording is
        only a bonus. Both the collect attempts and the waits are hard-capped so a page we don't
        understand can never turn into a request loop."""
        collect_tries, waits = 0, 0
        job_name = job["name"] or "production"
        while job and not self.stop_evt.is_set():
            action = job["collect"] or (job["any_form"] if job["finished"] else None)

            if action:
                if collect_tries >= 3:
                    self.log("Crafting: tried to collect 3 times and the job is still showing. "
                             "Collect it in your browser; pausing crafting for this round.")
                    return False
                collect_tries += 1
                if job["collect"] is None:
                    self.log("Timer is up but there's no Collect button; trying the panel's own form.")
                self.game.pause()
                reply = self.game.collect(action)
                said = COLLECTED_RE.search(reply)
                _, _, job = self.game.workshop()
                if job is None or said:
                    exp = f" (+{said.group(1)} profession EXP)" if said and said.group(1) else ""
                    self.log(f"Collected {job_name}{exp}.")
                    return True
                self.log(f"Collect attempt {collect_tries} didn't clear the job; retrying.")
                continue

            if job["finished"]:
                self.log("Crafting: production has finished but I can't see any way to collect it. "
                         "Collect it in your browser.")
                return False

            waits += 1
            if waits > 20:
                self.log("Crafting: this job isn't progressing. Leaving it for you to check.")
                return False
            self.log(f"Waiting {job['wait']}s for {job['name'] or 'production'} "
                     f"({job['done']}/{job['total']} done)...")
            if self.sleep(job["wait"] + 3):
                return False
            _, _, job = self.game.workshop()
        return not self.stop_evt.is_set()

    def craft_phase(self, cfg):
        crafted, last_sig, handled = 0, None, 0
        checked = [int(i) for i in cfg["craft_checked"]]
        if not checked:
            self.log("Crafting: no recipes ticked.")
            return
        while crafted < int(cfg["max_crafts_per_round"]) and not self.stop_evt.is_set():
            recipes, status, job = self.game.workshop()
            if job:                       # a craft is already running - the recipe list is hidden
                handled += 1
                if handled > 6:
                    self.log("Crafting: the workshop keeps showing a running job. Stopping for this round.")
                    return
                if not self.wait_out_job(job):
                    return
                continue
            by_id = {r["id"]: r for r in recipes}
            pick, blocked = None, []
            for rid in [r["id"] for r in recipes if r["id"] in checked]:   # list order = priority
                batch = int(cfg["craft_batch"].get(str(rid), 1))
                n, why = craftable_amount(by_id[rid], status, cfg, batch)
                if n > 0:
                    pick = (by_id[rid], n)
                    break
                blocked.append(f"{by_id[rid]['name']}: {why}")
            if not pick:
                self.log(f"Crafting: nothing can be started (gold {status['gold']:,}, "
                         f"chi {status['chi']:,}, backpack {status['bag']}/{status['bag_max']}). Why:")
                for line in blocked[:8]:
                    self.log("    - " + line)
                return
            rec, n = pick
            sig = (rec["id"], tuple(m["owned"] for m in rec["materials"]), status["gold"])
            if sig == last_sig:
                self.log(f"Crafting: nothing changed after crafting {rec['name']} - the request may not "
                         "have worked. Stopping crafting for this round.")
                return
            last_sig = sig
            self.game.pause()
            result, job = self.game.start_craft(rec, n)
            crafted += n
            self.log(f"Craft {rec['name']} x{n}: {result}")
            if job:
                if not self.wait_out_job(job):
                    return
            else:
                secs = rec["secs"] * (1 + 0.6 * (n - 1)) + 3
                if self.sleep(secs):
                    return
        self.log(f"Crafting phase finished ({crafted} attempts).")


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
def build_gui():
    import tkinter as tk
    from tkinter import messagebox, simpledialog, ttk

    class CheckTree(ttk.Frame):
        ON, OFF, NA = "\u2611", "\u2610", "\u2014"

        def __init__(self, master, columns, widths, on_toggle, on_cell=None):
            super().__init__(master)
            self.on_toggle, self.on_cell, self.cols = on_toggle, on_cell, columns
            self.state, self._last = {}, (None, 0.0)
            allcols = ("sel",) + tuple(columns)
            self.tree = ttk.Treeview(self, columns=allcols, show="headings", selectmode="browse")
            self.tree.heading("sel", text="\u2713")
            self.tree.column("sel", width=40, anchor="center", stretch=False)
            for c, w in zip(columns, widths):
                self.tree.heading(c, text=c)
                self.tree.column(c, width=w, anchor="w")
            sb = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=sb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self.tree.bind("<Button-1>", self._click)
            self.tree.bind("<Double-1>", self._dbl)

        def set_rows(self, rows):
            self.tree.delete(*self.tree.get_children())
            self.state = {}
            for iid, checked, values in rows:
                self.state[iid] = checked
                mark = self.NA if checked is None else (self.ON if checked else self.OFF)
                self.tree.insert("", "end", iid=str(iid), values=(mark,) + tuple(values))

        def _mark(self, iid):
            v = self.state[iid]
            self.tree.set(str(iid), "sel", self.NA if v is None else (self.ON if v else self.OFF))

        def toggle(self, iid, value=None):
            if self.state.get(iid) is None:
                return
            self.state[iid] = (not self.state[iid]) if value is None else value
            self._mark(iid)
            self.on_toggle(iid, self.state[iid])

        def set_all(self, value, only=None):
            for iid in list(self.state):
                if self.state[iid] is not None and (only is None or only(iid)):
                    self.toggle(iid, value)

        def _click(self, e):
            if self.tree.identify_region(e.x, e.y) != "cell" or self.tree.identify_column(e.x) != "#1":
                return
            iid = self.tree.identify_row(e.y)
            if not iid:
                return
            iid = type(next(iter(self.state)))(iid) if self.state else iid
            last_iid, last_t = self._last
            if last_iid == iid and time.time() - last_t < 0.35:
                return
            self._last = (iid, time.time())
            self.toggle(iid)

        def _dbl(self, e):
            if self.on_cell and self.tree.identify_region(e.x, e.y) == "cell":
                col = self.tree.identify_column(e.x)
                iid = self.tree.identify_row(e.y)
                if iid and col != "#1":
                    idx = int(col[1:]) - 2
                    self.on_cell(type(next(iter(self.state)))(iid), self.cols[idx])

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title("CrewWar Helper")
            self.geometry("980x680")
            self.cfg = copy.deepcopy(DEFAULT_CONFIG)
            if CONFIG_PATH.exists():
                try:
                    self.cfg.update(json.loads(CONFIG_PATH.read_text()))
                except Exception:
                    pass
            self.cfg_lock = threading.Lock()
            self.ui_q = queue.Queue()
            self.game, self.bot = None, None
            self.players, self.recipes = [], []
            self.vars = {}
            self._build()
            self.protocol("WM_DELETE_WINDOW", self.on_close)
            self.after(200, self.poll)

        # -- config plumbing
        def cfg_get(self):
            with self.cfg_lock:
                return copy.deepcopy(self.cfg)

        def cfg_set(self, key, value):
            with self.cfg_lock:
                self.cfg[key] = value

        def sync_cfg(self, *_):
            with self.cfg_lock:
                for key, (var, cast) in self.vars.items():
                    try:
                        self.cfg[key] = cast(var.get())
                    except (ValueError, tk.TclError):
                        pass
                self.cfg["username"] = self.user_var.get().strip()
                self.cfg["remember_password"] = bool(self.remember_var.get())

        def save_cfg(self):
            self.sync_cfg()
            try:
                CONFIG_PATH.write_text(json.dumps(self.cfg_get(), indent=2))
            except OSError as e:
                self.log(f"Could not save config: {e}")

        def log(self, msg):
            line = f"[{time.strftime('%H:%M:%S')}] {msg}"
            self.ui_q.put(("log", line))
            try:
                with LOG_PATH.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass

        # -- layout
        def _build(self):
            nb = ttk.Notebook(self)
            nb.pack(fill="both", expand=True, padx=6, pady=6)
            self.t_run, self.t_pvp, self.t_craft, self.t_log = (ttk.Frame(nb) for _ in range(4))
            nb.add(self.t_run, text="Control & settings")
            nb.add(self.t_pvp, text="PvP targets")
            nb.add(self.t_craft, text="Workshop")
            nb.add(self.t_log, text="Log")
            self._build_run()
            self._build_pvp()
            self._build_craft()
            self.logbox = tk.Text(self.t_log, state="disabled", wrap="word", height=20)
            self.logbox.pack(fill="both", expand=True)

        def _var(self, key, kind):
            if kind is bool:
                v = tk.BooleanVar(value=bool(self.cfg[key]))
                cast = bool
            elif kind is int:
                v = tk.StringVar(value=str(self.cfg[key]))
                cast = int
            elif kind is float:
                v = tk.StringVar(value=str(self.cfg[key]))
                cast = float
            else:
                v = tk.StringVar(value=str(self.cfg[key]))
                cast = str
            v.trace_add("write", self.sync_cfg)
            self.vars[key] = (v, cast)
            return v

        def _build_run(self):
            f = self.t_run
            acct = ttk.LabelFrame(f, text="Account")
            acct.pack(fill="x", padx=8, pady=6)
            self.user_var = tk.StringVar(value=self.cfg["username"])
            self.pass_var = tk.StringVar()
            self.remember_var = tk.BooleanVar(value=self.cfg["remember_password"])
            ttk.Label(acct, text="Username").grid(row=0, column=0, sticky="w", padx=4, pady=3)
            ttk.Entry(acct, textvariable=self.user_var, width=24).grid(row=0, column=1, padx=4)
            ttk.Label(acct, text="Password").grid(row=0, column=2, sticky="w", padx=4)
            ttk.Entry(acct, textvariable=self.pass_var, show="*", width=24).grid(row=0, column=3, padx=4)
            rem = ttk.Checkbutton(acct, text="Remember password (Windows Credential Manager)",
                                  variable=self.remember_var)
            rem.grid(row=1, column=0, columnspan=4, sticky="w", padx=4, pady=3)
            if keyring is None:
                rem.state(["disabled"])
                ttk.Label(acct, text="(pip install keyring to enable)").grid(row=1, column=3, sticky="e")
            elif self.cfg["remember_password"] and self.cfg["username"]:
                try:
                    self.pass_var.set(keyring.get_password(KEYRING_SERVICE, self.cfg["username"]) or "")
                except Exception:
                    pass
            self.user_var.trace_add("write", self.sync_cfg)
            self.remember_var.trace_add("write", self.sync_cfg)

            feat = ttk.LabelFrame(f, text="What to run")
            feat.pack(fill="x", padx=8, pady=6)
            for i, (k, t) in enumerate([("pvp_enabled", "PvP attacks"), ("craft_enabled", "Crafting"),
                                        ("stop_if_bag_full", "Don't craft when backpack is full (off: outputs stack / land on collect)")]):
                ttk.Checkbutton(feat, text=t, variable=self._var(k, bool)).grid(row=0, column=i, padx=10, pady=4)

            lim = ttk.LabelFrame(f, text="Limits")
            lim.pack(fill="x", padx=8, pady=6)
            rows = [("min_power_pct", "Min target power (% of mine)", int), ("max_power_pct", "Max target power (% of mine)", int),
                    ("max_attacks_per_round", "Max attacks per round", int), ("chi_reserve", "Chi reserve (never spend below)", int),
                    ("min_target_gold", "Skip targets with less gold on hand than", int),
                    ("gold_floor", "Gold floor (crafting stops below)", int), ("max_crafts_per_round", "Max craft attempts per round", int),
                    ("delay_min", "Min delay between actions (s)", float), ("delay_max", "Max delay between actions (s)", float)]
            for i, (k, label, kind) in enumerate(rows):
                r, c = divmod(i, 2)
                ttk.Label(lim, text=label).grid(row=r, column=c * 2, sticky="w", padx=6, pady=3)
                ttk.Spinbox(lim, from_=0, to=100000, width=9, textvariable=self._var(k, kind)).grid(row=r, column=c * 2 + 1, sticky="w")

            adv = ttk.LabelFrame(f, text="Advanced (leave blank to auto-detect)")
            adv.pack(fill="x", padx=8, pady=6)
            for i, (k, label) in enumerate([("login_url", "Login page URL/path"),
                                            ("pvp_stop_regex", "Stop-PvP text (regex)")]):
                ttk.Label(adv, text=label).grid(row=i, column=0, sticky="w", padx=6, pady=2)
                ttk.Entry(adv, textvariable=self._var(k, str), width=70).grid(row=i, column=1, sticky="we", padx=4)

            btns = ttk.Frame(f)
            btns.pack(fill="x", padx=8, pady=10)
            self.start_btn = ttk.Button(btns, text="\u25B6  Start bot", command=self.start_bot)
            self.stop_btn = ttk.Button(btns, text="\u25A0  Stop", command=self.stop_bot, state="disabled")
            self.start_btn.pack(side="left", padx=4)
            self.stop_btn.pack(side="left", padx=4)
            self.status_lbl = ttk.Label(btns, text="Idle")
            self.status_lbl.pack(side="left", padx=12)

        def _build_pvp(self):
            top = ttk.Frame(self.t_pvp)
            top.pack(fill="x", padx=6, pady=6)
            ttk.Button(top, text="Refresh from rankings", command=self.refresh_players).pack(side="left", padx=3)
            ttk.Button(top, text="Check all", command=lambda: self.pvp_tree.set_all(True)).pack(side="left", padx=3)
            ttk.Button(top, text="Uncheck all", command=lambda: self.pvp_tree.set_all(False)).pack(side="left", padx=3)
            ttk.Button(top, text="Check only within power range", command=self.pvp_in_range).pack(side="left", padx=3)
            ttk.Label(self.t_pvp, text="Tick the players the bot may attack. Unticked players are never attacked. "
                                       "New players appear ticked.").pack(anchor="w", padx=8)
            self.pvp_tree = CheckTree(self.t_pvp, ("Rank", "Name", "Power", "% of mine"), (60, 260, 90, 90),
                                      self.on_target_toggle)
            self.pvp_tree.pack(fill="both", expand=True, padx=6, pady=6)

        def _build_craft(self):
            top = ttk.Frame(self.t_craft)
            top.pack(fill="x", padx=6, pady=6)
            ttk.Button(top, text="Refresh workshop", command=self.refresh_recipes).pack(side="left", padx=3)
            ttk.Button(top, text="Check all craftable", command=self.craft_all_ok).pack(side="left", padx=3)
            ttk.Button(top, text="Uncheck all", command=lambda: self.craft_tree.set_all(False)).pack(side="left", padx=3)
            ttk.Label(self.t_craft, text="Tick recipes to craft (top of list = highest priority). Double-click the "
                      "Batch cell to change it. Batches over 1 are 'rushed': slower, 10 points less success.").pack(anchor="w", padx=8)
            self.craft_tree = CheckTree(self.t_craft, ("Recipe", "Status", "Gold", "Chi", "Secs", "Batch", "Materials (owned/needed)"),
                                        (185, 330, 45, 45, 45, 45, 260), self.on_recipe_toggle, self.on_recipe_cell)
            self.craft_tree.pack(fill="both", expand=True, padx=6, pady=6)

        # -- handlers
        def on_target_toggle(self, pid, checked):
            with self.cfg_lock:
                s = set(self.cfg["unchecked_targets"])
                (s.discard if checked else s.add)(pid)
                self.cfg["unchecked_targets"] = sorted(s)

        def on_recipe_toggle(self, rid, checked):
            with self.cfg_lock:
                s = set(self.cfg["craft_checked"])
                (s.add if checked else s.discard)(rid)
                self.cfg["craft_checked"] = sorted(s)

        def on_recipe_cell(self, rid, col):
            if col != "Batch":
                return
            rec = next((r for r in self.recipes if r["id"] == rid), None)
            lim = rec["limit"] if rec else 5
            n = simpledialog.askinteger("Batch size", f"Attempts per craft (1-{lim}):",
                                        minvalue=1, maxvalue=lim, parent=self)
            if n:
                with self.cfg_lock:
                    self.cfg["craft_batch"][str(rid)] = n
                self.craft_tree.tree.set(str(rid), "Batch", n)

        def pvp_in_range(self):
            me = next((p for p in self.players if p["name"].lower() == self.user_var.get().strip().lower()), None)
            if not me:
                messagebox.showinfo("Power range", "Couldn't find you in the rankings; refresh first.")
                return
            lo, hi = self.cfg_get()["min_power_pct"], self.cfg_get()["max_power_pct"]
            ok = {p["id"] for p in self.players if lo <= 100 * p["power"] / me["power"] <= hi and p["id"] != me["id"]}
            self.pvp_tree.set_all(False)
            self.pvp_tree.set_all(True, only=lambda i: i in ok)

        def craft_all_ok(self):
            ok = {r["id"] for r in self.recipes if r["unlocked"]}
            self.craft_tree.set_all(True, only=lambda i: i in ok)

        def make_game(self):
            self.sync_cfg()
            user, pw = self.user_var.get().strip(), self.pass_var.get()
            if not user or not pw:
                messagebox.showwarning("Login", "Enter username and password first.")
                return None
            if self.game is None or self.game.username != user or self.game.password != pw:
                self.game = Game(user, pw, self.cfg_get, self.log)
            return self.game

        def worker(self, fn):
            def run():
                try:
                    fn()
                except CaptchaDetected as e:
                    self.log(f"CAPTCHA detected at {e}")
                except Exception as e:
                    self.log(f"Error: {type(e).__name__}: {e}")
            threading.Thread(target=run, daemon=True).start()

        def refresh_players(self):
            g = self.make_game()
            if g:
                def job():
                    players, _ = g.rankings()
                    self.ui_q.put(("players", players))
                self.worker(job)

        def refresh_recipes(self):
            g = self.make_game()
            if g:
                def job():
                    recipes, wstatus, running = g.workshop()
                    if running and not recipes:
                        nm = running["name"] or "a craft"
                        if running["finished"]:
                            self.log(f"{nm} has FINISHED ({running['done']}/{running['total']}) and is "
                                     "waiting to be collected. Press Start and the bot will collect it, "
                                     "or collect it in the game. The recipe list stays hidden until then.")
                        else:
                            self.log(f"Workshop busy: {nm} is still running "
                                     f"({running['done']}/{running['total']}, about {running['wait']}s left). "
                                     "The recipe list is hidden until it finishes.")
                    self.ui_q.put(("recipes", (recipes, wstatus)))
                self.worker(job)

        def fill_players(self, players):
            self.players = players
            me_name = self.user_var.get().strip().lower()
            me = next((p for p in players if p["name"].lower() == me_name), None)
            unchecked = set(self.cfg_get()["unchecked_targets"])
            rows = []
            for p in players:
                pct = f"{100 * p['power'] / me['power']:.0f}%" if me and me["power"] else "?"
                is_me = bool(me and p["id"] == me["id"])
                rows.append((p["id"], None if is_me else p["id"] not in unchecked,
                             (p["rank"], p["name"] + ("  (you)" if is_me else ""), p["power"], pct)))
            self.pvp_tree.set_rows(rows)

        def fill_recipes(self, payload):
            recipes, wstatus = payload if isinstance(payload, tuple) else (payload, None)
            self.recipes = recipes
            cfg = self.cfg_get()
            checked = set(cfg["craft_checked"])
            rows = []
            for r in recipes:
                n, why = craftable_amount(r, wstatus, cfg,
                                          int(cfg["craft_batch"].get(str(r["id"]), 1)))
                status = "Locked" if not r["unlocked"] else (f"Ready x{n}" if n > 0 else f"No: {why}")
                mats = ", ".join(f"{m['name']} {m['owned']}/{m['per']}" for m in r["materials"])
                batch = cfg["craft_batch"].get(str(r["id"]), 1)
                rows.append((r["id"], None if not r["unlocked"] else r["id"] in checked,
                             (r["name"], status, r["gold"], r["chi"], r["secs"], batch, mats)))
            self.craft_tree.set_rows(rows)

        # -- run control
        def start_bot(self):
            g = self.make_game()
            if not g:
                return
            self.save_cfg()
            if self.remember_var.get() and keyring:
                try:
                    keyring.set_password(KEYRING_SERVICE, self.user_var.get().strip(), self.pass_var.get())
                except Exception as e:
                    self.log(f"Couldn't store password: {e}")
            self.bot = Bot(g, self.cfg_get, self.log, self.ui_q)
            self.bot.start()
            self.start_btn.state(["disabled"])
            self.stop_btn.state(["!disabled"])
            self.status_lbl.config(text="Running")

        def stop_bot(self):
            if self.bot:
                self.bot.stop()
                self.status_lbl.config(text="Stopping...")

        def poll(self):
            try:
                while True:
                    kind, data = self.ui_q.get_nowait()
                    if kind == "log":
                        self.logbox.config(state="normal")
                        self.logbox.insert("end", data + "\n")
                        self.logbox.see("end")
                        self.logbox.config(state="disabled")
                    elif kind == "players":
                        self.fill_players(data)
                    elif kind == "recipes":
                        self.fill_recipes(data)
                    elif kind == "alert":
                        messagebox.showwarning("CrewWar Helper", data)
                    elif kind == "stopped":
                        self.start_btn.state(["!disabled"])
                        self.stop_btn.state(["disabled"])
                        self.status_lbl.config(text="Idle")
            except queue.Empty:
                pass
            self.after(200, self.poll)

        def on_close(self):
            if self.bot and self.bot.is_alive():
                self.bot.stop()
            self.save_cfg()
            self.destroy()

    return App()


if __name__ == "__main__":
    build_gui().mainloop()
