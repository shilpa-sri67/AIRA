# AIRA - Advanced Cybernetic AI Voice Assistant

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-green.svg)](https://fastapi.tiangolo.com/)
[![Ollama](https://img.shields.io/badge/Ollama-Local_LLM-purple.svg)](https://ollama.ai/)
[![Whisper](https://img.shields.io/badge/STT-Faster--Whisper-orange.svg)](https://github.com/SYSTRAN/faster-whisper)

**AIRA** is an advanced holographic cybernetic AI voice companion featuring real-time 3D WebGL neural lip-sync, local offline speech recognition powered by OpenAI Faster-Whisper, and ultra-fast sub-second streaming conversational intelligence powered by local LLMs via Ollama.

---

## 🌟 Key Features

* **🎙️ OpenAI Faster-Whisper STT**: High-accuracy, offline local speech-to-text with real-time audio volume monitoring and automatic noise suppression.
* **⚡ Sub-Second Streaming LLM**: Local LLM intelligence (`qwen2.5:0.5b`) with Server-Sent Events (SSE) streaming for instant conversational replies (< 1s turnaround).
* **🤖 3D Holographic Cybernetic Avatar**: Three.js and WebGL shaders rendering cybernetic particle rings, interactive mouse gaze tracking, dynamic blinking, and expressive facial states (`IDLE`, `LISTENING`, `THINKING`, `SPEAKING`).
* **👄 Real-Time Viseme Neural Lip-Sync**: Talking avatar neural lip-sync engine synchronized to speech phonemes and viseme weights (`viseme-model.bin`).
* **🛡️ Self-Healing Architecture**: Zero-failure dynamic fallback brain, automatic port conflict resolution, and self-managed background engine lifecycle.
* **🚀 1-Click Desktop Launch**: Preconfigured batch launchers (`Launch_AIRA.bat`, `start_aira.bat`) that prepare Ollama, start the FastAPI backend, and launch the UI.
* **📂 Restricted Desktop File Actions**: Search, open, and move files only within the AIRA workspace, Desktop, Documents, and Downloads. Deletion requires confirmation and sends files to the Windows Recycle Bin.
* **📝 Notes & File Explorer Commands**: In chat, say “make a note that …”, “search my notes for …”, or “search in File Explorer for …”. Notes are stored in `Documents\JARVIS Notes`; file searches stay inside the allowed folders. AIRA asks before saving notes or moving files, and opens a file only when the search finds one unambiguous match.
* **🧰 Allowlisted App Controls**: Open supported built-in apps and close only applications in AIRA's process allowlist; the dedicated app-close control accepts app names, not arbitrary executable names or process IDs.
* **📚 Local Document Q&A**: Ask questions about PDF, Word (`.docx`), TXT, and Markdown files stored in AIRA Workspace, Desktop, Documents, or Downloads. AIRA creates local embeddings with Ollama and answers with citations; document contents stay on this computer.
* **✅ Local To-Do List**: Add, list, complete, and remove persistent to-do items from Planner or chat. Try “add buy groceries to my to-do list”, “show my to-do list”, or “complete task buy groceries”.
* **🎵 Spotify Playback**: Connect Spotify once, then ask AIRA to play a song or artist; playback is started on an available Spotify device rather than merely opening Spotify.

File search results include Open, Move, and Delete actions. Move destinations are limited to the AIRA workspace, Desktop, Documents, and Downloads. The app allowlist includes Calculator, Notepad, Paint, Task Manager, Chrome, Edge, VS Code, Windows Terminal, Spotify, Clock, Calendar, Microsoft To Do, Sticky Notes, Outlook/Mail, Snipping Tool, Camera, Photos, Microsoft Store, Control Panel, and Settings. ChatGPT opens in a browser, and WhatsApp opens WhatsApp Web. File Explorer can be opened but is intentionally not closable.

* **✉️ Gmail & Google Calendar**: Say “send email”, provide a recipient and message, review the prepared Gmail draft, then confirm. AIRA opens Gmail; with Google connected, confirmation sends through Gmail, and without OAuth you must click Send in Gmail. Sending always requires explicit confirmation in AIRA.

### Configure Google Workspace

1. In Google Cloud Console, enable the **Gmail API** and **Google Calendar API**, and configure the OAuth consent screen. Add your Google account as a test user if the consent screen is in testing mode.
2. Create an OAuth client ID for a **Web application** and add this authorized redirect URI:
   `http://127.0.0.1:8000/api/google/oauth/callback`
3. Save the downloaded client JSON as `google_credentials.json` in the AIRA project folder (`D:\aira v\Aira\google_credentials.json`).
4. Start AIRA, open **Planner → Gmail**, and choose **Connect Google**. Google access and refresh tokens are stored locally in `google_token.json`; both Google JSON files are ignored by Git.

The Gmail inbox is read-only. AIRA creates and updates drafts in Gmail, and sends a draft only after you confirm. If Google is not connected, AIRA opens a prefilled Gmail compose window after confirmation; click Send there, as AIRA cannot verify delivery. Google Calendar changes are written to Google Calendar when connected; existing local calendar events remain available.

### Configure Spotify playback

1. Create an app in the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) and add this exact Redirect URI to the app:
   `http://127.0.0.1:8000/api/spotify/oauth/callback`
2. In AIRA, open **Planner → Spotify**, enter the app's **Client ID**, choose **Connect Spotify**, and approve the requested playback permissions. AIRA uses OAuth PKCE and stores the Client ID and access tokens locally in ignored `spotify_client.json` and `spotify_token.json` files; no Client Secret is required.
3. Keep AIRA running on port 8000, open Spotify and sign in, then choose a song or artist in Planner or ask “play [song or artist] on Spotify”.

Spotify's playback API requires a Premium account and an available, unrestricted Spotify device. If no device is available, open the Spotify desktop or mobile app and try again. AIRA reports setup, account, and device errors instead of claiming playback started.

### Ask questions about local documents

Install the requirements, then download the local embedding model once:

```bash
ollama pull nomic-embed-text
```

In AIRA chat, ask a question such as **“Ask my documents about the project deadline”** or **“What does this PDF say about the warranty?”** AIRA scans only its existing allowed folders, indexes supported documents locally, and cites the matching file and PDF page. The local index is stored in the ignored `aira_document_index.json`; set `AIRA_EMBED_MODEL` to use another Ollama embedding model.

---

## 🏗️ Architecture

```
[ User Microphone ]
       │
       ▼
[ Web Audio PCM (16kHz WAV) ]
       │
       ▼ (POST /api/stt)
[ FastAPI Server (server.py) ] ──► [ Faster-Whisper Engine ] ──► Extracted Query Text
       │
       ▼ (POST /api/chat)
[ Local Ollama (qwen2.5:0.5b) ] ──► Real-Time Token Stream
       │
       ▼ (SSE data: ...)
[ Web UI (AIRA_JARVIS_homepage (3).html) ]
       │
       ├─► [ SpeechSynthesis / Neural TTS ]
       └─► [ Viseme Timeline & 3D WebGL Lip-Sync Mesh ]
```

---

## 📋 Prerequisites

1. **Python 3.10+**: Ensure Python is installed and added to your system PATH.
2. **Ollama**: Download and install from [ollama.ai](https://ollama.ai/).
   * Pull the fast conversational and document embedding models:
     ```bash
     ollama pull qwen2.5:0.5b
     ollama pull nomic-embed-text
     ```

---

## 🚀 Quick Start Guide

### 1. Clone the Repository
```bash
git clone https://github.com/Nithin21-03/Aira.git
cd Aira
```

### 2. Install Dependencies
```bash
pip install -r requirements.txt
```

### 3. Launch AIRA
Double-click **`Launch_AIRA.bat`** (or run via terminal):
```bash
start_aira.bat
```
This script will:
1. Verify Ollama is running and ready.
2. Start the FastAPI backend server on `http://localhost:8000`.
3. Pre-warm the Whisper AI speech model and Ollama LLM into RAM.
4. Launch the AIRA cybernetic holographic interface in your default browser.

---

## ⚙️ Project Structure

```
Aira/
├── AIRA_JARVIS_homepage (3).html # Main 3D WebGL cybernetic interface & client engine
├── index.html                    # Mirror entrypoint for standard web servers
├── server.py                     # FastAPI backend (Whisper STT, Ollama LLM streaming)
├── viseme-model.bin              # Binary tensor weights for real-time avatar lip-sync
├── requirements.txt              # Python package dependencies
├── start_aira.bat                # Workspace launch script with auto-recovery
├── Launch_AIRA.bat               # Desktop launcher script
├── avatars/
│   ├── female.glb                # 3D female cybernetic avatar model
│   ├── male.glb                  # 3D male cybernetic avatar model
│   └── LICENSE                   # Avatar 3D asset license
└── README.md                     # Documentation
```

---

## 🎙️ Voice Interaction Tips

* **Microphone Access**: When opening in Chrome, allow microphone permissions for `http://localhost:8000`.
* **Visual VU Meter**: When you speak, the dialogue bar displays live audio input percentage (e.g. `[🎙️ Volume: 45%]`).
* **Hands-Free Chat**: Speak naturally; AIRA automatically finalizes after 1.2s of silence and transcribes using Faster-Whisper.
* **Text Fallback**: You can also type messages in the input box below the avatar and hit Enter.

---

## 📄 License
This project is licensed under the MIT License - see the LICENSE file for details. Avatar models retain their respective Creative Commons licenses as detailed in `avatars/LICENSE`.
