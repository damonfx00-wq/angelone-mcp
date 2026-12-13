@echo off
REM NIFTY ORB algo - PAPER mode. Schedule this in Task Scheduler for 09:05 Mon-Fri.
cd /d D:\script\mcp\angelone-mcp
uv run python algo\nifty_orb_algo.py --mode paper --sl mid --tp 6
