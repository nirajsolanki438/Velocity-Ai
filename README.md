# VELOCITY AI — Local AI Stream Clipping Desktop App

Desktop application built with Electron + React + TypeScript (frontend) and FastAPI + faster-whisper + Ollama (`qwen2.5:7b`) + FFmpeg NVENC (backend).

## Backup Scope

This repository stores all source code, tests, UI assets, Kick streamer overlay PNGs (`backend/assets/kick_layers/`), icons, and dependency manifests.  
Large local binaries and runtime caches (`backend/models/whisper/`, `backend/cache/`, `backend/gameplay_pool/`, `backend/output/`, `tools/ffmpeg/`, `frontend/node_modules/`, `frontend/out/`) are excluded via `.gitignore`.

## Restore on a Fresh Windows PC

1. Install **Python 3.11**, **Node.js**, **Ollama**, and **FFmpeg** (extract FFmpeg into `D:\V AI\tools\ffmpeg\bin\`).
2. Clone this repo into **`D:\V AI`**:
   ```powershell
   git clone https://github.com/nirajsolanki438/Velocity-Ai.git "D:\V AI"
   ```
3. Install Python backend dependencies:
   ```powershell
   cd "D:\V AI"
   pip install -r backend\requirements.txt
   ```
4. Pull the default local LLM model:
   ```powershell
   ollama pull qwen2.5:7b
   ```
5. Install frontend dependencies and build `VELOCITY AI.exe`:
   ```powershell
   cd "D:\V AI\frontend"
   npm install
   npm run package
   ```
6. Run `frontend\out\VELOCITY AI-win32-x64\VELOCITY AI.exe` (or `Start VELOCITY AI.bat`).
