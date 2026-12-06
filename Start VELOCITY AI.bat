@echo off
title VELOCITY AI Launcher

REM Start Ollama if not already running
tasklist /FI "IMAGENAME eq ollama.exe" 2>NUL | find /I "ollama.exe" >NUL
if errorlevel 1 (
    start "" /B "C:\Users\NIRAJ SOLANKI\AppData\Local\Programs\Ollama\ollama.exe" serve
    timeout /t 3 /nobreak >NUL
)

REM Start Backend on port 8000 if not already listening
netstat -ano | findstr ":8000 " | findstr "LISTENING" >NUL
if errorlevel 1 (
    start "VELOCITY AI Backend" cmd /k "cd /d D:\V AI && set PATH=D:\V AI\tools\ffmpeg\bin;%PATH% && "C:\Users\NIRAJ SOLANKI\AppData\Local\Programs\Python\Python311\python.exe" -m uvicorn backend.main:app --host 127.0.0.1 --port 8000"
    timeout /t 3 /nobreak >NUL
)

REM Launch Desktop App (Electron + Vite)
cd /d "D:\V AI\frontend"
npm start
