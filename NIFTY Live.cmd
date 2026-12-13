@echo off
title NIFTY Live - price, EMA 5/9 (HLC/3), ADX
chcp 65001 >nul
mode con cols=170 lines=45
cd /d D:\script\mcp\angelone-mcp
.venv\Scripts\python.exe algo\live_nifty.py %*
echo.
pause
