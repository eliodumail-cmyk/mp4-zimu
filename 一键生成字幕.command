#!/bin/zsh
# 双击运行：输入或拖入视频路径，自动生成中文字幕
cd "$(dirname "$0")" || exit 1
echo "====== MP4 中文字幕生成器 ======"
echo "把视频文件拖到这里，或直接输入路径，然后回车："
read -r video
video="${video#"${video%%[![:space:]]*}"}"
video="${video%"${video##*[![:space:]]}"}"
video="${video//\\ / }"
video="${video#\'}"; video="${video%\'}"
video="${video#\"}"; video="${video%\"}"
if [[ -z "$video" ]]; then
  echo "没有输入文件路径。"; read -r "?按回车退出"; exit 1
fi
.venv/bin/python add_subtitles.py "$video"
echo
read -r "?处理结束，按回车退出"
