@echo off
REM VELOCITY AI Backend Startup Script
REM Run this from D:\V AI\backend

set PYTHONPATH=D:\V AI\backend
set PATH=D:\V AI\tools\ffmpeg\bin;%PATH%

echo Starting VELOCITY AI Backend...
echo Python: D:\Users\NIRAJ SOLANKI\AppData\Local\Programs\Python\Python311\python.exe
echo FFmpeg: D:\V AI\tools\ffmpeg\bin\ffmpeg.exe

"C:\Users\NIRAJ SOLANKI\AppData\Local\Programs\Python\Python311\python.exe" -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
