import os
import re
import subprocess
import threading
from datetime import datetime
from db import get_conn

SHOWS_ROOT = "/data/shows"
ADHOC_ROOT = "/data/adhoc"

active_jobs = {}
active_lock = threading.Lock()


def safe_name(text):
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", text.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or "LANrip"



ON_DEMAND_DOMAINS = (
    "soundcloud.com",
    "mixcloud.com",
    "youtube.com",
    "youtu.be",
    "bandcamp.com",
    "vimeo.com",
)


def is_on_demand_url(url):
    low = url.lower()
    return any(d in low for d in ON_DEMAND_DOMAINS) or low.endswith((".m3u8", ".mp3", ".m4a", ".ogg"))


def build_output_path(schedule_type, pattern, subfolder, base_root=SHOWS_ROOT, add_stamp=None):
    parts = [safe_name(x) for x in re.split(r"[/\\]+", subfolder or "") if x.strip()]
    out_dir = os.path.join(base_root, *parts) if parts else base_root
    os.makedirs(out_dir, exist_ok=True)

    now = datetime.now()
    stamp = now.strftime("%Y_%m_%d_%a_%I%M") + ("am" if now.hour < 12 else "pm")
    base = safe_name(re.sub(r"\.mp3$", "", pattern.strip(), flags=re.I))
    use_stamp = (schedule_type != "once" or "{stamp}" in pattern) if add_stamp is None else bool(add_stamp)

    if not use_stamp:
        filename = base
    else:
        clean_base = base.replace("_stamp_", "").replace("stamp", "").strip("_") or "CtD"
        filename = f"{clean_base}_{stamp}"

    return out_dir, filename


def write_id3_tags(mp3_path, tags):
    if not tags or not os.path.isfile(mp3_path):
        return True, ''
    tmp = mp3_path + '.tagtmp.mp3'
    cmd = ['ffmpeg', '-y', '-i', mp3_path, '-c', 'copy',
           '-map_metadata', '-1', '-id3v2_version', '3']
    for k in ('track','artist','title','album','date','comment'):
        v = str(tags.get(k) or '').strip()
        if v:
            cmd += ['-metadata', f'{k}={v}']
    cmd.append(tmp)
    r = subprocess.run(cmd, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True)
    if r.returncode != 0:
        if os.path.exists(tmp): os.remove(tmp)
        return False, r.stdout[-200:]
    os.replace(tmp, mp3_path)
    return True, ''

def start_rip(stream_id, schedule_type="once", pattern="CtD", duration_minutes=64, subfolder="", schedule_id=None, delete_cue=True, base_root=SHOWS_ROOT, tags=None):
    with get_conn() as conn:
        stream = conn.execute("SELECT * FROM streams WHERE id = ?", (stream_id,)).fetchone()
        if not stream:
            return None

    out_dir, filename = build_output_path(schedule_type, pattern, subfolder, base_root=base_root, add_stamp=(True if schedule_id is not None else None))
    duration_sec = max(1, int(duration_minutes)) * 60
    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    mp3_path = os.path.join(out_dir, f"{filename}.mp3")

    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO history (stream_name, output_file, started_at, status) VALUES (?, ?, ?, ?)",
            (stream["name"], mp3_path, started_at, "Running"),
        )
        history_id = cur.lastrowid

    vod = is_on_demand_url(stream["url"])
    if vod:
        out_tmpl = os.path.join(out_dir, f"{filename}.%(ext)s")
        ck = "/data/db/cookies.txt"
        ck_args = ["--cookies", ck] if os.path.isfile(ck) and os.path.getsize(ck) > 0 else []
        cmd = [
            "yt-dlp",
            "--newline",
            "--sleep-requests", "1",
            *ck_args,
            "-x",
            "--audio-format", "mp3",
            "--audio-quality", "0",
            "--no-playlist",
            "-o", out_tmpl,
            stream["url"],
        ]
    else:
        cmd = [
            "streamripper",
            stream["url"],
            "-u", "Mozilla/5.0",
            "-d", out_dir,
            "-l", str(duration_sec),
            "-a", filename,
            "-o", "always",
        ]

    def _worker():
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        with active_lock:
            active_jobs[history_id] = {
                "history_id": history_id,
                "stream_name": stream["name"],
                "mp3_path": mp3_path,
                "started_at": started_at,
                "duration_minutes": duration_minutes,
                "schedule_id": schedule_id,
                "is_vod": vod,
                "progress_pct": 5 if vod else 0,
                "stage": "Downloading" if vod else "Recording",
                "proc": proc,
            }

        last_err = ""
        if proc.stdout:
            for line in proc.stdout:
                sline = line.strip()
                if "ERROR:" in sline or "Error" in sline:
                    last_err = sline.split("ERROR:", 1)[-1].strip()[:240]
                if vod:
                    m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
                    if m:
                        pct = min(90, max(5, int(5 + float(m.group(1)) * 0.85)))
                        with active_lock:
                            if history_id in active_jobs:
                                active_jobs[history_id]["progress_pct"] = pct
                                active_jobs[history_id]["stage"] = f"DL {int(float(m.group(1)))}%"
                    elif "[ExtractAudio]" in line or "Post-process" in line:
                        with active_lock:
                            if history_id in active_jobs:
                                active_jobs[history_id]["progress_pct"] = 95
                                active_jobs[history_id]["stage"] = "Converting MP3"

        proc.wait()
        finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        size = os.path.getsize(mp3_path) if os.path.exists(mp3_path) else 0

        with active_lock:
            was_stopped = active_jobs.get(history_id, {}).get("stopped", False)
            active_jobs.pop(history_id, None)

        err_msg = f"Error ({proc.returncode}): {last_err}" if last_err else f"Error ({proc.returncode})"
        if not was_stopped and not vod and size == 0:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error",
                "-user_agent", "Mozilla/5.0", "-i", stream["url"],
                "-t", str(duration_sec), "-c", "copy", mp3_path])
            size = os.path.getsize(mp3_path) if os.path.exists(mp3_path) else 0
        ok = (proc.returncode == 0 and size > 0) or (not vod and size > 0)
        err_msg = err_msg if last_err else "Error: 0 bytes written"
        status = "Stopped" if was_stopped else ("Completed" if ok else err_msg)
        if status == "Completed" and tags:
            write_id3_tags(mp3_path, tags)
        if status == "Completed" and delete_cue:
            cp = os.path.join(out_dir, f"{filename}.cue")
            if os.path.exists(cp):
                os.remove(cp)
        with get_conn() as conn:
            conn.execute(
                "UPDATE history SET finished_at = ?, status = ?, file_size_bytes = ? WHERE id = ?",
                (finished_at, status, size, history_id),
            )
            if schedule_id and schedule_type == "once":
                conn.execute("UPDATE schedules SET enabled = 0 WHERE id = ?", (schedule_id,))

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return history_id


def stop_rip(history_id):
    with active_lock:
        job = active_jobs.get(history_id)
        if not job:
            return False
        job["stopped"] = True
        job["proc"].terminate()
        return True


def list_active():
    items = []
    with active_lock:
        for hid, job in active_jobs.items():
            mp3 = job["mp3_path"]
            cur_bytes = 0
            if os.path.exists(mp3):
                cur_bytes = os.path.getsize(mp3)
            else:
                stem = os.path.splitext(mp3)[0]
                parent = os.path.dirname(mp3)
                if os.path.isdir(parent):
                    for fn in os.listdir(parent):
                        if fn.startswith(os.path.basename(stem)):
                            cur_bytes = max(cur_bytes, os.path.getsize(os.path.join(parent, fn)))
            size_mb = round(cur_bytes / (1024 * 1024), 2)
            elapsed = max(0, int((datetime.now() - datetime.strptime(job["started_at"], "%Y-%m-%d %H:%M:%S")).total_seconds()))
            dur_sec = max(1, int(job["duration_minutes"]) * 60)
            pct = job.get("progress_pct", 0) if job.get("is_vod") else min(100, round(elapsed * 100 / dur_sec))
            items.append({
                "history_id": hid,
                "stream_name": job["stream_name"],
                "filename": os.path.basename(mp3),
                "started_at": job["started_at"],
                "duration_minutes": job["duration_minutes"],
                "size_mb": size_mb,
                "schedule_id": job.get("schedule_id"),
                "is_vod": job.get("is_vod", False),
                "progress_pct": pct,
                "stage": job.get("stage", "Recording"),
                "elapsed_sec": elapsed,
                "duration_sec": dur_sec,
            })
    return items
