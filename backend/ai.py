"""Demo-mode language understanding + room scoring. Rule-based: NO language model is connected."""
import re, datetime as dt

_AD = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_M = r"(am|pm|ص|م)"
_RANGE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*" + _M + r"?\s*(?:to|until|till|-|–|إلى|الى|حتى)\s*(\d{1,2})(?::(\d{2}))?\s*" + _M + "?")

def is_ar(s): return bool(re.search(r"[\u0600-\u06FF]", s))

def _h(h, mer):
    m = {"am": "a", "ص": "a", "pm": "p", "م": "p"}.get(mer or "")
    if m == "p" and h < 12: return h + 12
    if m == "a" and h == 12: return 0
    if m is None and 1 <= h < 8: return h + 12  # library hours assumption
    return h


_MON = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        "يناير": 1, "فبراير": 2, "مارس": 3, "ابريل": 4, "أبريل": 4, "مايو": 5, "يونيو": 6, "يوليو": 7, "اغسطس": 8, "أغسطس": 8,
        "سبتمبر": 9, "اكتوبر": 10, "أكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12}
_MONRE = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*|يناير|فبراير|مارس|[أا]بريل|مايو|يونيو|يوليو|[أا]غسطس|سبتمبر|[أا]كتوبر|نوفمبر|ديسمبر"
_AL = r"(?:ال|لل)"  # "الأحد" and the merged "للأحد" (for Sunday)
_WD = [(r"mon(?:day)?", _AL + r"(?:اثنين|إثنين|اتنين)"), (r"tue(?:s|sday)?", _AL + r"(?:ثلاثاء|ثلاثا|تلات)"),
       (r"wed(?:nesday)?", _AL + r"(?:أربعاء|اربعاء|اربع)"), (r"thu(?:r|rs|rsday)?", _AL + r"خميس"),
       (r"fri(?:day)?", _AL + r"(?:جمعة|جمعه)"), (r"sat(?:urday)?", _AL + r"سبت"), (r"sun(?:day)?", _AL + r"(?:أحد|احد)")]  # Mon=0 ... Sun=6
_DN = {"en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
       "ar": ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]}

def day_name(d, lang="en"): return _DN[lang][d.weekday()]

def upcoming(wd, today, n=2):
    """The next n dates that fall on weekday wd (0=Monday), starting from today."""
    first = today + dt.timedelta(days=(wd - today.weekday()) % 7)
    return [first + dt.timedelta(days=7 * i) for i in range(n)]

def next_day_of_month(n, today):
    """A lone number such as '13' -> the next date (today or later) with that day of the month."""
    y, m = today.year, today.month
    for _ in range(13):
        try:
            x = dt.date(y, m, n)
            if x >= today: return x
        except ValueError: pass
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)

def _mk(y, m, d, today):
    try:
        x = dt.date(y, m, d)
        if x < today: x = dt.date(y + 1, m, d)  # a past day/month means next year
        return x
    except ValueError: return None

def _date(s, today):
    """Find a date in the text. Returns (date or None, text with the date removed)."""
    def cut(m): return s.replace(m.group(), " ", 1)
    m = re.search(r"\d{4}-\d{2}-\d{2}", s)
    if m:
        try: return dt.date.fromisoformat(m.group()), cut(m)
        except ValueError: pass
    m = re.search(r"day after tomorrow|بعد غد|بعد بكرة|بعد بكره|بعد غدا|بعد غداً", s)
    if m: return today + dt.timedelta(days=2), cut(m)
    m = re.search(r"tomorrow|غدا|غداً|بكرة|بكره", s)
    if m: return today + dt.timedelta(days=1), cut(m)
    m = re.search(r"today|tonight|اليوم|الليلة", s)
    if m: return today, cut(m)
    m = re.search(r"\b(\d{1,2})\s*(?:st|nd|rd|th)?\s*(?:of\s+)?(" + _MONRE + r")", s)  # 5 december
    if m:
        x = _mk(today.year, _MON.get(m.group(2)[:3] if m.group(2).isascii() else m.group(2), 0), int(m.group(1)), today)
        if x: return x, cut(m)
    m = re.search(r"(" + _MONRE + r")\s*(\d{1,2})\b", s)  # december 5
    if m:
        x = _mk(today.year, _MON.get(m.group(1)[:3] if m.group(1).isascii() else m.group(1), 0), int(m.group(m.lastindex)), today)
        if x: return x, cut(m)
    m = re.search(r"\b(\d{1,2})/(\d{1,2})\b", s)  # 5/12 = day/month
    if m:
        x = _mk(today.year, int(m.group(2)), int(m.group(1)), today)
        if x: return x, cut(m)
    for i, (en, ar) in enumerate(_WD):  # weekday name -> the next one coming up (also "Sundays", "للأحد", "ليوم الأحد")
        m = re.search(r"\b(?:" + en + r")s?\b|" + ar, s)
        if m: return ("wd", i), cut(m)  # only a weekday name: the app asks which date, it never guesses
    return None, s

def parse(text, today=None):
    today = today or dt.date.today()
    s = text.translate(_AD).lower(); o = {}
    d, s = _date(s, today)
    if isinstance(d, tuple): o["weekday"] = d[1]
    elif d: o["date"] = d.isoformat()
    g = re.search(r"(\d+)\s*(?:students?|people|persons?|of us|طلاب|طالب|طالبات|اشخاص|أشخاص)", s)
    g = g or re.search(r"(?:group of|for|مجموعة من|لـ?)\s*(\d{1,2})\b(?!\s*(?::|am|pm|ص|م|hour|hr|ساع))", s)
    if g: o["group"] = int(g.group(1))
    elif re.search(r"\b(alone|myself|solo)\b|وحدي|لوحدي", s): o["group"] = 1
    if re.search(r"quiet|silent|هادئ|هدوء", s): o["quiet"] = "quiet"
    elif re.search(r"collaborat|discussion|team|تعاون|نقاش|جماعي", s): o["quiet"] = "collaborative"
    fac = [f for f, p in (("Whiteboard", r"whiteboard|سبورة"), ("Wi-Fi", r"wi-?fi|واي ?فاي|انترنت|إنترنت"), ("Power outlets", r"outlet|power|charg|كهرباء|شاحن")) if re.search(p, s)]
    if fac: o["facilities"] = fac
    st = en = None; mins = ()
    r = _RANGE.search(s)
    if r:
        h1, m1, a1, h2, m2, a2 = r.groups(); a1 = a1 or a2
        st, en, mins = _h(int(h1), a1), _h(int(h2), a2 or a1), (m1, m2)
    else:
        m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|ص|م)", s) or re.search(r"\b(\d{1,2}):(\d{2})()", s)
        if m:
            st, mins = _h(int(m.group(1)), m.group(3)), (m.group(2),)
            d = re.search(r"(\d+)\s*(?:hours?|hrs?|ساعات|ساعة)", s)
            if d: en = st + int(d.group(1))
    if st is None:
        d = re.search(r"(\d+)\s*(?:hours?|hrs?|ساعات|ساعة)", s)
        if d: o["duration"] = int(d.group(1))
        elif re.search(r"\b(an|one) hour\b|ساعة واحدة", s): o["duration"] = 1
    if any(x and int(x) for x in mins): o["minutes"] = True
    elif st is not None:
        o["start"] = f"{st:02d}:00"
        if en is not None and en <= 23: o["end"] = f"{en:02d}:00"
    return o

MSG = {"en": {"date": "Which day do you need the room?", "time": "What time do you need it, for example “from 2 PM to 4 PM”?",
  "group": "How many students will use the room?", "whole": "Bookings are in whole hours. Please give times like 2 PM to 4 PM.",
  "bad": "That time can't be booked: it may be in the past, or the end is before the start. Please give the day and time again.",
  "none": "No room is free for that time and group size. Try another time, or contact library staff.",
  "found": "These rooms are free for {g} students on {d}, {s}–{e}. Pick one and I'll show a summary before booking anything.",
  "ampm": "Please specify the time: is it {h} PM or {h} AM?",
  "wdate": "Which {w} do you mean? Please give the date, for example {a} or {b}, or just the day number.",
  "wmis": "{d} is a {x}, not a {w}. Which date do you mean?"},
 "ar": {"date": "في أي يوم تحتاج الغرفة؟", "time": "في أي وقت تحتاجها؟ مثال: «من ٢ م إلى ٤ م».",
  "group": "كم عدد الطلاب الذين سيستخدمون الغرفة؟", "whole": "الحجز بالساعات الكاملة. يرجى ذكر الوقت مثل ٢ م إلى ٤ م.",
  "bad": "لا يمكن حجز هذا الوقت: قد يكون في الماضي أو أن النهاية قبل البداية. يرجى ذكر اليوم والوقت مرة أخرى.",
  "none": "لا توجد غرفة متاحة لهذا الوقت وعدد الطلاب. جرّب وقتًا آخر أو تواصل مع موظفي المكتبة.",
  "found": "هذه الغرف متاحة لـ{g} طلاب بتاريخ {d} من {s} إلى {e}. اختر غرفة وسأعرض ملخصًا قبل أي حجز.",
  "ampm": "يرجى تحديد الوقت: هل هي الساعة {h} مساءً (م) أم {h} صباحًا (ص)؟",
  "wdate": "أي {w} تقصد؟ يرجى ذكر التاريخ، مثل {a} أو {b}، أو رقم اليوم فقط.",
  "wmis": "{d} هو يوم {x} وليس {w}. ما التاريخ الذي تقصده؟"}}

_R = {"en": {"cap": "fits your group of {g}", "tight": "is a close fit for your group size", "quiet": "matches your quiet-room preference",
  "collab": "suits group work", "fac": "has {f}", "avail": "is free at your selected time", "liked": "is a room you chose before"},
 "ar": {"cap": "تناسب مجموعتك المكوّنة من {g}", "tight": "سعتها قريبة من حجم مجموعتك", "quiet": "تطابق تفضيلك للغرفة الهادئة",
  "collab": "تناسب العمل الجماعي", "fac": "فيها {f}", "avail": "متاحة في الوقت الذي اخترته", "liked": "غرفة اخترتها سابقًا"}}
_FA = {"Wi-Fi": "واي فاي", "Whiteboard": "سبورة", "Power outlets": "مآخذ كهرباء"}

def score(rooms, prefs, req, rejected, chosen, lang="en"):
    """rooms must already be capacity-fit AND free (checked against the reservation table)."""
    g = req.get("group", 1); q = req.get("quiet") or prefs.get("quietness"); pc = prefs.get("capacity")
    want = set(req.get("facilities") or []) | set(prefs.get("facilities") or []); out = []
    for r in rooms:
        sc, why = 1, [("cap", {"g": g})]; gap = r["capacity"] - g
        if gap <= 1: sc += 2; why.append(("tight", {}))
        elif gap <= 2: sc += 1
        if q and r["quietness_category"] == q: sc += 3; why.append(("quiet" if q == "quiet" else "collab", {}))
        for f in r["facilities"]:
            if f in want: sc += 1; why.append(("fac", {"f": _FA.get(f, f) if lang == "ar" else f}))
        if pc and 0 <= r["capacity"] - pc <= 1: sc += 1
        if r["room_id"] in chosen: sc += 1; why.append(("liked", {}))
        if r["room_id"] in rejected: sc -= 10  # dismissed rooms sink for 14 days
        why.append(("avail", {}))
        parts = [_R[lang][k].format(**v) for k, v in why]
        txt = ("Recommended because it " if lang == "en" else "موصى بها لأنها ") + ((", " if lang == "en" else "، ").join(parts)) + "."
        out.append({"room_id": r["room_id"], "room_name": r["room_name"], "capacity": r["capacity"], "score": sc,
                    "reasons": [k for k, _ in why], "explanation": txt})
    return sorted(out, key=lambda x: (-x["score"], x["capacity"]))
