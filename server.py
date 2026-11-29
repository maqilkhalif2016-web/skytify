"""Server Musikku.  Jalankan: python server.py   (tambah 'lan' agar bisa dibuka dari perangkat lain di WiFi yang sama)"""
import hashlib, json, os, re, shutil, socket, struct, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", 3000))
CACHE = os.path.join(HERE, "cache")
DL = os.path.join(CACHE, "dl")
CFG = os.path.join(HERE, "config.json")
IMG = os.path.join(CACHE, "img")
os.makedirs(DL, exist_ok=True)
os.makedirs(IMG, exist_ok=True)
FFMPEG = shutil.which("ffmpeg")
# yt-dlp butuh JS runtime untuk YouTube: deno aktif otomatis, node harus diaktifkan manual
JS = [] if shutil.which("deno") else (["--js-runtimes", "node"] if shutil.which("node") else [])
BASE = [sys.executable, "-m", "yt_dlp", "--no-warnings"] + JS
MIME = {".m4a": "audio/mp4", ".mp4": "video/mp4", ".webm": "video/webm", ".mp3": "audio/mpeg", ".opus": "audio/ogg", ".ogg": "audio/ogg"}
locks, DLSEM = {}, threading.Semaphore(2)


def cfg_get():
    try:
        with open(CFG, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def cfg_set(**kw):
    c = cfg_get()
    c.update(kw)
    with open(CFG, "w", encoding="utf-8") as f:
        json.dump(c, f)


def run(args, timeout=60):
    p = subprocess.run(BASE + args, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        lines = p.stderr.strip().splitlines() or ["yt-dlp gagal"]
        raise RuntimeError(lines[-1][:240])
    return p.stdout


# ---------- pencarian ----------
_ytm = None


def get_ytm():
    global _ytm
    if _ytm is None:
        try:
            from ytmusicapi import YTMusic
            _ytm = YTMusic()
        except Exception:
            return None
    return _ytm


def _img(th):
    if not th:
        return ""
    u = th[-1]["url"]
    return re.sub(r"=w\d+-h\d+.*$", "=w400-h400-l90-rj", u) if ("googleusercontent" in u or "ggpht" in u) else u


def ytm_search(q, f):
    items = []
    for r in get_ytm().search(q, filter=f, limit=20):
        if not r.get("videoId"):
            continue
        items.append({
            "id": r["videoId"], "title": r.get("title") or "",
            "artist": ", ".join(a["name"] for a in (r.get("artists") or []) if a.get("name")),
            "dur": r.get("duration_seconds") or 0, "img": _img(r.get("thumbnails")),
            "album": (r.get("album") or {}).get("name", ""), "vt": r.get("videoType", "")})
    return items


def yt_search(q):
    data = json.loads(run(["--flat-playlist", "-J", "ytsearch15:" + q]))
    return [{"id": e["id"], "title": e.get("title") or "", "artist": e.get("uploader") or e.get("channel") or "",
             "dur": e.get("duration") or 0, "img": "", "album": "", "vt": ""}
            for e in (data.get("entries") or []) if e and e.get("id") and (e.get("duration") or 0) <= 900]


scache = {}


def do_search(q, f):
    key = (q.lower(), f)
    c = scache.get(key)
    if c and time.time() - c[0] < 600:
        return c[1]
    res = None
    if f in ("songs", "videos") and get_ytm():
        try:
            res = ytm_search(q, f)
        except Exception:
            res = None
    if res is None:
        res = yt_search(q)
    scache[key] = (time.time(), res)
    _spawn_warm(res, 128)
    return res


SHELVES = [("Hits Indonesia", "lagu hits indonesia terbaru"), ("Pop dunia", "top pop hits"), ("Dangdut", "dangdut terpopuler")]
MIXES = [("Mix Viral", "lagu viral tiktok terbaru"), ("Mix Enak Didengar", "lagu enak didengar"), ("Mix Galau", "lagu galau indonesia"),
         ("Mix Semangat", "lagu semangat"), ("Mix Santai", "lagu santai chill"), ("Mix Indie", "indie indonesia")]
hcache = {"t": 0, "d": None}


def home():
    if hcache["d"] and time.time() - hcache["t"] < 10800:
        return hcache["d"]
    if not get_ytm():
        return {"shelves": [], "mixes": []}
    jobs = [("s", t, q) for t, q in SHELVES] + [("m", t, q) for t, q in MIXES]

    def one(j):
        try:
            return j[0], {"title": j[1], "items": ytm_search(j[2], "songs")[:12 if j[0] == "s" else 20]}
        except Exception:
            return None
    with ThreadPoolExecutor(6) as ex:
        res = [x for x in ex.map(one, jobs) if x and x[1]["items"]]
    d = {"shelves": [v for k, v in res if k == "s"], "mixes": [v for k, v in res if k == "m"]}
    if d["shelves"] or d["mixes"]:
        hcache.update(t=time.time(), d=d)
        _spawn_warm([t for x in d["shelves"] for t in x["items"]] + [t for x in d["mixes"] for t in x["items"][:4]], 300)
    return d


def _dur(s):
    try:
        return sum(int(v) * 60 ** i for i, v in enumerate(reversed(str(s).split(":"))))
    except Exception:
        return 0


rcache = {}


def radio(vid, n=40):
    """Mix/radio ala YouTube Music: lagu-lagu serupa dari satu lagu."""
    c = rcache.get(vid)
    if c and time.time() - c[0] < 1800:
        return c[1]
    y = get_ytm()
    if not y:
        raise RuntimeError("Mix butuh ytmusicapi. Jalankan: python -m pip install ytmusicapi")
    items = []
    for t in y.get_watch_playlist(videoId=vid, radio=True, limit=n).get("tracks", []):
        if not t.get("videoId"):
            continue
        al = t.get("album")
        items.append({"id": t["videoId"], "title": t.get("title") or "",
                      "artist": ", ".join(a["name"] for a in (t.get("artists") or []) if a.get("name")),
                      "dur": _dur(t.get("length")), "img": _img(t.get("thumbnail")),
                      "album": al.get("name", "") if isinstance(al, dict) else "", "vt": t.get("videoType", "")})
    rcache[vid] = (time.time(), items)
    return items


def _sz(u, px):
    """Ukuran sampul Google; HARUS sama persis dengan fungsi cover() di index.html agar cache disk terpakai."""
    return re.sub(r"=w\d+-h\d+[^?]*$", "=w%d-h%d-l90-rj" % (px, px), u) if ("googleusercontent" in u or "ggpht" in u) else u


def image(u):
    """Proxy gambar sampul (hanya host YouTube/Google) dengan cache disk dan 3x percobaan."""
    pu = urlparse(u)
    h = pu.hostname or ""
    if pu.scheme != "https" or not (h.endswith(".googleusercontent.com") or h.endswith(".ggpht.com") or h.endswith("ytimg.com")):
        raise ValueError("Host gambar tidak diizinkan")
    f = os.path.join(IMG, hashlib.sha1(u.encode()).hexdigest())
    if not os.path.isfile(f):
        last = None
        for i in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=10) as r:
                    data = r.read()
                if not data:
                    raise ValueError("gambar kosong")
                with open(f + ".tmp", "wb") as o:
                    o.write(data)
                os.replace(f + ".tmp", f)
                break
            except Exception as e:
                last = e
                time.sleep(0.4 * (i + 1))
        else:
            raise last
    with open(f, "rb") as fh:
        return fh.read()


def warm(urls):
    """Isi cache gambar di latar belakang supaya sampul langsung muncul."""
    def one(u):
        try:
            image(u)
        except Exception:
            pass
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(one, urls))


def _spawn_warm(items, px):
    urls = [_sz(t["img"], px) for t in items if t.get("img")]
    if urls:
        threading.Thread(target=warm, args=(urls,), daemon=True).start()


# ---------- unduh & sajikan media (yt-dlp yang mengunduh, jadi PO token/SABR/chunk ditangani yt-dlp) ----------
def _find(key):
    for f in os.listdir(CACHE):
        if f.startswith(key + ".") and not f.endswith((".part", ".ytdl", ".temp")) and os.path.isfile(os.path.join(CACHE, f)):
            return f


def _trim():
    fs = [os.path.join(CACHE, f) for f in os.listdir(CACHE) if os.path.isfile(os.path.join(CACHE, f)) and not f.endswith((".part", ".ytdl"))]
    fs.sort(key=os.path.getmtime, reverse=True)
    for f in fs[40:]:
        try:
            os.remove(f)
        except OSError:
            pass


def _opts(fmt, out, fast, video):
    o = {"format": fmt, "outtmpl": out, "quiet": True, "no_warnings": True, "noplaylist": True,
         "concurrent_fragment_downloads": 4, "retries": 3, "fragment_retries": 3, "overwrites": True}
    if JS[:1] == ["--js-runtimes"]:
        o["js_runtimes"] = {"node": {}}
    if fast:  # klien yang tidak butuh tantangan JS: ekstraksi jauh lebih cepat
        o["extractor_args"] = {"youtube": {"player_client": ["android_vr"]}}
    if video and FFMPEG:
        o["merge_output_format"] = "mp4"
    return o


def _download(vid, key, fmt, video):
    url = "https://www.youtube.com/watch?v=" + vid
    out = os.path.join(CACHE, key + ".%(ext)s")
    last = None
    try:
        import yt_dlp
    except ImportError:
        yt_dlp = None
    if yt_dlp:
        for fast in ((False,) if video else (True, False)):
            try:
                with yt_dlp.YoutubeDL(_opts(fmt, out, fast, video)) as y:
                    y.download([url])
                if _find(key):
                    return
            except Exception as e:
                last = e
    args = ["-f", fmt, "-N", "4", "--no-playlist"] + (["--merge-output-format", "mp4"] if video and FFMPEG else []) + ["-o", out, url]
    try:
        run(args, 600)
    except Exception as e:
        raise RuntimeError(re.sub(r"^ERROR: ", "", str(last) if last else str(e))[:240])


BG = threading.Semaphore(1)
_bg = set()


def prepare(vid, video=False, fresh=False, bg=False):
    key = vid + ("_v" if video else "")
    with locks.setdefault(key, threading.Lock()):
        f = _find(key)
        if f and fresh:
            os.remove(os.path.join(CACHE, f))
            f = None
        if not f:
            if video:
                fmt = "bv*[height<=720]+ba/b[height<=720]/b" if FFMPEG else "b[ext=mp4][height<=720]/b[height<=720]/b"
            else:
                fmt = "140/ba[ext=m4a]/ba/b"
            with (BG if bg else DLSEM):
                _download(vid, key, fmt, video)
            f = _find(key)
            if not f:
                raise RuntimeError("Unduhan gagal")
    _trim()
    return "/media/" + f


def prefetch(vid):
    """Unduh di latar belakang supaya saat lagunya diklik langsung bunyi."""
    if vid in _bg or _find(vid):
        return

    def w():
        try:
            prepare(vid, bg=True)
        except Exception:
            pass
        finally:
            _bg.discard(vid)
    _bg.add(vid)
    threading.Thread(target=w, daemon=True).start()


def mp3(vid, name):
    safe = re.sub(r'[\\/:*?"<>|]+', "", name).strip()[:120] or vid
    if not FFMPEG:  # tanpa ffmpeg tidak bisa konversi: kirim M4A
        return {"url": prepare(vid), "name": safe + ".m4a", "note": "ffmpeg belum terpasang, diunduh sebagai M4A. Pasang: winget install ffmpeg"}
    out = os.path.join(DL, vid + ".mp3")
    with locks.setdefault(vid + "_mp3", threading.Lock()):
        if not os.path.isfile(out):
            with DLSEM:
                run(["-x", "--audio-format", "mp3", "--audio-quality", "0", "--embed-metadata", "--no-playlist",
                     "-o", os.path.join(DL, vid + ".%(ext)s"), "https://www.youtube.com/watch?v=" + vid], 600)
    return {"url": "/media/dl/" + vid + ".mp3", "name": safe + ".mp3"}


# ---------- Discord Rich Presence (IPC lokal, tanpa pustaka tambahan) ----------
class Discord:
    def __init__(self):
        self.f = self.sock = self.cid = self.user = None
        self.lock = threading.Lock()
        self.err = ""

    def _paths(self):
        if os.name == "nt":
            return [r"\\?\pipe\discord-ipc-%d" % i for i in range(10)]
        base = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR") or "/tmp"
        return [os.path.join(base, "discord-ipc-%d" % i) for i in range(10)]

    def _send(self, op, payload):
        data = json.dumps(payload).encode()
        frame = struct.pack("<II", op, len(data)) + data
        if self.sock:
            self.sock.sendall(frame)
        else:
            self.f.write(frame)
            self.f.flush()

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf)) if self.sock else self.f.read(n - len(buf))
            if not chunk:
                raise EOFError("Discord menutup koneksi")
            buf += chunk
        return buf

    def _recv(self):
        op, n = struct.unpack("<II", self._read(8))
        return op, json.loads(self._read(n))

    def close(self):
        for o in (self.f, self.sock):
            try:
                o and o.close()
            except Exception:
                pass
        self.f = self.sock = self.cid = None

    def connect(self, cid):
        self.close()
        for p in self._paths():
            try:
                if os.name == "nt":
                    self.f = open(p, "r+b", buffering=0)
                else:
                    s = socket.socket(socket.AF_UNIX)
                    s.settimeout(5)
                    s.connect(p)
                    self.sock = s
                break
            except OSError:
                self.f = self.sock = None
        else:
            raise RuntimeError("Discord tidak terdeteksi. Buka aplikasi Discord (bukan versi web).")
        self._send(0, {"v": 1, "client_id": cid})
        _, res = self._recv()
        if res.get("evt") != "READY":
            self.close()
            raise RuntimeError("Discord menolak Application ID: " + str(res.get("data", {}).get("message", res))[:120])
        self.cid = cid
        self.user = (res.get("data") or {}).get("user")

    def set(self, cid, activity):
        with self.lock:
            for attempt in (0, 1):
                try:
                    if self.cid != cid:
                        self.connect(cid)
                    for act in ([activity, _basic(activity)] if activity else [None]):
                        args = {"pid": os.getpid()}
                        if act:
                            args["activity"] = act
                        self._send(1, {"cmd": "SET_ACTIVITY", "args": args, "nonce": str(uuid.uuid4())})
                        _, res = self._recv()
                        if res.get("evt") != "ERROR":
                            self.err = ""
                            return
                        self.err = str((res.get("data") or {}).get("message", res))[:140]
                    raise RuntimeError(self.err)
                except Exception as e:
                    self.err = str(e)
                    self.close()
                    if attempt:
                        raise


def _basic(a):
    return {k: a[k] for k in ("type", "details", "state", "timestamps") if k in a}


disc = Discord()


def discord_status(connect=True):
    cid = cfg_get().get("discord_client_id", "")
    if cid and connect and disc.cid != cid:
        with disc.lock:
            try:
                disc.connect(cid)
                disc.err = ""
            except Exception as e:
                disc.err = str(e)
    u = disc.user or {}
    av = None
    if u.get("id"):
        av = ("https://cdn.discordapp.com/avatars/%s/%s.png?size=64" % (u["id"], u["avatar"])) if u.get("avatar") else "https://cdn.discordapp.com/embed/avatars/0.png"
    return {"id": cid, "connected": disc.cid is not None,
            "user": {"name": u.get("global_name") or u.get("username"), "avatar": av} if u else None, "err": disc.err}


def _activity(d):
    """Gaya Spotify: tipe Listening, judul, artis, sampul album, dan bilah progres dari timestamps."""
    pad = lambda s: (s or "").strip()[:120].ljust(2, " ")
    a = {"type": 2, "details": pad(d.get("title")), "state": pad(d.get("artist") or "-")}
    dur, pos = int(d.get("dur") or 0), int(d.get("pos") or 0)
    if d.get("playing") and dur > 0:
        start = int(time.time()) - pos
        a["timestamps"] = {"start": start, "end": start + dur}
    elif not d.get("playing"):
        a["state"] = pad("Dijeda - " + (d.get("artist") or ""))
    img = d.get("img") or ("https://i.ytimg.com/vi/%s/hqdefault.jpg" % d.get("id"))
    a["assets"] = {"large_image": img, "large_text": pad(d.get("album") or d.get("title"))}
    if re.fullmatch(r"[\w-]{11}", d.get("id") or ""):
        a["buttons"] = [{"label": "Dengarkan di YouTube Music", "url": "https://music.youtube.com/watch?v=" + d["id"]}]
    return a


def presence(d):
    cid = cfg_get().get("discord_client_id", "")
    if not cid:
        return {"ok": False, "msg": "Application ID Discord belum diisi di Setelan."}
    try:
        disc.set(cid, None if d.get("clear") else _activity(d))
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


lcache = {}


def _clean(s):
    s = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", s or "")
    s = re.sub(r"(?i)\b(official|lyrics?|lirik|video|audio|mv|hd|4k|visualizer|clip)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip(" -|~")


def _lrc(s):
    out = []
    for line in (s or "").splitlines():
        m = re.match(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)", line)
        if m:
            out.append([int(m.group(1)) * 60 + float(m.group(2)), m.group(3).strip()])
    return out


def _get(params):
    url = "https://lrclib.net/api/search?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "Skytify/1.0 (personal use)"})
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode())


def _hits(i, words):
    low = ((i.get("trackName") or "") + " " + (i.get("artistName") or "")).lower()
    return sum(w in low for w in words)


def _good(i, words, dur, manual):
    if _hits(i, words) < max(1, min(2, len(words))):
        return False
    return bool(manual) or not dur or abs((i.get("duration") or 0) - dur) <= 30


def lyrics(title, artist, dur, manual=""):
    key = (manual or title, artist, dur)
    if key in lcache:
        return lcache[key]
    if manual:
        ar, tr = "", manual
        queries = [{"q": manual}]
    else:
        t = _clean(title)
        a = _clean(re.sub(r"(?i)\s*-\s*topic$|vevo$", "", artist or ""))
        ar, tr = [x.strip() for x in t.split(" - ", 1)] if " - " in t else [a, t]
        queries = [{"track_name": tr, "artist_name": ar}, {"q": (ar + " " + tr).strip()}, {"q": tr}]
    words = [w for w in re.findall(r"\w+", (ar + " " + tr).lower()) if len(w) > 1]
    pool, err = {}, None
    for params in queries:
        try:
            for i in _get(params):
                if i.get("syncedLyrics") or i.get("plainLyrics"):
                    pool[i["id"]] = i
        except Exception as e:
            err = str(e)
            continue
        if any(_good(i, words, dur, manual) for i in pool.values()):
            break
    cands = [i for i in pool.values() if _good(i, words, dur, manual)]
    if not cands:
        return {"error": "Tidak bisa menghubungi LRCLIB: " + err} if err and not pool else {}
    cands.sort(key=lambda i: (-_hits(i, words), abs((i.get("duration") or 0) - dur) if dur else 0,
                              not i.get("syncedLyrics")))
    best = cands[0]
    res = {"synced": _lrc(best.get("syncedLyrics")), "plain": best.get("plainLyrics") or ""}
    lcache[key] = res
    return res


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json; charset=utf-8"):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def media(self, rel):
        p = os.path.normpath(os.path.join(CACHE, rel))
        if not p.startswith(CACHE + os.sep) or not os.path.isfile(p):
            return self.reply(404, {"error": "File tidak ada"})
        size = os.path.getsize(p)
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start >= size:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                return self.end_headers()
            code = 206
        else:
            try:
                os.utime(p)  # tandai baru dipakai agar tidak ikut terhapus saat bersih-bersih cache
            except OSError:
                pass
        self.send_response(code)
        self.send_header("Content-Type", MIME.get(os.path.splitext(p)[1].lower(), "application/octet-stream"))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def caps(self):
        c = cfg_get()
        return {"ffmpeg": bool(FFMPEG), "ytm": bool(get_ytm()),
                "discord": discord_status(False)}

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        vid = q.get("id", "")
        try:
            if p == "/":
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    return self.reply(200, f.read(), "text/html; charset=utf-8")
            if p.startswith("/media/"):
                return self.media(urllib.parse.unquote(p[7:]))
            if p == "/api/search":
                s = q.get("q", "").strip()
                if not s:
                    return self.reply(400, {"error": "Kata kunci kosong"})
                return self.reply(200, {"items": do_search(s, q.get("f", "songs"))})
            if p == "/api/home":
                return self.reply(200, home())
            if p == "/api/caps":
                return self.reply(200, self.caps())
            if p == "/api/discord":
                return self.reply(200, discord_status(True))
            if p == "/api/prefetch":
                if re.fullmatch(r"[\w-]{11}", vid):
                    prefetch(vid)
                return self.reply(200, {"ok": True})
            if p == "/api/radio":
                if not re.fullmatch(r"[\w-]{11}", vid):
                    return self.reply(400, {"error": "ID tidak valid"})
                return self.reply(200, {"items": radio(vid)})
            if p == "/api/img":
                try:
                    b = image(q.get("u", ""))
                except Exception as e:
                    return self.reply(502, {"error": str(e)})
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "public, max-age=604800")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                return self.wfile.write(b)
            if p == "/api/config":
                if "discord_id" in q:
                    cfg_set(discord_client_id=q["discord_id"].strip())
                    disc.close()
                return self.reply(200, self.caps())
            if p == "/api/lyrics":
                d = q.get("d", "0")
                return self.reply(200, lyrics(q.get("t", ""), q.get("a", ""), int(d) if d.isdigit() else 0, q.get("q", "").strip()))
            if p in ("/api/prepare", "/api/mp3"):
                if not re.fullmatch(r"[\w-]{11}", vid):
                    return self.reply(400, {"error": "ID tidak valid"})
                if p == "/api/mp3":
                    return self.reply(200, mp3(vid, q.get("name", "")))
                return self.reply(200, {"url": prepare(vid, q.get("v") == "1", q.get("fresh") == "1")})
            self.reply(404, {"error": "Tidak ditemukan"})
        except Exception as e:
            self.reply(500, {"error": str(e)})

    def do_POST(self):
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if urlparse(self.path).path == "/api/presence":
                return self.reply(200, presence(d))
            self.reply(404, {"error": "Tidak ditemukan"})
        except Exception as e:
            self.reply(500, {"error": str(e)})

if __name__ == "__main__":
    host = "0.0.0.0"
    PORT = int(os.environ.get("PORT", 3000))
    print(f"Skytify jalan. Buka http://localhost:{PORT} di Chrome. (Ctrl+C untuk berhenti)")
    threading.Thread(target=lambda: (get_ytm(), home()), daemon=True).start()  # panaskan cache beranda
    print("YouTube Music:", "aktif" if get_ytm() else "BELUM (jalankan: python -m pip install ytmusicapi)", "| MP3:", "ya" if FFMPEG else "tidak (butuh ffmpeg)")
    ThreadingHTTPServer((host, PORT), H).serve_forever()
