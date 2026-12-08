# -*- coding: utf-8 -*-
"""
קו יוטיוב לימות המשיח
---------------------
שלוחת API: המאזין אומר שם שיר -> השרת מחפש ביוטיוב -> מוריד שמע -> מעלה לשלוחת השירים
במערכת ימות המשיח -> השיר מתנגן -> ואז חוזרים לבקש שיר נוסף.

משתני סביבה (מוגדרים ב-Render):
  YEMOT_TOKEN      מפתח (טוקן) של ימות המשיח - חובה
  SONGS_EXT        שלוחה לשמירת השירים, ברירת מחדל 9
  MAX_SECONDS      אורך מקסימלי של שיר בשניות, ברירת מחדל 900
  WAIT_SECONDS     כמה שניות להמתין בתוך בקשה אחת לפני שמשמיעים "נא להמתין", ברירת מחדל 20
  YT_COOKIES       (לא חובה) תוכן קובץ cookies.txt של יוטיוב, אם יוטיוב חוסם את השרת
"""
import os
import re
import sys
import time
import glob
import shutil
import tempfile
import threading
import subprocess

import requests
from flask import Flask, request, Response

YEMOT_TOKEN = os.environ.get("YEMOT_TOKEN", "").strip()
SONGS_EXT = os.environ.get("SONGS_EXT", "9").strip().strip("/")
MAX_SECONDS = int(os.environ.get("MAX_SECONDS", "900"))
WAIT_SECONDS = int(os.environ.get("WAIT_SECONDS", "20"))
YT_COOKIES = os.environ.get("YT_COOKIES", "")
YEMOT_API = "https://www.call2all.co.il/ym/api"

app = Flask(__name__)

# מצב לכל שיחה, לפי ApiCallId. שרת אחד בלבד (worker אחד) כדי שהזיכרון יהיה משותף.
JOBS = {}      # call_id -> {"status": "pending|ready|error", "name":..., "title":..., "error":...}
TO_DELETE = {}  # call_id -> [שמות קבצים להסרה מהשלוחה אחרי שהושמעו]
LOCK = threading.Lock()


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- יוטיוב ----

def ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


def ydl_base_opts():
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "ffmpeg_location": os.path.dirname(ffmpeg_exe())}
    if YT_COOKIES.strip():
        path = os.path.join(tempfile.gettempdir(), "yt_cookies.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(YT_COOKIES)
        opts["cookiefile"] = path
    return opts


def search_youtube(query):
    """מחזיר (url, title) של התוצאה הראשונה שמתאימה באורך."""
    import yt_dlp
    opts = ydl_base_opts()
    opts["extract_flat"] = True
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info("ytsearch5:" + query, download=False)
    for e in (info or {}).get("entries", []) or []:
        dur = e.get("duration")
        if e.get("live_status") in ("is_live", "is_upcoming"):
            continue
        if dur and dur > MAX_SECONDS:
            continue
        url = e.get("url") or ("https://www.youtube.com/watch?v=" + e.get("id", ""))
        return url, e.get("title") or query
    raise RuntimeError("no result")


def download_audio(url, outdir):
    import yt_dlp
    opts = ydl_base_opts()
    opts.update({"format": "bestaudio/best",
                 "outtmpl": os.path.join(outdir, "src.%(ext)s")})
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    files = glob.glob(os.path.join(outdir, "src.*"))
    if not files:
        raise RuntimeError("download failed")
    return files[0]


def to_wav(src, dst):
    """ימות המשיח: wav, 8000Hz, מונו, 16 ביט."""
    subprocess.run([ffmpeg_exe(), "-y", "-i", src, "-vn", "-ac", "1", "-ar", "8000",
                    "-acodec", "pcm_s16le", dst],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ------------------------------------------------------------ ימות המשיח ----

def upload_to_yemot(wav_path, name):
    with open(wav_path, "rb") as f:
        r = requests.post(
            YEMOT_API + "/UploadFile",
            data={"token": YEMOT_TOKEN, "path": "ivr2:%s/%s.wav" % (SONGS_EXT, name),
                  "convertAudio": "1"},
            files={"file": (name + ".wav", f, "audio/wav")},
            timeout=120)
    try:
        j = r.json()
    except Exception:
        raise RuntimeError("yemot upload bad response: %s" % r.text[:200])
    if j.get("responseStatus") != "OK":
        raise RuntimeError("yemot upload failed: %s" % j)


def delete_from_yemot(name):
    try:
        requests.get(YEMOT_API + "/FileAction",
                     params={"token": YEMOT_TOKEN, "action": "delete",
                             "what": "ivr2:%s/%s.wav" % (SONGS_EXT, name)}, timeout=20)
    except Exception as e:
        log("delete failed", e)


def process_song(call_id, query):
    """רץ ברקע: חיפוש -> הורדה -> המרה -> העלאה."""
    tmp = tempfile.mkdtemp(prefix="yt_")
    try:
        url, title = search_youtube(query)
        src = download_audio(url, tmp)
        wav = os.path.join(tmp, "song.wav")
        to_wav(src, wav)
        name = str(int(time.time() * 1000))  # שם קובץ מספרי וייחודי
        upload_to_yemot(wav, name)
        with LOCK:
            JOBS[call_id].update(status="ready", name=name, title=title)
    except Exception as e:
        log("job failed:", repr(e))
        with LOCK:
            JOBS[call_id].update(status="error", error=str(e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------ תשובות ימות ----

def speakable(text):
    """בטקסט להקראה אסור נקודה, מקף, שווה ו-&"""
    text = re.sub(r"[^\w\s]", " ", text or "", flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()[:60]


def reply(text):
    return Response(text, mimetype="text/plain; charset=utf-8")


def ask_song():
    return reply("read=t-אמרו את שם השיר שברצונכם לשמוע=SongName,,voice")


def restart(ext, msg=None):
    parts = []
    if msg:
        parts.append("id_list_message=t-" + speakable(msg))
    parts.append("go_to_folder=" + ext)
    return reply("&".join(parts))


@app.route("/")
def health():
    return "yt-yemot-line OK"


@app.route("/yemot", methods=["GET", "POST"])
def yemot():
    p = request.values
    call_id = p.get("ApiCallId", "")
    ext = p.get("ApiExtension", "/1") or "/1"
    if not ext.startswith("/"):
        ext = "/" + ext

    if p.get("hangup") == "yes":
        for n in TO_DELETE.pop(call_id, []):
            delete_from_yemot(n)
        JOBS.pop(call_id, None)
        return reply("ok")

    if not YEMOT_TOKEN:
        return reply("id_list_message=t-השרת לא הוגדר&go_to_folder=hangup")

    # שיר קודם של השיחה הזו כבר הושמע (הבקשה הזו הגיעה אחרי שהוא נגמר) - מנקים אותו
    for n in TO_DELETE.pop(call_id, []):
        threading.Thread(target=delete_from_yemot, args=(n,), daemon=True).start()

    song = (p.get("SongName") or "").strip()
    with LOCK:
        job = JOBS.get(call_id)

    if job is None:
        if not song or song.lower() in ("none", "null"):
            return ask_song()
        job = {"status": "pending", "query": song}
        with LOCK:
            JOBS[call_id] = job
        threading.Thread(target=process_song, args=(call_id, song[:100]), daemon=True).start()

    # ממתינים בתוך הבקשה (המאזין שומע מוזיקה בהמתנה אם הוגדר api_wait_answer_music_on_hold)
    deadline = time.time() + WAIT_SECONDS
    while time.time() < deadline:
        with LOCK:
            status = job["status"]
        if status != "pending":
            break
        time.sleep(0.5)

    with LOCK:
        status = job["status"]
    if status == "pending":
        return restart(ext, "נא להמתין השיר בהורדה")   # חוזרים לשלוחה, והשרת ימשיך לחכות לאותה שיחה
    with LOCK:
        JOBS.pop(call_id, None)
    if status == "error":
        return restart(ext, "לא הצלחנו להשיג את השיר נסו שוב")
    TO_DELETE.setdefault(call_id, []).append(job["name"])
    title = speakable(job.get("title"))
    msg = "id_list_message=t-מנגן " + title + ".f-/" + SONGS_EXT + "/" + job["name"]
    return reply(msg + "&go_to_folder=" + ext)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
