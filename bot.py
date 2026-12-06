"""
בוט "תהילים כל יום" – מעלה כל יום ריל של הפרק היומי לאינסטגרם.

כללים:
  * פרק אחד ביום, לפי הסדר (יחידה = פרק, עם כל החלקים שלו).
  * ימי חול: העלאה בשעה POST_TIME (ברירת מחדל 19:30, שעון ישראל).
  * ערב שבת / ערב חג: העלאה מוקדמת, לפחות שעתיים לפני השקיעה.
  * שבת / חג: לא מעלים. הפרק של השבת עולה שעה אחרי צאת השבת/החג.
  * הבוט רץ כל חצי שעה (GitHub Actions) ומחליט לבד אם הגיע הזמן להעלות.

הרצה:
  python bot.py                 # בודק אם צריך להעלות, ומעלה
  python bot.py --dry-run       # מראה מה היה קורה, בלי להעלות
  python bot.py --check         # רק בודק אם הגיע זמן העלאה (ל-GitHub Actions)
  python bot.py --plan 21       # מדפיס תוכנית העלאות ל-21 הימים הבאים
  python bot.py --build N       # בונה את הסרטון של יחידה N לבדיקה (out/)
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from astral import LocationInfo
from astral.sun import sun
from pyluach import dates as hdates

ROOT = Path(__file__).resolve().parent
TZ = ZoneInfo("Asia/Jerusalem")
CITY = LocationInfo("Ashkelon", "Israel", "Asia/Jerusalem", 31.668, 34.571)
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
# רשימת הפרקים נבנית לבד מתיקיית images: 001_1.png, 001_2.png ... 150_1.png
UNITS = [{"chapter": c, "images": sorted((f"images/{p.name}" for p in (ROOT / "images").glob(f"{c:03d}_*.png")),
                                         key=lambda s: int(Path(s).stem.split("_")[1]))}
         for c in range(1, 151)]
STATE_FILE = ROOT / "state.json"
LEARN_FILE = ROOT / "learn.json"
LEARN = json.loads(LEARN_FILE.read_text(encoding="utf-8")) if LEARN_FILE.exists() else {}

GRAPH = "https://graph.instagram.com/v21.0"   # מתעדכן לבד לפי סוג המפתח (connect())
IG_GRAPH = "https://graph.instagram.com/v21.0"
FB_GRAPH = "https://graph.facebook.com/v21.0"


# ---------------------------------------------------------------- dates
def sunset(day: dt.date) -> dt.datetime:
    return sun(CITY.observer, date=day, tzinfo=TZ)["sunset"]


def is_holy(day: dt.date) -> bool:
    """שבת או יום טוב (לפי לוח ארץ ישראל)."""
    if day.weekday() == 5:
        return True
    h = hdates.HebrewDate.from_pydate(day)
    return bool(h.festival(israel=True, include_working_days=False))


def holy_end(day: dt.date) -> dt.datetime:
    """הרגע שבו מותר להעלות אחרי רצף של שבת/חג שמכיל את day."""
    while is_holy(day + dt.timedelta(days=1)):
        day += dt.timedelta(days=1)
    return sunset(day) + dt.timedelta(minutes=CONFIG["minutes_after_holy_end"])


def day_kind(day: dt.date) -> str:
    if is_holy(day):
        return "holy"
    return "erev" if is_holy(day + dt.timedelta(days=1)) else "weekday"


def planned_slot(day: dt.date) -> str:
    """השעה המתוכננת להעלאה ביום הזה.
    ברוב הימים: השעה הכי טובה שהבוט למד מהנתונים (learn.json).
    בחלק מהימים (explore_rate) הוא מנסה שעה אחרת מהרשימה, כדי להמשיך ללמוד."""
    import random
    kind = day_kind(day)
    slots = CONFIG["slots"][kind]
    best = LEARN.get("best", {}).get(kind, CONFIG["default_slot"][kind])
    test = CONFIG.get("slot_test") or {}
    if test.get(kind) and test["from"] <= day.isoformat() <= test["until"]:
        # ניסוי מסודר: מחליפים לסירוגין בין השעות שבניסוי, כדי שלכל שעה יהיו מספיק ריילס להשוואה
        d, n = dt.date.fromisoformat(test["from"]), 0
        while d < day:
            n += day_kind(d) == kind
            d += dt.timedelta(days=1)
        return test[kind][n % len(test[kind])]
    rng = random.Random(day.toordinal())  # אותה החלטה בכל הרצה באותו יום
    if rng.random() < CONFIG["explore_rate"]:
        return rng.choice(slots)
    return best


def release_time(day: dt.date) -> dt.datetime:
    """מתי הפרק של היום הזה מותר/אמור לעלות."""
    if is_holy(day):
        return holy_end(day)
    hh, mm = map(int, planned_slot(day).split(":"))
    target = dt.datetime.combine(day, dt.time(hh, mm), TZ)
    if day_kind(day) == "erev":  # ערב שבת / ערב חג – לעולם לא מאוחר משעתיים לפני השקיעה
        latest = sunset(day) - dt.timedelta(minutes=CONFIG["minutes_before_sunset_on_erev"])
        target = min(target, latest)
    return target


def is_forbidden(now: dt.datetime) -> bool:
    """האם עכשיו שבת/חג (כולל מרווח ביטחון)."""
    for offset in (-1, 0):
        day = (now + dt.timedelta(days=offset)).date()
        if is_holy(day + dt.timedelta(days=1)) and not is_holy(day):
            start = sunset(day) - dt.timedelta(minutes=40)
            end = holy_end(day + dt.timedelta(days=1))
            if start <= now < end:
                return True
    day = now.date()
    if is_holy(day) and now < holy_end(day):
        return True
    return False


# ---------------------------------------------------------------- hebrew text
def growth_adjusted(rows, window_days=90, near_days=14):
    """מתקן את החשיפה של כל ריל לפי הגודל של העמוד באותה תקופה, כדי שהשוואות (שעה, מוזיקה, כיתוב)
    יישארו הוגנות גם כשהעמוד גדל: ריל נמדד מול חציון הריילס שעלו סביבו (±near_days),
    ומתורגם ל"חשיפות במונחים של היום" (מול חציון 28 הימים האחרונים).
    נכנסים רק ריילס מ-window_days הימים האחרונים – ניסויים ישנים מתיישנים והבוט ממשיך ללמוד מחדש.
    מוסיף לכל שורה את המפתח "adj" ומחזיר רק את השורות שבחלון."""
    import statistics
    pts = [(dt.datetime.fromisoformat(r["at"]), r) for r in rows if r.get("at") and r.get("reach")]
    if not pts:
        return []
    last = max(t for t, _ in pts)
    pts = [(t, r) for t, r in pts if (last - t).days <= window_days]
    recent = [r["reach"] for t, r in pts if (last - t).days <= 28] or [r["reach"] for _, r in pts]
    today = statistics.median(recent)
    out = []
    for t, r in pts:
        near = [x["reach"] for u, x in pts if abs((u - t).days) <= near_days]
        base = statistics.median(near) if len(near) >= 3 else today
        r["adj"] = round(r["reach"] / base * today) if base else r["reach"]
        out.append(r)
    return out


def gematria(n: int) -> str:
    ones = "אבגדהוזחט"
    tens = "יכלמנסעפצ"
    hundreds = "קרשת"
    s = ""
    while n >= 400:
        s += "ת"; n -= 400
    if n >= 100:
        s += hundreds[n // 100 - 1]; n %= 100
    if n == 15:
        s += "טו"; n = 0
    elif n == 16:
        s += "טז"; n = 0
    if n >= 10:
        s += tens[n // 10 - 1]; n %= 10
    if n:
        s += ones[n - 1]
    return s[:-1] + '"' + s[-1] if len(s) > 1 else s + "'"


def hebrew_date(day: dt.date) -> str:
    return (hdates.HebrewDate.from_pydate(day).hebrew_date_string()
            .replace("״", '"').replace("׳", "'").replace(" חשון ", " מרחשוון "))


BUILT = {}  # פרטים על הריל האחרון שנבנה (מוזיקה, אורך) – נשמרים ב-state לסטטיסטיקות
MARKETING_FILE = ROOT / "marketing.json"


def cta_index(day: dt.date) -> int:
    """ניסוי A/B על משפט ההנעה לפעולה בכיתוב.
    עד שלכל נוסח יש 3 ריילס – מחליפים לפי הסדר. אחר כך: ברוב הימים הנוסח שהביא הכי הרבה
    הצטרפויות (תגובות "תהילים" ביחס לחשיפה), ובחלק מהימים נוסח אחר – כדי להמשיך לבדוק."""
    import random
    variants = CONFIG.get("cta_variants") or [""]
    force = CONFIG.get("cta_force") or {}  # ניסוי שמשה חיים אישר – נוסח קבוע עד תאריך מסוים
    if force.get("index") is not None and day.isoformat() <= force.get("until", ""):
        return int(force["index"]) % len(variants)
    m = json.loads(MARKETING_FILE.read_text(encoding="utf-8")) if MARKETING_FILE.exists() else {}
    stats = m.get("cta", {})
    counts = [stats.get(str(i), {}).get("n", 0) for i in range(len(variants))]
    if min(counts) < 3:
        return min(range(len(variants)), key=lambda i: (counts[i], (i - day.toordinal()) % len(variants)))
    rng = random.Random(day.toordinal() * 7 + 1)
    if rng.random() < CONFIG.get("cta_explore_rate", 0.2):
        return rng.randrange(len(variants))
    return int(m.get("cta_best", 0))


def hook_index(day: dt.date) -> int:
    """ניסוי פתיח: 0 = פתיח הלוגו, 1 = מתחילים מיד בפרק עם מספר הפרק גדול למעלה.
    עד שלכל גרסה יש 8 ריילס עם נתוני צפייה – לסירוגין בזוגות של יומיים. אחר כך: ברוב הימים הגרסה
    שמחזיקה צופים יותר זמן (אחוז צפייה ממוצע), ובחלק מהימים השנייה – כדי להמשיך לבדוק."""
    import random
    if not (CONFIG.get("hook_test") or {}).get("enabled"):
        return 0
    m = json.loads(MARKETING_FILE.read_text(encoding="utf-8")) if MARKETING_FILE.exists() else {}
    stats = m.get("hook", {})
    rng = random.Random(day.toordinal() * 13 + 5)
    if min(stats.get(str(i), {}).get("n", 0) for i in (0, 1)) < 8:
        # אושר ב-23/11/2026: הפתיחה המיידית מובילה (19% צפייה מול 8%), אז היא ברירת המחדל,
        # והלוגו עולה רק בחלק קטן מהימים (אקראי, כדי לא להתערבב עם ניסוי השעות) עד שיש לו 8 ריילס
        default = int((CONFIG.get("hook_test") or {}).get("default", 1))
        return 1 - default if rng.random() < CONFIG.get("hook_explore_rate", 0.2) else default
    best = int(m.get("hook_best", day.toordinal() % 2))
    return 1 - best if rng.random() < CONFIG.get("hook_explore_rate", 0.2) else best


def caption(unit: dict, day: dt.date, cta: int = 0) -> str:
    variants = CONFIG.get("cta_variants") or [""]
    return CONFIG["caption"].format(
        chapter=gematria(unit["chapter"]),
        hebrew_date=hebrew_date(day),
        group_link=CONFIG["whatsapp_link"],
        cta=variants[cta % len(variants)],
    )


# ---------------------------------------------------------------- state
def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"posted": []}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def slots_released(now: dt.datetime) -> list:
    """רשימת הימים (מתחילת המחזור) שהפרק שלהם כבר מותר לעלות."""
    start = dt.date.fromisoformat(CONFIG["cycle_start"])
    out, day = [], start
    while day <= now.date():
        if release_time(day) <= now:
            out.append(day)
        day += dt.timedelta(days=1)
    return out


def next_job(now: dt.datetime, state: dict):
    """מחזיר (יחידה, יום) אם צריך להעלות עכשיו, אחרת None.
    קודם משלימים את פרקי ההשלמה (catch_up), ואז ממשיכים במחזור לפי הסדר.
    כל עוד יש פיגור, אפשר עד max_posts_per_day ריילס ביום, בהפרש של חצי שעה לפחות."""
    if is_forbidden(now):
        return None
    posted = state["posted"]
    if posted:
        last = dt.datetime.fromisoformat(posted[-1]["at"])
        if now - last < dt.timedelta(minutes=25):
            return None
        today_count = sum(1 for p in posted if dt.datetime.fromisoformat(p["at"]).date() == now.date())
        if today_count >= CONFIG["max_posts_per_day"]:
            return None
    by_chapter = {u["chapter"]: u for u in UNITS}
    done_catch = {p["chapter"] for p in posted if p.get("kind") == "catch_up"}
    for ch in CONFIG.get("catch_up", []):
        if ch not in done_catch:
            return by_chapter[ch], now.date(), "catch_up"
    released = slots_released(now)
    done = sum(1 for p in posted if p.get("kind", "cycle") == "cycle")
    if done >= len(released):
        return None
    # פיגור (למשל אחרי תקלה): משלימים בהדרגה – לא יותר משני פרקים ביום, לא בלילה (07:00–23:00),
    # והשני רק אחרי שעת ההעלאה הרגילה של היום ולפחות 3 שעות אחרי הראשון.
    if released[done] < now.date():
        today_posts = [dt.datetime.fromisoformat(p["at"]) for p in posted
                       if dt.datetime.fromisoformat(p["at"]).date() == now.date()]
        if not (7 <= now.hour < 23) or len(today_posts) >= 2:
            return None
        if today_posts and (released[-1] != now.date() or now - max(today_posts) < dt.timedelta(hours=3)):
            return None
    idx = done % len(UNITS)  # בסוף הספר מתחילים מחזור חדש
    return UNITS[idx], released[done], "cycle"


# ---------------------------------------------------------------- video
def text_amount(path: Path) -> float:
    """כמה טקסט יש בעמוד: אחוז הפיקסלים הכהים באזור הפסוקים (בין הכותרת ללוגו)."""
    from PIL import Image
    im = Image.open(path).convert("L").resize((270, 480))
    box = im.crop((20, 90, 250, 360))  # אזור הפסוקים
    dark = sum(1 for v in box.getdata() if v < 110)
    return dark / (box.width * box.height)


def reading_times(pages, join_secs):
    """זמן לכל עמוד לפי כמות הטקסט בו: עמוד מלא ~ full_page_seconds, עמוד קצר פחות.
    כל עמוד לפחות min_page_seconds, וכל הריל לפחות min_reel_seconds."""
    full = CONFIG.get("full_page_seconds", 32)
    lo = CONFIG.get("min_page_seconds", 8)
    ref = CONFIG.get("full_page_ink", 0.16)
    t = [max(lo, min(full * 1.15, full * text_amount(p) / ref)) for p in pages]
    need = CONFIG.get("min_reel_seconds", 30) - join_secs
    if sum(t) < need:
        t = [x * need / sum(t) for x in t]
    cap = CONFIG.get("max_reel_seconds", 180) - join_secs
    if sum(t) > cap:  # פרקים ארוכים מאוד (כמו קי"ט) – לא יותר מ-3 דקות
        t = [max(lo * 0.75, x * cap / sum(t)) for x in t]
    return [round(x, 2) for x in t]


def build_video(unit: dict, out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    frames = [(ROOT / p, CONFIG["seconds_per_page"]) for p in unit["images"]]
    missing = [str(p) for p, _ in frames if not p.exists()]
    if not missing and CONFIG.get("replace_phone_with_qr", True):
        # מוריד את מספר הטלפון מתחתית התמונה ושם במקומו QR לקבוצה (לא נוגע בקבצים המקוריים)
        import design
        (ROOT / "out" / "clean").mkdir(parents=True, exist_ok=True)
        frames = [(design.clean_footer(p, ROOT / "out" / "clean" / p.name, CONFIG["whatsapp_link"]), s)
                  if "out" not in p.parts else (p, s) for p, s in frames]
    # חלקים צריכים להיות רצופים (_1, _2, ...). אם חסר חלק – לא מעלים פרק חלקי.
    nums = sorted(int(Path(p).stem.split("_")[1]) for p in unit["images"])
    if not nums or nums != list(range(1, len(nums) + 1)):
        missing.append(f"חלק חסר (קיימים: {nums})")
    if missing:
        raise FileNotFoundError(f"חסרות תמונות לפרק {unit['chapter']}: {missing}")
    join = ROOT / CONFIG["join_image"]
    join_secs = CONFIG["seconds_join"] if join.exists() else 0
    # לפחות min_reel_seconds (ברירת מחדל 30) – הזמן מתחלק שווה בין עמודי הפרק, כדי שיהיה זמן לקרוא
    frames = [(f, s) for f, s in zip([f for f, _ in frames], reading_times([f for f, _ in frames], join_secs))]
    if join_secs:
        frames.append((join, join_secs))
    hook = hook_index(dt.datetime.now(TZ).date())
    BUILT["hook"] = hook
    if hook == 1 and frames[0][1] > 4:
        import design
        ht = (CONFIG.get("hook_test") or {})
        hs = float(ht.get("secs", 2.5))
        hp = design.hook_frame(frames[0][0], f"פרק {gematria(unit['chapter'])}", ht.get("sub", "תהילים כל יום - פרק אחד ביום"),
                               ROOT / "out" / "hook.png")
        frames = [(hp, hs), (frames[0][0], round(frames[0][1] - hs, 2))] + frames[1:]
    total = sum(s for _, s in frames)

    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for path, secs in frames:
        cmd += ["-loop", "1", "-t", str(secs), "-i", str(path)]
    tracks = sorted((ROOT / "assets" / "music").glob("*.mp3"))
    music = tracks[unit["chapter"] % len(tracks)] if tracks else ROOT / CONFIG["music"]
    # אם הבוט כבר אימת שסגנון מוזיקה מסוים מביא יותר חשיפה – ברוב הפרקים בוחרים ממנו (ובשאר ממשיכים לגוון ולבדוק)
    try:
        import random
        from music_styles import STYLES
        mk = json.loads((ROOT / "marketing.json").read_text(encoding="utf-8"))
        best = mk.get("music_best_style")
        if tracks and best in STYLES and random.Random(unit["chapter"] * 31).random() < 0.7:
            pool = [t for t in tracks if t.name.split("_")[0] in STYLES[best]]
            if pool:
                music = pool[unit["chapter"] % len(pool)]
    except Exception:
        pass
    # ניסוי מוזיקה שמשה חיים אישר: בימי חול, לסירוגין לפי זוגיות הפרק – פרק זוגי עם קטע מהרשימה
    # (שומאן "סצנות ילדים"), פרק אי-זוגי עם קטע רגיל שאינו מהרשימה, כדי להשוות ביניהם
    mt = CONFIG.get("music_test") or {}
    today = dt.datetime.now(TZ).date()
    if tracks and mt.get("tracks") and today.isoformat() <= mt.get("until", "") and day_kind(today) == "weekday":
        pool = [t for t in tracks if t.name.split("_")[0] in mt["tracks"]]
        rest = [t for t in tracks if t not in pool]
        if pool and rest:
            if unit["chapter"] % 2 == 0:
                music = pool[(unit["chapter"] // 2) % len(pool)]
            elif music in pool:
                music = rest[unit["chapter"] % len(rest)]
            BUILT["music_test"] = "test" if music in pool else "control"
    BUILT["music"], BUILT["secs"] = music.stem if music.exists() else None, total
    if music.exists():
        cmd += ["-stream_loop", "-1", "-i", str(music)]
    else:
        cmd += ["-f", "lavfi", "-t", str(total), "-i", "anullsrc=r=44100:cl=stereo"]
    a = len(frames)
    fx = "".join(
        f"[{i}:v]scale=1080:1920:force_original_aspect_ratio=decrease,"
        f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=white,setsar=1,fps=30,format=yuv420p[v{i}];"
        for i in range(a))
    intro = ROOT / "assets" / "intro.mp4"
    if CONFIG.get("intro", True) and intro.exists() and BUILT.get("hook") != 1:
        # פתיח: הלוגו צף פנימה, ואז מעבר רך לפרק
        cmd += ["-i", str(intro)]
        idur, xf = 1.6, 0.4
        fx += "".join(f"[v{i}]" for i in range(a)) + f"concat=n={a}:v=1:a=0,settb=AVTB,fps=30[vp];"
        fx += (f"[{a + 1}:v]settb=AVTB,fps=30,format=yuv420p,setsar=1[vi];"
               f"[vi][vp]xfade=transition=fade:duration={xf}:offset={round(idur - xf, 2)},format=yuv420p[v];")
        total = round(total + idur - xf, 2)
    else:
        fx += "".join(f"[v{i}]" for i in range(a)) + f"concat=n={a}:v=1:a=0[v];"
    fx += f"[{a}:a]atrim=0:{total},afade=t=in:d=0.8,afade=t=out:st={max(total - 1.5, 0)}:d=1.5,asetpts=N/SR/TB[a]"
    cmd += ["-filter_complex", fx, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-profile:v", "high", "-preset", "medium", "-crf", "20",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
            "-movflags", "+faststart", "-t", str(total), str(out)]
    subprocess.run(cmd, check=True)
    return out


# ---------------------------------------------------------------- instagram
def _clean(kw):
    for k in ("params", "data"):
        if isinstance(kw.get(k), dict) and "access_token" in kw[k]:
            kw[k]["access_token"] = kw[k]["access_token"].strip().strip('"').strip()
    if kw.get("headers", {}).get("Authorization"):
        kw["headers"]["Authorization"] = "OAuth " + kw["headers"]["Authorization"][6:].strip().strip('"').strip()
    return kw


def ig_request(method, url, **kw):
    kw = _clean(kw)
    import requests
    for attempt in range(3):
        r = requests.request(method, url, timeout=120, **kw)
        if r.status_code < 500:
            break
        time.sleep(10 * (attempt + 1))
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram API {r.status_code}: {r.text}")
    return r.json()


def host_video(video: Path) -> str:
    """מעלה את הסרטון לענף 'media' במאגר (ציבורי) ומחזיר כתובת שאינסטגרם יכול להוריד ממנה.
    בענף נשמר תמיד רק הסרטון האחרון (force push), כדי שהמאגר לא יתנפח."""
    repo = os.environ["GITHUB_REPOSITORY"]
    name = f"reel_{int(time.time())}.mp4"
    work = ROOT / "out" / "media"
    work.mkdir(parents=True, exist_ok=True)
    (work / name).write_bytes(video.read_bytes())
    remote = f"https://x-access-token:{os.environ['GITHUB_TOKEN']}@github.com/{repo}.git"
    git = lambda *a: subprocess.run(["git", "-C", str(work), *a], check=True, capture_output=True)
    git("init", "-q", "-b", "media")
    git("-c", "user.name=tehilim-bot", "-c", "user.email=bot@users.noreply.github.com",
        "add", name)
    git("-c", "user.name=tehilim-bot", "-c", "user.email=bot@users.noreply.github.com",
        "commit", "-q", "-m", "reel")
    git("push", "-q", "--force", remote, "media")
    time.sleep(15)
    return f"https://raw.githubusercontent.com/{repo}/media/{name}"


COVER = {}  # כתובת תמונת השער של הריל הנוכחי (נקבעת ב-main)


def create_container(uid: str, video: Path, text: str, token: str, media_type: str = "REELS") -> str:
    if media_type == "STORIES":
        base = {"media_type": "STORIES", "access_token": token}
    else:
        base = {"media_type": "REELS", "caption": text, "share_to_feed": "true",
                "thumb_offset": "500", "access_token": token}
        if COVER.get("url"):
            base["cover_url"] = COVER["url"]
    # דרך 1: העלאה ישירה של הקובץ
    try:
        c = ig_request("POST", f"{GRAPH}/{uid}/media", data={**base, "upload_type": "resumable"})
        if "uri" in c:
            data = video.read_bytes()
            ig_request("POST", c["uri"], headers={
                "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(len(data))}, data=data)
            return c["id"]
    except RuntimeError as e:
        print("resumable upload not available, falling back to video_url:", e)
    # דרך 2: אינסטגרם מוריד את הסרטון מכתובת ציבורית
    url = host_video(video)
    c = ig_request("POST", f"{GRAPH}/{uid}/media", data={**base, "video_url": url})
    return c["id"]


def connect(token: str):
    token = token.strip().strip('"').strip()
    """מזהה את סוג המפתח ומחזיר (מזהה חשבון האינסטגרם, שם המשתמש).
    מפתח של 'התחברות עם אינסטגרם' עובד מול graph.instagram.com;
    מפתח של פייסבוק / משתמש מערכת (Unified login) עובד מול graph.facebook.com."""
    global GRAPH
    try:
        me = ig_request("GET", f"{IG_GRAPH}/me", params={"fields": "user_id,username", "access_token": token})
        GRAPH = IG_GRAPH
        return me["user_id"], me.get("username")
    except RuntimeError as e:
        print("not an Instagram-login token, trying Facebook Graph:", str(e)[:200])
    GRAPH = FB_GRAPH
    pages = ig_request("GET", f"{FB_GRAPH}/me/accounts", params={
        "fields": "name,instagram_business_account{id,username}", "access_token": token, "limit": 100})
    for pg in pages.get("data", []):
        ig = pg.get("instagram_business_account")
        if ig:
            return ig["id"], ig.get("username")
    # מפתח של משתמש מערכת (Unified login) – פונים ישירות למזהה חשבון האינסטגרם
    if CONFIG.get("ig_user_id"):
        ig = ig_request("GET", f"{FB_GRAPH}/{CONFIG['ig_user_id']}", params={
            "fields": "id,username", "access_token": token})
        return ig["id"], ig.get("username")
    me = ig_request("GET", f"{FB_GRAPH}/me", params={"fields": "id,name", "access_token": token})
    raise RuntimeError(f"לא נמצא חשבון אינסטגרם מקושר למפתח הזה (משתמש: {me})")


def publish(video: Path, text: str, token: str, media_type: str = "REELS") -> str:
    uid, _ = connect(token)
    cid = create_container(uid, video, text, token, media_type)
    for _ in range(60):  # עד 10 דקות עיבוד
        st = ig_request("GET", f"{GRAPH}/{cid}", params={"fields": "status_code,status", "access_token": token})
        if st.get("status_code") == "FINISHED":
            break
        if st.get("status_code") == "ERROR":
            raise RuntimeError(f"Instagram processing error: {st}")
        time.sleep(10)
    else:
        raise RuntimeError("Instagram processing timeout")
    pub = ig_request("POST", f"{GRAPH}/{uid}/media_publish", data={"creation_id": cid, "access_token": token})
    return pub["id"]


def publish_reel(video: Path, text: str, token: str) -> str:
    return publish(video, text, token, "REELS")


# ---------------------------------------------------------------- status page
def write_status(now: dt.datetime) -> None:
    state = load_state()
    posted = state["posted"]
    have = {u["chapter"] for u in UNITS if u["images"]}
    missing = [c for c in range(1, 151) if c not in have]
    # מתי כל פרק חסר יידרש (לפי המחזור הנוכחי)
    start = dt.date.fromisoformat(CONFIG["cycle_start"])
    need = {}
    for c in missing:
        d = start + dt.timedelta(days=c - 1)
        while d < now.date():
            d += dt.timedelta(days=150)
        need[c] = d
    catch_left = [c for c in CONFIG.get("catch_up", []) if c not in
                  {p["chapter"] for p in posted if p.get("kind") == "catch_up"}]
    lines = ["# סטטוס הבוט – תהילים כל יום 📖", "",
             f"_עודכן: {now:%d/%m/%Y}_", ""]
    lines += ["## מה עלה לאחרונה", "", "| מתי | פרק | סוג | סטורי |", "|---|---|---|---|"]
    for p in posted[-10:][::-1]:
        when = dt.datetime.fromisoformat(p["at"]).strftime("%d/%m %H:%M")
        kind = "השלמה" if p.get("kind") == "catch_up" else "יומי"
        lines.append(f"| {when} | {gematria(p['chapter'])} | {kind} | {'✅' if p.get('story_id') else '—'} |")
    if not posted:
        lines.append("| — | עדיין לא עלה כלום | | |")
    lines += ["", "## הבא בתור", ""]
    if catch_left:
        lines.append(f"- השלמה: נשארו {len(catch_left)} פרקים ({', '.join(gematria(c) for c in catch_left)})")
    first = start
    for i in range(7):
        day = max(now.date(), first) + dt.timedelta(days=i)
        n = (day - first).days % len(UNITS)
        lines.append(f"- {day:%d/%m} – פרק {gematria(UNITS[n]['chapter'])}, בערך ב-{release_time(day):%H:%M}"
                     + (" (אחרי שבת/חג)" if is_holy(day) else ""))
    if LEARN.get("best"):
        lines += ["", "## שעות העלאה שנלמדו", "",
                  f"- ימי חול: {LEARN['best'].get('weekday', '—')}  |  ערב שבת/חג: {LEARN['best'].get('erev', '—')}",
                  f"- לפי מתי העוקבים מחוברים: {LEARN.get('by_followers', {})}",
                  f"- עודכן: {LEARN.get('updated', '—')[:10]}"]
    lines += ["", "## תמונות שחסרות", ""]
    if missing:
        soon = [c for c in missing if (need[c] - now.date()).days <= 21]
        if soon:
            lines.append("**⚠️ דחוף (נדרש בשלושת השבועות הקרובים):** " +
                         ", ".join(f"{gematria(c)} ({need[c]:%d/%m})" for c in soon))
            lines.append("")
        lines.append(f"סה\"כ חסרים {len(missing)} פרקים: " + ", ".join(gematria(c) for c in missing))
        lines.append("")
        lines.append(f"הראשון שיידרש: פרק {gematria(min(missing, key=lambda c: need[c]))} "
                     f"ב-{min(need.values()):%d/%m/%Y}")
    else:
        lines.append("אין – כל 150 הפרקים קיימים ✅")
    replied = ROOT / "replied.json"
    if replied.exists():
        r = json.loads(replied.read_text(encoding="utf-8"))
        lines += ["", "## תגובות \"תהילים\"", "",
                  f"- נענו עד היום: {len(r.get('done', []))}",
                  f"- הודעות פרטיות שנשלחו: {sum(1 for x in r.get('done', []) if x.get('dm'))}"]
    (ROOT / "STATUS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true", help="only report whether a post is due")
    ap.add_argument("--plan", type=int, metavar="DAYS")
    ap.add_argument("--build", type=int, metavar="UNIT")
    ap.add_argument("--now", help="ISO time, for testing")
    ap.add_argument("--whoami", action="store_true", help="בדיקת חיבור לאינסטגרם")
    ap.add_argument("--status", action="store_true", help="כתיבת STATUS.md")
    args = ap.parse_args()

    if args.status:
        write_status(dt.datetime.now(TZ))
        return

    if args.whoami:
        t = os.environ.get("IG_TOKEN", "")
        print(f"IG_TOKEN: אורך {len(t)}, מתחיל ב-{t.strip()[:3]!r}, רווחים/שורות בקצוות: {t != t.strip()}")
        uid, username = connect(os.environ["IG_TOKEN"])
        print(f"מחובר לאינסטגרם: @{username} (id {uid}) דרך {GRAPH}")
        lim = ig_request("GET", f"{GRAPH}/{uid}/content_publishing_limit",
                         params={"fields": "quota_usage,config", "access_token": os.environ["IG_TOKEN"]})
        print("מכסת פרסום:", lim)
        return

    if args.plan:
        start = max(dt.date.fromisoformat(CONFIG["cycle_start"]), dt.datetime.now(TZ).date())
        first = dt.date.fromisoformat(CONFIG["cycle_start"])
        for i in range(args.plan):
            day = start + dt.timedelta(days=i)
            n = (day - first).days % len(UNITS)
            rt = release_time(day)
            tag = "שבת/חג" if is_holy(day) else ("ערב שבת/חג" if is_holy(day + dt.timedelta(days=1)) else "")
            print(f"{day} {day.strftime('%a')}  {hebrew_date(day):<16} פרק {gematria(UNITS[n]['chapter']):<5} "
                  f"עולה ב-{rt.strftime('%a %d/%m %H:%M')}  {tag}")
        return

    if args.build:
        unit = UNITS[args.build - 1]
        out = build_video(unit, ROOT / "out" / f"unit_{args.build:03d}.mp4")
        print(out)
        print(caption(unit, dt.datetime.now(TZ).date()))
        return

    now = dt.datetime.fromisoformat(args.now).astimezone(TZ) if args.now else dt.datetime.now(TZ)
    state = load_state()
    job = next_job(now, state)
    wait = 0
    if not job and args.check:
        # הגעה מוקדמת: אם ההעלאה מתוכננת בשעה הקרובה – מתחילים עכשיו ומחכים עד הדקה המדויקת,
        # כך שעיכובים של GitHub לא גורמים לפספס את שעת השיא
        lead = dt.timedelta(minutes=CONFIG.get("early_start_minutes", 55))
        soon = next_job(now + lead, state)
        if soon and soon[2] == "cycle":
            target = release_time(soon[1])
            if now < target <= now + lead and not is_forbidden(target):
                job, wait = soon, int((target - now).total_seconds()) + 5
    if not job:
        print(f"{now:%Y-%m-%d %H:%M} – אין מה להעלות עכשיו.")
        return
    unit, day, kind = job
    if args.check:
        if os.environ.get("IG_TOKEN_SET", "true") != "true":
            print("IG_TOKEN עדיין לא הוגדר – מדלג (שום פרק לא מסומן כהועלה).")
            return
        print(f"due: chapter {unit['chapter']} of {day}" + (f" – מחכה {wait // 60} דקות לשעה המדויקת" if wait else ""))
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write(f"post=true\nwait={wait}\n")
        return
    cta = cta_index(now.date())
    text = caption(unit, day if day == now.date() else now.date(), cta)
    ovr_file = ROOT / "overrides.json"
    ovr = json.loads(ovr_file.read_text(encoding="utf-8")) if ovr_file.exists() else {}
    if str(unit["chapter"]) in ovr.get("caption", {}):  # כיתוב שתוקן ידנית מהדשבורד
        text = ovr["caption"][str(unit["chapter"])]
    print(f"מעלה את פרק {gematria(unit['chapter'])} (של {day})\n{text}")
    if args.dry_run:
        return
    import extras
    ded = None
    try:
        ded = extras.take_dedication()
    except Exception as e:
        print("קריאת תור ההקדשות נכשלה:", e)
    if ded:
        text = extras.dedication_caption(text, ded)
        print("מוקדש", ded["text"])
    video = build_video(extras.apply_dedication(unit, ded) if ded else unit, ROOT / "out" / "reel.mp4")
    cov = ROOT / "docs" / "6dd35a90fba60637" / "covers" / f"{unit['chapter']:03d}.jpg"
    if CONFIG.get("reel_cover", True) and cov.exists():
        COVER["url"] = (f"https://raw.githubusercontent.com/{os.environ.get('GITHUB_REPOSITORY', 'mozssss-ai/tehilim-bot')}"
                        f"/main/docs/6dd35a90fba60637/covers/{unit['chapter']:03d}.jpg")
    # תמונת השער: אם אינסטגרם לא מצליח להוריד אותה מכתובת אחת – מנסים כתובת שנייה (GitHub Pages),
    # ורק אם גם זה נכשל מעלים בלי שער (כדי שהפרק יעלה בכל מקרה)
    cover_urls = [COVER["url"]] if COVER.get("url") else []
    if cover_urls:
        cover_urls.append(f"https://mozssss-ai.github.io/tehilim-bot/6dd35a90fba60637/covers/{unit['chapter']:03d}.jpg")
    media_id = None
    for i, cu in enumerate(cover_urls):
        COVER["url"] = cu
        try:
            media_id = publish_reel(video, text, os.environ["IG_TOKEN"])
            break
        except RuntimeError as e:
            print(f"העלאה עם תמונת שער ({i + 1}/{len(cover_urls)}) נכשלה:", str(e)[:300])
            time.sleep(20)
    if media_id is None:
        if cover_urls:
            print("מעלה בלי תמונת שער")
        COVER.clear()
        media_id = publish_reel(video, text, os.environ["IG_TOKEN"])
    COVER.clear()
    if ded:
        try:
            extras.finish_dedication(ded, unit, media_id, os.environ["IG_TOKEN"])
        except Exception as e:
            print("סיום ההקדשה נכשל:", e)
    story_id = None
    if CONFIG.get("also_story", True):
        try:
            dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                        "-of", "csv=p=0", str(video)], capture_output=True, text=True).stdout or 0)
            parts = max(1, int(-(-dur // 59)))  # סטורי מוגבל לדקה – מפצלים לחלקים שווים
            seg = dur / parts
            story_ids = []
            for i in range(parts):
                part = video
                if parts > 1:
                    part = ROOT / "out" / f"story_{i + 1}.mp4"
                    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{i * seg:.2f}", "-i", str(video),
                                    "-t", f"{seg:.2f}", "-c:v", "libx264", "-crf", "20", "-c:a", "aac",
                                    "-movflags", "+faststart", str(part)], check=True)
                story_ids.append(publish(part, "", os.environ["IG_TOKEN"], "STORIES"))
            story_id = ",".join(story_ids)
            print(f"הועלה גם לסטורי ({parts} חלקים):", story_id)
        except Exception as e:  # סטורי שנכשל לא מבטל את הריל
            print("העלאת הסטורי נכשלה:", e)
    more = []
    try:
        more = extras.after_reel(unit, day, kind, media_id, os.environ["IG_TOKEN"], publish)
    except Exception as e:  # תוספת שנכשלה לא מבטלת את הריל
        print("תוספת נכשלה:", e)
    slot = planned_slot(day) if (kind == "cycle" and day == now.date() and day_kind(day) != "holy") else None
    state["posted"].append({"chapter": unit["chapter"], "day": day.isoformat(), "kind": kind,
                            "day_kind": day_kind(day), "slot": slot,
                            "at": now.isoformat(timespec="minutes"), "media_id": media_id,
                            "story_id": story_id, "cta": cta, "hook": BUILT.get("hook", 0),
                            "music": BUILT.get("music"), "secs": BUILT.get("secs"),
                            "dedication": ded["text"] if ded else None, "extras": more})
    save_state(state)
    if str(unit["chapter"]) in ovr.get("caption", {}):
        ovr["caption"].pop(str(unit["chapter"]))
        ovr_file.write_text(json.dumps(ovr, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"הועלה בהצלחה: {media_id}")


if __name__ == "__main__":
    sys.exit(main())
