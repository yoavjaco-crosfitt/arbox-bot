#!/usr/bin/env python3
"""
Arbox auto-registration bot (CrossFit Florentin).

Runs on GitHub Actions a few dozen minutes before registration opens (72h before
the class), logs in, waits for the exact second and registers. If the class is
full it joins the waitlist. Sends a push via ntfy.

Modes:
  python arbox_bot.py run          scheduled run (default)
  python arbox_bot.py discover     print box/location/membership ids + upcoming classes
  python arbox_bot.py test-notify  send a test push
  python arbox_bot.py book YYYY-MM-DD HH:MM   register right now for one class (real!)
  python arbox_bot.py set-plan "<text>"       save next week's classes (e.g. "sun 07:00, tue 19:00")
  python arbox_bot.py catchup      register right now for plan classes whose registration is already open
  python arbox_bot.py remind       push reminder to set next week's plan
  python arbox_bot.py status [YYYY-MM-DD HH:MM]
                                   check booked / standby / not-registered for planned classes
                                   (or one specific class) and write the result to status.json

A plan entry may carry its own "class_name_contains" (e.g. "W.LIFTING" for the
weightlifting class); entries without one use the top-level filter (default "W.O.D").

Uses Arbox's unofficial mobile API (apiappv2.arboxapp.com). It can change without notice.
"""

import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Asia/Jerusalem")
API = os.environ.get("ARBOX_API_BASE", "https://apiappv2.arboxapp.com/api/v2")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
CONFIG_PATH = Path(os.environ.get("ARBOX_CONFIG", Path(__file__).with_name("schedule.json")))
STATUS_PATH = Path(os.environ.get("ARBOX_STATUS", Path(__file__).with_name("status.json")))

OPEN_HOURS_BEFORE = 72      # registration opens 72h before the class
LOOKAHEAD_MIN = 75          # a run handles classes whose registration opens within this many minutes
LATE_GRACE_MIN = 45         # ...or opened up to this many minutes ago (GitHub cron can be late)
REGISTER_WINDOW_SEC = 150   # keep retrying for this long after opening
RETRY_INTERVAL_SEC = 0.4
FIRE_EARLY_SEC = 0.3        # first attempt this much before the exact opening second

DAY_INDEX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
DAY_HE = ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"]


class ClassFull(Exception):
    pass


class AlreadyRegistered(Exception):
    pass


# ---------------------------------------------------------------- utilities

def now() -> datetime:
    return datetime.now(TZ)


def log(msg: str) -> None:
    print(f"[{now().strftime('%H:%M:%S.%f')[:-3]}] {msg}", flush=True)


def load_config() -> Dict[str, Any]:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    for c in cfg.get("classes", []):
        if c["day"].lower()[:3] not in DAY_INDEX:
            raise ValueError(f"Unknown day in schedule.json: {c['day']}")
        datetime.strptime(c["time"], "%H:%M")
    for p in cfg.get("plan", []):
        date.fromisoformat(p["date"])
        datetime.strptime(p["time"], "%H:%M")
    return cfg


def save_config(cfg: Dict[str, Any]) -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


def notify(title: str, message: str, tags: str = "", priority: int = 3, click: str = "") -> None:
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        log(f"(no NTFY_TOPIC) {title}: {message}")
        return
    body = {"topic": topic, "title": title, "message": message, "priority": priority}
    if tags:
        body["tags"] = [t for t in tags.split(",") if t]
    if click:
        body["click"] = click
    try:
        requests.post(NTFY_SERVER, json=body, timeout=10)
    except Exception as exc:  # noqa: BLE001
        log(f"notify failed: {exc}")


def gh_error(title: str, message: str) -> None:
    """Put the reason in the GitHub Actions annotations (visible on the run page and in the failure e-mail)."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return

    def esc(s: str, prop: bool = False) -> str:
        s = s.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        return s.replace(":", "%3A").replace(",", "%2C") if prop else s

    print(f"::error title={esc(title, True)}::{esc(message)}", flush=True)


def he_day(d: date) -> str:
    return DAY_HE[d.weekday()]


# ---------------------------------------------------------------- Arbox client

class Arbox:
    def __init__(
        self,
        email: Optional[str] = None,
        password: Optional[str] = None,
        token: Optional[str] = None,
        refresh: Optional[str] = None,
    ):
        self.email = email
        self.password = password
        self.s = requests.Session()
        self.token: Optional[str] = token
        self.refresh: Optional[str] = refresh
        self.box_id: Optional[int] = int(os.environ["ARBOX_BOX_ID"]) if os.environ.get("ARBOX_BOX_ID") else None
        self.location_id: Optional[int] = (
            int(os.environ["ARBOX_LOCATION_ID"]) if os.environ.get("ARBOX_LOCATION_ID") else None
        )
        self.membership_id: Optional[int] = (
            int(os.environ["ARBOX_MEMBERSHIP_ID"]) if os.environ.get("ARBOX_MEMBERSHIP_ID") else None
        )

    def headers(self) -> Dict[str, str]:
        h = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "User-Agent": "okhttp/4.9.2",
            "referername": "app",
            "version": "13",
            "whitelabel": os.environ.get("ARBOX_WHITELABEL", "ROUND2"),
            "lang": "he",
        }
        if self.token:
            h["accesstoken"] = self.token
        if self.refresh:
            h["refreshtoken"] = self.refresh
        return h

    def _post(self, path: str, payload: Dict[str, Any]) -> requests.Response:
        return self.s.post(f"{API}{path}", headers=self.headers(), json=payload, timeout=5)

    def _get(self, path: str) -> requests.Response:
        return self.s.get(f"{API}{path}", headers=self.headers(), timeout=5)

    @staticmethod
    def _err(resp: requests.Response) -> str:
        try:
            j = resp.json()
            e = j.get("error") if isinstance(j, dict) else None
            if isinstance(e, dict):
                return e.get("messageToUser") or e.get("message") or json.dumps(e, ensure_ascii=False)
            return json.dumps(j, ensure_ascii=False)[:300]
        except Exception:  # noqa: BLE001
            return resp.text[:300]

    # -- auth / ids

    def login(self) -> None:
        if self.token:
            log("using saved access token (no login needed)")
            return
        if not self.email or not self.password:
            raise RuntimeError("No ARBOX_ACCESS_TOKEN and no ARBOX_EMAIL/ARBOX_PASSWORD – cannot log in")
        r = self._post("/user/login", {"email": self.email, "password": self.password})
        if r.status_code != 200:
            raise RuntimeError(f"Login failed ({r.status_code}): {self._err(r)}")
        data = r.json().get("data", {})
        self.token = data.get("token")
        self.refresh = data.get("refreshToken") or data.get("refreshtoken")
        if not self.token:
            raise RuntimeError("Login OK but no token in response")
        log("login ok")

    def profile(self) -> Dict[str, Any]:
        r = self._get("/user/profile")
        r.raise_for_status()
        return r.json().get("data", {}) or {}

    def resolve_ids(self) -> None:
        if self.box_id is None or self.location_id is None:
            p = self.profile()
            boxes = p.get("activeBoxes") or p.get("boxes") or []
            locs = p.get("activeLocationsBox") or p.get("locations") or []
            if self.box_id is None and boxes:
                self.box_id = int(boxes[0])
            if self.location_id is None and locs:
                self.location_id = int(locs[0])
        if self.box_id is None or self.location_id is None:
            raise RuntimeError("Could not determine box/location id. Run the 'discover' mode and set ARBOX_BOX_ID / ARBOX_LOCATION_ID.")
        if self.membership_id is None:
            self.membership_id = self.find_membership_id()
        log(f"box={self.box_id} location={self.location_id} membership={self.membership_id}")

    def memberships(self) -> List[Dict[str, Any]]:
        r = self._get(f"/boxes/{self.box_id}/memberships/1/false")
        if r.status_code != 200:
            return []
        data = r.json().get("data")
        return data if isinstance(data, list) else []

    def find_membership_id(self) -> int:
        ms = self.memberships()
        active = [m for m in ms if m.get("active", 1)]
        for m in active or ms:
            if m.get("id") is not None:
                return int(m["id"])
        # fallback: a past booking carries membership_user_fk
        start = (now() - timedelta(days=14)).date()
        for e in self.schedule(start, now().date()):
            for su in e.get("schedule_user") or []:
                if isinstance(su, dict) and su.get("membership_user_fk"):
                    return int(su["membership_user_fk"])
        raise RuntimeError("Could not determine membership id. Run 'discover' and set ARBOX_MEMBERSHIP_ID.")

    # -- schedule / booking

    def schedule(self, d_from: date, d_to: date) -> List[Dict[str, Any]]:
        payload = {
            "from": f"{d_from.isoformat()}T00:00:00.000Z",
            "to": f"{d_to.isoformat()}T00:00:00.000Z",
            "locations_box_id": self.location_id,
            "boxes_id": self.box_id,
        }
        r = self._post("/schedule/betweenDates", payload)
        r.raise_for_status()
        return r.json().get("data", []) or []

    def register(self, schedule_id: int) -> Dict[str, Any]:
        r = self._post(
            "/scheduleUser/insert",
            {"schedule_id": schedule_id, "membership_user_id": self.membership_id, "extras": {"spot": None}},
        )
        if r.status_code == 200:
            return r.json()
        if r.status_code == 516:
            raise ClassFull(self._err(r))
        if r.status_code == 425:
            raise AlreadyRegistered(self._err(r))
        raise RuntimeError(f"{r.status_code}: {self._err(r)}")

    def join_standby(self, schedule_id: int) -> Dict[str, Any]:
        r = self._post("/scheduleStandBy/insert", {"schedule_id": schedule_id, "membership_user_id": self.membership_id})
        if r.status_code == 200:
            return r.json()
        if r.status_code == 425:
            raise AlreadyRegistered(self._err(r))
        raise RuntimeError(f"{r.status_code}: {self._err(r)}")


def class_name(entry: Dict[str, Any]) -> str:
    return ((entry.get("box_categories") or {}).get("name") or entry.get("name") or "").strip()


def _norm(text: str) -> str:
    """lowercase, letters/digits only: 'W.O.D' -> 'wod'"""
    return "".join(ch for ch in text.lower() if ch.isalnum())


def find_entry(entries: List[Dict[str, Any]], d: date, hhmm: str, name_filter: str) -> Optional[Dict[str, Any]]:
    """Class on that date/time whose name contains name_filter (ignoring dots/spaces/case).
    If a filter is set and nothing matches we return None - we never fall back to another class type."""
    cands = [
        e for e in entries
        if e.get("date") == d.isoformat() and str(e.get("time", ""))[:5] == hhmm and e.get("id") is not None
        and e.get("status", "active") == "active"
    ]
    if name_filter:
        cands = [e for e in cands if _norm(name_filter) in _norm(class_name(e))]
    return cands[0] if cands else None


def entry_name_filter(cfg: Dict[str, Any], entry: Optional[Dict[str, Any]]) -> str:
    """Per-entry class-name filter (e.g. a W.LIFTING plan entry), else the global one."""
    if entry and entry.get("class_name_contains"):
        return str(entry["class_name_contains"])
    return cfg.get("class_name_contains", "")


# ---------------------------------------------------------------- planning

def _class_dt(d: date, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)


def due_targets(cfg: Dict[str, Any], at: datetime, catchup: bool = False) -> List[Tuple[datetime, datetime, Dict[str, Any]]]:
    """Classes to handle now.
    normal: registration opens within [at - LATE_GRACE, at + LOOKAHEAD] (recurring `classes` + dated `plan`).
    catchup: plan classes whose registration is already open and that have not started yet."""
    skip = set(cfg.get("skip_dates", []))
    out: Dict[datetime, Tuple[datetime, datetime, Dict[str, Any]]] = {}

    if not catchup:
        for offset in range(0, 4):
            d = (at + timedelta(days=offset)).date()
            for c in cfg.get("classes", []):
                if c.get("enabled", True) is False:
                    continue
                if DAY_INDEX[c["day"].lower()[:3]] != d.weekday() or d.isoformat() in skip:
                    continue
                class_dt = _class_dt(d, c["time"])
                open_dt = class_dt - timedelta(hours=OPEN_HOURS_BEFORE)
                if at - timedelta(minutes=LATE_GRACE_MIN) <= open_dt <= at + timedelta(minutes=LOOKAHEAD_MIN):
                    out[class_dt] = (open_dt, class_dt, c)

    for p in cfg.get("plan", []):
        if p.get("enabled", True) is False or p["date"] in skip:
            continue
        class_dt = _class_dt(date.fromisoformat(p["date"]), p["time"])
        open_dt = class_dt - timedelta(hours=OPEN_HOURS_BEFORE)
        if catchup:
            ok = open_dt <= at < class_dt
        else:
            ok = at - timedelta(minutes=LATE_GRACE_MIN) <= open_dt <= at + timedelta(minutes=LOOKAHEAD_MIN)
        if ok:
            out[class_dt] = (open_dt, class_dt, {"time": p["time"],
                                                 "class_name_contains": p.get("class_name_contains", "")})
    return sorted(out.values(), key=lambda t: t[0])


def sleep_until(target: datetime) -> None:
    while True:
        remaining = (target - now()).total_seconds()
        if remaining <= 0:
            return
        if remaining > 60:
            log(f"waiting {int(remaining)}s until {target.strftime('%H:%M:%S')}")
        time.sleep(min(remaining, 30 if remaining > 60 else 0.05))


# ---------------------------------------------------------------- flows

def book_one(api: Arbox, cfg: Dict[str, Any], open_dt: datetime, class_dt: datetime, label_time: str,
             name_filter: str = "") -> str:
    """Wait for opening and register. Returns status: booked / already / standby / full / failed."""
    d = class_dt.date()
    name_filter = name_filter or cfg.get("class_name_contains", "")
    label = f"{he_day(d)} {d.strftime('%d/%m')} {label_time}"
    entry = None
    open_dt = max(open_dt, now())   # late run / catch-up: registration is already open
    deadline = open_dt + timedelta(seconds=REGISTER_WINDOW_SEC)

    # Find the class (try ahead of time; it may only show up at opening)
    while entry is None and now() < deadline:
        try:
            entry = find_entry(api.schedule(d, d), d, label_time, name_filter)
        except Exception as exc:  # noqa: BLE001
            log(f"schedule fetch failed: {exc}")
        if entry is None:
            log(f"class {label} not found yet")
            time.sleep(20 if now() < open_dt - timedelta(seconds=30) else 1)
    if entry is None:
        notify("❌ Arbox: לא נמצא שיעור", f"{label} – לא מצאתי שיעור בשעה הזו (חג? שינוי מערכת?)", "x", 4)
        return "failed"

    sid = int(entry["id"])
    log(f"target schedule_id={sid} name='{class_name(entry)}' free={entry.get('free')} booked={entry.get('user_booked')}")
    if entry.get("user_booked"):
        log("already booked – nothing to do")
        return "already"
    if entry.get("user_in_standby"):
        log("already on waitlist – nothing to do")
        return "already"

    sleep_until(open_dt - timedelta(seconds=FIRE_EARLY_SEC))
    last_err = ""
    attempt = 0
    while now() < deadline:
        attempt += 1
        try:
            api.register(sid)
            log(f"REGISTERED on attempt {attempt}")
            notify("✅ נרשמת ל-WOD", f"{label} – ההרשמה הצליחה אוטומטית", "white_check_mark")
            return "booked"
        except AlreadyRegistered:
            log("already registered")
            return "already"
        except ClassFull as exc:
            log(f"class full: {exc}")
            if cfg.get("join_standby_if_full", True):
                try:
                    api.join_standby(sid)
                    notify("⏳ השיעור מלא – נכנסת לרשימת המתנה", f"{label} – אם יתפנה מקום תקבל מייל מ-Arbox", "hourglass", 4)
                    return "standby"
                except AlreadyRegistered:
                    return "already"
                except Exception as sexc:  # noqa: BLE001
                    notify("⚠️ השיעור מלא", f"{label} – גם הכניסה לרשימת המתנה נכשלה: {sexc}", "warning", 4)
                    return "full"
            notify("⚠️ השיעור מלא", f"{label} – לא נרשמת", "warning", 4)
            return "full"
        except Exception as exc:  # noqa: BLE001  (e.g. registration not open yet)
            last_err = str(exc)
            if attempt <= 3 or attempt % 10 == 0:
                log(f"attempt {attempt}: {last_err}")
            time.sleep(RETRY_INTERVAL_SEC)
    notify("❌ ההרשמה האוטומטית נכשלה", f"{label} – {last_err[:150]}. היכנס ל-Arbox ידנית!", "x", 5)
    return "failed"


DAY_WORDS = {
    "sun": 6, "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5,
    "ראשון": 6, "שני": 0, "שלישי": 1, "רביעי": 2, "חמישי": 3, "שישי": 4, "שבת": 5,
}


def next_week_start(today: date) -> date:
    """The coming Sunday (tomorrow if today is Saturday; a week from today if today is Sunday)."""
    return today + timedelta(days=((6 - today.weekday()) % 7) or 7)


def _day_from_token(tok: str) -> Optional[int]:
    t = tok.lower()
    if t[:3] in DAY_WORDS and t.isascii():
        return DAY_WORDS[t[:3]]
    if t in DAY_WORDS:
        return DAY_WORDS[t]
    if len(t) > 3 and t[0] in "בל" and t[1:] in DAY_WORDS:       # "בראשון", "בשלישי"
        return DAY_WORDS[t[1:]]
    return None


_ISO_DATE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_SLASH_DATE = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?(?!\d)")
_DOT_DATE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})(?!\d)")     # 3 parts only: "8.10" could be a time


def _extract_date(raw: str, today: date) -> Tuple[Optional[date], str, Optional[str]]:
    """Explicit date inside an entry: 2026-11-20, 20/11/2026, 20/11/26, 20.11.26 or 20/11 (no year = this year,
    or next year if that date is long past). Returns (date or None, the text without the date, error or None)."""
    m = _ISO_DATE.search(raw)
    if m:
        try:
            return date.fromisoformat(m.group(0)), raw.replace(m.group(0), " "), None
        except ValueError:
            return None, raw, "תאריך לא תקין"
    m = _SLASH_DATE.search(raw) or _DOT_DATE.search(raw)
    if not m:
        return None, raw, None
    dd, mo, yy = int(m.group(1)), int(m.group(2)), m.group(3)
    year = (2000 + int(yy) if len(yy) == 2 else int(yy)) if yy else today.year
    try:
        d = date(year, mo, dd)
        if not yy and d < today - timedelta(days=30):
            d = date(year + 1, mo, dd)
    except ValueError:
        return None, raw, "תאריך לא תקין"
    return d, raw[:m.start()] + " " + raw[m.end():], None


def parse_plan_text(text: str, today: date) -> Tuple[List[Dict[str, str]], List[str], date]:
    """'ראשון 07:00, tue 19:00, 2026-11-26 07:00' -> dated entries for the coming Sun..Sat week."""
    week_start = next_week_start(today)
    entries: List[Dict[str, str]] = []
    errors: List[str] = []
    if text.strip().lower() in ("", "none", "-", "ללא", "אין"):
        return entries, errors, week_start
    text = re.sub(r"\s+ו(?=[א-ת])", ", ", text)     # "ראשון 07:00 ושלישי 19:00" -> two entries
    for raw in re.split(r"[,;\n]+", text):
        raw = raw.strip()
        if not raw:
            continue
        d_explicit, rest, date_err = _extract_date(raw, today)
        if date_err:
            errors.append(f"'{raw}' - {date_err}")
            continue
        m_time = re.search(r"(?<!\d)(\d{1,2})[:.](\d{2})(?!\d)", rest) or re.search(r"(?<!\d)(\d{1,2})(?!\d)", rest)
        if not m_time:
            errors.append(f"'{raw}' - לא מצאתי שעה")
            continue
        hh, mm = int(m_time.group(1)), int(m_time.group(2)) if m_time.lastindex == 2 else 0
        if hh > 23 or mm > 59:
            errors.append(f"'{raw}' - שעה לא תקינה")
            continue
        if d_explicit:
            d = d_explicit
        else:
            idx = next((i for i in (_day_from_token(t) for t in re.findall(r"\w+", raw)) if i is not None), None)
            if idx is None:
                errors.append(f"'{raw}' - לא מצאתי יום")
                continue
            days_ahead = (idx - today.weekday()) % 7
            d = today + timedelta(days=days_ahead or 7)   # nearest such day, never today itself
        e = {"date": d.isoformat(), "time": f"{hh:02d}:{mm:02d}"}
        if re.search(r"הנפות|lifting", raw, re.IGNORECASE):
            e["class_name_contains"] = "W.LIFTING"
        if e not in entries:
            entries.append(e)
    entries.sort(key=lambda e: (e["date"], e["time"]))
    return entries, errors, week_start


def fmt_entry(p: Dict[str, str]) -> str:
    d = date.fromisoformat(p["date"])
    suffix = " (הנפות)" if p.get("class_name_contains") else ""
    return f"{he_day(d)} {d.strftime('%d/%m')} {p['time']}{suffix}"


def cmd_set_plan(text: str) -> int:
    cfg = load_config()
    today = now().date()
    entries, errors, week_start = parse_plan_text(text, today)
    if errors or (not entries and text.strip().lower() not in ("none", "-", "ללא", "אין")):
        msg = "; ".join(errors) or "לא הבנתי את הטקסט"
        log(f"plan NOT saved: {msg}")
        gh_error("התוכנית לא נשמרה", f"{msg} (הטקסט שהוזן: {text!r})")
        notify("❌ התוכנית לא נשמרה", f"{msg}. דוגמה: ראשון 07:00, שלישי 19:00  או  20/11 09:00", "x", 4)
        return 1
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for p in cfg.get("plan", []):                       # already-saved entries for the rest of this week
        if today <= date.fromisoformat(p["date"]) < week_start:
            merged.setdefault((p["date"], p["time"]), p)
    for e in entries:                                   # never duplicate an entry that is already saved
        merged.setdefault((e["date"], e["time"]), e)
    cfg["plan"] = sorted(merged.values(), key=lambda p: (p["date"], p["time"]))
    save_config(cfg)
    summary = ", ".join(fmt_entry(p) for p in entries) or "אין שיעורים"
    log(f"plan saved: {summary}")
    notify("📋 התוכנית לשבוע הבא נשמרה", summary, "calendar")
    return 0


def cmd_catchup() -> int:
    cfg = load_config()
    targets = due_targets(cfg, now(), catchup=True)
    if not targets:
        log("nothing to catch up")
        return 0
    api = make_api()
    api.login()
    api.resolve_ids()
    rc = 0
    for open_dt, class_dt, c in targets:
        log(f"catch-up {class_dt.isoformat()}")
        if book_one(api, cfg, open_dt, class_dt, c["time"], entry_name_filter(cfg, c)) == "failed":
            gh_error("catch-up נכשל", f"לא הצלחתי להירשם לשיעור {class_dt.strftime('%Y-%m-%d %H:%M')}")
            rc = 1
    return rc


def cmd_remind() -> int:
    cfg = load_config()
    ws = next_week_start(now().date())
    mine = [p for p in cfg.get("plan", []) if ws <= date.fromisoformat(p["date"]) <= ws + timedelta(days=6)]
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    click = f"https://github.com/{repo}/actions/workflows/plan.yml" if repo else ""
    if mine:
        notify("📋 התוכנית לשבוע הבא", "כבר מוגדר: " + ", ".join(fmt_entry(p) for p in mine) + ". ללחוץ כדי לשנות", "calendar", 3, click)
    else:
        notify("📋 לבחור אימונים לשבוע הבא", "עוד לא הגדרת. ללחוץ כדי לבחור", "calendar", 4, click)
    return 0


def make_api() -> Arbox:
    token = os.environ.get("ARBOX_ACCESS_TOKEN")
    if token:
        return Arbox(token=token, refresh=os.environ.get("ARBOX_REFRESH_TOKEN"))
    email, password = os.environ.get("ARBOX_EMAIL"), os.environ.get("ARBOX_PASSWORD")
    if not email or not password:
        raise RuntimeError("Missing ARBOX_ACCESS_TOKEN (or ARBOX_EMAIL / ARBOX_PASSWORD) secrets")
    return Arbox(email, password)


def cmd_run() -> int:
    cfg = load_config()
    targets = due_targets(cfg, now())
    if not targets:
        log("no registration opening in this window – exiting")
        return 0
    api = make_api()
    api.login()
    api.resolve_ids()
    rc = 0
    for open_dt, class_dt, c in targets:
        log(f"class {class_dt.isoformat()} – registration opens {open_dt.strftime('%a %H:%M')}")
        status = book_one(api, cfg, open_dt, class_dt, c["time"], entry_name_filter(cfg, c))
        log(f"result: {status}")
        if status == "failed":
            gh_error("ההרשמה נכשלה", f"לא הצלחתי להירשם לשיעור {class_dt.strftime('%Y-%m-%d %H:%M')}")
            rc = 1
    return rc


def cmd_book(d_str: str, hhmm: str) -> int:
    cfg = load_config()
    d = date.fromisoformat(d_str)
    h, m = map(int, hhmm.split(":"))
    class_dt = datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)
    api = make_api()
    api.login()
    api.resolve_ids()
    plan_entry = next((p for p in cfg.get("plan", [])
                       if p["date"] == d_str and p["time"] == hhmm), None)
    status = book_one(api, cfg, now(), class_dt, hhmm, entry_name_filter(cfg, plan_entry))
    log(f"result: {status}")
    if status == "failed":
        gh_error("ההרשמה נכשלה", f"לא הצלחתי להירשם לשיעור {class_dt.strftime('%Y-%m-%d %H:%M')}")
    return 0 if status != "failed" else 1


def cmd_discover() -> int:
    api = make_api()
    api.login()
    p = api.profile()
    print("activeBoxes:", p.get("activeBoxes"), " activeLocationsBox:", p.get("activeLocationsBox"))
    for ub in p.get("users_boxes") or []:
        box = ub.get("box") or {}
        print(f"  users_box: box_fk={ub.get('box_fk')} name={box.get('name')} active={ub.get('active')} locations_box_fk={ub.get('locations_box_fk')}")
    api.resolve_ids()
    print("memberships:")
    for m in api.memberships():
        mt = m.get("membership_types") or {}
        print(f"  id={m.get('id')} active={m.get('active')} type={mt.get('name')} end={m.get('end')}")
    today = now().date()
    print("\nclasses (today .. +3 days):")
    for e in api.schedule(today, today + timedelta(days=3)):
        print(f"  {e.get('date')} {e.get('time')}  {class_name(e):<20} free={e.get('free')}/{e.get('max_users')}"
              f" booked={bool(e.get('user_booked'))} standby={bool(e.get('user_in_standby'))} id={e.get('id')}")
    return 0


def cmd_status(d_str: str = "", hhmm: str = "") -> int:
    """Report, for each upcoming planned class (or one specific class), whether the
    user is booked, on the standby list, or not registered. Writes status.json so
    the result can be read back from the repo; never registers or changes anything."""
    cfg = load_config()
    at = now()
    if d_str and hhmm:
        plan_entry = next((p for p in cfg.get("plan", [])
                           if p["date"] == d_str and p["time"] == hhmm), None)
        targets = [dict(plan_entry) if plan_entry else {"date": d_str, "time": hhmm}]
    else:
        targets = [
            p for p in cfg.get("plan", [])
            if _class_dt(date.fromisoformat(p["date"]), p["time"]) >= at
        ]
    targets = sorted(targets, key=lambda p: (p["date"], p["time"]))

    results: List[Dict[str, Any]] = []
    if targets:
        api = make_api()
        api.login()
        api.resolve_ids()
        d_from = min(date.fromisoformat(p["date"]) for p in targets)
        d_to = max(date.fromisoformat(p["date"]) for p in targets) + timedelta(days=1)
        entries = api.schedule(d_from, d_to)
        for p in targets:
            d = date.fromisoformat(p["date"])
            class_dt = _class_dt(d, p["time"])
            entry = find_entry(entries, d, p["time"], entry_name_filter(cfg, p))
            if entry is None:
                status = "not_found"
            elif entry.get("user_booked"):
                status = "booked"
            elif entry.get("user_in_standby"):
                status = "standby"
            else:
                status = "not_registered"
            results.append({
                "date": p["date"],
                "time": p["time"],
                "day_he": he_day(d),
                "class_name": class_name(entry) if entry else None,
                "status": status,
                "free": entry.get("free") if entry else None,
                "max_users": entry.get("max_users") if entry else None,
                "registration_open": at >= class_dt - timedelta(hours=OPEN_HOURS_BEFORE),
            })

    payload = {"checked_at": at.isoformat(), "classes": results}
    with open(STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")

    labels = {"booked": "רשום ✅", "standby": "ברשימת המתנה ⏳",
              "not_registered": "לא רשום ❌", "not_found": "השיעור לא נמצא ❓"}
    if not results:
        log("status: no upcoming planned classes")
    for r in results:
        log(f"status {r['date']} {r['time']} ({r['day_he']}): {labels[r['status']]}"
            f" free={r['free']}/{r['max_users']} registration_open={r['registration_open']}")
    return 0


def main(argv: List[str]) -> int:
    mode = argv[1] if len(argv) > 1 else "run"
    try:
        if mode == "run":
            return cmd_run()
        if mode == "discover":
            return cmd_discover()
        if mode == "set-plan":
            return cmd_set_plan(argv[2] if len(argv) > 2 else os.environ.get("PLAN_TEXT", ""))
        if mode == "catchup":
            return cmd_catchup()
        if mode == "remind":
            return cmd_remind()
        if mode == "test-notify":
            notify("🏋️ בדיקה", "הבוט של Arbox מחובר להתראות ✅", "tada")
            return 0
        if mode == "book" and len(argv) == 4:
            return cmd_book(argv[2], argv[3])
        if mode == "status":
            return cmd_status(argv[2] if len(argv) > 3 else "", argv[3] if len(argv) > 3 else "")
        print(__doc__)
        return 2
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR: {exc}")
        gh_error(f"{mode} נכשל", str(exc))
        if mode in ("run", "set-plan", "catchup", "book"):
            notify(f"❌ בוט Arbox נכשל ({mode})", f"{str(exc)[:180]} – כדאי לבדוק / להירשם ידנית", "x", 5)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
