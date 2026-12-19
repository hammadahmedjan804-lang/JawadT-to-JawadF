"""Video editor: bot isay apni machine par (self-hosted runner) child process ki tarah chalata hai.
Job JSON stdin se aati hai (koi file repo mein nahi likhi jati). Result 'result.json' mein current folder mein likha jata hai.
Kaam: download -> transcript -> OCR (sirf purana text blur) -> pro edit -> Facebook upload."""
import os, re, sys, json, time, subprocess, textwrap, shutil
import requests

OUT_W = int(os.environ.get("OUT_W", "1080"))
OUT_H = int(os.environ.get("OUT_H", "1920"))
MAX_SEC = int(os.environ.get("MAX_SEC", "180"))
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")
SPEED = float(os.environ.get("SPEED", "1.08"))
ZOOM_START = float(os.environ.get("ZOOM_START", "1.05"))
ZOOM_MAX_EXTRA = float(os.environ.get("ZOOM_MAX_EXTRA", "0.09"))
SUPERSAMPLE = float(os.environ.get("SUPERSAMPLE", "1.2"))
X264_PRESET = os.environ.get("X264_PRESET", "superfast")
X264_CRF = os.environ.get("X264_CRF", "22")
PREVIEW_DIR = os.environ.get("PREVIEW_DIR", "")
KEEP_DAYS = 2
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# ---- purani caption/text ko OCR se dhoondh kar blur karna (sirf asli text par, bina text wali video par kuch nahi) ----
OCR_BLUR = os.environ.get("OCR_BLUR", "1") != "0"
OCR_MAX_FPS = float(os.environ.get("OCR_MAX_FPS", "1"))
OCR_MAX_FRAMES = int(os.environ.get("OCR_MAX_FRAMES", "120"))
OCR_SIDE = int(os.environ.get("OCR_SIDE", "720"))
OCR_MAX_REGIONS = int(os.environ.get("OCR_MAX_REGIONS", "30"))
OCR_MIN_CONF = float(os.environ.get("OCR_MIN_CONF", "0.60"))
OCR_MAX_H_FRAC = float(os.environ.get("OCR_MAX_H_FRAC", "0.20"))
OCR_MAX_AREA_FRAC = float(os.environ.get("OCR_MAX_AREA_FRAC", "0.25"))
OCR_MAX_COVER = float(os.environ.get("OCR_MAX_COVER", "0.35"))

result = {"ok": False, "upload_ok": False, "transcript": "", "stage": "", "error": ""}
SECRETS = []


def clean(s):
    s = str(s)
    for v in SECRETS:
        if v:
            s = s.replace(v, "***")
    return s


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "")[-400:])
    return p.stdout


def download(url, path):
    last = ""
    for _ in range(3):
        try:
            with requests.get(url, stream=True, timeout=60,
                              headers={"User-Agent": UA, "Referer": "https://www.tikwm.com/"}) as r:
                r.raise_for_status()
                with open(path, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
            if os.path.getsize(path) > 10000:
                return
            last = "downloaded file is too small"
        except Exception as e:
            last = clean(e)
        time.sleep(3)
    raise RuntimeError("download failed: " + last[:200])


def transcribe(src):
    """English transcript + word timings (spoken language translated to English). Never fails the job."""
    text, words = "", []
    try:
        run(["ffmpeg", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000", "-t", "200", "audio.wav"])
        from faster_whisper import WhisperModel
        model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 2)
        try:
            segs, _ = model.transcribe("audio.wav", task="translate", beam_size=1, vad_filter=True, word_timestamps=True)
            parts = []
            for s in segs:
                parts.append(s.text.strip())
                for w in (s.words or []):
                    t = (w.word or "").strip()
                    if t and w.end > w.start:
                        words.append((t, float(w.start), float(w.end)))
            text = " ".join(parts).strip()
        except Exception as e:
            print("word timing skipped:", clean(e)[:120])
            segs, _ = model.transcribe("audio.wav", task="translate", beam_size=1, vad_filter=True)
            text = " ".join(s.text.strip() for s in segs).strip()
            words = []
    except Exception as e:
        print("transcript skipped:", clean(e)[:150])
    return text[:1500], words


# ---------- pro edit helpers ----------
def probe_duration(path):
    try:
        return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path]).strip())
    except Exception:
        return 30.0


def probe_dims(path):
    try:
        w, h = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                    "-of", "csv=s=x:p=0", path]).strip().split("x")
        return int(w), int(h)
    except Exception:
        return 0, 0


def has_audio(path):
    try:
        return "audio" in run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type",
                               "-of", "csv=p=0", path])
    except Exception:
        return False


def video_stats(src):
    """Average brightness / colour strength of the clip (first 30s) -> used to pick the grade."""
    try:
        run(["ffmpeg", "-y", "-v", "error", "-t", "30", "-i", src, "-vf",
             "fps=2,scale=160:-2,signalstats,metadata=mode=print:file=stats.txt", "-an", "-f", "null", "-"])
        y, s = [], []
        for line in open("stats.txt", encoding="utf-8", errors="ignore"):
            if "YAVG=" in line: y.append(float(line.split("=")[1]))
            elif "SATAVG=" in line: s.append(float(line.split("=")[1]))
        return (sum(y) / len(y) if y else 110.0), (sum(s) / len(s) if s else 40.0)
    except Exception as e:
        print("stats skipped:", clean(e)[:100])
        return 110.0, 40.0


# ---------- OCR: video mein pehle se maujood text dhoondhna (sirf asli text, sirf text ki jagah) ----------
def _parse_ocr_item(item):
    """RapidOCR ka ek result: [4 points, text, score]. Return (points, text, score) ya None."""
    import numpy as np
    try:
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            return None
        pts = np.array(item[0], dtype=float)
        if pts.shape != (4, 2):
            return None
        return pts, str(item[1] or "").strip(), float(item[2])
    except Exception:
        return None


def _is_real_text(text):
    """Kam az kam 2 harf/ankh hon (sirf nishan ya ek harf = shor, blur nahi karna)."""
    return len(re.sub(r"[\W_]+", "", text, flags=re.UNICODE)) >= 2


def _area(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _iou(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = _area(a) + _area(b) - inter
    return inter / union if union > 0 else 0.0


def build_regions(dets, sw, sh, step):
    """dets: [(waqt, x0, y0, x1, y1, conf)] source ke pixels mein.
    Har jagah ka text ek 'track' banta hai. Dabba kabhi bhi shuru ke dabbe se 2 guna se bara nahi hota.
    Return: [(x, y, w, h, start_sec, end_sec)]."""
    even = lambda v: int(v) // 2 * 2
    gap = step * 1.6 + 0.3
    tracks = []
    for (t, x0, y0, x1, y1, conf) in sorted(dets):
        box = (x0, y0, x1, y1)
        best, best_iou = None, 0.0
        for tr in tracks:
            if tr["t1"] < t - gap:
                continue
            i = _iou(box, tr["box"])
            if i > best_iou:
                best, best_iou = tr, i
        if best is not None and best_iou >= 0.35:
            ub = (min(x0, best["box"][0]), min(y0, best["box"][1]), max(x1, best["box"][2]), max(y1, best["box"][3]))
            if _area(ub) <= 2.0 * best["base"]:
                best["box"] = ub
                best["t1"] = t
                best["n"] += 1
                best["conf"] = max(best["conf"], conf)
                continue
        tracks.append({"box": box, "base": _area(box), "t0": t, "t1": t, "n": 1, "conf": conf})

    regions = []
    for tr in tracks:
        if tr["n"] < 2 and tr["conf"] < 0.85:
            continue
        x0, y0, x1, y1 = tr["box"]
        x0, y0 = even(max(0, x0)), even(max(0, y0))
        x1, y1 = min(sw, even(x1) + 2), min(sh, even(y1) + 2)
        w, h = even(x1 - x0), even(y1 - y0)
        if w < 8 or h < 8:
            continue
        regions.append((x0, y0, w, h, max(0.0, tr["t0"] - step * 0.6), tr["t1"] + step * 0.6))
    return regions


def find_text_regions(src):
    """Frames mein sirf wo dabbe dhoondhta hai jahan sach mein parha ja sakne wala text hai.
    Return: [(x, y, w, h, start_sec, end_sec), ...] source video ke pixels aur source ke waqt mein."""
    t_begin = time.time()
    sw, sh = probe_dims(src)
    if not sw or not sh:
        return []
    from rapidocr_onnxruntime import RapidOCR
    dur = min(probe_duration(src), MAX_SEC * SPEED + 1.0)
    fps = max(0.3, min(OCR_MAX_FPS, OCR_MAX_FRAMES / max(dur, 1.0)))
    step = 1.0 / fps
    k = min(1.0, OCR_SIDE / float(min(sw, sh)))
    fw, fh = max(32, int(sw * k) // 2 * 2), max(32, int(sh * k) // 2 * 2)
    sx, sy = sw / float(fw), sh / float(fh)

    shutil.rmtree("ocr_frames", ignore_errors=True)
    os.makedirs("ocr_frames")
    run(["ffmpeg", "-y", "-v", "error", "-t", "%.2f" % dur, "-i", src,
         "-vf", "fps=%.4f,scale=%d:%d" % (fps, fw, fh), "-q:v", "4", "ocr_frames/f_%05d.jpg"])
    files = sorted(os.listdir("ocr_frames"))

    engine = RapidOCR()
    dets = []
    for idx, name in enumerate(files):
        t = idx * step
        try:
            res, _ = engine(os.path.join("ocr_frames", name), use_det=True, use_cls=False, use_rec=True)
        except Exception as e:
            print("ocr frame skipped:", clean(e)[:100])
            continue
        for item in (res or []):
            p = _parse_ocr_item(item)
            if p is None:
                continue
            pts, text, score = p
            if score < OCR_MIN_CONF or not _is_real_text(text):
                continue
            x0, y0 = pts[:, 0].min() * sx, pts[:, 1].min() * sy
            x1, y1 = pts[:, 0].max() * sx, pts[:, 1].max() * sy
            bw, bh = x1 - x0, y1 - y0
            if bh < 8 * sy or bw < 8 * sx:
                continue
            if bh > OCR_MAX_H_FRAC * sh or bw * bh > OCR_MAX_AREA_FRAC * sw * sh:
                continue
            px, py = 0.12 * bh + 3, 0.10 * bh + 2
            dets.append((t, max(0, x0 - px), max(0, y0 - py), min(sw, x1 + px), min(sh, y1 + py), score))
    shutil.rmtree("ocr_frames", ignore_errors=True)

    regions = build_regions(dets, sw, sh, step)
    if len(regions) > OCR_MAX_REGIONS:
        print("ocr: %d regions found, keeping the %d biggest" % (len(regions), OCR_MAX_REGIONS))
        regions.sort(key=lambda r: (r[5] - r[4]) * r[2] * r[3], reverse=True)
        regions = regions[:OCR_MAX_REGIONS]
    regions.sort(key=lambda r: r[4])

    d_eff = max(dur, 1.0)
    cover = sum(w * h * max(0.0, min(b, d_eff) - a) for (x, y, w, h, a, b) in regions) / float(sw * sh * d_eff)
    print("ocr: %d frames checked (%.2f fps), %d text hits, %d blur regions, cover %.1f%%, %.1fs"
          % (len(files), fps, len(dets), len(regions), cover * 100, time.time() - t_begin))
    if cover > OCR_MAX_COVER:
        print("ocr: blur area too large (likely wrong detection), blur skipped")
        return []
    return regions


def blur_chain(regions):
    """Source video par sirf text wale chhote dabbon par blur. Return (filter_text, output_label)."""
    parts, cur = [], "0:v"
    for i, (x, y, w, h, a, b) in enumerate(regions):
        r = max(1, min(30, min(w, h) // 4 - 1))
        parts.append("[%s]split=2[m%d][c%d];[c%d]crop=%d:%d:%d:%d,boxblur=%d:3[k%d];"
                     "[m%d][k%d]overlay=%d:%d:enable='between(t,%.2f,%.2f)'[s%d]"
                     % (cur, i, i, i, w, h, x, y, r, i, i, i, x, y, a, b, i))
        cur = "s%d" % i
    return ";".join(parts), cur


LOOKS = {
    "warm": ("food cook recipe eat delicious kitchen tea coffee family mother father baby child love wedding beauty makeup "
             "dress fashion sunset village home dinner lunch breakfast mom kids marriage gift"),
    "cool": ("tech phone car truck drive speed city night game gaming robot computer ai news rain snow winter ice water "
             "ocean sea space science internet money business"),
    "vivid": ("nature animal cat dog bird travel mountain beach flower garden sport football cricket match run fitness "
              "workout dance music party comedy funny joke fun trip holiday river"),
    "cine": ("politic minister government speech leader election war army police crime court drama story movie film "
             "emotional sad cry death rally parliament protest law judge vote prime president party"),
}
LOOK_FILTER = {
    "warm":  "lutyuv=u='val-4':v='val+4'",
    "cool":  "lutyuv=u='val+4':v='val-3'",
    "vivid": "",
    "cine":  "lutyuv=u='val+4':v='val+3'",
    "clean": "",
}


def choose_look(text):
    t = " " + re.sub(r"[^a-z ]", " ", text.lower()) + " "
    best, score = "clean", 0
    for name, kws in LOOKS.items():
        n = sum(1 for k in kws.split() if (" " + k) in t)
        if n > score:
            best, score = name, n
    return best


def grade_chain(yavg, satavg, look):
    br = 0.0; gm = 1.0
    if yavg < 80: br, gm = 0.07, 1.15
    elif yavg < 105: br, gm = 0.03, 1.07
    elif yavg > 175: br, gm = -0.04, 0.97
    sat = 1.35 if satavg < 20 else (1.22 if satavg < 35 else 1.12)
    con = 1.06
    if look == "vivid": sat *= 1.10; con = 1.09
    if look == "cine": con = 1.10; sat *= 0.97
    parts = ["eq=contrast=%.2f:saturation=%.2f:brightness=%.2f:gamma=%.2f" % (con, sat, br, gm)]
    if LOOK_FILTER[look]: parts.append(LOOK_FILTER[look])
    parts.append("unsharp=3:3:0.6:3:3:0.0")
    parts.append("vignette=PI/3.6")
    return ",".join(parts)


def ass_time(t):
    cs = int(round(max(t, 0) * 100))
    h, cs = divmod(cs, 360000); m, cs = divmod(cs, 6000); s, cs = divmod(cs, 100)
    return "%d:%02d:%02d.%02d" % (h, m, s, cs)


def ass_clean(s):
    s = re.sub(r"[\U00010000-\U0010FFFF☀-➿️‍]", "", str(s))
    return re.sub(r"[{}\\]", "", s).replace("\n", " ").strip()


def pick_font():
    try:
        fams = run(["fc-list", ":", "family"]).lower()
    except Exception:
        fams = ""
    for f in ("Montserrat", "Inter", "DejaVu Sans"):
        if f.lower() in fams:
            return f
    return "DejaVu Sans"


def make_chunks(words):
    chunks, cur = [], []
    for w in words:
        if cur:
            gap = w[1] - cur[-1][2]
            chars = sum(len(x[0]) + 1 for x in cur) + len(w[0])
            last = cur[-1][0][-1:]
            if gap > 0.7 or len(cur) >= 4 or chars > 26 or last in ".?!" or (last in ",;:" and len(cur) >= 2):
                chunks.append(cur); cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def build_ass(words, brand, hook, out_dur, path="cap.ass"):
    sc = OUT_W / 1080.0
    font = pick_font()
    px = lambda v: int(round(v * sc))
    lines = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: %d" % OUT_W, "PlayResY: %d" % OUT_H, "WrapStyle: 0",
        "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, "
        "StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Cap,%s,%d,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,%d,%d,2,%d,%d,%d,1"
        % (font, px(78), px(7), px(3), px(90), px(90), px(560)),
        "Style: Hook,%s,%d,&H00FFFFFF,&H00FFFFFF,&H78000000,&H78000000,-1,0,0,0,100,100,0,0,3,%d,0,8,%d,%d,%d,1"
        % (font, px(56), px(20), px(90), px(90), px(300)),
        "Style: Brand,%s,%d,&H80FFFFFF,&H80FFFFFF,&H80000000,&H00000000,-1,0,0,0,100,100,0,0,1,%d,0,9,%d,%d,%d,1"
        % (font, px(34), px(2), px(40), px(40), px(120)),
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    b = ass_clean(brand)
    if b:
        lines.append("Dialogue: 0,%s,%s,Brand,,0,0,0,,%s" % (ass_time(0), ass_time(out_dur + 1), b))
    h = ass_clean(hook)
    if h:
        wrapped = "\\N".join(textwrap.wrap(h[:90], 24))
        lines.append("Dialogue: 1,%s,%s,Hook,,0,0,0,,{\\fad(220,260)}%s" % (ass_time(0.15), ass_time(3.4), wrapped))
    prev_end = 0.0
    chunks = make_chunks([(ass_clean(t), s / SPEED, e / SPEED) for t, s, e in words if ass_clean(t)])
    for ci, ch in enumerate(chunks):
        nxt = chunks[ci + 1][0][1] if ci + 1 < len(chunks) else None
        for i, w in enumerate(ch):
            st = max(w[1], prev_end)
            en = ch[i + 1][1] if i + 1 < len(ch) else w[2] + 0.2
            if nxt is not None:
                en = min(en, nxt)
            en = max(en, st + 0.06)
            if st >= out_dur:
                continue
            txt = " ".join(("{\\c&H00E5FF&}%s{\\c}" % x[0].upper()) if j == i else x[0].upper() for j, x in enumerate(ch))
            lines.append("Dialogue: 0,%s,%s,Cap,,0,0,0,,%s" % (ass_time(st), ass_time(en), txt))
            prev_end = en
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return len([l for l in lines if l.startswith("Dialogue") and ",Cap," in l])


def edit_pro(src, dst, brand, hook, words, transcript, regions=None):
    in_dur = probe_duration(src)
    out_dur = min(in_dur / SPEED, float(MAX_SEC))
    yavg, satavg = video_stats(src)
    look = choose_look(" ".join([hook, transcript, brand]))
    n_cap = build_ass(words, brand, hook, out_dur)

    sw, sh = probe_dims(src)
    portrait = sh > 0 and abs((sw / sh) - (OUT_W / OUT_H)) < 0.03
    print("pro edit | speed %.2f | look %s | brightness %.0f sat %.0f | captions %d | blur regions %d | %s"
          % (SPEED, look, yavg, satavg, n_cap, len(regions or []), "portrait fast path" if portrait else "blur background"))

    even = lambda v: int(v) // 2 * 2
    SW, SH = even(OUT_W * SUPERSAMPLE), even(OUT_H * SUPERSAMPLE)
    extra = min(ZOOM_MAX_EXTRA, max(0.03, 0.003 * out_dur))
    Z = "(%.4f+%.4f*min(t/%.2f,1))" % (ZOOM_START, extra, max(out_dur, 1.0))

    pre, lbl = "", "0:v"
    if regions:
        pre, lbl = blur_chain(regions)
        pre += ";"

    if portrait:
        base = (f"[{lbl}]setpts=PTS/{SPEED},fps=30,"
                f"scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase,crop={OUT_W}:{OUT_H},")
    else:
        base = (f"[{lbl}]setpts=PTS/{SPEED},fps=30,split=2[a][b];"
                f"[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=8:2,"
                f"eq=brightness=-0.08,scale={OUT_W}:{OUT_H}[bg];"
                f"[b]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=decrease[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,")
    fc = (pre + base +
          f"scale={SW}:{SH}:flags=bicubic,"
          f"scale=w='2*trunc(iw*{Z}/2)':h='2*trunc(ih*{Z}/2)':eval=frame:flags=bicubic,"
          f"crop={SW}:{SH},"
          f"scale={OUT_W}:{OUT_H}:flags=lanczos,"
          f"{grade_chain(yavg, satavg, look)},"
          f"subtitles=cap.ass[v]")
    cmd = ["ffmpeg", "-y", "-i", src, "-filter_complex", fc, "-map", "[v]"]
    if has_audio(src):
        af = f"atempo={SPEED},highpass=f=70,loudnorm=I=-14:TP=-1.5:LRA=11,aresample=44100"
        cmd += ["-map", "0:a:0", "-af", af, "-c:a", "aac", "-b:a", "160k", "-ac", "2"]
    cmd += ["-t", "%.2f" % out_dur, "-c:v", "libx264", "-preset", X264_PRESET, "-crf", X264_CRF, "-pix_fmt", "yuv420p",
            "-r", "30", "-movflags", "+faststart", dst]
    run(cmd)
    return look


def edit_basic(src, dst, brand, hook):
    """Fallback (simple edit) so the job never fails just because the fancy edit did."""
    fc = (f"[0:v]split=2[a][b];"
          f"[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=8:2,scale={OUT_W}:{OUT_H}[bg];"
          f"[b]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=decrease[fg];"
          f"[bg][fg]overlay=(W-w)/2:(H-h)/2[v]")
    run(["ffmpeg", "-y", "-i", src, "-filter_complex", fc, "-map", "[v]", "-map", "0:a?", "-t", str(MAX_SEC),
         "-c:v", "libx264", "-preset", "superfast", "-crf", "23", "-pix_fmt", "yuv420p", "-r", "30",
         "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", dst])


def upload(path, upload_url, token):
    size = os.path.getsize(path)
    last = ""
    for _ in range(2):
        try:
            with open(path, "rb") as f:
                r = requests.post(upload_url, headers={"Authorization": "OAuth " + token, "offset": "0",
                                                       "file_size": str(size)}, data=f, timeout=900)
            try:
                j = r.json()
            except Exception:
                j = {}
            if r.status_code == 200 and j.get("success") is True:
                return
            last = "HTTP %s: %s" % (r.status_code, clean(r.text)[:200])
        except Exception as e:
            last = clean(e)[:200]
        time.sleep(5)
    raise RuntimeError("facebook upload failed: " + last)


def save_preview(job_id):
    """Test mode: edited video sirf apni machine ke folder mein (repo mein kuch commit nahi hota)."""
    if not PREVIEW_DIR:
        return ""
    os.makedirs(PREVIEW_DIR, exist_ok=True)
    limit = time.time() - KEEP_DAYS * 86400
    for name in os.listdir(PREVIEW_DIR):
        p = os.path.join(PREVIEW_DIR, name)
        try:
            if name.endswith(".mp4") and os.path.getmtime(p) < limit:
                os.remove(p)
        except Exception:
            pass
    dst = os.path.join(PREVIEW_DIR, "%s.mp4" % job_id)
    shutil.copyfile("edited.mp4", dst)
    return dst


def main():
    global SECRETS
    stage = "job"
    try:
        job = json.loads(sys.stdin.read())
        job_id = str(job.get("job_id", "job"))
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", job_id):
            raise RuntimeError("bad job id")
        media_url = job["media_url"]
        upload_url = job["upload_url"]
        token = job["page_access_token"]
        SECRETS = [token, upload_url, media_url]
        for v in SECRETS:
            print("::add-mask::" + v)
        brand = str(job.get("brand", "")).strip()
        hook = str(job.get("hook", "")).strip()
        test_mode = bool(job.get("test_mode"))

        stage = "download"
        download(media_url, "source.mp4")
        stage = "transcript"
        result["transcript"], words = transcribe("source.mp4")

        stage = "ocr"
        regions = []
        if OCR_BLUR:
            try:
                regions = find_text_regions("source.mp4")
            except Exception as e:
                print("ocr skipped:", clean(e)[:200])
                regions = []
        result["ocr_regions"] = len(regions)

        stage = "edit"
        try:
            result["edit_mode"] = "pro:" + edit_pro("source.mp4", "edited.mp4", brand, hook, words, result["transcript"], regions)
        except Exception as e:
            print("pro edit failed:", clean(e)[-250:])
            done = False
            if regions:
                try:
                    result["edit_mode"] = "pro-noblur:" + edit_pro("source.mp4", "edited.mp4", brand, hook, words,
                                                                   result["transcript"], [])
                    done = True
                except Exception as e2:
                    print("pro edit (no blur) failed:", clean(e2)[-250:])
            if not done:
                edit_basic("source.mp4", "edited.mp4", brand, hook)
                result["edit_mode"] = "basic"

        stage = "upload"
        upload("edited.mp4", upload_url, token)
        if test_mode:
            stage = "preview"
            result["preview"] = save_preview(job_id)
        result.update(ok=True, upload_ok=True, stage="done")
    except Exception as e:
        result.update(ok=False, stage=stage, error=clean(e)[:300])
        print("FAILED at", stage)
    finally:
        with open("result.json", "w", encoding="utf-8") as f:
            json.dump(result, f)
    sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
