#!/bin/zsh
# 双击启动网页版字幕助手（默认端口 8765，自动打开浏览器）
cd "$(dirname "$0")" || exit 1
.venv/bin/python webapp.py
echo
read -r "?字幕助手已退出，按回车关闭窗口"
