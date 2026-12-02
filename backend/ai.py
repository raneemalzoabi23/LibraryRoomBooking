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

def parse(text, today=None):
    today = today or dt.date.today()
    s = text.translate(_AD).lower(); o = {}
    iso = re.search(r"\d{4}-\d{2}-\d{2}", s)
    if iso: o["date"] = iso.group(); s = s.replace(iso.group(), " ")
    elif re.search(r"tomorrow|غدا|غداً|بكرة|بكره", s): o["date"] = (today + dt.timedelta(days=1)).isoformat()
    elif re.search(r"today|اليوم", s): o["date"] = today.isoformat()
    g = re.search(r"(\d+)\s*(?:students?|people|persons?|of us|طلاب|طالب|طالبات|اشخاص|أشخاص)", s)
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
    if any(x and int(x) for x in mins): o["minutes"] = True
    elif st is not None:
        o["start"] = f"{st:02d}:00"
        if en is not None and en <= 23: o["end"] = f"{en:02d}:00"
    return o

MSG = {"en": {"date": "Which day do you need the room?", "time": "What time do you need it, for example “from 2 PM to 4 PM”?",
  "group": "How many students will use the room?", "whole": "Bookings are in whole hours. Please give times like 2 PM to 4 PM.",
  "bad": "That time can't be booked: it may be in the past, or the end is before the start. Please give the day and time again.",
  "none": "No room is free for that time and group size. Try another time, or contact library staff.",
  "found": "These rooms are free for {g} students on {d}, {s}–{e}. Pick one and I'll show a summary before booking anything."},
 "ar": {"date": "في أي يوم تحتاج الغرفة؟", "time": "في أي وقت تحتاجها؟ مثال: «من ٢ م إلى ٤ م».",
  "group": "كم عدد الطلاب الذين سيستخدمون الغرفة؟", "whole": "الحجز بالساعات الكاملة. يرجى ذكر الوقت مثل ٢ م إلى ٤ م.",
  "bad": "لا يمكن حجز هذا الوقت: قد يكون في الماضي أو أن النهاية قبل البداية. يرجى ذكر اليوم والوقت مرة أخرى.",
  "none": "لا توجد غرفة متاحة لهذا الوقت وعدد الطلاب. جرّب وقتًا آخر أو تواصل مع موظفي المكتبة.",
  "found": "هذه الغرف متاحة لـ{g} طلاب بتاريخ {d} من {s} إلى {e}. اختر غرفة وسأعرض ملخصًا قبل أي حجز."}}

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
