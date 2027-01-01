import asyncio, urllib.request, urllib.parse, uuid
import gzip, shutil, sqlite3, json, os, subprocess
from datetime import datetime
from flask import (
    Flask, render_template, request,
    redirect, url_for, send_file, jsonify
)
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from db import init_db, get_conn, DB_PATH
from recorder import (
    start_rip, stop_rip, list_active,
    SHOWS_ROOT, ADHOC_ROOT, is_on_demand_url, write_id3_tags
)

EDITOR_ROOT = "/data/editor"
ITUNES_API = "https://itunes.apple.com/search"

app = Flask(__name__)
scheduler = BackgroundScheduler()


def get_version():
    try:
        with open("/app/VERSION", "r", encoding="utf-8") as f:
            return f.read().strip() or "1.7.0"
    except OSError:
        return "1.7.0"


def sync_scheduler():
    scheduler.remove_all_jobs()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT s.*, st.name AS stream_name "
            "FROM schedules s JOIN streams st "
            "ON s.stream_id = st.id WHERE s.enabled = 1"
        ).fetchall()
    now = datetime.now()
    for r in rows:
        jid = f"sched_{r['id']}"
        hh, mm = [int(x) for x in r["run_time"].split(":")]
        kw = {
            "stream_id": r["stream_id"],
            "schedule_type": r["schedule_type"],
            "pattern": r["filename_pattern"],
            "duration_minutes": r["duration_minutes"],
            "subfolder": r["subfolder"],
            "schedule_id": r["id"],
            "base_root": SHOWS_ROOT,
        }
        if r["schedule_type"] == "weekly":
            tr = CronTrigger(
                day_of_week=r["day_of_week"],
                hour=hh, minute=mm
            )
            scheduler.add_job(
                start_rip, trigger=tr, id=jid,
                kwargs=kw, replace_existing=True
            )
        elif r["schedule_type"] == "once" and r["run_date"]:
            dt = datetime.strptime(
                f"{r['run_date']} {r['run_time']}",
                "%Y-%m-%d %H:%M"
            )
            if dt > now:
                tr = DateTrigger(run_date=dt)
                scheduler.add_job(
                    start_rip, trigger=tr, id=jid,
                    kwargs=kw, replace_existing=True
                )


@app.route("/api/active")
def api_active():
    return jsonify(list_active())


@app.route("/api/telemetry", methods=["POST"])
def api_telemetry():
    try:
        raw = request.get_data(as_text=True) or "{}"
        d = json.loads(raw)
        bid = str(d.get("button_id") or "").strip()[:48]
        if bid:
            now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with get_conn() as conn:
                conn.execute(
                    "INSERT INTO ui_telemetry "
                    "(button_id, clicks, last_used) "
                    "VALUES (?, 1, ?) ON CONFLICT(button_id) "
                    "DO UPDATE SET clicks = clicks + 1, "
                    "last_used = excluded.last_used",
                    (bid, now_s),
                )
    except Exception:
        pass
    return ("", 204)


@app.route("/health")
def health():
    return jsonify({"status": "ok", "version": get_version()})


def _root_for(scope):
    if scope == "shows":
        return SHOWS_ROOT
    if scope == "adhoc":
        return ADHOC_ROOT
    return EDITOR_ROOT


def _safe_path(rel_path, scope="editor"):
    root = os.path.realpath(_root_for(scope))
    clean = (rel_path or "").lstrip("/\\")
    full = os.path.realpath(os.path.join(root, clean))
    ok = full == root or full.startswith(root + os.sep)
    return full if ok else None


def _scan_dir(root_dir, tracked_set):
    items, exts, tot_b, untracked = [], {}, 0, 0
    if not os.path.isdir(root_dir):
        return items, exts, tot_b, untracked
    for rdir, _, fnames in os.walk(root_dir):
        for fn in fnames:
            full = os.path.join(rdir, fn)
            rel = os.path.relpath(full, root_dir)
            rel = rel.replace("\\", "/")
            fld = rel.split("/")[0] if "/" in rel else "(root)"
            ext = os.path.splitext(fn)[1].lower() or "(none)"
            exts[ext] = exts.get(ext, 0) + 1
            st = os.stat(full)
            in_db = full in tracked_set
            tot_b += st.st_size
            untracked += 0 if in_db else 1
            m_str = datetime.fromtimestamp(
                st.st_mtime
            ).strftime("%Y-%m-%d %H:%M:%S")
            items.append({
                "rel": rel, "folder": fld, "ext": ext,
                "size_mb": round(st.st_size / 1048576, 2),
                "mtime": st.st_mtime, "mtime_str": m_str,
                "in_db": in_db,
            })
    items.sort(key=lambda x: (x["mtime"], x["rel"]), reverse=True)
    return items, exts, tot_b, untracked


@app.route("/files")
def files_redirect():
    return redirect(url_for("studio"))


@app.route("/studio")
def studio():
    os.makedirs(EDITOR_ROOT, exist_ok=True)
    q = request.args.get("q", "").strip().lower()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT output_file FROM history"
        ).fetchall()
        tracked = {r["output_file"] for r in rows}
    all_it, exts, tot_b, untr = _scan_dir(EDITOR_ROOT, tracked)
    items = [x for x in all_it if not q or q in x["rel"].lower()]
    sh_it, _, _, _ = _scan_dir(SHOWS_ROOT, tracked)
    audio_ext = (".mp3", ".m4a", ".ogg", ".flac", ".wav")
    stageable = [x for x in sh_it if x["ext"] in audio_ext]
    return render_template(
        "files.html",
        version=get_version(),
        items=items,
        stageable=stageable,
        ext_counts=sorted(exts.items()),
        q=request.args.get("q", "").strip(),
        total_files=sum(exts.values()),
        total_gb=round(tot_b / (1024 ** 3), 2),
        untracked_count=untr,
        default_show_folder=os.environ.get("SHOW_FOLDER", "shows"),
    )


@app.route("/adhoc")
def adhoc():
    os.makedirs(ADHOC_ROOT, exist_ok=True)
    q = request.args.get("q", "").strip().lower()
    with get_conn() as conn:
        streams = conn.execute(
            "SELECT * FROM streams ORDER BY name ASC"
        ).fetchall()
        rows = conn.execute(
            "SELECT output_file FROM history"
        ).fetchall()
        tracked = {r["output_file"] for r in rows}
    all_it, exts, tot_b, _ = _scan_dir(ADHOC_ROOT, tracked)
    items = [x for x in all_it if not q or q in x["rel"].lower()]
    subs = sorted([
        d for d in os.listdir(ADHOC_ROOT)
        if os.path.isdir(os.path.join(ADHOC_ROOT, d))
    ])
    return render_template(
        "adhoc.html",
        version=get_version(),
        streams=streams,
        items=items,
        subfolders=subs,
        ext_counts=sorted(exts.items()),
        q=request.args.get("q", "").strip(),
        total_files=sum(exts.values()),
        total_gb=round(tot_b / (1024 ** 3), 2),
        active=list_active(),
    )


@app.route("/files/stream")
def files_stream():
    scope = request.args.get("scope", "editor")
    full = _safe_path(request.args.get("path", ""), scope=scope)
    if full and os.path.isfile(full):
        return send_file(
            full, as_attachment=False, conditional=True
        )
    return ("Not found", 404)


def _clean_fn(s):
    ok_ch = " _-.()"
    out = "".join(
        c if (c.isalnum() or c in ok_ch) else "_" for c in s
    ).strip(" .")
    return out or "clip"


@app.route("/files/clip", methods=["POST"])
def files_clip():
    d = request.get_json(force=True)
    src = _safe_path(d.get("path", ""), scope="editor")
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "error": "Not found"}), 404
    st = float(d.get("start_sec", 0))
    en = float(d.get("end_sec", 0))
    if en <= st:
        return jsonify({"ok": False, "error": "End <= start"}), 400
    artist = (d.get("artist") or "").strip()
    title = (d.get("title") or "").strip()
    album = (d.get("album") or "CtD").strip()
    year = (d.get("date") or "").strip()
    os.makedirs(EDITOR_ROOT, exist_ok=True)
    master = os.path.basename(src)
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM history WHERE stream_name=?",
            (f"Clip:{master}",)
        ).fetchone()
        trk = row[0] + 1
    ft = lambda x: (
        f"{int(x//3600):02d}:{int((x%3600)//60):02d}:{x%60:04.1f}"
    )
    cmt = f"Source: {master} [{ft(st)}-{ft(en)}]"
    bn = (
        f"{artist} - {title}" if (artist and title)
        else (title or f"clip_{int(st)}_{int(en)}")
    )
    out_path = os.path.join(
        EDITOR_ROOT, f"{trk:02d} - {_clean_fn(bn)}.mp3"
    )
    tmp = out_path + ".cliptmp.mp3"
    cmd = [
        "ffmpeg", "-y", "-ss", f"{st:.2f}", "-to", f"{en:.2f}",
        "-i", src, "-c", "copy", "-map_metadata", "-1",
        "-id3v2_version", "3"
    ]
    meta = [
        ("track", str(trk)), ("artist", artist),
        ("title", title), ("album", album),
        ("date", year), ("comment", cmt)
    ]
    for k, v in meta:
        if v:
            cmd += ["-metadata", f"{k}={v}"]
    cmd.append(tmp)
    pr = subprocess.run(
        cmd, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True
    )
    if pr.returncode != 0:
        if os.path.exists(tmp):
            os.remove(tmp)
        return jsonify({"ok": False, "error": pr.stdout[-200:]}), 500
    os.replace(tmp, out_path)
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO history (stream_name, output_file, "
            "started_at, finished_at, status, file_size_bytes) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                f"Clip:{master}", out_path, now_s, now_s,
                "Completed", os.path.getsize(out_path)
            )
        )
    rel = os.path.relpath(out_path, EDITOR_ROOT).replace(chr(92), "/")
    return jsonify({"ok": True, "rel": rel})


@app.route("/files/tag", methods=["POST"])
def files_tag():
    d = request.get_json(force=True)
    scope = d.get("scope", "editor")
    if scope not in ("editor", "adhoc"):
        return jsonify({"ok": False, "error": "Bad scope"}), 403
    root = _root_for(scope)
    src = _safe_path(d.get("path", ""), scope=scope)
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "error": "Not found"}), 404
    ex_tags = {}
    try:
        pr = subprocess.check_output(
            [
                "ffprobe", "-v", "quiet",
                "-print_format", "json", "-show_format", src
            ],
            stderr=subprocess.DEVNULL, timeout=5
        )
        fmt_i = json.loads(
            pr.decode("utf-8", errors="replace")
        ).get("format") or {}
        dur = float(fmt_i.get("duration") or 0)
        if scope == "editor" and dur >= 900:
            msg = "Use Export Lossless Clip on master (>=15m)"
            return jsonify({"ok": False, "error": msg}), 400
        raw_t = fmt_i.get("tags") or {}
        ex_tags = {
            k.lower(): str(v).strip()
            for k, v in raw_t.items() if v
        }
    except Exception:
        pass
    tmp = src + ".tagtmp.mp3"
    cmd = [
        "ffmpeg", "-y", "-i", src, "-c", "copy",
        "-map_metadata", "-1", "-id3v2_version", "3"
    ]
    for k in ("track", "artist", "title", "album", "date", "comment"):
        has_v = k in d and (k != "track" or (d.get(k) or "").strip())
        v = (d.get(k) or "").strip() if has_v else ex_tags.get(k, "")
        if v:
            cmd += ["-metadata", f"{k}={v}"]
    cmd.append(tmp)
    p = subprocess.run(
        cmd, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True
    )
    if p.returncode != 0:
        if os.path.exists(tmp):
            os.remove(tmp)
        return jsonify({"ok": False, "error": p.stdout[-200:]}), 500
    os.replace(tmp, src)
    new_src = src
    artist = (d.get("artist") or "").strip()
    title = (d.get("title") or "").strip()
    if d.get("rename", True) and (artist or title):
        bn = os.path.basename(src)
        stem, ext = os.path.splitext(bn)
        pfx = ""
        if len(stem) >= 5 and stem[:2].isdigit() and stem[2:5] == " - ":
            pfx = stem[:5]
        nb = (
            f"{artist} - {title}" if (artist and title)
            else (title or artist)
        )
        tdir = os.path.dirname(src)
        if scope == "adhoc":
            alb_v = (d.get("album") or "").strip()
            trk_v = (d.get("track") or "").strip()
            pts = [root] + ([_clean_fn(artist)] if artist else []) + ([_clean_fn(alb_v)] if alb_v else [])
            tdir = os.path.join(*pts)
            os.makedirs(tdir, exist_ok=True)
            tp = f"{int(trk_v)}) " if trk_v.isdigit() else ""
            nb = f"{tp}{title or artist}"
            pfx = ""
        cand = os.path.join(tdir, f"{pfx}{_clean_fn(nb)}{ext}")
        if os.path.abspath(cand) != os.path.abspath(src):
            os.replace(src, cand)
            new_src = cand
            with get_conn() as conn:
                conn.execute(
                    "UPDATE history SET output_file=? "
                    "WHERE output_file=?",
                    (new_src, src)
                )
    rel = os.path.relpath(new_src, root).replace(chr(92), "/")
    return jsonify({"ok": True, "rel": rel})


@app.route("/files/probe")
def files_probe():
    scope = request.args.get("scope", "editor")
    rel = request.args.get("path", "")
    full = _safe_path(rel, scope=scope)
    if not full or not os.path.isfile(full):
        return jsonify({"ok": False, "error": "Not found"}), 404
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_format", "-show_streams", full
        ],
        stderr=subprocess.STDOUT, timeout=10
    )
    data = json.loads(out.decode("utf-8", errors="replace"))
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    a0 = next(
        (s for s in streams if s.get("codec_type") == "audio"), {}
    )
    dur = float(fmt.get("duration") or 0)
    h, rem = divmod(int(dur), 3600)
    m, s = divmod(rem, 60)
    br = int(fmt.get("bit_rate") or a0.get("bit_rate") or 0) // 1000
    return jsonify({
        "ok": True, "path": rel,
        "duration": f"{h:02d}:{m:02d}:{s:02d}",
        "duration_sec": round(dur, 1),
        "codec": a0.get("codec_name", "-"),
        "sample_rate": a0.get("sample_rate", "-"),
        "bitrate_kbps": br,
        "tags": fmt.get("tags", {})
    })


@app.route("/")
def index():
    with get_conn() as conn:
        streams = conn.execute(
            "SELECT * FROM streams ORDER BY name ASC"
        ).fetchall()
        schedules = conn.execute(
            "SELECT s.*, st.name AS stream_name, "
            "st.url AS stream_url FROM schedules s "
            "JOIN streams st ON s.stream_id = st.id "
            "ORDER BY s.enabled DESC, s.id DESC"
        ).fetchall()
        history = conn.execute(
            "SELECT * FROM history "
            "WHERE output_file LIKE '/data/shows/%' "
            "ORDER BY id DESC LIMIT 15"
        ).fetchall()
        rows = conn.execute(
            "SELECT output_file FROM history"
        ).fetchall()
        tracked = {r["output_file"] for r in rows}

    next_runs = {}
    for job in scheduler.get_jobs():
        if job.next_run_time:
            next_runs[job.id] = job.next_run_time.strftime(
                "%Y-%m-%d %a %I:%M %p"
            )

    show_items, _, _, _ = _scan_dir(SHOWS_ROOT, tracked)
    return render_template(
        "index.html",
        version=get_version(),
        streams=streams,
        schedules=schedules,
        history=history,
        show_items=show_items,
        active=list_active(),
        next_runs=next_runs,
        now_str=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        env_url=os.environ.get("STREAM_URL", "").strip(),
        env_prefix=os.environ.get("SHOW_PREFIX", "CtD").strip() or "CtD",
    )


@app.route("/streams/add", methods=["POST"])
def add_stream():
    name = request.form.get("name", "").strip()
    url = request.form.get("url", "").strip()
    notes = request.form.get("notes", "").strip()
    if name and url:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with get_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO streams "
                "(name, url, notes, created_at) "
                "VALUES (?, ?, ?, ?)",
                (name, url, notes, now),
            )
    return redirect(request.referrer or url_for("index"))


@app.route("/streams/<int:stream_id>/delete", methods=["POST"])
def delete_stream(stream_id):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM streams WHERE id = ?", (stream_id,)
        )
    sync_scheduler()
    return redirect(url_for("index"))


@app.route("/schedules/add", methods=["POST"])
def add_schedule():
    stream_id = int(request.form.get("stream_id"))
    stype = request.form.get("schedule_type", "weekly")
    dow = request.form.get("day_of_week", "fri")
    rdate = request.form.get("run_date", "")
    rtime = request.form.get("run_time", "16:59")
    dur = int(request.form.get("duration_minutes", 64))
    pat = request.form.get("filename_pattern", "CtD").strip() or "CtD"
    sub = request.form.get("subfolder", "").strip()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with get_conn() as conn:
        conn.execute(
            "INSERT INTO schedules (stream_id, schedule_type, "
            "day_of_week, run_date, run_time, "
            "duration_minutes, filename_pattern, subfolder, "
            "enabled, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
            (
                stream_id, stype, dow, rdate, rtime,
                dur, pat, sub, now
            ),
        )
    sync_scheduler()
    return redirect(url_for("index"))


@app.route("/schedules/<int:schedule_id>/toggle", methods=["POST"])
def toggle_schedule(schedule_id):
    with get_conn() as conn:
        conn.execute(
            "UPDATE schedules SET enabled = 1 - enabled "
            "WHERE id = ?", (schedule_id,)
        )
    sync_scheduler()
    return redirect(url_for("index"))


@app.route("/schedules/<int:schedule_id>/delete", methods=["POST"])
def delete_schedule(schedule_id):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM schedules WHERE id = ?", (schedule_id,)
        )
    sync_scheduler()
    return redirect(url_for("index"))


@app.route("/rip/now", methods=["POST"])
def rip_now():
    url = request.form.get("stream_url", "").strip()
    del_cue = bool(request.form.get("delete_cue"))
    add_st = bool(request.form.get("add_stamp"))
    raw_d = request.form.get("duration_minutes", "").strip()
    dur = int(raw_d) if raw_d.isdigit() and int(raw_d) > 0 else 60
    pat = request.form.get("filename_pattern", "LANrip").strip() or "LANrip"
    sub = request.form.get("subfolder", "").strip()
    sid = None
    with get_conn() as conn:
        if url:
            row = conn.execute(
                "SELECT id FROM streams WHERE url = ?", (url,)
            ).fetchone()
            if row:
                sid = row["id"]
            else:
                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                cur = conn.execute(
                    "INSERT INTO streams "
                    "(name, url, notes, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (pat, url, "Added via Ad-Hoc Rip", now)
                )
                sid = cur.lastrowid
    if sid:
        start_rip(
            stream_id=sid,
            schedule_type=("weekly" if add_st else "once"),
            pattern=pat,
            duration_minutes=dur,
            subfolder=sub,
            delete_cue=del_cue,
            base_root=ADHOC_ROOT,
            tags={k: request.form.get(f"tag_{k}", "").strip()
                  for k in ("artist","title","album","date","track","comment")},
        )
    return redirect(url_for("adhoc"))


@app.route("/cue/cleanup", methods=["POST"])
def cue_cleanup():
    n = 0
    for rd in (SHOWS_ROOT, EDITOR_ROOT, ADHOC_ROOT):
        if os.path.isdir(rd):
            for r, _, fs in os.walk(rd):
                for f in fs:
                    if f.lower().endswith(".cue"):
                        os.remove(os.path.join(r, f))
                        n += 1
    return redirect(request.referrer or url_for("adhoc", cue_cleaned=n))


@app.route("/rip/stop/<int:history_id>", methods=["POST"])
def rip_stop(history_id):
    stop_rip(history_id)
    return redirect(request.referrer or url_for("index"))


@app.route("/db", methods=["GET", "POST"])
def db_manager():
    tables = ["streams", "schedules", "history", "telemetry"]
    table = request.values.get("table", "history")
    if table not in tables:
        table = "history"
    msg = request.args.get("msg", "")
    sql_q = request.form.get("sql_query", "").strip()
    sql_cols, sql_rows = [], []
    with get_conn() as conn:
        if request.method == "POST":
            act = request.form.get("act", "")
            if act == "save_row":
                rid = request.form.get("rowid")
                info = conn.execute(
                    f"PRAGMA table_info({table})"
                ).fetchall()
                cols = [r["name"] for r in info if r["name"] != "id"]
                vals = [request.form.get(f"col_{c}", "") for c in cols]
                sets = ", ".join(f"{c} = ?" for c in cols)
                conn.execute(
                    f"UPDATE {table} SET {sets} WHERE id = ?",
                    (*vals, rid)
                )
                conn.commit()
                return redirect(
                    url_for("db_manager", table=table, msg="Updated")
                )
            elif act == "delete_row":
                rid = request.form.get("rowid")
                conn.execute(
                    f"DELETE FROM {table} WHERE id = ?", (rid,)
                )
                conn.commit()
                return redirect(
                    url_for("db_manager", table=table, msg="Deleted")
                )
            elif act == "clear_bad":
                cur = conn.execute(
                    "DELETE FROM history WHERE status != 'Completed'"
                )
                conn.commit()
                m = f"Removed {cur.rowcount} non-completed row(s)"
                return redirect(
                    url_for("db_manager", table="history", msg=m)
                )
            elif act == "reset_telemetry":
                conn.execute("DELETE FROM ui_telemetry")
                conn.commit()
                return redirect(
                    url_for("db_manager", table=table, msg="Reset stats")
                )
            elif act == "vacuum":
                conn.execute("VACUUM")
                return redirect(
                    url_for("db_manager", table=table, msg="VACUUM ok")
                )
            elif act == "run_sql" and sql_q:
                try:
                    cur = conn.execute(sql_q)
                    if cur.description:
                        sql_cols = [d[0] for d in cur.description]
                        sql_rows = cur.fetchall()
                        msg = f"Returned {len(sql_rows)} row(s)"
                    else:
                        conn.commit()
                        msg = f"Executed OK ({cur.rowcount} affected)"
                except Exception as exc:
                    msg = f"SQL Error: {exc}"
        if table == "telemetry":
            columns = ["button_id", "clicks", "last_used"]
            rows = []
        else:
            info = conn.execute(f"PRAGMA table_info({table})").fetchall()
            columns = [r["name"] for r in info]
            rows = conn.execute(
                f"SELECT * FROM {table} ORDER BY id DESC LIMIT 200"
            ).fetchall()
        telem = conn.execute(
            "SELECT button_id, clicks, last_used "
            "FROM ui_telemetry ORDER BY clicks DESC, button_id ASC"
        ).fetchall()
    bdir = os.path.join(os.path.dirname(DB_PATH), "backups")
    backups = []
    if os.path.isdir(bdir):
        for fn in sorted(os.listdir(bdir), reverse=True):
            if fn.endswith(".db.gz"):
                kb = max(1, os.path.getsize(os.path.join(bdir, fn)) // 1024)
                backups.append({"name": fn, "kb": kb})
    return render_template(
        "db.html", version=get_version(), tables=tables,
        table=table, columns=columns, rows=rows, msg=msg,
        sql_query=sql_q, sql_cols=sql_cols, sql_rows=sql_rows,
        backups=backups, telemetry=telem
    )


@app.route("/db/backup-wipe", methods=["POST"])
def db_backup_wipe():
    bdir = os.path.join(os.path.dirname(DB_PATH), "backups")
    os.makedirs(bdir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    raw_bak = os.path.join(bdir, f"lanrip_{ts}.db")
    gz_bak = f"{raw_bak}.gz"
    with sqlite3.connect(DB_PATH) as src, sqlite3.connect(raw_bak) as dst:
        src.backup(dst)
    with open(raw_bak, "rb") as fi, gzip.open(gz_bak, "wb", compresslevel=6) as fo:
        shutil.copyfileobj(fi, fo)
    os.remove(raw_bak)
    with get_conn() as conn:
        conn.executescript(
            "DELETE FROM history; DELETE FROM schedules; "
            "DELETE FROM streams; DELETE FROM sqlite_sequence "
            "WHERE name IN ('history','schedules','streams');"
        )
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("VACUUM")
    sync_scheduler()
    return redirect(
        url_for("db_manager", msg=f"Backed up {os.path.basename(gz_bak)}")
    )


@app.route("/db/restore", methods=["POST"])
def db_restore():
    fn = os.path.basename(request.form.get("backup_file", "").strip())
    if not fn.endswith(".db.gz"):
        return redirect(url_for("db_manager", msg="Invalid backup"))
    bdir = os.path.join(os.path.dirname(DB_PATH), "backups")
    gz_path = os.path.join(bdir, fn)
    if not os.path.isfile(gz_path):
        return redirect(url_for("db_manager", msg="Not found"))
    tmp_db = os.path.join(bdir, f".restore_{os.getpid()}.db")
    try:
        with gzip.open(gz_path, "rb") as fi, open(tmp_db, "wb") as fo:
            shutil.copyfileobj(fi, fo)
        with sqlite3.connect(tmp_db) as src:
            chk = src.execute("PRAGMA integrity_check").fetchone()
            if not chk or chk[0] != "ok":
                return redirect(url_for("db_manager", msg="Corrupt backup"))
            with sqlite3.connect(DB_PATH) as dst:
                src.backup(dst)
        init_db()
        sync_scheduler()
        return redirect(url_for("db_manager", msg=f"Restored {fn}"))
    except Exception as exc:
        return redirect(url_for("db_manager", msg=f"Error: {exc}"))
    finally:
        if os.path.exists(tmp_db):
            os.remove(tmp_db)


@app.route("/files/clip_markers")
def files_clip_markers():
    rel = request.args.get("path", "")
    src = _safe_path(rel, scope="editor")
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "markers": []})
    mname = os.path.basename(src)
    markers = []
    exts = (".mp3", ".m4a", ".ogg", ".flac", ".wav")
    for root, _, fnames in os.walk(EDITOR_ROOT):
        for fn in fnames:
            if not fn.lower().endswith(exts):
                continue
            fp = os.path.join(root, fn)
            if os.path.abspath(fp) == os.path.abspath(src):
                continue
            try:
                out = subprocess.check_output(
                    ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", fp],
                    stderr=subprocess.DEVNULL, timeout=5
                )
                fmt = json.loads(out.decode("utf-8", errors="replace")).get("format") or {}
                tags = fmt.get("tags") or {}
                cmt = (tags.get("comment") or tags.get("COMMENT") or "").strip()
                if not cmt.startswith("Source:") or "[" not in cmt or not cmt.endswith("]"):
                    continue
                left, span = cmt[7:].rsplit("[", 1)
                if left.strip() != mname or "-" not in span:
                    continue
                s_s, e_s = span[:-1].split("-", 1)
                sp, ep = s_s.strip().split(":"), e_s.strip().split(":")
                s_sec = int(sp[0])*3600 + int(sp[1])*60 + float(sp[2])
                e_sec = int(ep[0])*3600 + int(ep[1])*60 + float(ep[2])
                tr = str(tags.get("track") or tags.get("TRACK") or "0").split("/")[0]
                markers.append({
                    "track": int(tr) if tr.isdigit() else 0,
                    "artist": tags.get("artist") or tags.get("ARTIST") or "",
                    "title": tags.get("title") or tags.get("TITLE") or fn,
                    "start_sec": round(s_sec, 1),
                    "end_sec": round(e_sec, 1),
                    "end_str": e_s.strip(),
                })
            except Exception:
                continue
    markers.sort(key=lambda x: (x["track"] == 0, x["track"], x["end_sec"]))
    return jsonify({"ok": True, "markers": markers})


def _lookup_track_info(artist, title):
    q = f"{artist} {title}".strip()
    if not q: return 0.0, "", ""
    try:
        pm = urllib.parse.urlencode({"term":q,"media":"music","entity":"song","limit":3})
        rq = urllib.request.Request(f"{ITUNES_API}?{pm}", headers={"User-Agent":"LANrip/1.8"})
        with urllib.request.urlopen(rq, timeout=4) as rs:
            dt = json.loads(rs.read().decode("utf-8", errors="replace"))
        for it in dt.get("results") or []:
            ms = float(it.get("trackTimeMillis") or 0)
            rd = str(it.get("releaseDate") or "")[:4]
            tn = str(it.get("trackNumber") or "").strip()
            if ms: return round(ms / 1000.0, 1), (rd if rd.isdigit() else ""), tn
    except Exception: pass
    return 0.0, "", ""

@app.route("/files/identify", methods=["POST"])
def files_identify():
    d = request.get_json(force=True)
    raw_u = (d.get("url") or "").strip()
    scope = d.get("scope", "editor")
    src = raw_u if raw_u else _safe_path(d.get("path", ""), scope=scope)
    if not raw_u and (not src or not os.path.isfile(src)):
        return jsonify({"ok": False, "error": "Not found"}), 404
    st = max(0.0, float(d.get("start_sec", 0)))
    tmp = f"/tmp/id_{uuid.uuid4().hex}.wav"
    try:
        in_src = src
        if raw_u and is_on_demand_url(raw_u):
            in_src = subprocess.check_output(
                ["yt-dlp", "-g", "-f", "bestaudio", "--no-playlist", raw_u],
                stderr=subprocess.DEVNULL, text=True, timeout=15
            ).splitlines()[0].strip()
        ua = ["-user_agent", "Mozilla/5.0"] if raw_u else []
        ss_a = [] if raw_u else ["-ss", f"{st:.2f}"]
        subprocess.run(
            ["ffmpeg", "-y", *ua, *ss_a, "-t", "15",
             "-i", in_src, "-vn", "-ac", "1", "-ar", "16000", tmp],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=True, timeout=15
        )
        from shazamio import Shazam
        res = asyncio.run(Shazam().recognize(tmp))
        trk = (res or {}).get("track") or {}
        if not trk.get("title"):
            return jsonify({"ok": False, "error": "No Shazam match"})
        alb, yr = "", ""
        for sec in trk.get("sections") or []:
            for m in sec.get("metadata") or []:
                mt, mv = m.get("title"), str(m.get("text") or "").strip()
                if mt == "Album" and mv and not alb: alb = mv
                elif mt == "Released" and mv and not yr:
                    yr = mv[:4] if len(mv) in range(4, 30) and mv[:4].isdigit() else mv
        matches = (res or {}).get("matches") or []
        off = round(float(matches[0].get("offset") or 0), 1) if matches else 0.0
        artist, title = trk.get("subtitle", ""), trk.get("title", "")
        dur, it_yr, it_tn = _lookup_track_info(artist, title)
        if not yr: yr = it_yr
        intro = round(max(0.0, st - off), 1)
        outro = round(max(0.0, intro + dur - 10.0), 1) if dur not in (0, 0.0) and dur != 10.0 else 0.0
        return jsonify({"ok": True, "score": 100, "artist": artist, "title": title,
            "album": alb, "date": yr, "track": it_tn, "offset_sec": off, "duration_sec": dur,
            "intro_sec": intro, "outro_sec": outro})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)[:180]}), 500
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _parse_episode_date(master_name):
    stem = os.path.splitext(master_name)[0]
    parts = stem.split("_")
    for i in range(len(parts) - 2):
        y, m, d = parts[i], parts[i + 1], parts[i + 2]
        if len(y) == 4 and y.isdigit() and len(m) == 2 and m.isdigit():
            if len(d) == 2 and d.isdigit():
                return f"{y}_{m}_{d}"
    return datetime.now().strftime("%Y_%m_%d")

@app.route("/files/stage", methods=["POST"])
def files_stage():
    d = request.get_json(force=True)
    src = _safe_path(d.get("path", ""), scope="shows")
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "error": "Not found"}), 404
    bn = os.path.basename(src)
    os.makedirs(EDITOR_ROOT, exist_ok=True)
    dst = os.path.join(EDITOR_ROOT, bn)
    if not (os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src)):
        shutil.copy2(src, dst)
    rel = os.path.relpath(dst, EDITOR_ROOT).replace(chr(92), "/")
    return jsonify({"ok": True, "rel": rel})

@app.route("/files/archive_show", methods=["POST"])
def files_archive_show():
    d = request.get_json(force=True)
    src = _safe_path(d.get("path", ""), scope="editor")
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "error": "Not found"}), 404
    mname = os.path.basename(src)
    def_ep = _parse_episode_date(mname)
    cl = lambda s: "".join(c if (c.isalnum() or c in "_-") else "_" for c in s).strip("_")
    sh_def = os.environ.get("SHOW_FOLDER", "shows")
    ar_def = os.environ.get("ARCHIVE_FOLDER", "archive")
    sdir = cl(d.get("show_folder") or sh_def) or "shows"
    edir = cl(d.get("episode_folder") or def_ep) or def_ep
    tdir = os.path.join(SHOWS_ROOT, sdir, edir)
    mdir = os.path.join(SHOWS_ROOT, ar_def)
    os.makedirs(tdir, exist_ok=True)
    os.makedirs(mdir, exist_ok=True)
    moved, exts = [], (".mp3", ".m4a", ".ogg", ".flac", ".wav")
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT output_file FROM history WHERE stream_name=?", (f"Clip:{mname}",)
        ).fetchall()
        db_clips = {os.path.abspath(r["output_file"]) for r in rows}
        for fn in sorted(os.listdir(EDITOR_ROOT)):
            fp = os.path.join(EDITOR_ROOT, fn)
            if not os.path.isfile(fp) or os.path.abspath(fp) == os.path.abspath(src):
                continue
            if not fn.lower().endswith(exts):
                continue
            ok = os.path.abspath(fp) in db_clips
            if not ok:
                try:
                    out = subprocess.check_output(
                        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", fp],
                        stderr=subprocess.DEVNULL, timeout=5
                    )
                    tags = (json.loads(out.decode("utf-8", errors="replace")).get("format") or {}).get("tags") or {}
                    cmt = (tags.get("comment") or tags.get("COMMENT") or "").strip()
                    ok = f"Source: {mname}" in cmt
                except Exception:
                    pass
            if ok:
                dst_t = os.path.join(tdir, fn)
                shutil.move(fp, dst_t)
                conn.execute("UPDATE history SET output_file=? WHERE output_file=?", (dst_t, fp))
                moved.append(fn)
        adst = os.path.join(mdir, mname)
        if os.path.isfile(adst) and os.path.getsize(adst) == os.path.getsize(src):
            os.remove(src)
        else:
            shutil.move(src, adst)
        conn.execute("UPDATE history SET output_file=? WHERE output_file=?", (adst, src))
    return jsonify({
        "ok": True, "tracks_moved": len(moved),
        "tracks_dir": f"{sdir}/{edir}", "archive_rel": f"{ar_def}/{mname}",
    })

@app.route("/files/delete", methods=["POST"])
def files_delete():
    d = request.get_json(force=True)
    scope = d.get("scope", "editor")
    if scope not in ("editor", "adhoc"):
        return jsonify({"ok": False, "error": "Bad scope"}), 403
    full = _safe_path(d.get("path", ""), scope=scope)
    if not full or not os.path.isfile(full):
        return jsonify({"ok": False, "error": "Not found"}), 404
    os.remove(full)
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM history WHERE output_file=? OR output_file LIKE ?",
            (full, f"%/{os.path.basename(full)}")
        )
    return jsonify({"ok": True})

init_db()
sync_scheduler()
scheduler.start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8088)
