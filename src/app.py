import asyncio
import urllib.request, urllib.parse, uuid
import gzip
import shutil
import sqlite3
import json
import os
import subprocess
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, send_file, jsonify
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from db import init_db, get_conn, DB_PATH
from recorder import start_rip, stop_rip, list_active

app = Flask(__name__)
scheduler = BackgroundScheduler()


def get_version():
    try:
        with open("/app/VERSION", "r", encoding="utf-8") as f:
            return f.read().strip() or "1.1.0"
    except OSError:
        return "1.1.0"


def sync_scheduler():
    scheduler.remove_all_jobs()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.*, st.name AS stream_name
            FROM schedules s
            JOIN streams st ON s.stream_id = st.id
            WHERE s.enabled = 1
            """
        ).fetchall()

    now = datetime.now()
    for r in rows:
        job_id = f"sched_{r['id']}"
        hour, minute = [int(x) for x in r["run_time"].split(":")]
        kwargs = {
            "stream_id": r["stream_id"],
            "schedule_type": r["schedule_type"],
            "pattern": r["filename_pattern"],
            "duration_minutes": r["duration_minutes"],
            "subfolder": r["subfolder"],
            "schedule_id": r["id"],
        }
        if r["schedule_type"] == "weekly":
            trigger = CronTrigger(day_of_week=r["day_of_week"], hour=hour, minute=minute)
            scheduler.add_job(start_rip, trigger=trigger, id=job_id, kwargs=kwargs, replace_existing=True)
        elif r["schedule_type"] == "once" and r["run_date"]:
            run_dt = datetime.strptime(f"{r['run_date']} {r['run_time']}", "%Y-%m-%d %H:%M")
            if run_dt > now:
                trigger = DateTrigger(run_date=run_dt)
                scheduler.add_job(start_rip, trigger=trigger, id=job_id, kwargs=kwargs, replace_existing=True)


@app.route("/api/active")
def api_active():
    return jsonify(list_active())


@app.route("/health")
def health():
    return jsonify({"status": "ok", "version": get_version()})

def _safe_rec_path(rel_path):
    root = os.path.realpath("/data/recordings")
    full = os.path.realpath(os.path.join(root, (rel_path or "").lstrip("/\\")))
    return full if (full == root or full.startswith(root + os.sep)) else None

@app.route("/files")
def files_inspector():
    root = "/data/recordings"
    ff, sf, q = request.args.get("folder", "").strip(), request.args.get("status", "all").strip(), request.args.get("q", "").strip().lower()
    with get_conn() as conn:
        tracked = {r["output_file"] for r in conn.execute("SELECT output_file FROM history").fetchall()}
    items, folders, exts, tot_b, untracked = [], {"editing_room"}, {}, 0, 0
    for rdir, _, fnames in (os.walk(root) if os.path.isdir(root) else []):
        for fn in fnames:
            full = os.path.join(rdir, fn)
            rel = os.path.relpath(full, root).replace("\\", "/")
            folder = rel.split("/")[0] if "/" in rel else "(root)"
            folders.add(folder)
            ext = os.path.splitext(fn)[1].lower() or "(none)"
            exts[ext] = exts.get(ext, 0) + 1
            st = os.stat(full)
            in_db = full in tracked
            tot_b += st.st_size
            untracked += 0 if in_db else 1
            if (ff and folder != ff) or (sf == "untracked" and in_db) or (sf == "tracked" and not in_db) or (q and q not in rel.lower()):
                continue
            items.append({"rel": rel, "folder": folder, "ext": ext, "size_mb": round(st.st_size / 1048576, 2), "mtime": st.st_mtime, "mtime_str": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"), "in_db": in_db})
    items.sort(key=lambda x: (x["mtime"], x["rel"]), reverse=True)
    return render_template("files.html", version=get_version(), items=items, folders=sorted(folders), ext_counts=sorted(exts.items()), folder_filter=ff, status_filter=sf, q=request.args.get("q", "").strip(), total_files=sum(exts.values()), total_gb=round(tot_b / (1024 ** 3), 2), untracked_count=untracked, default_show_folder=os.environ.get("SHOW_FOLDER", "shows"))

@app.route("/files/download")
def files_download():
    full = _safe_rec_path(request.args.get("path", ""))
    return send_file(full, as_attachment=True, download_name=os.path.basename(full), conditional=True) if full and os.path.isfile(full) else ("Not found", 404)

@app.route("/files/stream")
def files_stream():
    full = _safe_rec_path(request.args.get("path", ""))
    return send_file(full, as_attachment=False, conditional=True) if full and os.path.isfile(full) else ("Not found", 404)

@app.route("/files/clip", methods=["POST"])
def files_clip():
    d = request.get_json(force=True)
    src = _safe_rec_path(d.get("path", ""))
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "error": "Source not found"}), 404
    if not os.path.relpath(src, "/data/recordings").replace("\\", "/").startswith("editing_room/"):
        return jsonify({"ok": False, "error": "Clipping is restricted to editing_room/ only"}), 403
    st, en = float(d.get("start_sec", 0)), float(d.get("end_sec", 0))
    if en <= st:
        return jsonify({"ok": False, "error": "End must be after start"}), 400
    artist, title = (d.get("artist") or "").strip(), (d.get("title") or "").strip()
    album, year = (d.get("album") or "CtD").strip(), (d.get("date") or "").strip()
    clean = lambda s: "".join(c if (c.isalnum() or c in " _-.()") else "_" for c in s).strip(" .") or "clip"
    sub = "editing_room"
    out_dir = os.path.join("/data/recordings", sub)
    os.makedirs(out_dir, exist_ok=True)
    master = os.path.basename(src)
    with get_conn() as conn:
        trk = conn.execute("SELECT COUNT(*) FROM history WHERE stream_name=?", (f"Clip:{master}",)).fetchone()[0] + 1
    ft = lambda x: f"{int(x//3600):02d}:{int((x%3600)//60):02d}:{x%60:04.1f}"
    cmt = f"Source: {master} [{ft(st)}-{ft(en)}]"
    bn = f"{artist} - {title}" if (artist and title) else (title or f"clip_{int(st)}_{int(en)}")
    out_path = os.path.join(out_dir, f"{trk:02d} - {clean(bn)}.mp3")
    tmp = out_path + ".cliptmp.mp3"
    cmd = ["ffmpeg", "-y", "-ss", f"{st:.2f}", "-to", f"{en:.2f}", "-i", src, "-c", "copy", "-map_metadata", "-1", "-id3v2_version", "3"]
    for k, v in [("track", str(trk)), ("artist", artist), ("title", title), ("album", album), ("date", year), ("comment", cmt)]:
        if v:
            cmd += ["-metadata", f"{k}={v}"]
    cmd.append(tmp)
    pr = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if pr.returncode != 0:
        if os.path.exists(tmp): os.remove(tmp)
        return jsonify({"ok": False, "error": pr.stdout[-200:]}), 500
    os.replace(tmp, out_path)
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        sql = "INSERT INTO history (stream_name, output_file, started_at, finished_at, status, file_size_bytes) VALUES (?, ?, ?, ?, ?, ?)"
        conn.execute(sql, (f"Clip:{master}", out_path, now_s, now_s, "Completed", os.path.getsize(out_path)))
    return jsonify({"ok": True, "rel": os.path.relpath(out_path, "/data/recordings").replace("\\", "/")})

@app.route("/files/tag", methods=["POST"])
def files_tag():
    d = request.get_json(force=True)
    src = _safe_rec_path(d.get("path", ""))
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "error": "File not found"}), 404
    if not os.path.relpath(src, "/data/recordings").replace("\\", "/").startswith("editing_room/"):
        return jsonify({"ok": False, "error": "Tag editing is restricted to editing_room/ only"}), 403
    existing_tags = {}
    try:
        pr = subprocess.check_output(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", src], stderr=subprocess.DEVNULL, timeout=5)
        fmt_i = json.loads(pr.decode("utf-8", errors="replace")).get("format") or {}
        if float(fmt_i.get("duration") or 0) >= 900:
            return jsonify({"ok": False, "error": "Cannot save track tags onto a master recording (>=15m); use Export Lossless Clip"}), 400
        raw_t = fmt_i.get("tags") or {}
        existing_tags = {k.lower(): str(v).strip() for k, v in raw_t.items() if v}
    except Exception:
        pass
    tmp = src + ".tagtmp.mp3"
    cmd = ["ffmpeg", "-y", "-i", src, "-c", "copy", "-map_metadata", "-1", "-id3v2_version", "3"]
    for k in ("track", "artist", "title", "album", "date", "comment"):
        v = (d.get(k) or "").strip() if (k in d and (k != "track" or (d.get(k) or "").strip())) else existing_tags.get(k, "")
        if v:
            cmd += ["-metadata", f"{k}={v}"]
    cmd.append(tmp)
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if p.returncode != 0:
        if os.path.exists(tmp): os.remove(tmp)
        return jsonify({"ok": False, "error": p.stdout[-200:]}), 500
    os.replace(tmp, src)
    new_src = src
    artist, title = (d.get("artist") or "").strip(), (d.get("title") or "").strip()
    if artist or title:
        clean = lambda s: "".join(c if (c.isalnum() or c in " _-.()") else "_" for c in s).strip(" .") or "clip"
        bn = os.path.basename(src)
        stem, ext = os.path.splitext(bn)
        prefix = ""
        if len(stem) >= 5 and stem[:2].isdigit() and stem[2:5] == " - ":
            prefix = stem[:5]
        new_base = f"{artist} - {title}" if (artist and title) else (title or artist)
        cand = os.path.join(os.path.dirname(src), f"{prefix}{clean(new_base)}{ext}")
        if os.path.abspath(cand) != os.path.abspath(src):
            os.replace(src, cand)
            new_src = cand
            with get_conn() as conn:
                conn.execute("UPDATE history SET output_file=? WHERE output_file=?", (new_src, src))
    return jsonify({"ok": True, "rel": os.path.relpath(new_src, "/data/recordings").replace("\\", "/")})

@app.route("/files/probe")
def files_probe():
    rel = request.args.get("path", "")
    full = _safe_rec_path(rel)
    if not full or not os.path.isfile(full):
        return jsonify({"ok": False, "error": "Not found"}), 404
    out = subprocess.check_output(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", full], stderr=subprocess.STDOUT, timeout=10)
    data = json.loads(out.decode("utf-8", errors="replace"))
    fmt, a0 = data.get("format", {}), next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    dur = float(fmt.get("duration") or 0)
    h, rem = divmod(int(dur), 3600); m, s = divmod(rem, 60)
    return jsonify({"ok": True, "path": rel, "duration": f"{h:02d}:{m:02d}:{s:02d}", "duration_sec": round(dur, 1), "codec": a0.get("codec_name", "-"), "sample_rate": a0.get("sample_rate", "-"), "bitrate_kbps": int(fmt.get("bit_rate") or a0.get("bit_rate") or 0) // 1000, "tags": fmt.get("tags", {})})


@app.route("/")
def index():
    with get_conn() as conn:
        streams = conn.execute("SELECT * FROM streams ORDER BY name ASC").fetchall()
        schedules = conn.execute(
            """
            SELECT s.*, st.name AS stream_name, st.url AS stream_url
            FROM schedules s
            JOIN streams st ON s.stream_id = st.id
            ORDER BY s.enabled DESC, s.id DESC
            """
        ).fetchall()
        history = conn.execute("SELECT * FROM history ORDER BY id DESC LIMIT 15").fetchall()

    next_runs = {}
    for job in scheduler.get_jobs():
        if job.next_run_time:
            next_runs[job.id] = job.next_run_time.strftime("%Y-%m-%d %a %I:%M %p")

    subfolders = sorted([d for d in os.listdir("/data/recordings") if os.path.isdir(os.path.join("/data/recordings", d))]) if os.path.isdir("/data/recordings") else []
    return render_template(
        "index.html",
        subfolders=subfolders,
        version=get_version(),
        streams=streams,
        schedules=schedules,
        history=history,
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
                "INSERT OR IGNORE INTO streams (name, url, notes, created_at) VALUES (?, ?, ?, ?)",
                (name, url, notes, now),
            )
    return redirect(url_for("index"))


@app.route("/streams/<int:stream_id>/delete", methods=["POST"])
def delete_stream(stream_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM streams WHERE id = ?", (stream_id,))
    sync_scheduler()
    return redirect(url_for("index"))


@app.route("/schedules/add", methods=["POST"])
def add_schedule():
    stream_id = int(request.form.get("stream_id"))
    schedule_type = request.form.get("schedule_type", "weekly")
    day_of_week = request.form.get("day_of_week", "fri")
    run_date = request.form.get("run_date", "")
    run_time = request.form.get("run_time", "16:59")
    duration_minutes = int(request.form.get("duration_minutes", 64))
    filename_pattern = request.form.get("filename_pattern", "CtD").strip() or "CtD"
    subfolder = request.form.get("subfolder", "").strip()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO schedules
            (stream_id, schedule_type, day_of_week, run_date, run_time, duration_minutes, filename_pattern, subfolder, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (stream_id, schedule_type, day_of_week, run_date, run_time, duration_minutes, filename_pattern, subfolder, now),
        )
    sync_scheduler()
    return redirect(url_for("index"))


@app.route("/schedules/<int:schedule_id>/toggle", methods=["POST"])
def toggle_schedule(schedule_id):
    with get_conn() as conn:
        conn.execute("UPDATE schedules SET enabled = 1 - enabled WHERE id = ?", (schedule_id,))
    sync_scheduler()
    return redirect(url_for("index"))


@app.route("/schedules/<int:schedule_id>/delete", methods=["POST"])
def delete_schedule(schedule_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
    sync_scheduler()
    return redirect(url_for("index"))


@app.route("/rip/now", methods=["POST"])
def rip_now():
    url = request.form.get("stream_url", "").strip()
    delete_cue = bool(request.form.get("delete_cue"))
    add_stamp = bool(request.form.get("add_stamp"))
    duration_minutes = int(request.form.get("duration_minutes", 4))
    pattern = request.form.get("filename_pattern", "LANrip").strip() or "LANrip"
    subfolder = request.form.get("subfolder", "").strip()
    stream_id = None
    with get_conn() as conn:
        if url:
            row = conn.execute("SELECT id FROM streams WHERE url = ?", (url,)).fetchone()
            if row:
                stream_id = row["id"]
            else:
                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                cur = conn.execute("INSERT INTO streams (name, url, notes, created_at) VALUES (?, ?, ?, ?)", (pattern, url, "Added via Quick Rip", now))
                stream_id = cur.lastrowid
    if stream_id:
        start_rip(stream_id=stream_id, schedule_type=("weekly" if add_stamp else "once"), pattern=pattern, duration_minutes=duration_minutes, subfolder=subfolder, delete_cue=delete_cue)
    return redirect(url_for("index"))

@app.route("/cue/cleanup", methods=["POST"])
def cue_cleanup():
    n = sum(1 for r, _, fs in os.walk("/data/recordings") for f in fs if f.lower().endswith(".cue") and not os.remove(os.path.join(r, f)))
    return redirect(url_for("index", cue_cleaned=n))

@app.route("/rip/stop/<int:history_id>", methods=["POST"])
def rip_stop(history_id):
    stop_rip(history_id)
    return redirect(url_for("index"))

@app.route("/db", methods=["GET", "POST"])
def db_manager():
    tables = ["streams", "schedules", "history"]
    table = request.values.get("table", "history")
    if table not in tables:
        table = "history"
    msg = request.args.get("msg", "")
    sql_query = request.form.get("sql_query", "").strip()
    sql_cols, sql_rows = [], []
    with get_conn() as conn:
        if request.method == "POST":
            act = request.form.get("act", "")
            if act == "save_row":
                rowid = request.form.get("rowid")
                cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall() if r["name"] != "id"]
                vals = [request.form.get(f"col_{c}", "") for c in cols]
                conn.execute(f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?", (*vals, rowid))
                conn.commit()
                return redirect(url_for("db_manager", table=table, msg=f"Updated {table} row #{rowid}"))
            elif act == "delete_row":
                rowid = request.form.get("rowid")
                conn.execute(f"DELETE FROM {table} WHERE id = ?", (rowid,))
                conn.commit()
                return redirect(url_for("db_manager", table=table, msg=f"Deleted {table} row #{rowid}"))
            elif act == "clear_bad":
                cur = conn.execute("DELETE FROM history WHERE status != 'Completed'")
                conn.commit()
                return redirect(url_for("db_manager", table="history", msg=f"Removed {cur.rowcount} non-completed row(s)"))
            elif act == "vacuum":
                conn.execute("VACUUM")
                return redirect(url_for("db_manager", table=table, msg="VACUUM completed"))
            elif act == "run_sql" and sql_query:
                try:
                    cur = conn.execute(sql_query)
                    if cur.description:
                        sql_cols = [d[0] for d in cur.description]
                        sql_rows = cur.fetchall()
                        msg = f"Returned {len(sql_rows)} row(s)"
                    else:
                        conn.commit()
                        msg = f"Executed OK ({cur.rowcount} row(s) affected)"
                except Exception as exc:
                    msg = f"SQL Error: {exc}"
        columns = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY id DESC LIMIT 200").fetchall()
    bdir = os.path.join(os.path.dirname(DB_PATH), "backups")
    backups = []
    if os.path.isdir(bdir):
        for fn in sorted(os.listdir(bdir), reverse=True):
            if fn.endswith(".db.gz"):
                kb = max(1, os.path.getsize(os.path.join(bdir, fn)) // 1024)
                backups.append({"name": fn, "kb": kb})
    return render_template(
        "db.html", version=get_version(), tables=tables, table=table,
        columns=columns, rows=rows, msg=msg, sql_query=sql_query,
        sql_cols=sql_cols, sql_rows=sql_rows, backups=backups
    )

@app.route("/db/download")
def db_download():
    return send_file("/data/db/lanrip.db", as_attachment=True, download_name="lanrip.db")


@app.route("/db/backup-wipe", methods=["POST"])
def db_backup_wipe():
    backup_dir = os.path.join(os.path.dirname(DB_PATH), "backups")
    os.makedirs(backup_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    raw_bak = os.path.join(backup_dir, f"lanrip_{ts}.db")
    gz_bak = f"{raw_bak}.gz"
    with sqlite3.connect(DB_PATH) as src, sqlite3.connect(raw_bak) as dst:
        src.backup(dst)
    with open(raw_bak, "rb") as f_in, gzip.open(gz_bak, "wb", compresslevel=6) as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.remove(raw_bak)
    with get_conn() as conn:
        conn.executescript("""
            DELETE FROM history;
            DELETE FROM schedules;
            DELETE FROM streams;
            DELETE FROM sqlite_sequence WHERE name IN ('history', 'schedules', 'streams');
        """)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("VACUUM")
    sync_scheduler()
    return redirect(url_for("db_manager", msg=f"Backed up to {os.path.basename(gz_bak)} and wiped DB"))


@app.route("/db/restore", methods=["POST"])
def db_restore():
    fn = os.path.basename(request.form.get("backup_file", "").strip())
    if not fn.endswith(".db.gz"):
        return redirect(url_for("db_manager", msg="Invalid backup file"))
    bdir = os.path.join(os.path.dirname(DB_PATH), "backups")
    gz_path = os.path.join(bdir, fn)
    if not os.path.isfile(gz_path):
        return redirect(url_for("db_manager", msg="Backup file not found"))
    tmp_db = os.path.join(bdir, f".restore_{os.getpid()}.db")
    try:
        with gzip.open(gz_path, "rb") as f_in, open(tmp_db, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        with sqlite3.connect(tmp_db) as src:
            chk = src.execute("PRAGMA integrity_check").fetchone()
            if not chk or chk[0] != "ok":
                return redirect(url_for("db_manager", msg="Backup failed integrity check"))
            with sqlite3.connect(DB_PATH) as dst:
                src.backup(dst)
        init_db()
        sync_scheduler()
        return redirect(url_for("db_manager", msg=f"Restored {fn}"))
    except Exception as exc:
        return redirect(url_for("db_manager", msg=f"Restore failed: {exc}"))
    finally:
        if os.path.exists(tmp_db):
            os.remove(tmp_db)


@app.route("/files/clip_markers")
def files_clip_markers():
    rel = request.args.get("path", "")
    src = _safe_rec_path(rel)
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "markers": []})
    master_name = os.path.basename(src)
    markers = []
    for root, _, fnames in os.walk(os.path.dirname(src)):
        for fn in fnames:
            if not fn.lower().endswith((".mp3", ".m4a", ".ogg", ".flac", ".wav")):
                continue
            fp = os.path.join(root, fn)
            if os.path.abspath(fp) == os.path.abspath(src):
                continue
            try:
                out = subprocess.check_output(
                    ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", fp],
                    stderr=subprocess.DEVNULL, timeout=5
                )
                tags = (json.loads(out.decode("utf-8", errors="replace")).get("format") or {}).get("tags") or {}
                cmt = (tags.get("comment") or tags.get("COMMENT") or "").strip()
                if not cmt.startswith("Source:") or "[" not in cmt or not cmt.endswith("]"):
                    continue
                left, span = cmt[7:].rsplit("[", 1)
                if left.strip() != master_name or "-" not in span:
                    continue
                s_str, e_str = span[:-1].split("-", 1)
                sp = s_str.strip().split(":")
                ep = e_str.strip().split(":")
                s_sec = int(sp[0])*3600 + int(sp[1])*60 + float(sp[2])
                e_sec = int(ep[0])*3600 + int(ep[1])*60 + float(ep[2])
                trk_raw = str(tags.get("track") or tags.get("TRACK") or "0").split("/")[0]
                trk_num = int(trk_raw) if trk_raw.isdigit() else 0
                markers.append({
                    "track": trk_num,
                    "artist": tags.get("artist") or tags.get("ARTIST") or "",
                    "title": tags.get("title") or tags.get("TITLE") or fn,
                    "start_sec": round(s_sec, 1),
                    "end_sec": round(e_sec, 1),
                    "end_str": e_str.strip()
                })
            except Exception:
                continue
    markers.sort(key=lambda x: (x["track"] == 0, x["track"], x["end_sec"]))
    return jsonify({"ok": True, "markers": markers})

@app.route("/files/identify", methods=["POST"])
def files_identify():
    d = request.get_json(force=True)
    src = _safe_rec_path(d.get("path", ""))
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "error": "File not found"}), 404
    st = max(0.0, float(d.get("start_sec", 0)))
    tmp = f"/tmp/id_{uuid.uuid4().hex}.wav"
    try:
        subprocess.run(["ffmpeg", "-y", "-ss", f"{st:.2f}", "-t", "15", "-i", src, "-vn", "-ac", "1", "-ar", "16000", tmp],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=15)
        from shazamio import Shazam
        res = asyncio.run(Shazam().recognize(tmp))
        trk = (res or {}).get("track") or {}
        if not trk.get("title"):
            return jsonify({"ok": False, "error": "No Shazam match found"})
        alb = ""
        for sec in trk.get("sections") or []:
            for m in sec.get("metadata") or []:
                if m.get("title") == "Album" and m.get("text"):
                    alb = m["text"]
                    break
        return jsonify({"ok": True, "score": 100, "artist": trk.get("subtitle", ""), "title": trk.get("title", ""), "album": alb})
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
        if len(y) == 4 and y.isdigit() and len(m) == 2 and m.isdigit() and len(d) == 2 and d.isdigit():
            return f"{y}_{m}_{d}"
    return datetime.now().strftime("%Y_%m_%d")

@app.route("/files/stage", methods=["POST"])
def files_stage():
    d = request.get_json(force=True)
    src = _safe_rec_path(d.get("path", ""))
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "error": "Source file not found"}), 404
    bn = os.path.basename(src)
    stage_dir = os.path.join("/data/recordings", "editing_room")
    os.makedirs(stage_dir, exist_ok=True)
    dst = os.path.join(stage_dir, bn)
    if os.path.abspath(src) == os.path.abspath(dst):
        return jsonify({"ok": False, "error": "Already in editing_room"}), 400
    if not (os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src)):
        shutil.copy2(src, dst)
    rel = os.path.relpath(dst, "/data/recordings").replace("\\", "/")
    return jsonify({"ok": True, "rel": rel})

@app.route("/files/archive_show", methods=["POST"])
def files_archive_show():
    d = request.get_json(force=True)
    src = _safe_rec_path(d.get("path", ""))
    if not src or not os.path.isfile(src):
        return jsonify({"ok": False, "error": "Master file not found"}), 404
    rel_src = os.path.relpath(src, "/data/recordings").replace("\\", "/")
    if not rel_src.startswith("editing_room/"):
        return jsonify({"ok": False, "error": "Load master from editing_room first"}), 400
    master_name = os.path.basename(src)
    def_ep = _parse_episode_date(master_name)
    clean = lambda s: "".join(c if (c.isalnum() or c in "_-") else "_" for c in s).strip("_")
    show_dir = clean(d.get("show_folder") or os.environ.get("SHOW_FOLDER", "shows")) or "CtD2"
    ep_dir = clean(d.get("episode_folder") or def_ep) or def_ep
    tracks_dir = os.path.join("/data/recordings", show_dir, ep_dir)
    masters_dir = os.path.join("/data/recordings", os.environ.get("ARCHIVE_FOLDER", "archive"))
    os.makedirs(tracks_dir, exist_ok=True)
    os.makedirs(masters_dir, exist_ok=True)

    scan_dirs = []
    for cand in [os.path.dirname(src), os.path.join(os.path.dirname(src), "clips"), "/data/recordings/clips"]:
        if os.path.isdir(cand) and os.path.abspath(cand) not in [os.path.abspath(x) for x in scan_dirs]:
            scan_dirs.append(cand)

    moved_tracks = []
    with get_conn() as conn:
        db_clips = {
            os.path.abspath(r["output_file"])
            for r in conn.execute("SELECT output_file FROM history WHERE stream_name=?", (f"Clip:{master_name}",)).fetchall()
        }
        for sdir in scan_dirs:
            for fn in sorted(os.listdir(sdir)):
                fp = os.path.join(sdir, fn)
                if not os.path.isfile(fp) or os.path.abspath(fp) == os.path.abspath(src):
                    continue
                if not fn.lower().endswith((".mp3", ".m4a", ".ogg", ".flac", ".wav")):
                    continue
                matched = os.path.abspath(fp) in db_clips
                if not matched:
                    try:
                        out = subprocess.check_output(
                            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", fp],
                            stderr=subprocess.DEVNULL, timeout=5
                        )
                        tags = (json.loads(out.decode("utf-8", errors="replace")).get("format") or {}).get("tags") or {}
                        cmt = (tags.get("comment") or tags.get("COMMENT") or "").strip()
                        if cmt.startswith("Source:") and f"Source: {master_name}" in cmt:
                            matched = True
                    except Exception:
                        pass
                if matched:
                    dst_trk = os.path.join(tracks_dir, fn)
                    shutil.move(fp, dst_trk)
                    conn.execute("UPDATE history SET output_file=? WHERE output_file=?", (dst_trk, fp))
                    moved_tracks.append(fn)

        arch_dst = os.path.join(masters_dir, master_name)
        src_size = os.path.getsize(src)
        if os.path.isfile(arch_dst) and os.path.getsize(arch_dst) == src_size:
            os.remove(src)
        else:
            shutil.move(src, arch_dst)
        conn.execute("UPDATE history SET output_file=? WHERE output_file=?", (arch_dst, src))

    return jsonify({
        "ok": True,
        "tracks_moved": len(moved_tracks),
        "tracks_dir": f"{show_dir}/{ep_dir}",
        "archive_rel": f"{os.environ.get('ARCHIVE_FOLDER', 'archive')}/{master_name}",
    })

@app.route("/files/delete", methods=["POST"])
def files_delete():
    d = request.get_json(force=True)
    full = _safe_rec_path(d.get("path", ""))
    if not full or not os.path.isfile(full):
        return jsonify({"ok": False, "error": "Not found"}), 404
    os.remove(full)
    with get_conn() as conn:
        conn.execute("DELETE FROM history WHERE output_file=? OR output_file LIKE ?", (full, f"%/{os.path.basename(full)}"))
    return jsonify({"ok": True})

if __name__ == "__main__":
    init_db()
    scheduler.start()
    sync_scheduler()
    app.run(host="0.0.0.0", port=8088, debug=False)
