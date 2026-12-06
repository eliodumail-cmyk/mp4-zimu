#!/usr/bin/env python3
"""本地网页版：上传 MP4 自动生成中文字幕，或上传 SRT 直接合成。"""

import argparse
import hashlib
import json
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_file

import add_subtitles as core

BASE = Path(__file__).resolve().parent
JOBS_DIR = BASE / "jobs"
JOBS_DIR.mkdir(exist_ok=True)

app = Flask(__name__, static_folder=None)

jobs = {}
jobs_lock = threading.Lock()
task_queue = queue.Queue()

MODELS = {"base.en", "small.en", "medium.en",
          "small", "medium", "large-v3", "large-v3-turbo"}
LLM_MODELS = {"qwen3:4b", "qwen3:8b", "qwen3:14b"}


class CancelRequested(Exception):
    pass

CACHE_DIR = BASE / "cache" / "transcripts"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
TR_CACHE_DIR = BASE / "cache" / "translations"
TR_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def set_job(job_id, **kw):
    with jobs_lock:
        jobs[job_id].update(kw)


def get_job(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return None
        out = dict(job)
        out["log"] = list(job.get("log", []))
        out.pop("online_api_key", None)
        return out


LOG_MAX = 40


def add_log(job_id, en, zh=""):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        entries = job.setdefault("log", [])
        if entries and entries[-1]["en"] == en and not entries[-1]["zh"]:
            entries[-1]["zh"] = zh
        else:
            entries.append({"en": en, "zh": zh})
            del entries[:-LOG_MAX]


def is_cancelled(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        return bool(job and job.get("cancel"))


def check_cancel(job_id):
    if is_cancelled(job_id):
        raise CancelRequested()


def video_duration(path):
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            text=True, timeout=20,
        )
        return float(out.strip())
    except Exception:
        return 0.0


def decode_srt(raw):
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


_ytdlp_ver = {"value": None}


def ytdlp_current_version():
    if _ytdlp_ver["value"]:
        return _ytdlp_ver["value"]
    try:
        out = subprocess.check_output(
            [sys.executable, "-m", "yt_dlp", "--version"],
            text=True, timeout=30, stderr=subprocess.DEVNULL,
        ).strip()
        _ytdlp_ver["value"] = out or None
    except (subprocess.SubprocessError, OSError):
        _ytdlp_ver["value"] = None
    return _ytdlp_ver["value"]


def _ytdlp_js_args():
    deno = shutil.which("deno")
    if not deno and Path("/opt/homebrew/bin/deno").exists():
        deno = "/opt/homebrew/bin/deno"
    if deno:
        return ["--js-runtimes", f"deno:{deno}"]
    for cand in (shutil.which("node"), "/opt/homebrew/bin/node", "/usr/local/bin/node"):
        if not cand or not Path(cand).exists():
            continue
        try:
            ver = subprocess.check_output([cand, "--version"], text=True, timeout=5).strip()
            if int(ver.lstrip("v").split(".")[0]) >= 22:
                return ["--js-runtimes", f"node:{cand}"]
        except (subprocess.SubprocessError, OSError, ValueError):
            continue
    return []


YTDLP_HINTS = [
    ("Sign in to confirm", "YouTube 要求人机验证：请先在 Chrome 中打开 youtube.com 并登录账号，"
                           "然后勾选「使用 Chrome 登录状态」再试。"),
    ("could not find chrome cookies database", "没有找到 Chrome 的登录数据："
                                               "请先用 Chrome 打开 youtube.com 并登录一次。"),
    ("No video formats found", "没能获取视频格式：请确认链接可正常播放；"
                               "YouTube 请先在 Chrome 登录后再试。"),
]


YTDLP_SELECTOR = "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b"


def _ytdlp_cmd(browser_cookies=False):
    cmd = [sys.executable, "-m", "yt_dlp", "-4", "--no-playlist", "--no-color",
           "--remote-components", "ejs:github",
           "--socket-timeout", "20", "--retries", "3"]
    cmd += _ytdlp_js_args()
    if browser_cookies:
        cmd += ["--cookies-from-browser", "chrome"]
    return cmd


def _ytdlp_hint(detail, fallback):
    for kw, hint in YTDLP_HINTS:
        if kw in detail:
            return hint
    return f"{fallback}：{detail[:300]}"


def ytdlp_probe(url, browser_cookies=False, limit=30):
    cmd = _ytdlp_cmd(browser_cookies) + [
        "--flat-playlist", "--skip-download", "--dump-json", "--no-warnings",
        "--playlist-end", str(limit), url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise RuntimeError("解析链接超时，请稍后重试")
    if proc.returncode != 0:
        detail = " ".join((proc.stderr or proc.stdout or "").strip().splitlines()[-3:])
        raise RuntimeError(_ytdlp_hint(detail, "链接解析失败"))
    entries = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            info = json.loads(line)
        except ValueError:
            continue
        entry_url = info.get("url") or info.get("webpage_url") or None
        if entry_url and not re.match(r"^https?://", entry_url):
            entry_url = None
        entries.append({
            "index": len(entries) + 1,
            "title": info.get("title") or info.get("id") or "未命名视频",
            "duration": info.get("duration"),
            "uploader": info.get("uploader") or info.get("channel") or "",
            "url": entry_url,
        })
    if not entries:
        raise RuntimeError("没有解析到视频，链接可能无效或需要登录")
    return entries


def _estimate_size(info):
    fmts = info.get("formats") or []

    def sz(f):
        return f.get("filesize") or f.get("filesize_approx") or 0

    video = [f for f in fmts if f.get("vcodec") not in (None, "none")]
    audio = [f for f in fmts
             if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")]
    if video and audio:
        v = max(video, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
        a = max(audio, key=lambda f: (f.get("abr") or 0, f.get("tbr") or 0))
        if sz(v) and sz(a):
            return sz(v) + sz(a)
    combined = [f for f in fmts
                if f.get("acodec") not in (None, "none") and f.get("vcodec") not in (None, "none")]
    pool = combined or video
    if pool:
        best = max(pool, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
        return sz(best) or None
    return None


def ytdlp_video_info(url, browser_cookies=False, playlist_item=0):
    cmd = _ytdlp_cmd(browser_cookies) + [
        "--skip-download", "--dump-single-json", "--no-warnings",
    ]
    if playlist_item:
        cmd += ["--playlist-items", str(playlist_item)]
    cmd.append(url)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise RuntimeError("获取详情超时，请稍后重试")
    if proc.returncode != 0:
        detail = " ".join((proc.stderr or proc.stdout or "").strip().splitlines()[-3:])
        raise RuntimeError(_ytdlp_hint(detail, "获取视频信息失败"))
    try:
        info = json.loads(proc.stdout)
    except ValueError:
        info = None
    if not isinstance(info, dict) or info.get("_type") == "playlist":
        raise RuntimeError("获取视频信息失败")
    return {
        "title": info.get("title") or "",
        "resolution": info.get("resolution") or "",
        "size": _estimate_size(info),
        "duration": info.get("duration"),
    }


def ytdlp_download(job_id, url, d, browser_cookies=False, playlist_item=0):
    cmd = _ytdlp_cmd(browser_cookies) + [
        "--newline",
        "-f", YTDLP_SELECTOR,
        "--merge-output-format", "mp4",
        "--write-info-json",
        "-o", str(d / "input.%(ext)s"),
    ]
    if playlist_item:
        cmd += ["--playlist-items", str(playlist_item)]
    cmd.append(url)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    last = ""
    errors = []
    try:
        for line in proc.stdout:
            check_cancel(job_id)
            line = line.strip()
            if not line:
                continue
            last = line
            if "ERROR" in line:
                errors.append(line)
            m = re.search(r"\[download\]\s+([\d.]+)%", line)
            if m:
                pct = float(m.group(1))
                set_job(job_id, progress=2 + 6 * pct / 100,
                        step=f"下载视频中... {pct:.1f}%")
            elif line.startswith("[Merger]") or "Merging formats" in line:
                set_job(job_id, progress=8, step="下载完成，合并音视频...")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    if proc.returncode != 0:
        detail = " ".join(errors[-2:]) or last
        raise RuntimeError(_ytdlp_hint(detail, "视频下载失败"))


def lux_bin():
    found = shutil.which("lux")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/lux", "/usr/local/bin/lux"):
        if Path(candidate).exists():
            return candidate
    return None


def _lux_hint(detail):
    low = detail.lower()
    if "unsupported url" in low or "no extractor" in low or "not supported" in low:
        return "Lux 不支持这个链接，请换回 yt-dlp 引擎再试"
    return f"Lux 下载失败：{detail[:300]}"


def lux_download(job_id, url, d):
    exe = lux_bin()
    if not exe:
        raise RuntimeError("Lux 引擎未安装：在终端运行 brew install lux 后重试")
    cmd = [exe, "-o", str(d), "-O", "input", url]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    last = ""
    errors = []
    title = None
    try:
        for line in proc.stdout:
            check_cancel(job_id)
            line = line.strip()
            if not line:
                continue
            last = line
            m = re.match(r"Title:\s*(.+?)\s*$", line)
            if m and not title:
                title = m.group(1)
            if "error" in line.lower():
                errors.append(line)
            pcts = re.findall(r"([\d.]+)%", line)
            if pcts:
                pct = float(pcts[-1])
                set_job(job_id, progress=2 + 6 * pct / 100,
                        step=f"下载视频中（Lux）... {pct:.1f}%")
            elif "Merging video parts" in line:
                set_job(job_id, progress=8, step="下载完成，合并音视频...")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    if proc.returncode != 0:
        detail = " ".join(errors[-2:]) or last
        raise RuntimeError(_lux_hint(detail))
    return title


def process(job):
    jid = job["id"]
    d = job["dir"]
    try:
        check_cancel(jid)
        started = time.time()
        set_job(jid, status="running", progress=2, step="准备中...",
                started_at=started, log=[], asr="")
        if job.get("url"):
            engine = job.get("engine") or "ytdlp"
            check_cancel(jid)
            if engine == "lux":
                set_job(jid, progress=2, step="连接视频网站，使用 Lux 下载...")
                lux_title = lux_download(jid, job["url"], d)
            else:
                set_job(jid, progress=2, step="连接视频网站，获取视频信息...")
                ytdlp_download(jid, job["url"], d,
                               browser_cookies=bool(job.get("chrome_cookies")),
                               playlist_item=job.get("playlist_item") or 0)
                lux_title = None
            check_cancel(jid)
            mp4 = d / "input.mp4"
            if not mp4.exists():
                vids = [p for p in d.glob("input.*")
                        if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov",
                                                ".flv", ".ts", ".m4v")]
                if not vids:
                    raise RuntimeError("下载完成但没有找到视频文件")
                try:
                    subprocess.run(
                        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(vids[0]),
                         "-c", "copy", "-movflags", "+faststart", str(mp4)],
                        check=True, timeout=600)
                except subprocess.CalledProcessError:
                    raise RuntimeError("下载的视频格式无法转换为 MP4，请换回 yt-dlp 引擎试试")
                vids[0].unlink(missing_ok=True)
            title = lux_title or "video"
            try:
                title = json.loads((d / "input.info.json").read_text()).get("title") or title
            except (OSError, ValueError):
                pass
            job["stem"] = safe_stem(title)
            job["out_name"] = job["stem"] + ".zh.mp4"
            job["vhash"] = file_sha256(mp4)
        if job["mode"] == "srt":
            srt = d / "subtitle.srt"
            set_job(jid, progress=35, step="字幕已就绪，合成视频中...")
        else:
            lang = job["language"]
            cache_name = f"{job['vhash']}_{job['model']}.json"
            if lang != "en":
                cache_name = f"{job['vhash']}_{job['model']}_{lang}.json"
            cache_file = CACHE_DIR / cache_name
            if cache_file.exists():
                lines = [(s, e, t) for s, e, t in json.loads(cache_file.read_text())]
                set_job(jid, progress=55,
                        step=f"复用上次的识别结果（{len(lines)} 行），跳过识别")
            else:
                wav = d / "audio.wav"
                core.extract_audio(str(d / "input.mp4"), str(wav))
                duration = video_duration(str(d / "input.mp4"))
                lang_label = core.LANG_LABELS.get(lang, lang)
                set_job(jid, progress=8, step=f"加载语音模型并识别{lang_label}...")

                def on_seg(seg):
                    check_cancel(jid)
                    ratio = min(seg.end / duration, 1.0) if duration else 0
                    done = min(seg.end, duration) if duration else seg.end
                    set_job(
                        jid, progress=8 + 52 * ratio, asr=seg.text.strip(),
                        step=f"识别{lang_label}语音... {int(done)} / {int(duration)} 秒",
                    )

                segs = core.transcribe(str(wav), job["model"], language=lang,
                                       on_segment=on_seg)
                check_cancel(jid)
                lines = core.build_lines(segs, lang)
                if not lines:
                    raise RuntimeError("没有识别到语音内容，请确认视频里有英文语音。")
                set_job(jid, asr="")
                cache_file.write_text(json.dumps([[s, e, t] for s, e, t in lines]))

            def on_tr(i, n, en, zh):
                check_cancel(jid)
                set_job(jid, progress=60 + 34 * i / n, asr="",
                        step=f"翻译成中文... {i}/{n} 行")
                add_log(jid, en, zh)

            tr_ident = "|".join((job["language"],
                                 job.get("llm_model") or "",
                                 job.get("online_base_url") or "",
                                 job.get("online_model") or ""))
            tr_hash = hashlib.sha256(tr_ident.encode()).hexdigest()[:12]
            tr_path = str(TR_CACHE_DIR / f"{job['vhash']}_{job['translator']}_{tr_hash}.json")

            if job["translator"] == "llm":
                def on_llm(i, n, en, zh):
                    check_cancel(jid)
                    set_job(jid, progress=60 + 34 * i / n, asr="",
                            step=f"本地大模型润色中... {i}/{n} 行")
                    add_log(jid, en, zh)

                lines = core.llm_translate_lines(lines, job["llm_model"],
                                                 on_progress=on_llm,
                                                 resume_path=tr_path,
                                                 source_lang=job["language"])
            elif job["translator"] == "online":
                def on_online(i, n, en, zh):
                    check_cancel(jid)
                    set_job(jid, progress=60 + 34 * i / n, asr="",
                            step=f"在线大模型翻译中... {i}/{n} 行")
                    add_log(jid, en, zh)

                lines = core.online_llm_translate_lines(
                    lines, job["online_base_url"], job["online_api_key"],
                    job["online_model"], on_progress=on_online,
                    resume_path=tr_path, source_lang=job["language"])
            elif job["translator"] == "nmt":
                if job["language"] == "ja":
                    raise RuntimeError("快速机翻（本地）只支持英语视频，日语请用其他翻译引擎")
                lines = core.nmt_translate_lines(lines, on_progress=on_tr,
                                                 resume_path=tr_path)
            else:
                lines = core.translate_lines(lines, job["email"],
                                             on_progress=on_tr,
                                             source=job["language"])
            check_cancel(jid)
            srt = d / "subtitle.srt"
            core.write_srt(lines, str(srt))

        check_cancel(jid)
        set_job(jid, progress=96, step="生成视频文件...")
        out = d / job["out_name"]
        if job["burn"]:
            core.burn_hard(str(d / "input.mp4"), str(srt), str(out))
        else:
            core.remux_soft(str(d / "input.mp4"), str(srt), str(out))

        files = [{
            "name": job["out_name"],
            "download": job["stem"] + ".zh.mp4",
            "label": "下载带中文字幕的视频",
        }]
        if job["mode"] == "auto":
            files.append({
                "name": "subtitle.srt",
                "download": job["stem"] + ".zh.srt",
                "label": "下载中文字幕 SRT",
            })
        set_job(jid, status="done", progress=100, step="完成",
                files=files, asr="",
                elapsed=round(time.time() - started, 1))
    except CancelRequested:
        set_job(jid, status="cancelled", progress=0,
                step="已取消：有新任务提交，或手动取消")
    except Exception as exc:
        set_job(jid, status="error", step=str(exc), progress=0)


def worker_loop():
    while True:
        job = task_queue.get()
        try:
            current = get_job(job["id"])
            if current and current["status"] != "cancelled":
                process(job)
        finally:
            task_queue.task_done()


threading.Thread(target=worker_loop, daemon=True).start()


def cleanup_old_jobs(days=3):
    cutoff = time.time() - days * 86400
    for p in JOBS_DIR.iterdir():
        try:
            if p.is_dir() and p.stat().st_mtime < cutoff:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass
    for p in TR_CACHE_DIR.iterdir():
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


def safe_stem(filename):
    stem = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", Path(filename).stem).strip(" .")
    return (stem or "video")[:60]


@app.get("/")
def index():
    return send_file(BASE / "web" / "index.html")


@app.get("/api/meta")
def meta():
    return jsonify(version=3, translators=["llm", "online", "nmt", "free"],
                   url_source=True, ytdlp=ytdlp_current_version(),
                   engines=[
                       {"id": "ytdlp", "name": "yt-dlp", "available": True},
                       {"id": "lux", "name": "Lux", "available": bool(lux_bin())},
                   ])


@app.get("/api/ytdlp")
def ytdlp_info():
    return jsonify(version=ytdlp_current_version())


@app.post("/api/ytdlp/update")
def ytdlp_update():
    with jobs_lock:
        busy = any(j["status"] in ("queued", "running") for j in jobs.values())
    if busy:
        return jsonify(error="有任务正在处理，请等任务结束后再更新"), 409
    before = ytdlp_current_version()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade",
             "--disable-pip-version-check", "--no-input", "yt-dlp"],
            capture_output=True, text=True, timeout=240,
        )
    except subprocess.TimeoutExpired:
        return jsonify(error="更新超时，请检查网络后重试"), 504
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        return jsonify(error="更新失败：" + " / ".join(tail)[-300:]), 502
    _ytdlp_ver["value"] = None
    after = ytdlp_current_version()
    return jsonify(version=after, before=before,
                   updated=bool(after and after != before))


@app.post("/api/probe")
def probe_url():
    url = (request.form.get("url") or "").strip()
    if not re.match(r"^https?://", url) or len(url) > 500:
        return jsonify(error="视频链接需要以 http:// 或 https:// 开头"), 400
    browser_cookies = request.form.get("chrome_cookies") in {"1", "on", "true"}
    try:
        entries = ytdlp_probe(url, browser_cookies=browser_cookies)
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 502
    return jsonify(entries=entries)


@app.post("/api/video-info")
def video_info():
    url = (request.form.get("url") or "").strip()
    if not re.match(r"^https?://", url) or len(url) > 500:
        return jsonify(error="链接无效"), 400
    browser_cookies = request.form.get("chrome_cookies") in {"1", "on", "true"}
    try:
        item = int(request.form.get("playlist_item") or 0)
    except ValueError:
        item = 0
    try:
        return jsonify(ytdlp_video_info(url, browser_cookies=browser_cookies,
                                        playlist_item=item))
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 502


@app.post("/api/convert")
def convert():
    source = request.form.get("source", "file")
    if source not in {"file", "url"}:
        return jsonify(error="未知的视频来源"), 400

    mode = request.form.get("mode", "auto")
    if mode not in {"auto", "srt"}:
        return jsonify(error="未知的处理模式"), 400
    if source == "url" and mode == "srt":
        return jsonify(error="已有字幕模式仅支持本地视频"), 400

    video = request.files.get("video")
    url = (request.form.get("url") or "").strip()
    if source == "url":
        if not re.match(r"^https?://", url) or len(url) > 500:
            return jsonify(error="视频链接需要以 http:// 或 https:// 开头"), 400
    else:
        if not video or not video.filename:
            return jsonify(error="请选择视频文件"), 400
        suffix = Path(video.filename).suffix.lower()
        if suffix not in {".mp4", ".mov", ".m4v"}:
            return jsonify(error="目前支持 MP4 / MOV 格式的视频"), 400

    chrome_cookies = request.form.get("chrome_cookies") in {"1", "on", "true"}
    engine = (request.form.get("engine") or "ytdlp").strip()
    if engine not in {"ytdlp", "lux"}:
        engine = "ytdlp"
    if source == "url" and engine == "lux" and not lux_bin():
        return jsonify(error="Lux 引擎未安装：在终端运行 brew install lux 后重试"), 400
    playlist_item = 0
    if source == "url":
        try:
            playlist_item = int(request.form.get("playlist_item") or 0)
        except ValueError:
            playlist_item = 0
        if playlist_item < 0 or playlist_item > 1000:
            playlist_item = 0

    srt_file = request.files.get("srt")
    if mode == "srt" and (not srt_file or not srt_file.filename):
        return jsonify(error="请上传 SRT 字幕文件"), 400
    if mode == "srt" and Path(srt_file.filename).suffix.lower() not in {".srt", ".vtt"}:
        return jsonify(error="字幕文件需要是 .srt 格式"), 400

    email = (request.form.get("email") or "").strip()
    email = email if "@" in email and len(email) <= 120 else None
    language = request.form.get("language", "en")
    if language not in {"en", "ja"}:
        language = "en"
    default_model = "large-v3-turbo" if language == "ja" else "small.en"
    model = request.form.get("model", default_model)
    if model not in MODELS or (language == "ja" and model.endswith(".en")):
        model = default_model
    translator = request.form.get("translator", "llm")
    if translator not in {"llm", "free", "nmt", "online"}:
        translator = "llm"
    if language == "ja" and translator == "nmt":
        return jsonify(error="快速机翻（本地）只支持英语视频，日语请换用其他翻译引擎"), 400
    llm_model = request.form.get("llm_model", core.LLM_DEFAULT_MODEL)
    if llm_model not in LLM_MODELS:
        llm_model = core.LLM_DEFAULT_MODEL
    online_base_url = (request.form.get("online_base_url") or "").strip()
    online_model = (request.form.get("online_model") or "").strip()
    online_api_key = (request.form.get("online_api_key") or "").strip()
    if translator == "online":
        if not online_api_key:
            return jsonify(error="在线大模型模式需要填写 API Key"), 400
        if not re.match(r"^https?://", online_base_url):
            return jsonify(error="在线大模型接口地址需要以 http:// 或 https:// 开头"), 400
        if not online_model:
            return jsonify(error="在线大模型模式需要填写模型名称"), 400
        if len(online_api_key) > 500 or len(online_base_url) > 300:
            return jsonify(error="在线大模型参数过长"), 400

    jid = uuid.uuid4().hex[:12]
    d = JOBS_DIR / jid
    d.mkdir(parents=True)
    if source == "url":
        vhash = "u" + hashlib.sha256(f"{url}#{playlist_item}".encode()).hexdigest()[:31]
    else:
        video.save(d / "input.mp4")
        vhash = file_sha256(d / "input.mp4")

    text = ""
    if mode == "srt":
        text = decode_srt(srt_file.read())
        (d / "subtitle.srt").write_text(text, encoding="utf-8")

    burn = request.form.get("burn") in {"1", "on", "true"}
    key = f"{vhash}:{mode}:{language}:{model}:{translator}:{int(burn)}"
    if source == "url":
        key += f":{engine}"
    if translator == "online":
        key += f":{online_base_url}:{online_model}"
    if mode == "srt":
        key += ":" + hashlib.sha256(text.encode()).hexdigest()[:16]
    with jobs_lock:
        for other_id, other in jobs.items():
            if other.get("key") == key and other["status"] in ("queued", "running"):
                shutil.rmtree(d, ignore_errors=True)
                return jsonify(job_id=other_id, deduped=True)

    with jobs_lock:
        for other in jobs.values():
            if other["status"] == "queued":
                other.update(status="cancelled", progress=0,
                             step="已取消：有更新的任务提交")
            elif other["status"] == "running":
                other["cancel"] = True
                other["step"] = "正在停止，准备处理新任务..."

    stem = safe_stem(video.filename) if source == "file" else "video"
    job = {
        "id": jid,
        "dir": d,
        "mode": mode,
        "burn": burn,
        "email": email,
        "language": language,
        "model": model,
        "translator": translator,
        "llm_model": llm_model,
        "online_base_url": online_base_url,
        "online_model": online_model,
        "online_api_key": online_api_key,
        "vhash": vhash,
        "key": key,
        "url": url or None,
        "engine": engine,
        "chrome_cookies": chrome_cookies,
        "playlist_item": playlist_item,
        "stem": stem,
        "out_name": stem + ".zh.mp4",
    }
    with jobs_lock:
        jobs[jid] = {"status": "queued", "step": "排队中，马上开始...",
                     "progress": 0, "files": [], "key": key, "vhash": vhash}
    task_queue.put(job)
    return jsonify(job_id=jid)


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    job = get_job(job_id)
    if not job:
        return jsonify(error="任务不存在"), 404
    if job["status"] == "queued":
        ahead = 0
        with jobs_lock:
            for other_id, other in jobs.items():
                if other_id == job_id:
                    break
                if other["status"] in ("queued", "running"):
                    ahead += 1
        job["step"] = f"排队中，前面还有 {ahead} 个任务" if ahead else "马上开始..."
    return jsonify(job)


@app.get("/files/<job_id>/<name>")
def download(job_id, name):
    if Path(name).name != name:
        abort(404)
    d = JOBS_DIR / job_id
    p = d / name
    if not p.is_file():
        abort(404)
    download_name = request.args.get("download") or name
    download_name = Path(download_name).name or name
    return send_file(p, as_attachment=True, download_name=download_name)


def _port_open(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    url = f"http://127.0.0.1:{args.port}"
    if _port_open(args.port):
        print(f"字幕助手已经在运行：{url}")
        if not args.no_browser:
            webbrowser.open(url)
        return
    cleanup_old_jobs()
    print(f"MP4 中文字幕助手已启动: {url}")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=args.port, threaded=True)


if __name__ == "__main__":
    main()
