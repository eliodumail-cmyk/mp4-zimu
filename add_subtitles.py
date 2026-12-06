#!/usr/bin/env python3
"""给英文语音的 MP4 自动生成中文字幕（本地识别 + 免费翻译）。

用法:
  python add_subtitles.py input.mp4            # 输出 input.zh.srt 和带软字幕的 input.zh.mp4
  python add_subtitles.py input.mp4 --burn     # 中文字幕烧录进画面
  python add_subtitles.py input.mp4 --srt-only # 只输出 srt
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

OLLAMA_URL = "http://127.0.0.1:11434"
LLM_DEFAULT_MODEL = "qwen3:8b"
LLM_CHUNK = 20

ONLINE_DEFAULT_BASE = "https://open.bigmodel.cn/api/paas/v4"
ONLINE_DEFAULT_MODEL = "glm-4-flash"
ONLINE_CHUNK = 100

NMT_REPO = "Helsinki-NLP/opus-mt-en-zh"
NMT_FILES = {"config.json", "pytorch_model.bin", "source.spm", "target.spm",
             "vocab.json", "tokenizer_config.json", "generation_config.json"}
NMT_BATCH = 16

LLM_SYSTEM_PROMPT = (
    "你是资深影视字幕译者，负责把英文字幕翻译并润色成地道的中文口语字幕。要求：\n"
    "1. 以中国人的说话习惯表达，自然口语化，可少量使用常见网络用语或俏皮表达，但不要滥用梗、不要浮夸；\n"
    "2. 结合上下文，把断裂、口语化、听不完整的话补全成通顺句子，但不要虚构原文没有的关键信息"
    "（人名、数字、事实必须忠实原文）；\n"
    "3. 每条字幕简洁，一般不超过 20 个汉字，宁精勿长；\n"
    "4. 输入是一批带行号的英文字幕，有的行只是半句甚至一个词，必须逐行单独翻译，"
    "严格保持行数和顺序，不得与相邻行合并或拆分；\n"
    "5. 只输出 JSON 数组，长度必须与输入行数完全一致，例如 [\"第一行译文\",\"第二行译文\"]，"
    "不要输出行号、对象或任何解释。"
)

LLM_SYSTEM_PROMPT_JA = (
    "你是资深影视字幕译者，负责把日文字幕翻译并润色成地道的中文口语字幕。要求：\n"
    "1. 以中国人的说话习惯表达，自然口语化，可少量使用常见网络用语或俏皮表达，但不要滥用梗、不要浮夸；\n"
    "2. 结合上下文，把断裂、口语化、听不完整的话补全成通顺句子，但不要虚构原文没有的关键信息"
    "（人名、数字、事实必须忠实原文）；\n"
    "3. 每条字幕简洁，一般不超过 20 个汉字，宁精勿长；\n"
    "4. 输入是一批带行号的日文字幕，有的行只是半句甚至一个词，必须逐行单独翻译，"
    "严格保持行数和顺序，不得与相邻行合并或拆分；\n"
    "5. 只输出 JSON 数组，长度必须与输入行数完全一致，例如 [\"第一行译文\",\"第二行译文\"]，"
    "不要输出行号、对象或任何解释。"
)

LANG_LABELS = {"en": "英文", "ja": "日文"}


def _system_prompt(language):
    return LLM_SYSTEM_PROMPT_JA if language == "ja" else LLM_SYSTEM_PROMPT

MODELSCOPE_REPOS = {
    "tiny.en": "Systran/faster-whisper-tiny.en",
    "tiny": "Systran/faster-whisper-tiny",
    "base.en": "Systran/faster-whisper-base.en",
    "base": "Systran/faster-whisper-base",
    "small.en": "Systran/faster-whisper-small.en",
    "small": "Systran/faster-whisper-small",
    "medium.en": "Systran/faster-whisper-medium.en",
    "medium": "Systran/faster-whisper-medium",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
}
MODEL_FILES = {"config.json", "model.bin", "tokenizer.json",
               "vocabulary.txt", "vocabulary.json", "preprocessor_config.json"}

DEVNULL = subprocess.DEVNULL
MAX_LINE_WORDS = 14
MAX_LINE_SECONDS = 7.0


def log(msg):
    print(msg, flush=True)


def extract_audio(video, wav_out):
    subprocess.run(
        ["ffmpeg", "-y", "-i", video, "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", wav_out],
        check=True, stdout=DEVNULL, stderr=DEVNULL,
    )


def download_model(model_name):
    """从魔搭（国内直连）下载并缓存 faster-whisper 模型，返回本地目录。"""
    repo = MODELSCOPE_REPOS.get(model_name)
    if not repo:
        return model_name  # 本地路径或 HuggingFace 模型 id，交给 faster-whisper 处理
    dest = Path.home() / ".cache" / "mp4-zh-sub" / "models" / repo
    if (dest / "model.bin").exists() and (dest / "config.json").exists():
        return str(dest)

    log(f"从魔搭下载模型 {repo}（仅首次，约数百 MB）...")
    resp = requests.get(
        f"https://modelscope.cn/api/v1/models/{repo}/repo/files",
        params={"Revision": "master", "Root": ""}, timeout=20,
    )
    resp.raise_for_status()
    files = [f for f in resp.json()["Data"]["Files"] if f["Name"] in MODEL_FILES]
    if not files:
        sys.exit("魔搭上未找到模型文件，请检查网络或指定本地模型路径。")
    dest.mkdir(parents=True, exist_ok=True)
    for f in files:
        url = f"https://modelscope.cn/models/{repo}/resolve/master/{f['Name']}"
        target = dest / f["Name"]
        part = target.with_suffix(target.suffix + ".part")
        total = f.get("Size") or 0
        done = part.stat().st_size if part.exists() else 0
        if total and done == total:
            part.rename(target)
            continue
        if total and done > total:
            part.unlink()
            done = 0
        headers = {"Range": f"bytes={done}-"} if done else {}
        with requests.get(url, stream=True, timeout=60, headers=headers) as r:
            if done and r.status_code == 206:
                mode = "ab"
            elif r.status_code == 200:
                mode = "wb"
                done = 0
            else:
                r.raise_for_status()
                raise RuntimeError(f"下载失败: HTTP {r.status_code}")
            last_shown = int(done * 100 / total) if total else -1
            with open(part, mode) as fp:
                for chunk in r.iter_content(chunk_size=1 << 20):
                    fp.write(chunk)
                    done += len(chunk)
                    if total:
                        pct = int(done * 100 / total)
                        if pct >= last_shown + 10:
                            last_shown = pct
                            log(f"      {f['Name']}: {pct}%")
        part.rename(target)
    return str(dest)


def transcribe(wav, model_name, device="auto", compute_type="auto", on_segment=None,
               language="en"):
    from faster_whisper import WhisperModel

    path = download_model(model_name)
    log(f"[1/3] 加载语音模型 {model_name}...")
    model = WhisperModel(path, device=device, compute_type=compute_type)
    log(f"[1/3] 识别{LANG_LABELS.get(language, language)}语音中...")
    segments, _ = model.transcribe(
        wav, language=language, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 300},
        word_timestamps=True,
    )
    result = []
    for seg in segments:
        result.append(seg)
        if on_segment:
            on_segment(seg)
    return result


JA_MAX_LINE_CHARS = 24


def build_lines(segments, language="en"):
    """按标点/长度/时长把单词切成分行自然、时间准确的字幕行。"""
    if language == "ja":
        return _build_lines_ja(segments)
    lines = []
    for seg in segments:
        words = list(seg.words or [])
        if not words:
            lines.append((seg.start, seg.end, seg.text.strip()))
            continue
        cur, cur_start, cur_end = [], None, None
        for w in words:
            if cur_start is None:
                cur_start = w.start
            cur.append(w.word)
            cur_end = w.end
            text = "".join(cur).strip()
            ends_sentence = text[-1:] in ".?!"
            too_long = len(cur) >= MAX_LINE_WORDS or (cur_end - cur_start) >= MAX_LINE_SECONDS
            ends_clause = text[-1:] in ",;" and len(cur) >= 6
            if ends_sentence or too_long or ends_clause:
                lines.append((cur_start, cur_end, text))
                cur, cur_start, cur_end = [], None, None
        if cur:
            lines.append((cur_start, cur_end, "".join(cur).strip()))
    return [(s, e, t) for s, e, t in lines if t]


def _build_lines_ja(segments):
    lines = []
    for seg in segments:
        words = list(seg.words or [])
        if not words:
            lines.append((seg.start, seg.end, seg.text.strip()))
            continue
        cur, cur_start, cur_end = [], None, None
        for w in words:
            if cur_start is None:
                cur_start = w.start
            cur.append(w.word)
            cur_end = w.end
            text = "".join(cur).strip()
            ends_sentence = text[-1:] in "。！？!?"
            too_long = len(text) >= JA_MAX_LINE_CHARS or (cur_end - cur_start) >= MAX_LINE_SECONDS
            ends_clause = text[-1:] in "、," and len(text) >= 14
            if ends_sentence or too_long or ends_clause:
                lines.append((cur_start, cur_end, text))
                cur, cur_start, cur_end = [], None, None
        if cur:
            lines.append((cur_start, cur_end, "".join(cur).strip()))
    return [(s, e, t) for s, e, t in lines if t]


def fmt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def translate(text, email, retries=4, source="en"):
    params = {"q": text, "langpair": f"{source}|zh-CN"}
    if email:
        params["de"] = email
    for attempt in range(retries):
        try:
            r = requests.get(
                "https://api.mymemory.translated.net/get",
                params=params, timeout=20,
            )
            r.raise_for_status()
            data = r.json()
            result = data.get("responseData", {}).get("translatedText", "")
            if not result or "MYMEMORY WARNING" in result:
                raise RuntimeError(result or "空翻译结果")
            if data.get("responseStatus") not in (200, "200"):
                raise RuntimeError(f"接口返回: {data.get('responseDetails')}")
            return result
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(2.0 * (attempt + 1))


def translate_lines(lines, email=None, on_progress=None, source="en"):
    log(f"[2/3] 翻译 {len(lines)} 行字幕（MyMemory 免费接口）...")
    if not email:
        log("      提示：免费额度约 5000 字符/天，加 --email 可提到约 5 万字符/天")
    out = []
    for i, (start, end, text) in enumerate(lines, 1):
        zh = translate(text, email, source=source)
        out.append((start, end, zh))
        if on_progress:
            on_progress(i, len(lines), text, zh)
        if i % 10 == 0 or i == len(lines):
            log(f"      已翻译 {i}/{len(lines)}")
        time.sleep(0.2)
    return out


def download_nmt_model():
    dest = Path.home() / ".cache" / "mp4-zh-sub" / "models" / NMT_REPO
    if (dest / "pytorch_model.bin").exists() and (dest / "config.json").exists():
        return str(dest)

    log(f"从魔搭下载机翻模型 {NMT_REPO}（仅首次，约 300MB）...")
    resp = requests.get(
        f"https://modelscope.cn/api/v1/models/{NMT_REPO}/repo/files",
        params={"Revision": "master", "Root": ""}, timeout=20,
    )
    resp.raise_for_status()
    files = [f for f in resp.json()["Data"]["Files"] if f["Name"] in NMT_FILES]
    if not files:
        sys.exit("魔搭上未找到机翻模型文件，请检查网络。")
    dest.mkdir(parents=True, exist_ok=True)
    for f in files:
        url = f"https://modelscope.cn/models/{NMT_REPO}/resolve/master/{f['Name']}"
        target = dest / f["Name"]
        if target.exists() and target.stat().st_size:
            continue
        part = target.with_suffix(target.suffix + ".part")
        total = f.get("Size") or 0
        done = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={done}-"} if done else {}
        with requests.get(url, stream=True, timeout=60, headers=headers) as r:
            if done and r.status_code == 206:
                mode = "ab"
            elif r.status_code == 200:
                mode = "wb"
                done = 0
            else:
                r.raise_for_status()
                raise RuntimeError(f"下载失败: HTTP {r.status_code}")
            with open(part, mode) as fp:
                for chunk in r.iter_content(chunk_size=1 << 20):
                    fp.write(chunk)
        part.rename(target)
    return str(dest)


def nmt_translate_lines(lines, on_progress=None, resume_path=None):
    import torch
    from transformers import MarianMTModel, MarianTokenizer

    log(f"[2/3] 本地机翻模型翻译（{NMT_REPO}）...")
    path = download_nmt_model()
    tok = MarianTokenizer.from_pretrained(path)
    model = MarianMTModel.from_pretrained(path)
    model.eval()

    texts = [t for _, _, t in lines]
    total = len(texts)
    zh_map = _load_progress(resume_path)
    for start in range(0, total, NMT_BATCH):
        end = min(start + NMT_BATCH, total)
        todo = [i for i in range(start, end) if i not in zh_map]
        if todo:
            enc = tok([texts[i] for i in todo], return_tensors="pt",
                      padding=True, truncation=True, max_length=256)
            with torch.inference_mode():
                gen = model.generate(**enc, max_length=512, num_beams=2)
            for i, zh in zip(todo, tok.batch_decode(gen, skip_special_tokens=True)):
                zh_map[i] = _clean_zh(zh)
        for i in range(start, end):
            if on_progress:
                on_progress(i + 1, total, texts[i], zh_map[i])
        _save_progress(resume_path, zh_map)
        log(f"      已处理 {end}/{total} 行")
    return [(s, e, zh_map.get(i, "")) for i, (s, e, _) in enumerate(lines)]


def write_srt(lines, path):
    with open(path, "w", encoding="utf-8") as f:
        for i, (start, end, text) in enumerate(lines, 1):
            f.write(f"{i}\n{fmt_time(start)} --> {fmt_time(end)}\n{text}\n\n")


def ollama_available():
    try:
        requests.get(OLLAMA_URL + "/api/tags", timeout=3)
        return True
    except requests.RequestException:
        return False


def _ollama_chat(model, user_text, system=LLM_SYSTEM_PROMPT):
    resp = requests.post(
        OLLAMA_URL + "/api/chat",
        json={
            "model": model,
            "stream": False,
            "keep_alive": "30m",
            "think": False,
            "format": "json",
            "options": {"temperature": 0.3, "num_ctx": 8192, "num_predict": 1500},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_text},
            ],
        },
        timeout=300,
    )
    resp.raise_for_status()
    return resp.json()["message"]["content"]


def _online_chat(base_url, api_key, model, user_text, system=LLM_SYSTEM_PROMPT):
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": model,
            "temperature": 0.3,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_text},
            ],
        },
        timeout=180,
    )
    if resp.status_code == 429 or resp.status_code >= 500:
        raise requests.RequestException(
            f"在线接口返回 {resp.status_code}：{resp.text[:200]}")
    if resp.status_code != 200:
        raise RuntimeError(f"在线接口返回 {resp.status_code}：{resp.text[:200]}")
    return resp.json()["choices"][0]["message"]["content"]


def _clean_zh(text):
    text = re.sub(r"\s+", " ", str(text)).strip()
    text = text.strip("\"'“”「」")
    text = re.sub(r"^(译文|字幕)[:：]\s*", "", text)
    return text


def _parse_array_output(content, source):
    content = content.strip()
    content = re.sub(r"```(?:json)?", "", content).replace("```", "").strip()
    content = re.sub(r"^.*?</think>", "", content, flags=re.S).strip()
    data = json.loads(content)
    if isinstance(data, dict):
        for key in ("lines", "translations", "result", "zh"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            vals = list(data.values())
            if vals and all(isinstance(v, str) for v in vals):
                data = vals
    if not isinstance(data, list):
        raise ValueError("模型输出不是数组")
    out = []
    for idx, item in enumerate(data):
        if isinstance(item, str):
            zh = item
        elif isinstance(item, dict):
            zh = ""
            for key in ("zh", "t", "text", "translation", "中文"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    zh = val
                    break
            if not zh:
                en = item.get("en")
                # 兼容模型把译文写进 en 字段的情况，但不能是原文照抄
                if (isinstance(en, str) and 0 <= idx < len(source)
                        and en.strip() and en.strip() != source[idx].strip()):
                    zh = en
        else:
            zh = ""
        out.append(_clean_zh(zh))
    return out


def _build_llm_prompt(texts, start, end, lang="en"):
    label = LANG_LABELS.get(lang, lang)
    prev_ctx = "\n".join(texts[max(0, start - 3):start]) or "（无）"
    next_ctx = "\n".join(texts[end:end + 3]) or "（无）"
    numbered = "\n".join(f"{i - start + 1}. {texts[i]}" for i in range(start, end))
    return (
        f"上下文（仅供理解，不要翻译）：\n上一段：{prev_ctx}\n下一段：{next_ctx}\n\n"
        f"请逐行翻译下面 {end - start} 行{label}字幕（行号仅用于对应，不要出现在译文里）：\n"
        f"{numbered}\n\n"
        f"只输出一个 JSON 数组，共 {end - start} 项，每项是这一行的中文译文，"
        "顺序与输入一致，例如 [\"第一行译文\",\"第二行译文\"]。不要输出行号、对象或解释。"
    )


def _load_progress(path):
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text())
        return {int(k): v for k, v in data.items() if isinstance(v, str) and v}
    except (OSError, ValueError, TypeError):
        return {}


def _save_progress(path, zh_map):
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({str(k): v for k, v in zh_map.items()},
                              ensure_ascii=False))
    tmp.replace(p)


def llm_translate_lines(lines, model=LLM_DEFAULT_MODEL, on_progress=None,
                        chat=None, label="本地大模型", resume_path=None,
                        chunk=None, source_lang="en"):
    chunk = chunk or LLM_CHUNK
    system = _system_prompt(source_lang)
    if chat is None:
        if not ollama_available():
            raise RuntimeError(
                "本地大模型服务未启动：请先在终端运行 ollama serve，"
                "或改用免费机翻（--translator free）"
            )
        chat = lambda text: _ollama_chat(model, text, system)
    log(f"[2/3] {label}翻译润色（{model}）...")
    texts = [t for _, _, t in lines]
    total = len(lines)
    zh_map = _load_progress(resume_path)
    if zh_map:
        log(f"      发现翻译进度 {len(zh_map)}/{total} 行，继续翻译")
    for start in range(0, total, chunk):
        end = min(start + chunk, total)
        if all(i in zh_map for i in range(start, end)):
            continue
        if on_progress:
            on_progress(start + 1, total, texts[start], "")
        chunk_zh = []
        for _ in range(2):
            try:
                chunk_zh = _parse_array_output(
                    chat(_build_llm_prompt(texts, start, end, source_lang)),
                    texts[start:end],
                )
            except (ValueError, KeyError, IndexError, TypeError,
                    requests.RequestException):
                chunk_zh = []
            if len(chunk_zh) >= end - start and all(chunk_zh[:end - start]):
                break
            chunk_zh = []
        for i in range(start, end):
            if i in zh_map:
                continue
            pos = i - start
            zh = chunk_zh[pos] if pos < len(chunk_zh) else ""
            if not zh:
                try:
                    zh = translate(texts[i], None, source=source_lang)
                except Exception:
                    zh = ""
            zh_map[i] = zh
            if on_progress:
                on_progress(i + 1, total, texts[i], zh)
        _save_progress(resume_path, zh_map)
        log(f"      已处理 {end}/{total} 行")
    return [(s, e, zh_map.get(i, "")) for i, (s, e, _) in enumerate(lines)]


def online_llm_translate_lines(lines, base_url, api_key, model=ONLINE_DEFAULT_MODEL,
                               on_progress=None, resume_path=None, source_lang="en"):
    if not base_url or not api_key:
        raise RuntimeError("在线大模型需要填写接口地址和 API Key")
    system = _system_prompt(source_lang)
    return llm_translate_lines(
        lines, model=model, on_progress=on_progress, label="在线大模型",
        chat=lambda text: _online_chat(base_url, api_key, model, text, system),
        resume_path=resume_path, chunk=ONLINE_CHUNK, source_lang=source_lang,
    )


def remux_soft(video, srt, out):
    subprocess.run(
        ["ffmpeg", "-y", "-i", video, "-i", srt,
         "-map", "0", "-map", "1", "-c", "copy", "-c:s", "mov_text",
         "-metadata:s:s:0", "language=chi", "-metadata:s:s:0", "title=中文",
         out],
        check=True, stdout=DEVNULL, stderr=DEVNULL,
    )


def burn_hard(video, srt, out):
    style = "FontName=PingFang SC,FontSize=18,Outline=1,Shadow=0,MarginV=22"
    srt_escaped = str(srt).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    subprocess.run(
        ["ffmpeg", "-y", "-i", video,
         "-vf", f"subtitles={srt_escaped}:force_style='{style}'",
         "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
         "-c:a", "copy", out],
        check=True, stdout=DEVNULL, stderr=DEVNULL,
    )


def main():
    ap = argparse.ArgumentParser(description="给英文/日文 MP4 自动生成中文字幕")
    ap.add_argument("video", help="输入 MP4 文件")
    ap.add_argument("-o", "--output", help="输出 MP4 路径")
    ap.add_argument("--language", choices=["en", "ja"], default="en",
                    help="视频语言：en=英语（默认），ja=日语")
    ap.add_argument("--model", default=None,
                    help="Whisper 模型：英语默认 small.en，日语默认 large-v3-turbo；"
                         "多语言可选 small / medium / large-v3 / large-v3-turbo")
    ap.add_argument("--email", help="可用邮箱，提高 MyMemory 免费翻译额度")
    ap.add_argument("--translator", choices=["llm", "free", "nmt", "online"], default="llm",
                    help="llm=本地大模型翻译润色（默认），online=在线大模型（OpenAI 兼容接口），"
                         "free=MyMemory 免费机翻，nmt=本地机翻模型（快、直译）")
    ap.add_argument("--llm-model", default=LLM_DEFAULT_MODEL,
                    help=f"本地大模型名称，默认 {LLM_DEFAULT_MODEL}")
    ap.add_argument("--online-base-url", default=ONLINE_DEFAULT_BASE,
                    help=f"在线大模型接口地址（OpenAI 兼容），默认 {ONLINE_DEFAULT_BASE}")
    ap.add_argument("--online-model", default=ONLINE_DEFAULT_MODEL,
                    help=f"在线模型名称，默认 {ONLINE_DEFAULT_MODEL}")
    ap.add_argument("--online-api-key", default=os.environ.get("ONLINE_LLM_API_KEY", ""),
                    help="在线大模型 API Key，也可用环境变量 ONLINE_LLM_API_KEY")
    ap.add_argument("--device", default="auto", help="auto / cpu / mps（M 芯片可试 mps）")
    ap.add_argument("--compute-type", default="auto", help="auto / int8 / float16 等")
    ap.add_argument("--burn", action="store_true", help="烧录硬字幕（重新编码，较慢）")
    ap.add_argument("--srt-only", action="store_true", help="只生成 srt 字幕文件")
    args = ap.parse_args()

    video = Path(args.video).resolve()
    if not video.exists():
        sys.exit(f"文件不存在: {video}")
    model = args.model or ("large-v3-turbo" if args.language == "ja" else "small.en")
    srt = video.with_suffix(".zh.srt")
    out = Path(args.output).resolve() if args.output else video.with_suffix(".zh.mp4")

    with tempfile.TemporaryDirectory() as tmp:
        wav = str(Path(tmp) / "audio.wav")
        log("提取音轨...")
        extract_audio(str(video), wav)
        segments = transcribe(wav, model, args.device, args.compute_type,
                              language=args.language)

    lines = build_lines(segments, args.language)
    if not lines:
        sys.exit("没有识别到语音内容。")
    if args.translator == "llm":
        lines = llm_translate_lines(lines, args.llm_model,
                                    source_lang=args.language)
    elif args.translator == "nmt":
        if args.language == "ja":
            sys.exit("本地机翻模型只支持英语视频，日语请用 llm 或 online 翻译。")
        lines = nmt_translate_lines(lines)
    elif args.translator == "online":
        lines = online_llm_translate_lines(
            lines, args.online_base_url, args.online_api_key, args.online_model,
            source_lang=args.language)
    else:
        lines = translate_lines(lines, args.email, source=args.language)
    write_srt(lines, srt)
    log(f"[3/3] 字幕已写入 {srt}")
    if args.srt_only:
        return
    if args.burn:
        log("烧录中文字幕（重新编码，耗时较长）...")
        burn_hard(str(video), srt, str(out))
    else:
        log("封装软字幕 MP4（不重新编码）...")
        remux_soft(str(video), str(srt), str(out))
    log(f"完成: {out}")


if __name__ == "__main__":
    main()
