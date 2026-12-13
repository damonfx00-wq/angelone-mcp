@echo off
title NIFTY live
chcp 65001 >nul
cd /d D:\script\mcp\angelone-mcp
.venv\Scripts\python.exe algo\live_nifty.py %*
pause
