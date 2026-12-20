"""תוספות שיווק: סטורי שבת שלום, ריל סיום הספר, והקדשות שמגיעות מהצופים בהודעה פרטית.
כל תוספת נדלקת רק אם היא מסומנת true ב-config.json (אחרי אישור של משה חיים):
  shabbat_story, siyum_reel, dedications
"""
import datetime as dt
import json
import re
import subprocess
from pathlib import Path

import bot
import design

ROOT = Path(__file__).resolve().parent
DED_FILE = ROOT / "dedications.json"
OUT = ROOT / "out"
CFG = bot.CONFIG

PREFIXES = ["לרפואה שלמה של", "לרפואה שלמה ל", "לרפואה שלמה", "לרפואת", "לעילוי נשמת", "לעלוי נשמת", "לעילוי נשמתו של",
            "להצלחת", "להצלחה של", "לזיווג הגון ל", "לזיווגו של", "לזיווגה של", "לזיווג", "לזרע של קיימא ל",
            "לזרע של קיימא", "לשמירת", "לישועת", "לשלום", "לפרנסה טובה ל", "לשחרור"]
ALLOWED = re.compile(r"^[א-ת\s'\"׳״\-\(\),\.]+$")
EMOJI = re.compile("[‍ -⯿︀-️\U0001f000-\U0001ffff]")
BAD = ["זין", "כוס", "שרמוט", "זונה", "מניאק", "חרא", "בן זונה", "מזדיין", "הומו", "נאצי", "ערבי", "מוות ל"]


def load_ded():
    return json.loads(DED_FILE.read_text(encoding="utf-8")) if DED_FILE.exists() else {"queue": [], "done": [], "seen": []}


def save_ded(d):
    DED_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_dedication(msg: str):
    """מחזיר נוסח הקדשה תקין (למשל 'לרפואת יוסף בן שרה') או None."""
    t = EMOJI.sub("", (msg or "").replace("\n", " "))  # אימוג'י כמו 🙏🏼 לא נכנסים לנוסח, אבל גם לא פוסלים אותו
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^(הפרק|פרק)?\s*(מוקדש|להקדיש|הקדשה|אשמח להקדיש|נא להקדיש)[:\s]*", "", t).strip()
    start = min((t.find(p) for p in PREFIXES if p in t), default=-1)
    if start < 0:
        return None
    t = t[start:].strip(" .,")
    if not (6 <= len(t) <= 60) or not ALLOWED.match(t) or any(b in t for b in BAD):
        return None
    return t


def card_video(png: Path, out: Path, secs: float = 8, track: str = None) -> Path:
    """תמונה סטטית -> סרטון קצר עם מנגינה (מנגינת החג, אם יש)."""
    tracks = sorted((ROOT / "assets" / "music").glob("*.mp3"))
    music = tracks[dt.date.today().toordinal() % len(tracks)] if tracks else None
    if track and (ROOT / "assets" / "music" / "holiday" / f"{track}.mp3").exists():
        music = ROOT / "assets" / "music" / "holiday" / f"{track}.mp3"
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-t", str(secs), "-i", str(png)]
    cmd += ["-stream_loop", "-1", "-i", str(music)] if music else ["-f", "lavfi", "-t", str(secs), "-i", "anullsrc=r=44100:cl=stereo"]
    cmd += ["-filter_complex",
            "[0:v]scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=white,"
            f"setsar=1,fps=30,format=yuv420p[v];[1:a]atrim=0:{secs},afade=t=in:d=0.6,afade=t=out:st={secs - 1.2}:d=1.2[a]",
            "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-crf", "20", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", "-t", str(secs), str(out)]
    subprocess.run(cmd, check=True)
    return out


# ---------------------------------------------------------------- dedication applied to a reel
def take_dedication():
    """מוציא את ההקדשה הבאה מהתור (או None)."""
    if not CFG.get("dedications"):
        return None
    d = load_ded()
    return d["queue"][0] if d["queue"] else None


def apply_dedication(unit: dict, ded: dict) -> dict:
    """מחזיר עותק של הפרק שבו לתמונה הראשונה נוסף פס הקדשה."""
    OUT.mkdir(exist_ok=True)
    first = ROOT / unit["images"][0]
    (OUT / "ded").mkdir(parents=True, exist_ok=True)
    new = OUT / "ded" / first.name
    if CFG.get("replace_phone_with_qr", True):
        first = design.clean_footer(first, OUT / "ded" / ("clean_" + first.name), CFG["whatsapp_link"])
    design.dedicate(first, f"הפרק מוקדש {ded['text']}", new)
    return {**unit, "images": [str(new.relative_to(ROOT))] + unit["images"][1:]}


def dedication_caption(text: str, ded: dict) -> str:
    lines = text.split("\n")
    t = ded["text"]
    icon = "🕯️" if re.search(r"נשמת|לעילוי|ז\"ל|זצ\"ל", t) else "🙏"  # נר רק לעילוי נשמה
    lines.insert(1, f"{icon} הפרק מוקדש {t}")
    return "\n".join(lines)


def finish_dedication(ded: dict, unit: dict, media_id: str, token: str):
    d = load_ded()
    d["queue"] = [q for q in d["queue"] if q["id"] != ded["id"]]
    rec = {**ded, "chapter": unit["chapter"], "media_id": media_id,
           "posted": dt.datetime.now(bot.TZ).isoformat(timespec="minutes")}
    try:
        bot.connect(token)  # bot.py רץ כ-__main__, ולכן העותק של bot כאן עוד לא יודע מול איזה שרת לפנות
        link = bot.ig_request("GET", f"{bot.GRAPH}/{media_id}",
                              params={"fields": "permalink", "access_token": token}).get("permalink", "")
        icon = "🕯️" if re.search(r"נשמת|לעילוי|ז\"ל|זצ\"ל", ded["text"]) else "🙏"
        send_dm(ded["user_id"], f"הפרק של היום – פרק {bot.gematria(unit['chapter'])} – מוקדש {ded['text']} {icon}\n"
                                f"{link}\nשתפו אותו עם המשפחה והחברים, ושתהיה בשורה טובה 🙏", token)
        rec["notified"] = True
    except Exception as e:  # מחוץ לחלון של 24 שעות אינסטגרם לא מאפשר לשלוח – הם כבר קיבלו תאריך מראש
        rec["notify_error"] = str(e)[:200]
    d["done"].append(rec)
    save_ded(d)


# ---------------------------------------------------------------- messaging
def _page(token):
    for p in bot.ig_request("GET", f"{bot.FB_GRAPH}/me/accounts",
                            params={"fields": "id,access_token,instagram_business_account", "access_token": token}).get("data", []):
        if (p.get("instagram_business_account") or {}).get("id") == CFG.get("ig_user_id"):
            return p
    return None


def send_dm(user_id: str, text: str, token: str):
    uid, _ = bot.connect(token)
    body = {"recipient": {"id": user_id}, "message": {"text": text}}
    try:
        return bot.ig_request("POST", f"{bot.GRAPH}/{uid}/messages", json=body, params={"access_token": token})
    except RuntimeError:
        page = _page(token)
        if not page:
            raise
        return bot.ig_request("POST", f"{bot.FB_GRAPH}/{page['id']}/messages", json=body,
                              params={"access_token": page["access_token"]})


def conversations(token):
    uid, username = bot.connect(token)
    fields = "participants,messages.limit(5){id,message,from,created_time}"
    try:
        r = bot.ig_request("GET", f"{bot.GRAPH}/{uid}/conversations",
                           params={"platform": "instagram", "fields": fields, "access_token": token})
    except RuntimeError:
        page = _page(token)
        if not page:
            raise
        r = bot.ig_request("GET", f"{bot.FB_GRAPH}/{page['id']}/conversations",
                           params={"platform": "instagram", "fields": fields, "access_token": page["access_token"]})
    return r.get("data", []), uid, username


def queue_eta(position: int) -> str:
    """באיזה יום תעלה ההקדשה במקום ה-position בתור (פרק אחד ביום, בלי שבת)."""
    day = dt.datetime.now(bot.TZ).date()
    st = bot.load_state()
    if any(p["day"] == day.isoformat() and p["kind"] == "cycle" for p in st["posted"]):
        day += dt.timedelta(days=1)
    day += dt.timedelta(days=position)  # פרק אחד בכל יום; הפרק של שבת/חג עולה במוצאי השבת/החג
    return bot.hebrew_date(day) + (" (במוצאי השבת/החג)" if bot.is_holy(day) else "")


def check_inbox(token):
    """קורא הודעות פרטיות חדשות. הקדשה בפורמט תקין נכנסת לתור, והשולח מקבל אישור עם התאריך."""
    if not CFG.get("dedications"):
        return
    d = load_ded()
    seen = set(d["seen"])
    convs, uid, username = conversations(token)
    CORRECT = re.compile(r"תיקון|טעות|לתקן|תתקנו|במקום|התכוונתי|סליחה")
    CANCEL = re.compile(r"^\s*(בטל|ביטול|לבטל|תבטלו)")

    def dm(user, msg, item=None):
        try:
            send_dm(user, msg, token)
        except Exception as e:
            if item is not None:
                item["confirm_error"] = str(e)[:200]

    for c in convs:
        # הודעות מגיעות מהחדשה לישנה – מטפלים מהישנה לחדשה, כדי שתיקון יבוא אחרי ההקדשה המקורית
        for m in reversed((c.get("messages") or {}).get("data", [])):
            frm = m.get("from") or {}
            if m["id"] in seen or frm.get("id") == uid or frm.get("username") == username:
                continue
            seen.add(m["id"])
            d["seen"].append(m["id"])
            age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(m["created_time"].replace("+0000", "+00:00"))
            if age > dt.timedelta(hours=23):
                continue
            msg, user = m.get("message", ""), frm.get("id")
            pending = [q for q in d["queue"] if q.get("user_id") == user]
            if CANCEL.search(msg) and pending:
                d["queue"].remove(pending[-1])
                dm(user, f"ההקדשה \"{pending[-1]['text']}\" בוטלה. אפשר לשלוח הקדשה חדשה בכל עת 🙏")
                continue
            text = parse_dedication(msg)
            if text:
                if any(q["text"] == text for q in d["queue"]):
                    continue
                if pending and CORRECT.search(msg):
                    # תיקון של הקדשה שעוד לא עלתה – מחליפים את הנוסח ושומרים על המקום בתור
                    item = pending[-1]
                    item.update({"text": text, "corrected": dt.datetime.now(bot.TZ).isoformat(timespec="minutes")})
                    eta = queue_eta(d["queue"].index(item))
                    dm(user, f"תיקנו ✓\nהפרק יוקדש {text}.\nההקדשה תעלה בפרק של {eta}.", item)
                    print("הקדשה תוקנה:", text)
                    continue
                item = {"id": m["id"], "user_id": user, "username": frm.get("username", ""),
                        "text": text, "received": dt.datetime.now(bot.TZ).isoformat(timespec="minutes")}
                d["queue"].append(item)
                eta = queue_eta(len(d["queue"]) - 1)
                posted = [x for x in d.get("done", []) if x.get("user_id") == user]
                extra = ""
                if pending:
                    extra = "\n\nאם רציתם לתקן את ההקדשה הקודמת ולא להוסיף עוד אחת – כתבו: תיקון: והנוסח הנכון."
                elif CORRECT.search(msg) and posted:
                    extra = (f"\n\nההקדשה הקודמת כבר עלתה בפרק {bot.gematria(posted[-1]['chapter'])} ואי אפשר לשנות פרק שעלה, "
                             "לכן נקדיש לכם בנוסח המתוקן את הפרק הזה.")
                dm(user, f"קיבלנו, תודה 🙏\nהפרק יוקדש {text}.\nההקדשה תעלה בפרק של {eta} – בתמונה ובכיתוב.\n"
                         f"רוצים לתקן? כתבו: תיקון: והנוסח הנכון. לביטול כתבו: ביטול." + extra, item)
                print("הקדשה חדשה בתור:", text)
            elif any(k in msg for k in CFG.get("comment_keywords", ["תהילים"])):
                # כתבו "תהילים" בהודעה פרטית – שולחים את הקישור לקבוצה (פעם בשבוע לכל אדם לכל היותר)
                sent = d.setdefault("link_sent", {})
                last = sent.get(user)
                if not last or dt.datetime.now(bot.TZ) - dt.datetime.fromisoformat(last) > dt.timedelta(days=7):
                    dm(user, CFG["dm_message"].format(group_link=CFG["whatsapp_link"]))
                    sent[user] = dt.datetime.now(bot.TZ).isoformat(timespec="minutes")
                    print("נשלח קישור לקבוצה בהודעה פרטית")
            elif re.search(r"הקדש|מוקדש|לרפוא|לעילוי|נשמת|תיקון", msg):
                dm(user, "כדי להקדיש פרק, שלחו הודעה אחת בנוסח הזה:\n"
                         "לרפואת יוסף בן שרה / לעילוי נשמת יוסף בן שרה\n(שם + שם האם)\n"
                         "לתיקון הקדשה ששלחתם: תיקון: והנוסח הנכון.")
    d["seen"] = d["seen"][-500:]
    save_ded(d)


# ---------------------------------------------------------------- stories / reels around the daily reel
HOLIDAY_TRACK = {"ראש השנה": "rosh_hashana", "יום כיפור": "yom_kippur", "סוכות": "sukkot",
                 "שמיני עצרת": "simchat_torah", "פסח": "pesach", "שבועות": "shavuot", "חנוכה": "chanukah",
                 "פורים": "purim", "ט״ו בשבט": "tu_bishvat", "ל״ג בעומר": "lag_baomer", "ט״ו באב": "tu_beav"}
ORDINAL = ["ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי", "שביעי", "שמיני"]
MINOR = {"פורים": ('פורים שמח', "ונהפוך הוא", "crown"),
         "ט״ו בשבט": ('ט"ו בשבט שמח', "ראש השנה לאילנות", "tree"),
         "ל״ג בעומר": ('ל"ג בעומר שמח', "הילולת רבי שמעון בר יוחאי", "bonfire"),
         "ט״ו באב": ('ט"ו באב', "יום טוב לישראל", "grapes")}


def _fest(day, working):
    from pyluach import dates as hd
    return hd.HebrewDate.from_pydate(day).festival(israel=True, hebrew=True, include_working_days=working)


def erev_track(day):
    """המנגינה לסטורי של ערב חג (None בשבת רגילה)."""
    return HOLIDAY_TRACK.get(_fest(day + dt.timedelta(days=1), False) or "")


def minor_story(day):
    """סטורי לחגים שאינם יום טוב – עולה בערב שבו החג נכנס (אחרי הפרק היומי).
    מחזיר dict או None."""
    tom = day + dt.timedelta(days=1)
    f = _fest(tom, True)
    if not f or _fest(tom, False):
        return None
    if f == "חנוכה":
        k, x = 1, tom
        while _fest(x - dt.timedelta(days=1), True) == "חנוכה":
            k, x = k + 1, x - dt.timedelta(days=1)
        if k > 8:
            return None
        return {"title": "חנוכה שמח", "subtitle": f"נר {ORDINAL[k - 1]} של חנוכה", "icon": "chanukiah", "lit": k,
                "question": "מדליקים יחד – גם אתם איתנו?", "track": "chanukah", "key": f"chanukah{k}"}
    if f in MINOR and _fest(day, True) != f:
        t, s, icon = MINOR[f]
        return {"title": t, "subtitle": s, "icon": icon, "lit": 0, "question": "החג הזה – גם אתם איתנו?",
                "track": HOLIDAY_TRACK[f], "key": HOLIDAY_TRACK[f]}
    return None


GREETINGS = {  # חג -> (ברכה, שם החג להצגה)
    "ראש השנה": ("שנה טובה ומתוקה", "ראש השנה"),
    "יום כיפור": ("גמר חתימה טובה", "יום הכיפורים"),
    "סוכות": ("חג שמח", "חג הסוכות"),
    "שמיני עצרת": ("חג שמח", "שמחת תורה"),
    "פסח": ("חג כשר ושמח", "חג הפסח"),
    "שבועות": ("חג שמח", "חג השבועות"),
}


def shabbat_texts(day: dt.date):
    """day = ערב שבת/חג. מחזיר (כותרת, תת-כותרת, שאלה)."""
    from pyluach import dates as hd, parshios
    nxt = day + dt.timedelta(days=1)
    h = hd.HebrewDate.from_pydate(nxt)
    fest = h.festival(israel=True, hebrew=True, include_working_days=False)
    if fest:
        greet, name = GREETINGS.get(fest, ("חג שמח", fest))
        if fest == "פסח" and h.day == 21:
            greet, name = "חג שמח", "שביעי של פסח"
        if nxt.weekday() == 5:
            if len(greet) <= 8:
                greet = "שבת שלום ו" + greet
            else:
                name = "שבת שלום · " + name
        q = "היום הקדוש הזה – גם אתם איתנו?" if fest == "יום כיפור" else "החג הזה – גם אתם איתנו?"
        return greet, name, q
    p = parshios.getparsha_string(hd.GregorianDate.from_pydate(nxt), israel=True, hebrew=True)
    return "שבת שלום", (f"פרשת {p}" if p else ""), "השבת הזאת – גם אתם איתנו?"


OVR_FILE = ROOT / "overrides.json"


def load_ovr():
    return json.loads(OVR_FILE.read_text(encoding="utf-8")) if OVR_FILE.exists() else {"caption": {}, "story": {}}


def story_override(day, texts):
    """תיקון ידני מהדשבורד לכותרת/תת-כותרת של סטורי שבת/חג בתאריך מסוים."""
    o = load_ovr().get("story", {}).get(day.isoformat())
    if not o:
        return texts
    return (o.get("title") or texts[0], o.get("subtitle", texts[1]), texts[2])


def story_jobs(day, today):
    """הסטוריז הנוספים של היום, לפי הסדר: [(שם, פונקציה שבונה את הסרטון)]."""
    jobs = []
    if CFG.get("shabbat_story") and bot.day_kind(day) == "erev" and day == today:
        def shabbat():
            title, sub, q = story_override(day, shabbat_texts(day))
            return card_video(design.shabbat_story(title, sub, OUT / "shabbat.png", q), OUT / "shabbat.mp4",
                              12 if erev_track(day) else 8, erev_track(day))
        jobs.append(("shabbat_story", shabbat))
    ms = minor_story(day) if day == today else None
    if ms and CFG.get("holiday_stories", True):
        def holiday():
            o = load_ovr().get("story", {}).get(day.isoformat()) or {}
            png = design.shabbat_story(o.get("title") or ms["title"], o.get("subtitle", ms["subtitle"]), OUT / "holiday.png",
                                       ms["question"], ms["icon"], ms["lit"])
            return card_video(png, OUT / "holiday.mp4", 12, ms["track"])
        jobs.append(("holiday_story", holiday))
    if day == today and CFG.get("dedications") and today.weekday() in CFG.get("dedication_invite_days", [6, 2]):
        jobs.append(("invite_story", lambda: card_video(design.invite_story(OUT / "invite.png"), OUT / "invite.mp4", 8)))
    return jobs


def after_reel(unit, day, kind, media_id, token, publish):
    """רץ אחרי שהריל היומי (והסטורי שלו) עלו."""
    OUT.mkdir(exist_ok=True)
    done = []
    today = dt.datetime.now(bot.TZ).date()
    already = {x[0] for p in bot.load_state()["posted"] if p.get("at", "")[:10] == today.isoformat()
               for x in (p.get("extras") or [])}
    daily = kind == "cycle"  # סטוריז נוספים רק אחרי הפרק היומי (לא אחרי השלמות), ופעם אחת ביום
    # אם מוגדר מרווח (אושר ב-06/12/2026) – הסטוריז הנוספים עולים בהמשך היום, אחד בכל פעם (post_pending_stories)
    # בערב שבת/חג, אם הריל עלה מאוחר ואין זמן לחכות – עולים מיד כמו קודם
    late_erev = bot.day_kind(today) == "erev" and \
        dt.datetime.now(bot.TZ) >= bot.sunset(today) - dt.timedelta(minutes=150)
    if daily and (not CFG.get("extra_story_delay_minutes") or late_erev):
        for name, make in story_jobs(day, today):
            if name not in already:
                done.append((name, publish(make(), "", token, "STORIES")))
    if CFG.get("siyum_reel") and unit["chapter"] == 150 and kind == "cycle":
        v = card_video(design.siyum_card(OUT / "siyum.png"), OUT / "siyum.mp4", 12)
        cap = ("סיימנו יחד את ספר התהילים! 🎉📖\nתודה לכל מי שאמר איתנו, פרק אחרי פרק.\n"
               "מחר מתחילים מחזור חדש מפרק א' – זה הזמן הכי טוב להצטרף.\n"
               "כתבו \"תהילים\" בתגובה ונשלח לכם קישור בפרטי 💬\n\n#תהילים #תהיליםכליום #סיוםספרתהילים")
        rid = publish(v, cap, token, "REELS")
        done.append(("siyum_reel", rid))
        try:
            done.append(("siyum_story", publish(v, "", token, "STORIES")))
        except Exception as e:
            print("סטורי סיום נכשל:", e)
    return done


# ---------------------------------------------------------------- delayed extra stories
def pending_story(now):
    """מחזיר (רשומת הריל של היום, שם, פונקציה) אם הגיע הזמן לסטורי הנוסף הבא, אחרת None.
    כל סטורי נוסף עולה extra_story_delay_minutes אחרי הריל/הסטורי הקודם, אחד בכל הרצה.
    בערב שבת/חג – לכל המאוחר שעה לפני כניסת השבת, ולעולם לא בשבת ובחג."""
    delay = CFG.get("extra_story_delay_minutes")
    if not delay or bot.is_forbidden(now) or bot.is_forbidden(now + dt.timedelta(minutes=45)):
        return None
    today = now.date()
    posted = bot.load_state()["posted"]
    recs = [p for p in posted if p.get("kind") == "cycle" and p.get("day") == today.isoformat()
            and p.get("at", "")[:10] == today.isoformat()]
    if not recs:
        return None
    rec = recs[-1]
    already = {x[0] for p in posted if p.get("at", "")[:10] == today.isoformat() for x in (p.get("extras") or [])}
    jobs = [j for j in story_jobs(today, today) if j[0] not in already]
    if not jobs:
        return None
    last = dt.datetime.fromisoformat(rec.get("extras_at") or rec["at"])
    due = last + dt.timedelta(minutes=delay)
    if bot.day_kind(today) == "erev":
        due = min(due, bot.sunset(today) - dt.timedelta(minutes=130))
    if now < due:
        return None
    return rec, jobs[0][0], jobs[0][1]


def post_pending_stories(now, token):
    job = pending_story(now)
    if not job:
        print("אין סטורי נוסף שממתין עכשיו.")
        return
    _, name, make = job
    OUT.mkdir(exist_ok=True)
    sid = bot.publish(make(), "", token, "STORIES")
    state = bot.load_state()
    rec = [p for p in state["posted"] if p.get("kind") == "cycle" and p.get("day") == now.date().isoformat()
           and p.get("at", "")[:10] == now.date().isoformat()][-1]
    rec.setdefault("extras", []).append([name, sid])
    rec["extras_at"] = now.isoformat(timespec="minutes")
    bot.save_state(state)
    print(f"עלה סטורי נוסף: {name} ({sid})")


if __name__ == "__main__":
    import argparse
    import os
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--stories-due", action="store_true", help="exit 0 אם יש סטורי נוסף שצריך לעלות עכשיו")
    ap.add_argument("--post-stories", action="store_true")
    ap.add_argument("--now", help="ISO time, for testing")
    a = ap.parse_args()
    now = dt.datetime.fromisoformat(a.now).astimezone(bot.TZ) if a.now else dt.datetime.now(bot.TZ)
    if a.stories_due:
        j = pending_story(now)
        print(f"due: {j[1]}" if j else "no extra story due")
        sys.exit(0 if j else 1)
    if a.post_stories:
        post_pending_stories(now, os.environ.get("IG_TOKEN", ""))
