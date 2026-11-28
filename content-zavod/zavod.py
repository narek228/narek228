#!/usr/bin/env python3
"""Контент-завод: после эфира качает запись, находит смешные моменты и собирает вертикальные ролики 9:16.

Запуск:
  python3 zavod.py --channel NAME --test   # прогон на последней записи одного канала, done.txt не трогаем
  python3 zavod.py                          # все каналы из channels.txt (так запускает расписание)
"""
import argparse, json, math, os, re, shutil, statistics, subprocess, sys, time
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent
OUT, WORK = ROOT / "out", ROOT / "work"
DONE, LAYOUT, CHANNELS = ROOT / "done.txt", ROOT / "layout.json", ROOT / "channels.txt"
LOCK = WORK / ".lock"
W, H, CAM_H = 1080, 1920, 640            # ролик 1080x1920, вебка сверху 640 px, игра снизу
MIN_LEN, MAX_LEN, MIN_GAP = 20, 45, 60   # секунды
AD_RE = re.compile(r"промокод|promo ?code|sponsor|спонсор|реклам|use (my )?code|партн[её]рск|affiliate", re.I)
LAUGH_RE = re.compile(r"ха-?ха|ахах|хах|lol|lmao|haha|omg|омг|what the|no way|не может быть|как так|ору\b", re.I)
JUNK_RE = re.compile(r"продолжение следует|субтитры|thanks for watching|спасибо за просмотр|amara\.org", re.I)
FONTS = [ROOT / "fonts" / n for n in ("Montserrat-Bold.ttf", "Montserrat-ExtraBold.ttf", "Montserrat[wght].ttf")] + [Path(p) for p in (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf")]


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def run(cmd, **kw):
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kw)


# ---------- 1. инструменты ----------
def whisper_kind():
    try:
        import faster_whisper  # noqa: F401
        return "faster"
    except ImportError:
        pass
    if shutil.which("whisper"):
        return "openai"
    if shutil.which("whisper-cli") and os.environ.get("WHISPER_MODEL"):
        return "cpp"
    return None


def check_tools():
    missing = [t for t in ("yt-dlp", "ffmpeg", "ffprobe") if not shutil.which(t)]
    try:
        import numpy  # noqa: F401
    except ImportError:
        missing.append("numpy (pip install numpy)")
    if not whisper_kind():
        missing.append("whisper (pip install openai-whisper) или whisper-cli + переменная WHISPER_MODEL")
    if missing:
        sys.exit("Не хватает: " + ", ".join(missing))


# ---------- Claude ----------
def ask_claude(prompt, tools=None, timeout=600):
    if not shutil.which("claude"):
        return None
    cmd = ["claude", "-p", "--output-format", "text"] + (["--allowedTools", tools] if tools else [])
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    return r.stdout if r.returncode == 0 else None


def parse_json(text):
    if not text:
        return None
    dec = json.JSONDecoder()
    for m in re.finditer(r"[\[{]", text):
        try:
            return dec.raw_decode(text[m.start():])[0]
        except ValueError:
            continue
    return None


# ---------- yt-dlp ----------
def ytdlp_json(url, extra=()):
    r = run(["yt-dlp", "-J", "--no-warnings", *extra, url])
    if r.returncode != 0:
        return None, r.stderr
    try:
        return json.loads(r.stdout), ""
    except ValueError:
        return None, "bad json"


def is_live(ch):
    info, _ = ytdlp_json(f"https://www.twitch.tv/{ch}", ["--no-playlist"])
    return bool(info and info.get("is_live"))


def latest_archive(ch):
    info, err = ytdlp_json(f"https://www.twitch.tv/{ch}/videos?filter=archives", ["--flat-playlist", "--playlist-items", "1"])
    ents = (info or {}).get("entries") or []
    if not ents:
        log(ch, "записей нет:", err.strip()[-200:])
        return None
    e = ents[0]
    return e.get("url") or f"https://www.twitch.tv/videos/{e['id']}"


# ---------- 2-3. звук, расшифровка, громкость ----------
def get_audio(url, d, minutes=None):
    wav = d / ("audio.wav" if not minutes else f"audio_{minutes}m.wav")
    full = d / "audio.wav"
    if wav.exists():
        return wav
    if minutes and full.exists():
        run(["ffmpeg", "-y", "-i", full, "-t", minutes * 60, wav])
        return wav if wav.exists() else None
    r = run(["yt-dlp", "-f", "Audio_Only/worstaudio", "-o", d / "audio.%(ext)s", "--no-warnings", url])
    src = next((p for p in d.glob("audio.*") if p.suffix != ".wav"), None)
    if r.returncode or not src:
        log("звук не скачался:", r.stderr.strip()[-300:])
        return None
    run(["ffmpeg", "-y", "-i", src, "-ac", "1", "-ar", "16000", *(["-t", minutes * 60] if minutes else []), wav])
    src.unlink()
    return wav if wav.exists() else None


def transcribe(wav, d):
    """-> (язык, [{start,end,text}])"""
    out = d / (wav.stem + ".json")
    if not out.exists():
        if whisper_kind() == "faster":
            from faster_whisper import WhisperModel
            model = WhisperModel(os.environ.get("WHISPER_MODEL_NAME", "small"), device="cpu", compute_type="int8")
            import numpy as np
            pcm = np.fromfile(wav, dtype=np.int16, offset=44).astype(np.float32) / 32768.0  # wav 16 кГц моно
            it, ginfo = model.transcribe(pcm, vad_filter=True, condition_on_previous_text=False)
            res = []
            for sg in it:
                res.append(dict(start=sg.start, end=sg.end, text=sg.text.strip(), no_speech_prob=sg.no_speech_prob))
                if len(res) % 200 == 0:
                    log(f"  расшифровано до {fmt(sg.end)} из {fmt(ginfo.duration)}")
            out.write_text(json.dumps(dict(language=ginfo.language, segments=res), ensure_ascii=False), encoding="utf-8")
        elif whisper_kind() == "openai":
            run(["whisper", wav, "--model", os.environ.get("WHISPER_MODEL_NAME", "base"), "--output_format", "json",
                 "--output_dir", d, "--condition_on_previous_text", "False", "--verbose", "False"])
        else:
            run(["whisper-cli", "-m", os.environ["WHISPER_MODEL"], "-f", wav, "-oj", "-of", d / wav.stem, "-l", "auto"])
    if not out.exists():
        return "", []
    j = json.loads(out.read_text(encoding="utf-8"))
    if "segments" in j:
        segs = [dict(start=s["start"], end=s["end"], text=s["text"].strip()) for s in j["segments"]
                if s.get("no_speech_prob", 0) < 0.6]
        lang = j.get("language", "")
    else:
        segs = [dict(start=t["offsets"]["from"] / 1000, end=t["offsets"]["to"] / 1000, text=t["text"].strip())
                for t in j.get("transcription", [])]
        lang = j.get("result", {}).get("language", "")
    return lang, [s for s in segs if s["text"] and not JUNK_RE.search(s["text"])]


def loudness(wav):
    """Громкость по секундам, дБ."""
    import numpy as np
    p = subprocess.Popen(["ffmpeg", "-v", "quiet", "-i", str(wav), "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                         stdout=subprocess.PIPE)
    out, chunk = [], 32000
    while True:
        b = p.stdout.read(chunk)
        if len(b) < chunk // 2:
            break
        a = np.frombuffer(b[:len(b) // 2 * 2], dtype=np.int16).astype(np.float32)
        out.append(20 * math.log10(max(float(np.sqrt((a * a).mean())), 1.0)))
    p.wait()
    return out


def candidates(segs, loud, top=40):
    """Окна по 30 с с наибольшим «смехом»: всплески громкости + слова-реакции. Рекламу и тишину выкидываем."""
    if not loud:
        return []
    med = statistics.median(loud)
    wins = []
    for s in range(0, max(len(loud) - 30, 0), 10):
        seg = [x for x in segs if x["end"] > s and x["start"] < s + 30]
        text = " ".join(x["text"] for x in seg)
        speech = sum(min(x["end"], s + 30) - max(x["start"], s) for x in seg)
        if speech < 8 or AD_RE.search(text):
            continue
        spikes = sum(1 for v in loud[s:s + 30] if v > med + 8)
        score = spikes + 2 * len(LAUGH_RE.findall(text.lower())) + 0.3 * text.count("!")
        if score > 0:
            wins.append(dict(start=s, end=s + 30, score=score, text=text))
    picked = []
    for w in sorted(wins, key=lambda w: -w["score"]):
        if all(abs(w["start"] - p["start"]) >= 45 for p in picked):
            picked.append(w)
        if len(picked) >= top:
            break
    return sorted(picked, key=lambda w: w["start"])


def pick_moments(cands, n):
    """Просим Claude выбрать лучшие. Без Claude — берём окна с самым высоким счётом."""
    prompt = (
        f"Ниже кандидаты в смешные моменты стрима (секунды от начала записи, текст расшифровки). Выбери до {n} лучших: "
        "шутки, оговорки, споры, крики, реакции на донаты. Выкинь рекламные интеграции, рекламные донаты, «отошёл на минуту», "
        f"загрузки и меню. Каждый момент {MIN_LEN}-{MAX_LEN} секунд, моменты не ближе {MIN_GAP} с друг к другу. "
        'Ответь ТОЛЬКО JSON: {"moments":[{"start":число,"end":число,"why":"почему смешно, коротко"}]}\n\n'
        + "\n".join(f"[{c['start']}-{c['end']}] {c['text'][:500]}" for c in cands))
    j = parse_json(ask_claude(prompt))
    moments = (j or {}).get("moments") if isinstance(j, dict) else None
    if not moments:
        log("Claude не ответил — беру окна по счёту")
        moments = [dict(start=c["start"], end=c["end"], why="всплеск громкости / реакции в тексте") for c in
                   sorted(cands, key=lambda c: -c["score"])]
    out = []
    for m in moments:
        try:
            s, e = float(m["start"]), float(m["end"])
        except (KeyError, TypeError, ValueError):
            continue
        e = min(max(e, s + MIN_LEN), s + MAX_LEN)
        if all(abs(s - o["start"]) >= MIN_GAP for o in out):
            out.append(dict(start=s, end=e, why=m.get("why", "")))
        if len(out) >= n:
            break
    return out


def viewer_clips(ch, vod):
    """Клипы зрителей за эфир -> [{url,views,offset,duration,title}] по убыванию просмотров."""
    info, _ = ytdlp_json(f"https://www.twitch.tv/{ch}/clips?filter=clips&range=24hr", ["--playlist-end", "25"])
    res = []
    for e in (info or {}).get("entries") or []:
        ts, dur = e.get("timestamp"), e.get("duration") or 30
        if not (ts and vod.get("timestamp")) or dur < 8:
            continue
        off = ts - vod["timestamp"] - dur
        if -5 <= off <= (vod.get("duration") or 0) + 30 and not AD_RE.search(e.get("title") or ""):
            res.append(dict(url=e.get("webpage_url") or e.get("url"), views=e.get("view_count") or 0, offset=off,
                            duration=min(dur, MAX_LEN), title=e.get("title") or ""))
    return sorted(res, key=lambda c: -c["views"])


# ---------- 5. видео кусками (без скачивания всей записи) ----------
def parse_m3u8(text, base):
    segs, cur_t, dur, m = [], 0.0, None, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MAP:"):
            m = urljoin(base, re.search(r'URI="([^"]+)"', line).group(1))
        elif line.startswith("#EXTINF:"):
            dur = float(line[8:].split(",")[0])
        elif line and not line.startswith("#") and dur is not None:
            segs.append(dict(url=urljoin(base, line), start=cur_t, dur=dur, muted="muted" in line))
            cur_t += dur
            dur = None
    return m, segs


def download_slice(vod_url, start, end, dest, cache={}):
    """Возвращает (файл, время начала файла в записи) или None, если звук там заглушен Twitch."""
    import requests
    if vod_url not in cache:
        for fmt in ("720p60", "720p", "best[height<=720]"):
            r = run(["yt-dlp", "-g", "-f", fmt, "--no-warnings", vod_url])
            if r.returncode == 0 and r.stdout.strip():
                pl = r.stdout.strip().splitlines()[0]
                cache[vod_url] = (pl, requests.get(pl, timeout=60).text)
                break
        else:
            return None
    pl, text = cache[vod_url]
    mapuri, segs = parse_m3u8(text, pl)
    chosen = [s for s in segs if s["start"] + s["dur"] > start and s["start"] < end]
    if not chosen or sum(s["muted"] for s in chosen) > 0.3 * len(chosen):
        log("  пропуск: звук на отрезке заглушен Twitch")
        return None
    with open(dest, "wb") as f:
        if mapuri:
            f.write(requests.get(mapuri, timeout=60).content)
        for s in chosen:
            url = s["url"].replace("-muted", "") if s["muted"] else s["url"]
            f.write(requests.get(url, timeout=60).content)
    return dest, chosen[0]["start"]


def download_clip(url, dest):
    r = run(["yt-dlp", "-f", "best[vcodec^=avc1]/best", "-o", dest, "--no-warnings", "--force-overwrites", url])
    return dest if r.returncode == 0 and Path(dest).exists() else None


# ---------- 6. монтаж ----------
def probe_size(path):
    r = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", path])
    w, h = r.stdout.strip().split(",")[:2]
    return int(w), int(h)


def detect_webcam(ch, video, ss, layouts):
    if ch in layouts:
        return layouts[ch]
    frame = WORK / f"frame_{ch}.jpg"
    run(["ffmpeg", "-y", "-ss", ss, "-i", video, "-frames:v", "1", "-q:v", "3", frame])
    lay = {"has_webcam": False}
    ans = parse_json(ask_claude(
        f"Посмотри кадр стрима: {frame}. Найди рамку вебки (камера стримера с лицом/комнатой). Ответь ТОЛЬКО JSON: "
        '{"has_webcam":true/false,"x":0.0,"y":0.0,"w":0.0,"h":0.0} — рамка в долях кадра (0..1), '
        "x,y — левый верхний угол. Если вебки нет — has_webcam=false.", tools="Read")) if frame.exists() else None
    if isinstance(ans, dict) and ans.get("has_webcam") and all(0 <= float(ans.get(k, -1)) <= 1 for k in "xywh") \
            and ans["w"] > 0.05 and ans["h"] > 0.05:
        lay = {k: float(ans[k]) for k in "xywh"} | {"has_webcam": True}
    else:
        log("  вебку не нашли — пишу кадр без вебки (поправь layout.json или попроси Claude найти заново)")
    layouts[ch] = lay
    LAYOUT.write_text(json.dumps(layouts, ensure_ascii=False, indent=1), encoding="utf-8")
    return lay


def wrap(text, width):
    lines, cur = [], ""
    for w in text.split():
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    return "\n".join(lines + ([cur] if cur else []))


def montage(src, ss, dur, out, layout, title, subs, tmp, banner=None):
    """src с позиции ss, длительность dur -> 1080x1920/30fps. subs: [(начало, конец, текст)] от начала ролика."""
    tmp.mkdir(parents=True, exist_ok=True)
    font = next((f for f in FONTS if f.exists()), None)
    if not font:
        sys.exit("Нет шрифта с кириллицей: положи Montserrat-Bold.ttf в content-zavod/fonts/")
    shutil.copy(font, tmp / "font.ttf")
    sw, sh = probe_size(src)
    even = lambda v: int(v) // 2 * 2
    game_w = even(sh * W / (H - CAM_H))
    if layout.get("has_webcam"):
        cx, cy, cw, ch_ = (even(layout["x"] * sw), even(layout["y"] * sh), even(layout["w"] * sw), even(layout["h"] * sh))
        cx, cy = min(cx, sw - 2), min(cy, sh - 2)
        cw, ch_ = min(cw, sw - cx), min(ch_, sh - cy)
        game_x = even((sw - game_w) / 2)
        base = (f"[0:v]split=2[a][b];[a]crop={cw}:{ch_}:{cx}:{cy},scale={W}:{CAM_H}:force_original_aspect_ratio=increase,"
                f"crop={W}:{CAM_H}[top];[b]crop={min(game_w, sw)}:{sh}:{game_x if game_w < sw else 0}:0,"
                f"scale={W}:{H - CAM_H}[bot];[top][bot]vstack[v0]")
    else:  # общение без игры: вебка на весь кадр
        base = f"[0:v]crop={min(even(sh * 9 / 16), sw)}:{sh},scale={W}:{H}[v0]"
    (tmp / "title.txt").write_text(wrap(title.upper(), 18), encoding="utf-8")
    f = (f"{base};[v0]drawtext=fontfile=font.ttf:textfile=title.txt:fontsize=50:fontcolor=white:box=1:"
         f"boxcolor=black@0.85:boxborderw=22:x=(w-text_w)/2:y=40:line_spacing=10[v1]")
    last = "v1"
    for i, (a, b, text) in enumerate(subs):
        (tmp / f"s{i}.txt").write_text(wrap(text, 26), encoding="utf-8")
        f += (f";[{last}]drawtext=fontfile=font.ttf:textfile=s{i}.txt:fontsize=58:fontcolor=white:bordercolor=black:"
              f"borderw=5:x=(w-text_w)/2:y=1500:line_spacing=8:enable='between(t,{a:.2f},{b:.2f})'[s{i}]")
        last = f"s{i}"
    extra = []
    if banner:  # баннер рекламодателя: во всю ширину у нижнего края, поверх субтитров не заходит выше y=1500-?
        shutil.copy(banner, tmp / "banner.png")
        extra = ["-i", "banner.png"]
        f += f";[1:v]scale={W}:-1[bn];[{last}][bn]overlay=0:H-h-30[ob]"
        last = "ob"
    f += f";[{last}]fade=t=in:st=0:d=0.4,fade=t=out:st={dur - 0.4:.2f}:d=0.4[v]"
    r = run(["ffmpeg", "-y", "-ss", f"{ss:.2f}", "-i", Path(src).resolve(), "-t", f"{dur:.2f}", *extra, "-filter_complex", f,
             "-map", "[v]", "-map", "0:a?", "-af", f"afade=t=in:st=0:d=0.3,afade=t=out:st={dur - 0.3:.2f}:d=0.3",
             "-r", "30", "-c:v", "libx264", "-preset", "medium", "-crf", "21", "-pix_fmt", "yuv420p", "-c:a", "aac",
             "-b:a", "160k", "-movflags", "+faststart", Path(out).resolve()], cwd=tmp)
    if r.returncode:
        log("ffmpeg упал:", r.stderr[-600:])
    return r.returncode == 0


def title_and_subs(segs, lang, why):
    """Заголовок до 6 слов и субтитры (английский -> короткий разговорный русский). segs от начала ролика."""
    need_tr = not lang.startswith("ru")
    prompt = (
        f"Смешной момент стрима. Почему смешно: {why}\nРасшифровка (индекс, текст), язык: {lang or 'неизвестен'}:\n"
        + "\n".join(f"{i}: {s['text']}" for i, s in enumerate(segs))
        + "\n\nСделай: 1) title — законченный заголовок СТРОГО не длиннее 6 слов, только то, что реально есть в моменте, без вранья и кликбейта; "
        + ("2) subs — перевод каждой реплики на короткий разговорный русский, список строк той же длины и в том же порядке. "
           if need_tr else "2) subs — исправь опечатки в репликах, список строк той же длины. ")
        + 'Ответь ТОЛЬКО JSON: {"title":"...","subs":["..."]}')
    j = parse_json(ask_claude(prompt))
    if isinstance(j, dict) and isinstance(j.get("subs"), list) and len(j["subs"]) == len(segs):
        return " ".join(str(j.get("title", "")).split()[:6]), [str(x) for x in j["subs"]]
    if need_tr:  # без перевода не публикуем английский как есть, оставляем оригинал — Claude перевёл бы позже
        log("  перевод не получился, субтитры остались на языке оригинала")
    first = " ".join(segs[0]["text"].split()[:6]) if segs else "Момент стрима"
    return first, [s["text"] for s in segs]


# ---------- 7. по каналу ----------
def fmt(t):
    return time.strftime("%H:%M:%S", time.gmtime(max(t, 0)))


def process(ch, n, test, minutes=None, banner=None, clips_only=False):
    done = set(DONE.read_text().split()) if DONE.exists() else set()
    if is_live(ch):
        return log(ch, "в эфире, пропускаю")
    url = latest_archive(ch)
    if not url:
        return
    vid = url.rstrip("/").split("/")[-1].split("?")[0]
    if f"{ch}/{vid}" in done and not test:
        return log(ch, vid, "уже обработана")
    log(ch, "запись", url)
    info, err = ytdlp_json(url)
    if not info:
        log("  недоступна (скорее всего только для подписчиков), пропускаю:", err.strip()[-150:])
        if not test:
            DONE.open("a").write(f"{ch}/{vid}\n")
        return
    d = WORK / ch / vid
    d.mkdir(parents=True, exist_ok=True)
    if clips_only:  # быстрый режим: без расшифровки всего эфира, только клипы зрителей
        lang, segs, loud = "", [], []
    else:
        wav = get_audio(url, d, minutes)
        if not wav:
            return
        log("  расшифровка (долго для длинных эфиров)...")
        lang, segs = transcribe(wav, d)
        loud = loudness(wav)
    cl = viewer_clips(ch, info)
    log(f"  клипов зрителей: {len(cl)}, сегментов речи: {len(segs)}")

    moments = [dict(kind="clip", offset=c["offset"], why=f"клип зрителей, {c['views']} просмотров", clip=c)
               for c in cl[: (n if clips_only else max(n // 2, 1))]]
    cands = [c for c in candidates(segs, loud) if all(abs(c["start"] - m["offset"]) >= MIN_GAP for m in moments)]
    for m in ([] if clips_only else pick_moments(cands, n - len(moments))):
        moments.append(dict(kind="vod", offset=m["start"], end=m["end"], why=m["why"]))
    moments.sort(key=lambda m: m["offset"])

    outdir = OUT / ch / time.strftime("%Y-%m-%d", time.localtime(info.get("timestamp") or time.time()))
    outdir.mkdir(parents=True, exist_ok=True)
    layouts = json.loads(LAYOUT.read_text(encoding="utf-8")) if LAYOUT.exists() else {}
    rows = []
    for k, m in enumerate(moments, 1):
        out = outdir / f"{len(rows) + 1:02d}.mp4"
        log(f"  ролик {k}: {m['kind']} @ {fmt(m['offset'])}")
        if m["kind"] == "clip":
            src = download_clip(m["clip"]["url"], str(d / f"clip{k}.mp4"))
            if not src:
                continue
            cw = d / f"clip{k}.wav"
            run(["ffmpeg", "-y", "-i", src, "-ac", "1", "-ar", "16000", cw])
            clang, csegs = transcribe(cw, d)
            ss, dur, lang_m, msegs = 0.0, m["clip"]["duration"], clang, csegs
        else:
            got = download_slice(url, m["offset"] - 2, m["end"] + 2, d / f"vod{k}.ts")
            if not got:
                continue
            src, seg0 = got
            ss, dur, lang_m = m["offset"] - seg0, m["end"] - m["offset"], lang
            msegs = [dict(start=s["start"] - m["offset"], end=s["end"] - m["offset"], text=s["text"]) for s in segs
                     if s["end"] > m["offset"] and s["start"] < m["end"]]
        msegs = [s for s in msegs if s["end"] > 0 and s["start"] < dur and not AD_RE.search(s["text"])]
        for s in msegs:
            s["start"], s["end"] = max(s["start"], 0), min(s["end"], dur)
        title, subs_text = title_and_subs(msegs, lang_m, m["why"])
        subs = [(s["start"], s["end"], t) for s, t in zip(msegs, subs_text)]
        lay = detect_webcam(ch, src, "1", layouts)
        if montage(src, ss, dur, out, lay, title, subs, d / f"tmp{k}", banner):
            rows.append(f"## {out.name} — {title}\n- таймкод в записи: {fmt(m['offset'])}\n- длительность: {dur:.0f} с\n"
                        f"- почему смешно: {m['why']}\n")
    (outdir / "list.md").write_text(f"# {ch} · {url}\n\n" + "\n".join(rows), encoding="utf-8")
    log(f"  готово: {len(rows)} роликов -> {outdir}")
    if not test:
        DONE.open("a").write(f"{ch}/{vid}\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", help="только этот канал")
    ap.add_argument("-n", type=int, default=8, help="роликов с одного эфира (1-2 на час эфира для длинных)")
    ap.add_argument("--minutes", type=int, help="анализировать только первые N минут записи (для быстрого пробного прогона)")
    ap.add_argument("--banner", help="PNG-баннер рекламодателя: накладывается внизу каждого ролика")
    ap.add_argument("--clips-only", action="store_true", help="быстро: только клипы зрителей, без расшифровки всего эфира")
    ap.add_argument("--test", action="store_true", help="не писать в done.txt")
    a = ap.parse_args()
    check_tools()
    chans = [a.channel] if a.channel else [l.strip() for l in CHANNELS.read_text(encoding="utf-8").splitlines()
                                           if l.strip() and not l.startswith("#")]
    WORK.mkdir(exist_ok=True)
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 12 * 3600:
        sys.exit("Уже идёт другой запуск (work/.lock)")
    LOCK.touch()
    try:
        for ch in chans:
            try:
                process(ch.lower(), a.n, a.test, a.minutes, a.banner, a.clips_only)
            except Exception as e:  # один канал не должен ронять остальные
                log(ch, "ошибка:", repr(e))
    finally:
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
