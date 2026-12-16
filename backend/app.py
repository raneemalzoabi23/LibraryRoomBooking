import os, json, secrets, hmac, datetime as dt
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

import mysql.connector
from dotenv import load_dotenv
from flask import Flask, jsonify, request, session, send_from_directory
from flask_cors import CORS
from werkzeug.security import check_password_hash

load_dotenv(Path(__file__).with_name(".env"))
SECRET_KEY = os.getenv("SECRET_KEY", "").strip()
if len(SECRET_KEY) < 32:
    raise RuntimeError("Set SECRET_KEY in backend/.env to a random value of at least 32 characters.")

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE") == "1")
CORS(app, origins=os.getenv("CORS_ORIGINS", "http://127.0.0.1:5000").split(","),
     supports_credentials=True)


# ---------- helpers ----------
@contextmanager
def db():
    missing = [key for key in ("DB_USER", "DB_PASSWORD") if not os.getenv(key)]
    if missing:
        raise RuntimeError("Set " + " and ".join(missing) + " in backend/.env before using database routes.")
    extra = {}
    if os.getenv("DB_SSL") == "1":  # hosted databases (e.g. TiDB Cloud) require TLS
        extra = {"ssl_ca": os.getenv("DB_SSL_CA", "/etc/ssl/certs/ca-certificates.crt"),
                 "ssl_verify_cert": True}
    conn = mysql.connector.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"), port=int(os.getenv("DB_PORT", "3306")),
        user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME", "smart_study_room"), **extra)
    try:
        yield conn
    finally:
        conn.close()

def ok(data=None, msg="OK", code=200):
    return jsonify(success=True, message=msg, data=data), code

def fail(err, msg, code, **extra):
    return jsonify(success=False, error=err, message=msg, **extra), code

@app.errorhandler(mysql.connector.Error)
def db_error(e):
    app.logger.error("DB error: %s", e)  # details stay in the server log only
    return fail("DB_UNAVAILABLE", "The database is unavailable. Please try again.", 503)

def login_required(f):
    @wraps(f)
    def wrapper(*a, **k):
        if "user_id" not in session:
            return fail("UNAUTHORIZED", "Please sign in first.", 401)
        return f(*a, **k)
    return wrapper

def parse_slot(src):
    try:
        d = dt.date.fromisoformat(src["date"])
        s = dt.time.fromisoformat(src["start"])
        e = dt.time.fromisoformat(src["end"])
        g = int(src.get("group_size", 1))
    except (KeyError, ValueError, TypeError):
        return None, "Date, start, end and group_size are required (YYYY-MM-DD, HH:MM)."
    if dt.datetime.combine(d, s) < dt.datetime.now():
        return None, "The selected time is in the past."
    if e <= s:
        return None, "End time must be after start time."
    if g < 1:
        return None, "Group size must be at least 1."
    return (d, s, e, g), None

OVERLAP = ("SELECT 1 FROM reservations v WHERE v.room_id = r.room_id AND v.booking_date = %s "
           "AND v.status = 'confirmed' AND v.start_time < %s AND v.end_time > %s")

def room_json(r):
    r["facilities"] = json.loads(r["facilities"]) if r.get("facilities") else []
    return r

def free_rooms(cur, d, s, e, g, exclude=None):
    cur.execute(f"""SELECT r.room_id, r.room_name, r.capacity, r.quietness_category, r.facilities
                    FROM rooms r WHERE r.is_active AND r.capacity >= %s
                    AND r.room_id <> %s AND NOT EXISTS ({OVERLAP})""",
                (g, exclude or 0, d.isoformat(), e.isoformat(), s.isoformat()))
    return [room_json(r) for r in cur.fetchall()]


# ---------- existing routes (kept) ----------
FRONTEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend")

@app.route("/")
def home():
    """Serves the web app. The old JSON message moved to /api/health."""
    return send_from_directory(FRONTEND, "index.html")

@app.route("/api/health")
def health():
    return jsonify({"message": "Smart Study Room Backend is running!"})

@app.route("/api/rooms")
def get_rooms():
    """Same fields as before (bare list) plus extras. Physical status only;
    reservation status comes from /api/rooms/availability."""
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("""SELECT r.room_id, r.room_code, r.room_name, r.capacity, r.facilities,
                              r.quietness_category, s.current_occupancy, s.pir_motion,
                              s.door_open, s.physical_status, s.data_source, s.last_updated,
                              TIMESTAMPDIFF(SECOND, s.last_updated, NOW()) AS age_seconds,
                              EXISTS(SELECT 1 FROM reservations v WHERE v.room_id = r.room_id
                                     AND v.status = 'confirmed' AND v.booking_date = CURDATE()
                                     AND CURTIME() >= v.start_time AND CURTIME() < v.end_time) AS reserved_now
                       FROM rooms r JOIN room_status s ON r.room_id = s.room_id
                       WHERE r.is_active""")
        return jsonify([room_json(r) for r in cur.fetchall()])

@app.route("/api/sensors/update", methods=["POST"])
def update_sensor_data():
    token = os.getenv("DEVICE_TOKEN", "").strip()
    if not token:
        return fail("DEVICE_AUTH_NOT_CONFIGURED", "Sensor updates are disabled until DEVICE_TOKEN is configured.", 503)
    if not hmac.compare_digest(request.headers.get("X-Device-Token", ""), token):
        return fail("DEVICE_UNAUTHORIZED", "Invalid device token.", 401)
    return apply_sensor_update(request.get_json(silent=True))


@app.route("/sensor-sim")
def sensor_sim_page():
    """Phone-friendly sensor simulator page (stands in for the ESP32 during demos)."""
    return send_from_directory(FRONTEND, "sensor-sim.html")

@app.post("/api/sensors/sim")
@login_required
def sim_sensor_update():
    """Same update as the device endpoint, authorised by the signed-in session instead of the device token."""
    return apply_sensor_update(request.get_json(silent=True))


def apply_sensor_update(data):
    if not data or not all(k in data for k in ("room_id", "occupancy", "pir_motion", "door_open")):
        return fail("VALIDATION_ERROR", "Missing required fields.", 400)
    if (type(data["room_id"]) is not int or type(data["occupancy"]) is not int
            or type(data["pir_motion"]) is not bool or type(data["door_open"]) is not bool):
        return fail("VALIDATION_ERROR", "Invalid data types.", 400)
    room_id, occ = data["room_id"], data["occupancy"]
    pir, door = data["pir_motion"], data["door_open"]
    if room_id <= 0 or occ < 0:
        return fail("VALIDATION_ERROR", "Invalid room or occupancy.", 400)
    # Clients cannot label a reading as live hardware; the simulator may identify itself as manual.
    source = "manual" if data.get("source") == "manual" else os.getenv("DEVICE_SOURCE", "wokwi")
    if source not in ("wokwi", "esp32", "manual"):
        return fail("CONFIGURATION_ERROR", "DEVICE_SOURCE must be wokwi, esp32, or manual.", 500)
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        conn.start_transaction()
        cur.execute("""SELECT r.capacity, s.current_occupancy, s.pir_motion, s.door_open
                       FROM rooms r JOIN room_status s ON s.room_id = r.room_id
                       WHERE r.room_id = %s FOR UPDATE""", (room_id,))
        row = cur.fetchone()
        if not row:
            conn.rollback()
            return fail("ROOM_NOT_FOUND", "Room not found.", 404)
        occ = min(occ, row["capacity"])  # never above capacity
        cur.execute("""UPDATE room_status SET current_occupancy=%s, pir_motion=%s, door_open=%s,
                       physical_status=%s, occupancy_confidence='normal', data_source=%s,
                       last_updated=NOW() WHERE room_id=%s""",
                    (occ, pir, door, "occupied" if occ > 0 else "available", source, room_id))
        # The device posts every ~3 s; only store history when something changed.
        if (row["current_occupancy"], bool(row["pir_motion"]), bool(row["door_open"])) != (occ, pir, door):
            cur.execute("""INSERT INTO sensor_readings
                           (room_id, occupancy, pir_motion, door_open, data_source, recorded_at)
                           VALUES (%s,%s,%s,%s,%s,NOW())""", (room_id, occ, pir, door, source))
        conn.commit()
    return jsonify({"message": "Sensor data updated successfully", "room_id": room_id, "occupancy": occ})


# ---------- auth ----------
@app.post("/api/login")
def login():
    b = request.get_json(silent=True) or {}
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT user_id, full_name, role, password_hash FROM users WHERE email=%s",
                    (str(b.get("email", "")).strip().lower(),))
        u = cur.fetchone()
    if not u or not u["password_hash"] or not check_password_hash(u["password_hash"], str(b.get("password", ""))):
        return fail("BAD_CREDENTIALS", "Email or password is incorrect.", 401)
    session.clear()
    session["user_id"] = u["user_id"]
    return ok({"full_name": u["full_name"], "role": u["role"]}, "Signed in")

@app.get("/api/me")
@login_required
def me():
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT full_name, role FROM users WHERE user_id=%s", (session["user_id"],))
        u = cur.fetchone()
    if not u:
        session.clear()
        return fail("UNAUTHORIZED", "Please sign in first.", 401)
    return ok(u)

@app.post("/api/logout")
def logout():
    session.clear()
    return ok(msg="Signed out")


# ---------- availability & reservations ----------
@app.get("/api/rooms/availability")
def availability():
    slot, err = parse_slot(request.args)
    if err:
        return fail("VALIDATION_ERROR", err, 400)
    d, s, e, g = slot
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(f"""SELECT r.room_id, r.room_name, r.capacity, r.quietness_category, r.facilities,
                               (r.capacity >= %s) AS fits, EXISTS({OVERLAP}) AS reserved
                        FROM rooms r WHERE r.is_active""",
                    (g, d.isoformat(), e.isoformat(), s.isoformat()))
        out = []
        for r in map(room_json, cur.fetchall()):
            r["reason"] = "TOO_SMALL" if not r["fits"] else "RESERVED" if r["reserved"] else None
            r["available"] = r["reason"] is None
            out.append(r)
    return ok(out)

@app.post("/api/reservations")
@login_required
def create_reservation():
    b = request.get_json(silent=True) or {}
    slot, err = parse_slot(b)
    if err:
        return fail("VALIDATION_ERROR", err, 400)
    d, s, e, g = slot
    try:
        room_id = int(b.get("room_id"))
    except (TypeError, ValueError):
        return fail("VALIDATION_ERROR", "room_id is required.", 400)
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        conn.start_transaction()
        # Row lock on the room serialises concurrent bookings of the same room.
        cur.execute("SELECT room_id, capacity, is_active FROM rooms WHERE room_id=%s FOR UPDATE", (room_id,))
        room = cur.fetchone()
        if not room or not room["is_active"]:
            conn.rollback()
            return fail("ROOM_NOT_FOUND", "Room not found.", 404)
        if g > room["capacity"]:
            conn.rollback()
            return fail("GROUP_TOO_LARGE", f"This room holds at most {room['capacity']} students.", 400)
        cur.execute("""SELECT 1 FROM reservations WHERE room_id=%s AND booking_date=%s
                       AND status='confirmed' AND start_time < %s AND end_time > %s""",
                    (room_id, d.isoformat(), e.isoformat(), s.isoformat()))
        if cur.fetchone():
            conn.rollback()
            return fail("ROOM_UNAVAILABLE", "This room is no longer available.", 409,
                        alternatives=free_rooms(cur, d, s, e, g, exclude=room_id))
        ref = "LRB-" + secrets.token_hex(4).upper()
        cur.execute("""INSERT INTO reservations (booking_reference, user_id, room_id, booking_date,
                       start_time, end_time, group_size) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (ref, session["user_id"], room_id, d.isoformat(), s.isoformat(), e.isoformat(), g))
        conn.commit()
    return ok({"booking_reference": ref, "room_id": room_id, "date": d.isoformat(),
               "start": s.isoformat(), "end": e.isoformat(), "group_size": g},
              "Reservation created successfully", 201)

@app.get("/api/reservations")
@login_required
def my_reservations():
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("""SELECT v.reservation_id, v.booking_reference, r.room_name, v.booking_date,
                              CAST(v.start_time AS CHAR) AS start_time, CAST(v.end_time AS CHAR) AS end_time,
                              v.group_size, v.status
                       FROM reservations v JOIN rooms r ON r.room_id = v.room_id
                       WHERE v.user_id=%s ORDER BY v.booking_date DESC, v.start_time DESC""",
                    (session["user_id"],))
        rows = cur.fetchall()
    for r in rows:
        r["booking_date"] = r["booking_date"].isoformat()
    return ok(rows)

@app.delete("/api/reservations/<int:reservation_id>")
@login_required
def cancel_reservation(reservation_id):
    with db() as conn:
        cur = conn.cursor()
        cur.execute("""UPDATE reservations SET status='cancelled'
                       WHERE reservation_id=%s AND user_id=%s AND status='confirmed'
                       AND TIMESTAMP(booking_date, start_time) > NOW()""",
                    (reservation_id, session["user_id"]))
        changed = cur.rowcount
        conn.commit()
    if not changed:  # same answer for "not yours" and "not found": no information leak
        return fail("NOT_CANCELLABLE", "This reservation can't be cancelled.", 404)
    return ok(msg="Reservation cancelled")


# ---------- AI: preferences, recommendations, assistant ----------
import re, ai
QUIET = ("quiet", "normal", "collaborative"); FACS = ("Wi-Fi", "Whiteboard", "Power outlets")

def log_event(cur, uid, room_id, typ, summary):
    cur.execute("INSERT INTO recommendation_events (user_id, room_id, event_type, context_summary) VALUES (%s,%s,%s,%s)",
                (uid, room_id, typ, summary[:300]))

def load_prefs(cur, uid):
    cur.execute("""SELECT preferred_quietness, preferred_capacity, preferred_facilities,
                   CAST(preferred_start_time AS CHAR) AS st FROM user_preferences WHERE user_id=%s""", (uid,))
    r = cur.fetchone() or {}
    return {"quietness": r.get("preferred_quietness"), "capacity": r.get("preferred_capacity"),
            "facilities": json.loads(r["preferred_facilities"]) if r.get("preferred_facilities") else [],
            "start_time": r.get("st")}

def rank(cur, uid, d, s, e, g, req, lang):
    cur.execute("""SELECT room_id, event_type FROM recommendation_events WHERE user_id=%s AND room_id IS NOT NULL
                   AND (event_type='selected' OR (event_type='rejected' AND created_at > NOW() - INTERVAL 14 DAY))""", (uid,))
    ev = cur.fetchall()
    return ai.score(free_rooms(cur, d, s, e, g), load_prefs(cur, uid), {**req, "group": g},
                    {x["room_id"] for x in ev if x["event_type"] == "rejected"},
                    {x["room_id"] for x in ev if x["event_type"] == "selected"}, lang)

@app.get("/api/preferences")
@login_required
def get_prefs():
    with db() as conn:
        return ok(load_prefs(conn.cursor(dictionary=True), session["user_id"]))

@app.put("/api/preferences")
@login_required
def put_prefs():
    b = request.get_json(silent=True) or {}
    q, cap, fac, st = b.get("quietness") or None, b.get("capacity") or None, b.get("facilities") or [], b.get("start_time") or None
    try:
        cap = int(cap) if cap else None
        if st: dt.time.fromisoformat(st)
    except (ValueError, TypeError):
        return fail("VALIDATION_ERROR", "Invalid capacity or time.", 400)
    if (q and q not in QUIET) or (cap and not 1 <= cap <= 20) or not isinstance(fac, list) or any(f not in FACS for f in fac):
        return fail("VALIDATION_ERROR", "Invalid preference value.", 400)
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("""INSERT INTO user_preferences (user_id, preferred_quietness, preferred_capacity, preferred_facilities, preferred_start_time)
                       VALUES (%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE preferred_quietness=VALUES(preferred_quietness),
                       preferred_capacity=VALUES(preferred_capacity), preferred_facilities=VALUES(preferred_facilities),
                       preferred_start_time=VALUES(preferred_start_time)""", (session["user_id"], q, cap, json.dumps(fac), st))
        log_event(cur, session["user_id"], None, "preferences_changed", "preferences updated")
        conn.commit()
    return ok(msg="Preferences saved")

@app.post("/api/ai/recommendations")
@login_required
def recommendations():
    b = request.get_json(silent=True) or {}
    slot, err = parse_slot(b)
    if err: return fail("VALIDATION_ERROR", err, 400)
    d, s, e, g = slot
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        res = rank(cur, session["user_id"], d, s, e, g, {}, "ar" if b.get("lang") == "ar" else "en")[:3]
        for r in res: log_event(cur, session["user_id"], r["room_id"], "shown", f"group={g}")
        conn.commit()
    return ok(res)

@app.post("/api/ai/feedback")
@login_required
def ai_feedback():
    b = request.get_json(silent=True) or {}
    try: rid = int(b.get("room_id"))
    except (TypeError, ValueError): return fail("VALIDATION_ERROR", "room_id is required.", 400)
    if b.get("event_type") not in ("selected", "rejected"): return fail("VALIDATION_ERROR", "event_type must be selected or rejected.", 400)
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT 1 FROM rooms WHERE room_id=%s", (rid,))
        if not cur.fetchone(): return fail("ROOM_NOT_FOUND", "Room not found.", 404)
        log_event(cur, session["user_id"], rid, b["event_type"], str(b.get("source", ""))[:40]); conn.commit()
    return ok(msg="Feedback saved")

@app.post("/api/ai/chat")
@login_required
def chat():
    """Stateless demo-mode assistant: parses the message, asks for what is missing, searches real availability.
    It never books. The browser shows a summary and calls POST /api/reservations only after the student confirms."""
    b = request.get_json(silent=True) or {}
    msg = str(b.get("message", ""))[:500].strip()
    if not msg: return fail("VALIDATION_ERROR", "Message is empty.", 400)
    lang = "ar" if (ai.is_ar(msg) or b.get("lang") == "ar") else "en"; M = ai.MSG[lang]
    old = b.get("state") if isinstance(b.get("state"), dict) else {}
    st = {k: old[k] for k in ("date", "start", "end", "group", "quiet", "facilities", "ask", "hour", "weekday") if old.get(k) is not None and old.get(k) != ""}
    new = ai.parse(msg)
    dur = new.pop("duration", None)
    wd = new.pop("weekday", None)
    if wd is not None: st["weekday"] = wd; st.pop("date", None)  # only a day name was given: forget any old date, ask for the date
    bare = re.fullmatch(r"\s*(\d{1,2})\s*", msg.translate(ai._AD))  # a lone number answers the last question
    if bare and st.get("ask") == "date" and "date" not in new:  # a lone number answers "which date?" as a day of the month
        x = ai.next_day_of_month(int(bare.group(1)), dt.date.today())
        if x: new["date"] = x.isoformat()
    if bare and st.get("ask") == "group" and "group" not in new: new["group"] = int(bare.group(1))
    def reply(text, rooms=(), handoff=False): return ok({"reply": text, "state": st, "rooms": list(rooms), "handoff": handoff, "demo": True})
    if new.pop("minutes", False): return reply(M["whole"])
    if st.get("ask") == "ampm" and st.get("hour") is not None and "start" not in new:  # answer to "PM or AM?"
        mer = re.fullmatch(r"\s*(a\.?m\.?|p\.?m\.?|ص|م|صباحا|صباحاً|مساء|مساءً|مساءا)\s*", msg.lower())
        if mer:
            new["start"] = f"{ai._h(int(st['hour']), 'pm' if mer.group(1)[0] in 'pم' else 'am'):02d}:00"
            st.pop("hour", None)
    elif bare and st.get("ask") == "time" and "start" not in new and "end" not in new:  # a lone number as the time
        n = int(bare.group(1))
        if st.get("start"):  # start known, so this is the end hour
            e = ai._h(n, None)
            if e <= int(st["start"][:2]) and e < 12: e += 12
            if e <= 23: new["end"] = f"{e:02d}:00"
        elif 1 <= n <= 12:
            st["hour"] = n; st["ask"] = "ampm"; return reply(M["ampm"].format(h=n))
        elif 13 <= n <= 23: new["start"] = f"{n:02d}:00"
    st.update(new)
    if "date" in new and st.get("weekday") is not None:  # the date must really fall on the day name they said
        x = dt.date.fromisoformat(st["date"])
        if x.weekday() != st["weekday"]:
            st.pop("date", None); st["ask"] = "date"
            return reply(M["wmis"].format(d=x.isoformat(), x=ai.day_name(x, lang), w=ai.day_name(dt.date.today() + dt.timedelta(days=(st["weekday"] - dt.date.today().weekday()) % 7), lang)))
        st.pop("weekday", None)
    if dur and st.get("start") and not st.get("end") and int(st["start"][:2]) + dur <= 23: st["end"] = f"{int(st['start'][:2]) + dur:02d}:00"
    for k, q in (("date", "date"), ("start", "time"), ("end", "time"), ("group", "group")):
        if not st.get(k):
            st["ask"] = q
            if q == "date" and st.get("weekday") is not None:
                a, b2 = ai.upcoming(st["weekday"], dt.date.today())
                return reply(M["wdate"].format(w=ai.day_name(a, lang), a=a.isoformat(), b=b2.isoformat()))
            return reply(M[q])
    st.pop("ask", None); st.pop("hour", None)
    slot, err = parse_slot({"date": st["date"], "start": st["start"], "end": st["end"], "group_size": st["group"]})
    if err:
        for k in ("date", "start", "end"): st.pop(k, None)
        return reply(M["bad"])
    d, s, e, g = slot
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        rooms = rank(cur, session["user_id"], d, s, e, g, {"quiet": st.get("quiet"), "facilities": st.get("facilities")}, lang)[:3]
        cur.execute("INSERT INTO ai_interaction_logs (user_id, interaction_type, request_summary, response_summary) VALUES (%s,'chat',%s,%s)",
                    (session["user_id"], f"parsed date/time/group={g} quiet={st.get('quiet')}", f"{len(rooms)} rooms offered"))
        conn.commit()
    txt = M["found"].format(g=g, d=ai.day_name(d, lang) + " " + d.isoformat(), s=s.strftime("%H:%M"), e=e.strftime("%H:%M")) if rooms else M["none"]
    return reply(txt, rooms, handoff=not rooms)


# ---------- staff: usability observations + Room 3 test switch ----------
def staff_required(f):
    @wraps(f)
    def w(*a, **k):
        if "user_id" not in session: return fail("UNAUTHORIZED", "Please sign in first.", 401)
        with db() as conn:
            cur = conn.cursor(); cur.execute("SELECT role FROM users WHERE user_id=%s", (session["user_id"],)); r = cur.fetchone()
        return f(*a, **k) if r and r[0] == "staff" else fail("FORBIDDEN", "Staff only.", 403)
    return w

@app.post("/api/staff/observations")
@staff_required
def add_observation():
    b = request.get_json(silent=True) or {}
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,20}", str(b.get("participant_code", ""))) or b.get("task_code") not in ("T1", "T2", "T3"):
        return fail("VALIDATION_ERROR", "participant_code (letters/digits) and task_code T1-T3 are required.", 400)
    def flag(k): return None if b.get(k) is None else bool(b[k])
    def num(k, hi):
        v = b.get(k)
        if v is None: return None
        if not isinstance(v, int) or not 0 <= v <= hi: raise ValueError
        return v
    try: secs, errs = num("seconds_taken", 36000), num("error_count", 1000)
    except ValueError: return fail("VALIDATION_ERROR", "seconds_taken / error_count out of range.", 400)
    with db() as conn:
        cur = conn.cursor()
        cur.execute("""INSERT INTO usability_observations (participant_code, task_code, completed, seconds_taken, error_count,
                       assistance_needed, used_ai, understood_conflict, comments) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (b["participant_code"], b["task_code"], flag("completed"), secs, errs, flag("assistance_needed"),
                     flag("used_ai"), flag("understood_conflict"), str(b.get("comments") or "")[:2000] or None))
        conn.commit()
    return ok(msg="Observation recorded", code=201)

@app.get("/api/staff/observations")
@staff_required
def list_observations():
    with db() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM usability_observations ORDER BY observation_id DESC LIMIT 200")
        rows = cur.fetchall()
    for r in rows: r["recorded_at"] = r["recorded_at"].isoformat()
    return ok(rows)

@app.post("/api/staff/room-block")
@staff_required
def room_block():
    """Makes a room unavailable for a slot (e.g. Room 3 before usability Task 3) by holding it for a system account."""
    b = request.get_json(silent=True) or {}
    slot, err = parse_slot(b)
    if err: return fail("VALIDATION_ERROR", err, 400)
    d, s, e, _ = slot
    try: rid = int(b.get("room_id"))
    except (TypeError, ValueError): return fail("VALIDATION_ERROR", "room_id is required.", 400)
    with db() as conn:
        cur = conn.cursor(dictionary=True); conn.start_transaction()
        cur.execute("SELECT room_id FROM rooms WHERE room_id=%s AND is_active FOR UPDATE", (rid,))
        if not cur.fetchone(): conn.rollback(); return fail("ROOM_NOT_FOUND", "Room not found.", 404)
        cur.execute("""SELECT 1 FROM reservations WHERE room_id=%s AND booking_date=%s AND status='confirmed'
                       AND start_time < %s AND end_time > %s""", (rid, d.isoformat(), e.isoformat(), s.isoformat()))
        if cur.fetchone(): conn.rollback(); return fail("ROOM_UNAVAILABLE", "Room already reserved in that slot.", 409)
        cur.execute("INSERT IGNORE INTO users (full_name, email, role) VALUES ('Room block (system)','room-block@system.local','staff')")
        cur.execute("SELECT user_id FROM users WHERE email='room-block@system.local'"); uid = cur.fetchone()["user_id"]
        ref = "BLK-" + secrets.token_hex(4).upper()
        cur.execute("""INSERT INTO reservations (booking_reference, user_id, room_id, booking_date, start_time, end_time, group_size)
                       VALUES (%s,%s,%s,%s,%s,%s,1)""", (ref, uid, rid, d.isoformat(), s.isoformat(), e.isoformat()))
        rid_new = cur.lastrowid; conn.commit()
    return ok({"block_id": rid_new, "booking_reference": ref}, "Room blocked", 201)

@app.delete("/api/staff/room-block/<int:block_id>")
@staff_required
def room_unblock(block_id):
    with db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE reservations SET status='cancelled' WHERE reservation_id=%s AND booking_reference LIKE 'BLK-%%' AND status='confirmed'", (block_id,))
        n = cur.rowcount; conn.commit()
    return ok(msg="Block removed") if n else fail("NOT_FOUND", "No such active block.", 404)


if __name__ == "__main__":
    app.run(host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "5000")),
            debug=os.getenv("FLASK_DEBUG") == "1", use_reloader=False)
