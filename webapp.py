#!/usr/bin/env python3
"""本地网页版：上传 MP4 自动生成中文字幕，或上传 SRT 直接合成。"""

import argparse
import hashlib
import json
import queue
import re
import shutil
import subprocess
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


def process(job):
    jid = job["id"]
    d = job["dir"]
    try:
        check_cancel(jid)
        started = time.time()
        set_job(jid, status="running", progress=2, step="准备中...",
                started_at=started, log=[], asr="")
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
    return jsonify(version=2, translators=["llm", "online", "nmt", "free"])


@app.post("/api/convert")
def convert():
    video = request.files.get("video")
    if not video or not video.filename:
        return jsonify(error="请选择视频文件"), 400
    suffix = Path(video.filename).suffix.lower()
    if suffix not in {".mp4", ".mov", ".m4v"}:
        return jsonify(error="目前支持 MP4 / MOV 格式的视频"), 400

    mode = request.form.get("mode", "auto")
    if mode not in {"auto", "srt"}:
        return jsonify(error="未知的处理模式"), 400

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
    video.save(d / "input.mp4")

    text = ""
    if mode == "srt":
        text = decode_srt(srt_file.read())
        (d / "subtitle.srt").write_text(text, encoding="utf-8")

    burn = request.form.get("burn") in {"1", "on", "true"}
    vhash = file_sha256(d / "input.mp4")
    key = f"{vhash}:{mode}:{language}:{model}:{translator}:{int(burn)}"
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
        "stem": safe_stem(video.filename),
        "out_name": safe_stem(video.filename) + ".zh.mp4",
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    cleanup_old_jobs()
    url = f"http://127.0.0.1:{args.port}"
    print(f"MP4 中文字幕助手已启动: {url}")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=args.port, threaded=True)


if __name__ == "__main__":
    main()
