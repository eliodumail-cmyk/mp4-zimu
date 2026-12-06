# MP4 中文字幕助手

给英文或日文语音的视频自动生成中文字幕，默认全部在本机完成，免费、无需 API Key。

- 网页版：上传视频（或粘贴 YouTube / Bilibili 等链接自动下载，可切换 yt-dlp / Lux 引擎，播放列表/频道可弹窗选一个）→ 识别语音 → 翻译润色 → 输出带中文字幕的 MP4
- 也可以上传现成的 SRT 字幕，直接合进视频
- 翻译可选：本地大模型（口语化、能补全断句）、本地机翻模型（快、直译）、免费机翻（MyMemory），
  也可选在线大模型（Gemini、Groq、OpenRouter、智谱、DeepSeek 等，需自备 Key，可选免费额度）

## 环境要求

- macOS（Apple Silicon 已验证）
- Python 3.10+
- ffmpeg：`brew install ffmpeg`
- yt-dlp：随 `requirements.txt` 安装，用于下载在线视频；也可在界面里一键更新
- 可选：Lux（备用下载引擎）：`brew install lux`，界面里可切换引擎
- 可选：本地大模型翻译需要 [Ollama](https://ollama.com) 和 qwen3 模型

## 安装

```bash
cd mp4-zh-sub
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

语音模型不用手动下载：第一次识别时会自动从魔搭（ModelScope，国内可直连）下载到
`~/.cache/mp4-zh-sub/models/`。英语默认 `small.en`（约 467MB）；日语默认 `large-v3-turbo`
（约 1.6GB，准确率最好），也可选多语言 `small`（约 500MB）。

## 使用：网页版（推荐）

双击 **启动字幕助手.command**，或在终端运行：

```bash
.venv/bin/python webapp.py
```

浏览器会自动打开 http://127.0.0.1:8765 。

1. 选择模式：**自动生成中文字幕**，或 **我已有字幕（SRT）**
2. 拖入视频（或选「粘贴视频链接」贴入 YouTube / Bilibili 等地址；SRT 模式再拖入字幕文件）
3. 选择字幕方式（软字幕 / 烧录进画面）和翻译引擎，点「开始处理」
4. 处理中可看到实时详情：当前识别到的英文句子、翻译出的中文
5. 完成后显示本次处理耗时，并自动保存到视频所在文件夹（见下）

其他参数：

```bash
.venv/bin/python webapp.py --port 8765   # 指定端口
.venv/bin/python webapp.py --no-browser  # 不自动打开浏览器
```

### 关于「自动保存到原视频文件夹」

首次勾选时浏览器会让你选一次文件夹（选原视频所在的那个），之后处理完会自动写入
`原文件名.zh.mp4`（以及 `.zh.srt`）。该能力依赖 Chrome / Edge 的文件夹授权，
Safari 不支持时会退回到自动触发浏览器下载。

### 在线视频链接（YouTube / Bilibili 等）

在「自动生成中文字幕」模式里选「粘贴视频链接」，贴入地址后点开始，服务端会下载视频，
再走同一套识别、翻译流程，输出文件按视频标题命名。

下载引擎可选：

- **yt-dlp（默认）**：网站覆盖最广（数千个），支持 Chrome 登录状态和多视频选择
- **Lux（备用）**：[Lux](https://github.com/iawia002/lux) 对部分国内站点（抖音、快手、西瓜等）
  更稳，适合 yt-dlp 解析不了的链接；需要先安装：`brew install lux`。
  它不读取 Chrome 登录状态，也不支持多视频列表选择，请尽量使用单视频链接。

如果两个引擎都不支持，可以先用浏览器扩展（例如 Video DownloadHelper）在页面上找到
视频直链（.m3u8 / .mp4），把直链粘贴进来，yt-dlp 同样能下载。

使用 yt-dlp 时，如果链接是播放列表、频道或合集（一个页面里有多个视频），会弹窗列出视频，
选择一个再处理：

- 列表会显示视频标题、上传者、时长（最多列出前 30 个）
- 点「获取详情」可再加载每个视频的清晰度和预计文件大小（需要逐个查询，稍慢）
- 直播 / 首播暂无时长信息，下载行为取决于网站

其他说明：

- **YouTube 提示人机验证**：先在 Chrome 浏览器里打开 youtube.com 并登录账号，
  再回到页面勾选「使用 Chrome 登录状态」重试（只读取本机 Chrome 的登录数据，不会上传）。
- **yt-dlp 经常更新，网站改版后旧版本可能下载失败**：链接框下方会显示当前版本，
  点「检查更新」即可在后台自动升级，无需重启服务；有任务正在处理时会提示稍后再更新。
- 下载后需要 ffmpeg 合并音视频（安装步骤里已包含）。

### 任务规则

- 同一时间只处理一个任务，其余排队
- **提交新任务会取消前面所有还没跑完的任务**
- 完全相同（同一视频 + 同一字幕 + 同一参数）的重复提交会直接复用正在跑的任务
- 同一视频的识别结果会缓存，再次翻译不用重新识别

## 使用：命令行

```bash
.venv/bin/python add_subtitles.py video.mp4            # 生成 video.zh.srt 和软字幕 video.zh.mp4
.venv/bin/python add_subtitles.py video.mp4 --burn     # 字幕烧录进画面
.venv/bin/python add_subtitles.py video.mp4 --srt-only # 只输出 srt
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--language en` | 视频语言：`en` 英语（默认）、`ja` 日语 |
| `--model small.en` | 识别模型：英语 `base.en` 快、`small.en` 默认、`medium.en` 更准但很慢；日语默认 `large-v3-turbo` |
| `--translator llm` | 本地大模型翻译（默认） |
| `--translator online` | 在线大模型（OpenAI 兼容接口），需配 Key，见下文 |
| `--translator nmt` | 本地机翻模型 opus-mt-en-zh：快、直译，无口语润色 |
| `--translator free` | MyMemory 免费机翻 |
| `--llm-model qwen3:8b` | 本地大模型名称，可选 `qwen3:4b`（快）、`qwen3:14b`（更自然但慢） |
| `--online-base-url` | 在线接口地址，默认智谱 `https://open.bigmodel.cn/api/paas/v4` |
| `--online-model` | 在线模型名称，默认 `glm-4-flash` |
| `--online-api-key` | 在线大模型 API Key，也可用环境变量 `ONLINE_LLM_API_KEY` |
| `--email you@example.com` | 免费机翻模式填邮箱可提高每日额度 |
| `--burn` | 烧录硬字幕（重新编码，较慢） |
| `--srt-only` | 只生成 SRT，不生成视频 |
| `-o out.mp4` | 指定输出路径 |

也可以双击 **一键生成字幕.command**，按提示拖入视频路径。

## 日语视频

网页版把「视频语言」选为**日语**，识别模型会自动切到 `large-v3-turbo`（首次下载约 1.6GB）；
翻译引擎用「在线大模型」（Gemini 等）或「本地大模型」都可以，「快速机翻（本地）」只支持英语。
命令行示例：

```bash
.venv/bin/python add_subtitles.py video.mp4 --language ja \
  --translator online --online-model gemini-3.5-flash \
  --online-api-key "$ONLINE_LLM_API_KEY"
```

## 本地大模型翻译

先确保 Ollama 在运行：

```bash
ollama serve
ollama pull qwen3:8b    # 已安装可跳过
```

服务不可用时会报「本地大模型服务未启动」。模型会在内存中保持 30 分钟（`keep_alive`），
连续处理时后续任务更快。

## 在线大模型翻译

网页里选「在线大模型」，或在命令行加 `--translator online`。走 OpenAI 兼容的
`/chat/completions` 接口，内置预设：

| 服务商 | 接口地址 | 模型 | 备注 |
| --- | --- | --- | --- |
| 智谱 | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash` | 国内，注册即可用，GLM-4-Flash 免费 |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` | 国内，质量高，按量付费（很便宜） |
| Google Gemini | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-3.5-flash` | 国外，免费额度大，中文质量最好 |
| Groq | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` | 国外，免费额度大 |
| OpenRouter | `https://openrouter.ai/api/v1` | `deepseek/deepseek-chat-v3.1:free` | 国外，有免费模型（带 `:free` 后缀） |
| 硅基流动 | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-7B-Instruct` | 国内，部分模型免费 |
| 通义千问 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` | 国内，新用户有免费额度 |

### 如何获取 API Key

- **智谱**：打开 https://open.bigmodel.cn 注册 → 控制台 → API Keys → 创建。
- **DeepSeek**：打开 https://platform.deepseek.com 注册并少量充值 → API Keys → 创建。
- **Google Gemini**：打开 https://aistudio.google.com/apikey → 用 Google 账号登录 → Create API key。
  免费额度按天重置；需要能访问 Google 的网络。
- **Groq**：打开 https://console.groq.com/keys → 注册（可用 Google 或 GitHub 登录）→ Create API Key。
- **OpenRouter**：打开 https://openrouter.ai/keys → 登录 → Create Key。免费模型以官网列表为准
  （名字一般以 `:free` 结尾）；不充值每天约 50 次免费请求，累计充值 $10 后每天约 1000 次。
- **硅基流动**：打开 https://cloud.siliconflow.cn → API 密钥。
- **通义千问**：打开 https://bailian.console.aliyun.com → API-KEY 管理。

模型名称如果报「模型不存在」，去对应官网的模型列表换一个当前可用的名字即可。

Key 只保存在本机浏览器（localStorage）或命令行环境变量里，不会上传到别处；
只有选择该模式时，英文字幕文本才会发送给对应的服务商。选「自定义」可填任意
OpenAI 兼容地址（如本地 LM Studio、vLLM）。

## 文件说明

| 路径 | 内容 |
| --- | --- |
| `webapp.py` | Flask 网页服务：上传、排队、进度、下载 |
| `add_subtitles.py` | 核心流程：提音轨、识别、分句、翻译、写 SRT、合成视频；也提供命令行 |
| `web/index.html` | 网页界面 |
| `jobs/` | 每个任务的临时文件（自动清理 3 天前的） |
| `cache/transcripts/` | 语音识别结果缓存 |
| `~/.cache/mp4-zh-sub/models/` | faster-whisper 语音模型 |
| `server.log` | 网页服务日志 |

输出命名：`原名.zh.mp4`（带中文字幕的视频）、`原名.zh.srt`（字幕）。

## 隐私说明

- 语音识别、本地大模型翻译、视频合成本机完成，视频不会上传
- 勾选「使用 Chrome 登录状态」时，只在本机读取 Chrome 中 youtube.com 的登录数据交给
  yt-dlp 使用，不会发送到别处
- 只有选择「免费机翻」时，英文字幕文本会发送给 MyMemory；选择「在线大模型」时，
  文本会发送给你填写的那个服务商（视频文件始终不上传）

## 常见问题

**处理很慢，或者中途卡住？**
长视频识别和翻译本身就需要时间；另外 Mac 合盖/睡眠会冻结进程，处理期间请保持唤醒。

本地大模型翻译按 20 行一批处理，一批约 1 分钟（换 Qwen3 4B 可快接近一倍，但译文会稍直白）；
两三千行字幕的长视频大约需要 1.5~2 小时。本地机翻模型则快得多，M2 上实测 60 行约 7 秒，
整部片子几分钟即可译完，代价是直译、专有名词偶有偏差（如把 Tianxia 译成“天霞”）。
在线大模型（Gemini 等）每批 100 行，一部 2200 行的片子约 23 次请求、15 分钟左右完成。
进度按批更新，界面上的“已用时”会持续走动，说明任务还在正常处理。识别结果有缓存，
同一个视频重新提交不会重复识别；翻译进度也会落盘，中断后重提可接着翻。

**端口被占用？**
默认 8765。双击启动脚本时如果助手已经在运行，会自动打开浏览器（不会报错）；
需要重启时，先在终端执行 `lsof -ti tcp:8765 | xargs kill` 结束旧进程。也可以用 `--port` 换端口。

**首次使用识别很慢？**
第一次会自动下载语音模型（small.en 约 467MB），之后不再下载。

**想换更准的模型？**
网页里选 `medium.en`（约 1.5GB，首次需下载，速度明显更慢），或在命令行用 `--model medium.en`。

**免费机翻报错或额度用完？**
MyMemory 匿名约 5000 字符/天，填邮箱可到约 5 万字符/天；或者改用本地大模型翻译。
