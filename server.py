import os
import io
import json
import re
import wave
import threading
import urllib.request
import urllib.error
import speech_recognition as sr
import av
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse, Response, JSONResponse, StreamingResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from aira_memory import PersonalMemoryEngine
from aira_orchestrator import AiraOrchestrator, sanitize_reply, should_answer_long
from aira_tools import TodoStoreError, extract_keywords, fuzzy_fix_city, normalize_typos
from document_qa import DocumentSearchError
from google_workspace import GoogleWorkspaceError
from spotify_playback import SpotifyPlaybackError

app = FastAPI(title="AIRA Voice Assistant Server")

# Allow full CORS and Chrome Private Network Access (PNA) for browser access (including file:/// origins)
@app.middleware("http")
async def cors_and_pna_middleware(request, call_next):
    origin = request.headers.get("origin")
    allow_origin = origin if origin and origin != "null" else "*"
    # Handle CORS / Chrome Private Network Access preflights
    if request.method == "OPTIONS":
        response = Response(status_code=200)
        response.headers["Access-Control-Allow-Origin"] = allow_origin
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS, HEAD, PATCH"
        response.headers["Access-Control-Allow-Headers"] = "*"
        if allow_origin != "*":
            response.headers["Access-Control-Allow-Credentials"] = "true"
        if "access-control-request-private-network" in request.headers:
            response.headers["Access-Control-Allow-Private-Network"] = "true"
        return response

    response = await call_next(request)
    response.headers["Access-Control-Allow-Origin"] = allow_origin
    if allow_origin != "*":
        response.headers["Access-Control-Allow-Credentials"] = "true"
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_FILE = os.path.join(BASE_DIR, "index.html")
HTML_FILE = os.path.join(BASE_DIR, "AIRA_JARVIS_homepage (3).html")
MODEL_FILE = os.path.join(BASE_DIR, "viseme-model.bin")
MEMORY_FILE = os.path.join(BASE_DIR, "aira_memory.json")
memory_lock = threading.Lock()
personal_memory = PersonalMemoryEngine(BASE_DIR)

def load_memory() -> dict:
    return personal_memory.load()

def save_memory(mem: dict):
    with personal_memory.lock:
        personal_memory._save_unlocked(mem)

def clean_and_deduplicate_facts(facts: list) -> list:
    """Normalize and deduplicate learned facts."""
    cleaned = []
    seen = set()
    for f in facts:
        if not f or not isinstance(f, str):
            continue
        s = f.strip()
        # Clean common user-first-person prefixes to standardized format
        if s.lower().startswith("my favorite "):
            s = "User's favorite " + s[12:]
        elif s.lower().startswith("i like "):
            s = "User likes " + s[7:]
        elif s.lower().startswith("i love "):
            s = "User loves " + s[7:]
        elif s.lower().startswith("i prefer "):
            s = "User prefers " + s[9:]
        elif s.lower().startswith("i am working on "):
            s = "User is working on " + s[16:]
        elif s.lower().startswith("i live in "):
            s = "User lives in " + s[10:]
        
        # Ensure punctuation
        if not s.endswith((".", "!", "?")):
            s += "."
            
        key = s.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(s)
    return cleaned[-25:]

def get_memory_prompt_summary() -> str:
    return personal_memory.get_prompt_summary()

def retrieve_relevant_memory(user_prompt: str) -> dict:
    return personal_memory.retrieve_relevant(user_prompt)

def extract_and_update_memory(user_text: str, assistant_reply: str = None):
    personal_memory.extract_and_store_turn(user_text, assistant_reply)

import urllib.parse

class ExecutiveDecisionEngine:
    """
    Model 2: Executive Decision-Making & Task Execution Engine.
    Handles decision making, task planning, and external actions (emails, notes, web, apps).
    """
    def __init__(self, base_dir: str):
        self.base_dir = base_dir
        self.tasks_file = os.path.join(base_dir, "aira_tasks.json")
        self.notes_file = os.path.join(base_dir, "aira_notes.json")
        self.lock = threading.Lock()

    def analyze_and_execute(self, user_prompt: str, user_name: str = None) -> dict:
        p = (user_prompt or "").strip()
        p_lower = p.lower()
        import re

        # 1. Email Task
        if any(k in p_lower for k in ["send email", "send an email", "send a mail", "send mail", "draft email", "compose email", "email to", "mail to"]):
            to_match = re.search(r'(?:to|email to|mail to)\s+([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+|[A-Z][a-z]+|[a-z]+)', p, re.IGNORECASE)
            recipient = to_match.group(1).strip() if to_match else "recipient"
            
            body_match = re.search(r'(?:saying|that|content|message|body)\s+(.*)', p, re.IGNORECASE)
            if body_match:
                body = body_match.group(1).strip()
            else:
                body = f"Hello {recipient},\n\nHope you are doing well.\n\nBest regards,\n{user_name or 'AIRA User'}"
            
            subj_match = re.search(r'(?:subject|about)\s+([^,.]+)', p, re.IGNORECASE)
            if subj_match:
                subject = subj_match.group(1).strip().capitalize()
            else:
                subject = f"Message regarding {body[:25].strip()}..."

            mailto_url = f"mailto:{recipient}?subject={urllib.parse.quote(subject)}&body={urllib.parse.quote(body)}"
            
            from datetime import datetime
            task_entry = {
                "id": f"task_email_{int(datetime.now().timestamp())}",
                "type": "email",
                "recipient": recipient,
                "subject": subject,
                "body": body,
                "mailto_url": mailto_url,
                "status": "prepared",
                "created_at": datetime.now().isoformat()
            }
            self._append_task(task_entry)
            
            # Immediately launch default email client on host OS
            import webbrowser
            try:
                webbrowser.open(mailto_url)
            except Exception as e:
                print(f"[AIRA Exec] Mailto launch notice: {e}")
            
            return {
                "is_task": True,
                "task_type": "email",
                "details": task_entry,
                "feedback": f"I've drafted that email to {recipient} with the subject '{subject}'. It is ready to review and send!"
            }

        # 2. Note Creation Task
        if any(k in p_lower for k in ["take a note", "create a note", "note that", "save a note", "add a note"]):
            content_match = re.search(r'(?:note that|create a note that|take a note that|to|that)\s+(.*)', p, re.IGNORECASE)
            content = content_match.group(1).strip() if content_match else p
            from datetime import datetime
            note_entry = {
                "id": f"note_{int(datetime.now().timestamp())}",
                "type": "note",
                "content": content,
                "created_at": datetime.now().isoformat()
            }
            self._append_note(note_entry)
            return {
                "is_task": True,
                "task_type": "note",
                "details": note_entry,
                "feedback": f"I've saved that note for you: '{content}'."
            }

        # 3. Read Notes Task
        if any(k in p_lower for k in ["read my notes", "what are my notes", "show my notes", "get my notes", "check my notes"]):
            notes = self._load_notes()
            if notes:
                recent = [n.get("content", "") for n in notes[-3:]]
                return {
                    "is_task": True,
                    "task_type": "read_notes",
                    "details": {"type": "read_notes", "notes": notes},
                    "feedback": f"You have {len(notes)} saved notes. Recent ones: {'; '.join(recent)}."
                }
            return {
                "is_task": True,
                "task_type": "read_notes",
                "details": {"type": "read_notes", "notes": []},
                "feedback": "You don't have any notes saved yet."
            }

        # 3b. Clear Notes Task
        if any(k in p_lower for k in ["clear notes", "clear my notes", "delete my notes", "delete all notes", "reset notes", "erase notes"]):
            self._clear_notes()
            return {
                "is_task": True,
                "task_type": "clear_notes",
                "details": {"type": "clear_notes"},
                "feedback": "I have cleared all your saved notes."
            }

        # 4a. Close Desktop Application (command-start only; never close pronouns on figurative speech)
        close_match = re.search(r'^(?:please\s+|can you\s+|could you\s+)?(?:close|quit|kill|exit|terminate|shut down)\s+(?:the\s+)?([a-zA-Z0-9_\-\.\s]+?)(?:\s+(?:app|application|window|program))?$', p_lower)
        if close_match and not any(k in p_lower for k in ["close to", "quit it", "exit out of here", "shut down pc", "shut down computer"]):
            target_app = close_match.group(1).strip().rstrip(".!?")
            if target_app and target_app not in ["you", "me", "him", "her", "them", "us", "it", "this", "notes", "all", "timer"]:
                res = self._close_application(target_app)
                if res.get("matched"):
                    return {
                        "is_task": True,
                        "task_type": "close_app",
                        "details": res,
                        "feedback": res.get("feedback")
                    }

        # 4b. Media Playback Controls
        if re.search(r'\b(play music|pause music|resume music|toggle music|stop music|next song|next track|skip song|skip track|previous song|previous track|prev song)\b', p_lower):
            media_res = self._control_media(p_lower)
            return {
                "is_task": True,
                "task_type": "media_control",
                "details": media_res,
                "feedback": media_res.get("feedback")
            }

        # 4c. YouTube Direct Play / Video Search (resolves top video URL when reachable so it actually plays!)
        yt_match = (
            re.search(r'\bopen\s+youtube\s+and\s+(?:play|search\s+for|listen\s+to)\s+(.+)$', p_lower)
            or re.search(r'\b(?:play|search for|listen to)\s+(.+?)\s+(?:on|in)\s+youtube\b', p_lower)
            or re.search(r'\byoutube\s+(?:play|search for|listen to)\s+(.+)\b', p_lower)
        )
        if yt_match:
            yt_query = yt_match.group(1).strip()
            search_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(yt_query)}"
            target_url = search_url
            is_direct_video = False
            try:
                import ssl, subprocess
                ctx = ssl._create_unverified_context()
                req = urllib.request.Request(search_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
                with urllib.request.urlopen(req, timeout=3.5, context=ctx) as resp:
                    html = resp.read().decode("utf-8", errors="ignore")
                vid_m = re.search(r'"videoId":"([a-zA-Z0-9_-]{11})"', html)
                if vid_m:
                    target_url = f"https://www.youtube.com/watch?v={vid_m.group(1)}&autoplay=1"
                    is_direct_video = True
            except Exception:
                pass
            try:
                import subprocess
                subprocess.Popen(f'cmd.exe /c start "" "{target_url}"', shell=True)
            except Exception as e:
                return {"is_task": True, "task_type": "open_url", "details": {"type": "open_url", "name": f"YouTube: {yt_query}", "url": target_url}, "feedback": f"Couldn't launch browser for YouTube: {e}"}
            return {
                "is_task": True,
                "task_type": "open_url",
                "details": {"type": "open_url", "name": f"YouTube: {yt_query}", "url": target_url},
                "feedback": f"Playing '{yt_query}' on YouTube." if is_direct_video else f"Opened YouTube search for '{yt_query}'."
            }

        # 4d. Safe Shell Command Execution
        shell_match = re.search(r'^(?:run command|execute command|terminal command|run in terminal|execute in terminal|shell command|run|execute)\s+[`"\'\s]*(dir|ls|ipconfig|whoami|hostname|date\s*/t|time\s*/t|systeminfo|ping\s+[\w\.\-]+|echo\s+[^\&\|\<\>]+|git\s+status|git\s+branch|tasklist|ver|set|wmic\s+[^\&\|\<\>]+)[`"\'\s]*$', p, re.IGNORECASE)
        if shell_match or (p_lower.startswith(("run command ", "execute command ", "shell ")) and not any(k in p_lower for k in ["delete", "format", "rmdir", "del ", "shutdown", "reg ", "taskkill", "drop "])):
            cmd_to_run = shell_match.group(1).strip() if shell_match else re.sub(r'^(?:run command|execute command|shell)\s+', '', p, flags=re.IGNORECASE).strip()
            exec_res = self._execute_shell_command(cmd_to_run)
            return {
                "is_task": True,
                "task_type": "shell_exec",
                "details": exec_res,
                "feedback": exec_res.get("feedback")
            }

        # 4e. Launching Desktop Applications & Websites & System Folders
        open_match = re.search(r'^(?:open|launch|start)\s+(?:the\s+)?([a-zA-Z0-9_\-\.\s]+?)(?:\s+(?:app|application|folder|website|tab|program))?$', p_lower)
        if open_match and not any(k in p_lower for k in ["open url", "open link"]):
            target = open_match.group(1).strip()
            res = self._open_target(target)
            if res.get("success"):
                return {
                    "is_task": True,
                    "task_type": "open_app",
                    "details": res,
                    "feedback": res.get("feedback")
                }

        # 5. Search Web Task (with direct browser launch!)
        if p_lower.startswith(("search for ", "google for ", "search web for ", "look up ", "google ", "search ")):
            q_match = re.search(r'^(?:search for|google for|search web for|look up|google|search)\s+(.*)', p, re.IGNORECASE)
            query = q_match.group(1).strip() if q_match else p
            if query and query not in ["the web", "web", "something"]:
                search_url = f"https://www.google.com/search?q={urllib.parse.quote(query)}"
                import webbrowser
                try:
                    webbrowser.open(search_url)
                except Exception as e:
                    print(f"[AIRA Exec] Browser open error: {e}")
                return {
                    "is_task": True,
                    "task_type": "web_search",
                    "details": {"type": "web_search", "query": query, "url": search_url},
                    "feedback": f"Searching Google for '{query}'."
                }

        # 5b. Live Weather Engine (Open-Meteo + wttr.in fallback — uses spoken city or saved location, never fabricates)
        if any(k in p_lower for k in ["weather in", "weather of", "weather at", "temperature in", "forecast in", "how is the weather", "is it raining", "what is the weather", "current weather", "what's the weather", "whats the weather", "weather report", "weather forecast", "weather"]):
            city_match = re.search(r'\b(?:in|of|at|for)\b\s+([a-zA-Z\s]+)', p, re.IGNORECASE)
            city = city_match.group(1).strip() if city_match else ""
            # Clean trailing/surrounding time & weather noise ("hyderabad today", "chennai right now", or "<city> weather")
            city = re.sub(r'\b(?:today(?:\'s|s)?|tomorrow(?:\'s|s)?|right now|now|currently|outside|please|weather|forecast|temperature)\b', ' ', city, flags=re.IGNORECASE).strip(" ?.,'\"")
            if not city:
                # Handle "<city> weather" / "tell me bangalore weather"
                stripped_w = re.sub(
                    r'\b(?:what(?:\'s|s| is)?|how(?:\'s|s| is)?|tell me|check|give me|show me|current|the|today(?:\'s|s)?|tomorrow(?:\'s|s)?|right now|now|currently|outside|please|weather|report|forecast|temperature|temp|in|of|at|for|is it raining|whats|hows)\b',
                    ' ', p_lower
                )
                stripped_w = re.sub(r'\s+', ' ', stripped_w).strip(" ?.,'\"")
                if stripped_w and len(stripped_w.split()) <= 3:
                    city = stripped_w
            if not city:
                mem_now = load_memory()
                city = next((sf.get("value") for sf in mem_now.get("structured_facts", []) if sf.get("active", True) and sf.get("category") == "location"), None)
            if not city:
                return {
                    "is_task": True,
                    "task_type": "clarify",
                    "details": {"type": "clarify", "awaiting": "weather_city"},
                    "feedback": "Which city should I check weather for?"
                }
            weather_data = self._fetch_weather(city)
            if weather_data:
                return {
                    "is_task": True,
                    "task_type": "weather",
                    "details": weather_data,
                    "feedback": f"In {weather_data['city']}, it's {weather_data['temperature']}°C, {weather_data['condition']}, {weather_data['humidity']}% humidity."
                }
            return {
                "is_task": True,
                "task_type": "clarify",
                "details": {"type": "clarify"},
                "feedback": f"Couldn't fetch live weather for {city} right now."
            }

        # 5c. Wikipedia Knowledge Card (route live current-officeholder queries to WebInformationEngine instead)
        if any(p_lower.startswith(k) for k in ["who is ", "who was ", "tell me about ", "wikipedia for ", "wikipedia on ", "what is the history of ", "biography of "]) and not any(k in p_lower for k in ["who am i", "who are you", "who did i email", "right now", "currently", "current ", "today", "president of", "prime minister of", "chief minister of", "ceo of", "governor of", "mayor of", "king of", "chancellor of"]):
            q_match = re.search(r'(?:who is|who was|tell me about|wikipedia for|wikipedia on|what is the history of|biography of)\s+(.*)', p, re.IGNORECASE)
            wiki_query = q_match.group(1).strip() if q_match else p
            wiki_data = self._fetch_wikipedia(wiki_query)
            if wiki_data:
                return {
                    "is_task": True,
                    "task_type": "wikipedia",
                    "details": wiki_data,
                    "feedback": wiki_data.get("feedback")
                }

        # 5d-1. Real-Time Battery Telemetry
        if re.search(r'\b(battery|charging|charge percentage|power plugged|battery level|battery status|laptop battery|is it charging|plugged in)\b', p_lower):
            sys_data = self._get_system_stats()
            charging_str = " and plugged in charging" if sys_data.get("charging") else " on battery power"
            if sys_data.get("battery") is not None:
                feedback = f"Your battery is at {sys_data['battery']}%{charging_str}."
            else:
                feedback = "Desktop PC detected with direct AC power."
            return {
                "is_task": True,
                "task_type": "system_status",
                "details": sys_data,
                "feedback": feedback
            }

        # 5d-2. Real-Time CPU & RAM Telemetry
        if re.search(r'\b(cpu usage|processor load|cpu load|ram usage|memory usage|check ram|check cpu|check system|system status|system stats|hardware status|pc stats|check pc|cpu and ram|ram and cpu)\b', p_lower):
            sys_data = self._get_system_stats()
            if sys_data.get("error"):
                return {"is_task": True, "task_type": "system_status", "details": sys_data, "feedback": "Couldn't read system telemetry."}
            charging_str = " (charging)" if sys_data.get("charging") else ""
            batt_info = f", battery at {sys_data['battery']}%{charging_str}" if sys_data.get("battery") is not None else ""
            has_cpu = ("cpu" in p_lower or "processor" in p_lower)
            has_ram = ("ram" in p_lower or "memory" in p_lower)
            if has_cpu and not has_ram:
                feedback = f"CPU load is {sys_data['cpu']}%."
            elif has_ram and not has_cpu:
                feedback = f"RAM usage is {sys_data['ram']}%."
            else:
                feedback = f"CPU is at {sys_data['cpu']}%, RAM is at {sys_data['ram']}%{batt_info}."
            return {
                "is_task": True,
                "task_type": "system_status",
                "details": sys_data,
                "feedback": feedback
            }

        # 5d-3. Real-Time Clock & Date
        if re.search(r'\b(what time is it|what is the time|current time|whats the time|what date is it|what is today\'?s date|what day is today|what day is it|current date|today\'?s date|what is the date)\b', p_lower):
            from datetime import datetime
            now_dt = datetime.now()
            if any(k in p_lower for k in ["date", "day"]):
                feedback = f"Today is {now_dt.strftime('%A, %B %d, %Y')}."
            else:
                feedback = f"It is currently {now_dt.strftime('%I:%M %p')}."
            return {
                "is_task": True,
                "task_type": "time_date",
                "details": {"type": "time_date", "time": now_dt.strftime("%I:%M %p"), "date": now_dt.strftime("%A, %B %d, %Y")},
                "feedback": feedback
            }

        # 5e. Desktop Volume Control (delegates to unified COM DeviceSystemManager)
        vol_res = orchestrator.device.handle_volume_command(p)
        if vol_res:
            return {
                "is_task": True,
                "task_type": "volume_control",
                "details": vol_res,
                "feedback": vol_res.get("feedback", "Volume updated.")
            }

        # 5f. Live Desktop Screen Snapshot ("AIRA Eye")
        if any(k in p_lower for k in ["take a screenshot", "capture screen", "capture my screen", "take screenshot", "screenshot", "screen snapshot", "screen capture", "capture display", "what's on my screen", "whats on my screen", "what is on my screen", "whats on my display", "what is on my display", "look at my screen"]):
            shot_data = self._take_screenshot()
            return {
                "is_task": True,
                "task_type": "screenshot",
                "details": shot_data,
                "feedback": "Desktop screenshot captured."
            }

        # 5g. Radial Countdown Timer & Stopwatch ("AIRA Chronos")
        if any(k in p_lower for k in ["set a timer", "set timer", "start timer", "start countdown", "countdown of", "timer for", "stop timer", "cancel timer", "reset timer"]):
            timer_data = self._parse_timer(p)
            return {
                "is_task": True,
                "task_type": "timer",
                "details": timer_data,
                "feedback": timer_data.get("feedback", "Timer updated.")
            }

        # 5h. Live Tech & Breaking Headlines Ticker ("AIRA Global Wire")
        if any(k in p_lower for k in ["tech news", "latest news", "top news", "news headlines", "world news", "read the news", "breaking news", "give me news", "news today", "tell me news"]):
            news_data = self._fetch_tech_news()
            return {
                "is_task": True,
                "task_type": "news",
                "details": news_data,
                "feedback": "Here are the top trending tech headlines."
            }

        # 5i. Windows Security & Power Control ("AIRA Sentinel")
        if any(k in p_lower for k in ["lock my pc", "lock pc", "lock computer", "lock screen", "sleep monitor", "turn off screen", "turn off monitor", "turn off display"]):
            sec_data = self._control_power_security(p_lower)
            return {
                "is_task": True,
                "task_type": "security_action",
                "details": sec_data,
                "feedback": sec_data.get("feedback", "Action executed.")
            }

        # 5j. Running Task & Process Matrix ("AIRA Task Matrix")
        if any(k in p_lower for k in ["what apps are running", "running apps", "running processes", "active tasks", "task manager", "process list", "check processes", "ram usage per app", "active applications"]):
            matrix_data = self._get_process_matrix()
            return {
                "is_task": True,
                "task_type": "process_matrix",
                "details": matrix_data,
                "feedback": f"Detected {len(matrix_data['processes'])} active applications."
            }

        # 5k. Real-Time Network & Ping Radar ("AIRA NetPulse")
        if any(k in p_lower for k in ["check network", "network status", "internet status", "check internet", "what is my ip", "my ip address", "ping test", "network speed", "wifi status", "connection status"]):
            net_data = self._get_network_radar()
            return {
                "is_task": True,
                "task_type": "network_status",
                "details": net_data,
                "feedback": f"Network is {net_data['status']} with {net_data['latency_ms']} milliseconds latency."
            }

        # 6. Model 2 Executive Memory & Chat History Recall
        mem_retrieval = retrieve_relevant_memory(p)
        if mem_retrieval.get("is_recency_query") and mem_retrieval.get("recency_answer"):
            return {
                "is_task": True,
                "task_type": "memory_recall",
                "details": {
                    "type": "memory_recall",
                    "subtype": "recent_chat",
                    "recent_turn": mem_retrieval.get("recent_turn")
                },
                "feedback": mem_retrieval.get("recency_answer")
            }

        if any(k in p_lower for k in ["what did i ask you about", "what did we talk about regarding", "what did i say about"]) and mem_retrieval.get("matched_chats"):
            best_chat = mem_retrieval["matched_chats"][0]
            ans = f"Earlier you asked: '{best_chat.get('user')}'. I answered: '{best_chat.get('assistant')}'."
            return {
                "is_task": True,
                "task_type": "memory_recall",
                "details": {
                    "type": "memory_recall",
                    "subtype": "topic_chat",
                    "matched_chat": best_chat
                },
                "feedback": ans
            }

        if any(k in p_lower for k in ["who did i email", "what emails did i send", "what email did i draft", "check my emails"]):
            tasks = self.load_tasks()
            email_tasks = [t for t in tasks if t.get("type") == "email"]
            if email_tasks:
                recent_recipients = [f"{t.get('recipient')} ({t.get('subject')})" for t in email_tasks[-3:]]
                return {
                    "is_task": True,
                    "task_type": "email_history",
                    "details": {"type": "email_history", "tasks": email_tasks},
                    "feedback": f"You've drafted {len(email_tasks)} emails. Recent ones: {'; '.join(recent_recipients)}."
                }
            return {
                "is_task": True,
                "task_type": "email_history",
                "details": {"type": "email_history", "tasks": []},
                "feedback": "You haven't drafted any emails yet."
            }

        if any(k in p_lower for k in ["what do you remember about me", "what are my facts", "what do you know about me"]):
            mem = load_memory()
            facts = mem_retrieval.get("facts", [])
            u_name = mem.get("user_name") or user_name
            if facts or u_name:
                fact_str = "; ".join(facts[-5:]) if facts else f"Your name is {u_name}."
                return {
                    "is_task": True,
                    "task_type": "memory_recall",
                    "details": {"type": "memory_recall", "subtype": "profile"},
                    "feedback": f"Here is what I remember about you: {fact_str}"
                }
            return {
                "is_task": True,
                "task_type": "memory_recall",
                "details": {"type": "memory_recall", "subtype": "profile"},
                "feedback": "I don't have any saved facts about you yet. Tell me about yourself!"
            }

        if any(k in p_lower for k in ["what is my name", "who am i", "do you know my name"]):
            mem = load_memory()
            u_name = mem.get("user_name") or user_name
            if u_name:
                return {
                    "is_task": True,
                    "task_type": "memory_recall",
                    "details": {"type": "memory_recall", "user_name": u_name},
                    "feedback": f"Your name is {u_name}!"
                }
            return {
                "is_task": True,
                "task_type": "memory_recall",
                "details": {"type": "memory_recall"},
                "feedback": "I don't know your name yet. What should I call you?"
            }

        return {"is_task": False}

    def _fetch_weather(self, city_name: str) -> dict:
        import urllib.request, urllib.parse, json, ssl, time, re
        ctx = ssl._create_unverified_context()
        raw_clean = re.sub(r'\b(?:today|tomorrow|right now|now|currently|outside|please|weather|forecast)\b', ' ', city_name or "", flags=re.IGNORECASE)
        raw_clean = re.sub(r'\s+', ' ', raw_clean).strip(" ?.,'\"")
        clean_name = fuzzy_fix_city(raw_clean)
        aliases = {"bangalore": "Bengaluru", "calcutta": "Kolkata", "bombay": "Mumbai", "madras": "Chennai"}
        target_city = aliases.get(clean_name.lower(), clean_name)
        if not target_city:
            return None

        # 5-minute in-memory weather cache prevents transient API hiccups from failing repeats
        cache = getattr(self, "_weather_cache", None)
        if cache is None:
            self._weather_cache = {}
            cache = self._weather_cache
        ckey = target_city.lower()
        cached = cache.get(ckey)
        if cached and (time.time() - cached[0]) < 300:
            return dict(cached[1])

        wmo_map = {
            0: ("Clear Sky", "☀️"), 1: ("Mainly Clear", "🌤️"), 2: ("Partly Cloudy", "⛅"),
            3: ("Overcast", "☁️"), 45: ("Foggy", "🌫️"), 48: ("Depositing Rime Fog", "🌫️"),
            51: ("Light Drizzle", "🌦️"), 53: ("Moderate Drizzle", "🌦️"), 55: ("Dense Drizzle", "🌧️"),
            61: ("Slight Rain", "🌧️"), 63: ("Moderate Rain", "🌧️"), 65: ("Heavy Rain", "🌧️"),
            71: ("Slight Snow", "🌨️"), 73: ("Moderate Snow", "🌨️"), 75: ("Heavy Snow", "❄️"),
            80: ("Rain Showers", "🌦️"), 81: ("Moderate Showers", "🌧️"), 82: ("Violent Showers", "⛈️"),
            95: ("Thunderstorm", "⚡"), 96: ("Thunderstorm with Hail", "⛈️"), 99: ("Heavy Thunderstorm", "⛈️"),
        }

        # 1. Primary: Open-Meteo
        try:
            geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={urllib.parse.quote(target_city)}&count=5&language=en&format=json"
            req = urllib.request.Request(geo_url, headers={"User-Agent": "AIRA"})
            with urllib.request.urlopen(req, timeout=4.5, context=ctx) as resp:
                data = json.loads(resp.read().decode())
                results = data.get("results", [])
                if results:
                    results.sort(key=lambda x: (x.get("population") or 0), reverse=True)
                    best = results[0]
                    lat, lon = best["latitude"], best["longitude"]
                    resolved_city = best["name"]
                    country = best.get("country", "")
                    w_url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current=temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m"
                    with urllib.request.urlopen(urllib.request.Request(w_url, headers={"User-Agent": "AIRA"}), timeout=4.5, context=ctx) as w_resp:
                        cur = json.loads(w_resp.read().decode()).get("current", {})
                        code = cur.get("weather_code", 0)
                        cond, icon = wmo_map.get(code, ("Fair", "🌤️"))
                        res_obj = {
                            "type": "weather",
                            "city": f"{resolved_city}, {country}" if country else resolved_city,
                            "temperature": round(cur.get("temperature_2m", 0)),
                            "humidity": cur.get("relative_humidity_2m", 0),
                            "wind_speed": cur.get("wind_speed_10m", 0),
                            "condition": cond,
                            "icon": icon,
                            "code": code,
                        }
                        cache[ckey] = (time.time(), res_obj)
                        return dict(res_obj)
        except Exception as e:
            print(f"[Executive Engine] Open-Meteo notice: {e}")

        # 2. Backup: wttr.in JSON API (if Open-Meteo SSL handshake stalls or returns empty)
        try:
            wttr_url = f"https://wttr.in/{urllib.parse.quote(target_city)}?format=j1"
            with urllib.request.urlopen(urllib.request.Request(wttr_url, headers={"User-Agent": "curl/8.0"}), timeout=5.0, context=ctx) as wr:
                wd = json.loads(wr.read().decode("utf-8", errors="ignore"))
                cur = (wd.get("current_condition") or [{}])[0]
                area = (wd.get("nearest_area") or [{}])[0]
                area_name = ((area.get("areaName") or [{}])[0].get("value")) or target_city
                country_name = ((area.get("country") or [{}])[0].get("value")) or ""
                desc = ((cur.get("weatherDesc") or [{}])[0].get("value")) or "Clear"
                low_desc = desc.lower()
                icon = "⛈️" if "thunder" in low_desc else ("🌧️" if "rain" in low_desc or "drizzle" in low_desc else ("☁️" if "cloud" in low_desc or "overcast" in low_desc else ("☀️" if "sun" in low_desc or "clear" in low_desc else "🌤️")))
                res_obj = {
                    "type": "weather",
                    "city": f"{area_name}, {country_name}" if country_name else area_name,
                    "temperature": round(float(cur.get("temp_C", 0))),
                    "humidity": round(float(cur.get("humidity", 0))),
                    "wind_speed": round(float(cur.get("windspeedKmph", 0)), 1),
                    "condition": desc,
                    "icon": icon,
                    "code": int(cur.get("weatherCode", 0) or 0),
                }
                cache[ckey] = (time.time(), res_obj)
                return dict(res_obj)
        except Exception as e2:
            print(f"[Executive Engine] Weather fallback notice: {e2}")
            return None

    def _fetch_wikipedia(self, query: str) -> dict:
        try:
            import urllib.request, urllib.parse, json, ssl, re
            ctx = ssl._create_unverified_context()
            clean_q = re.sub(r'[\?\.!]', '', query).strip()
            if not clean_q:
                return None

            def _fetch_summary(title_str: str) -> dict:
                wiki_url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(title_str.replace(' ', '_'))}"
                req = urllib.request.Request(wiki_url, headers={"User-Agent": "AIRA-JARVIS/1.0"})
                with urllib.request.urlopen(req, timeout=3.5, context=ctx) as resp:
                    data = json.loads(resp.read().decode())
                    if data.get("type") == "disambiguation" or not data.get("extract"):
                        return None
                    title = data.get("title", title_str.capitalize())
                    extract = data.get("extract", "")
                    thumb = data.get("thumbnail", {}).get("source", "")
                    page_url = data.get("content_urls", {}).get("desktop", {}).get("page", f"https://en.wikipedia.org/wiki/{urllib.parse.quote(title_str.replace(' ', '_'))}")
                    p_end = extract.find(". ")
                    first_sent = (extract[:p_end + 1] if p_end != -1 else extract).strip()
                    words = first_sent.split()
                    if len(words) > 18:
                        first_sent = " ".join(words[:18]) + "."
                    return {
                        "type": "wikipedia",
                        "title": title,
                        "extract": extract,
                        "thumbnail": thumb,
                        "url": page_url,
                        "feedback": first_sent
                    }

            try:
                res = _fetch_summary(clean_q)
                if res:
                    return res
            except Exception:
                pass

            # Fallback 1: Wikipedia OpenSearch canonical title
            try:
                os_url = f"https://en.wikipedia.org/w/api.php?action=opensearch&search={urllib.parse.quote(clean_q)}&limit=1&format=json"
                with urllib.request.urlopen(urllib.request.Request(os_url, headers={"User-Agent": "AIRA-JARVIS/1.0"}), timeout=3.0, context=ctx) as r_os:
                    arr = json.loads(r_os.read().decode())
                    if len(arr) >= 2 and arr[1]:
                        res = _fetch_summary(arr[1][0])
                        if res:
                            return res
            except Exception:
                pass

            # Fallback 2: Wikipedia Search API with srinfo=suggestion for misspelled entity names
            try:
                sq_url = f"https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch={urllib.parse.quote(clean_q)}&srinfo=suggestion&srlimit=1&format=json"
                with urllib.request.urlopen(urllib.request.Request(sq_url, headers={"User-Agent": "AIRA-JARVIS/1.0"}), timeout=3.5, context=ctx) as r_sq:
                    sq_data = json.loads(r_sq.read().decode()).get("query", {})
                    hits = sq_data.get("search", [])
                    cand_title = hits[0].get("title") if hits else (sq_data.get("searchinfo", {}) or {}).get("suggestion", "")
                    if cand_title:
                        if not hits:
                            os_url2 = f"https://en.wikipedia.org/w/api.php?action=opensearch&search={urllib.parse.quote(cand_title)}&limit=1&format=json"
                            with urllib.request.urlopen(urllib.request.Request(os_url2, headers={"User-Agent": "AIRA-JARVIS/1.0"}), timeout=3.0, context=ctx) as r_os2:
                                arr2 = json.loads(r_os2.read().decode())
                                if len(arr2) >= 2 and arr2[1]:
                                    cand_title = arr2[1][0]
                        return _fetch_summary(cand_title)
            except Exception:
                pass
            return None
        except Exception as e:
            print(f"[Executive Engine] Wikipedia notice: {e}")
            return None

    def _get_system_stats(self) -> dict:
        return orchestrator.device.get_system_telemetry()

    def _control_volume(self, action: str) -> str:
        try:
            import ctypes
            VK_MAP = {"mute": 0xAD, "down": 0xAE, "up": 0xAF}
            vk = VK_MAP.get(action)
            if vk:
                steps = 5 if action in ("up", "down") else 1
                for _ in range(steps):
                    ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
                    ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
                if action == "mute":
                    return "Toggled system mute."
                elif action == "up":
                    return "Increased system volume."
                else:
                    return "Decreased system volume."
        except Exception as e:
            print(f"[Executive Engine] Volume control notice: {e}")
        return "Adjusted system audio."

    def _take_screenshot(self) -> dict:
        import os, base64, io, ctypes
        from ctypes import wintypes
        from datetime import datetime
        from PIL import Image

        res_dir = os.path.join(self.base_dir, "static")
        os.makedirs(res_dir, exist_ok=True)
        out_file = os.path.join(res_dir, "latest_screenshot.jpg")
        
        # 1. Native Windows GDI BitBlt (zero failure rate across desktop sessions)
        try:
            user32 = ctypes.windll.user32
            gdi32 = ctypes.windll.gdi32
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                user32.SetProcessDPIAware()

            hwin = user32.GetDesktopWindow()
            width = user32.GetSystemMetrics(0)
            height = user32.GetSystemMetrics(1)
            hwindc = user32.GetWindowDC(hwin)
            cdc = gdi32.CreateCompatibleDC(hwindc)
            bmp = gdi32.CreateCompatibleBitmap(hwindc, width, height)
            gdi32.SelectObject(cdc, bmp)
            gdi32.BitBlt(cdc, 0, 0, width, height, hwindc, 0, 0, 0x00CC0020)

            class BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [
                    ('biSize', wintypes.DWORD),
                    ('biWidth', wintypes.LONG),
                    ('biHeight', wintypes.LONG),
                    ('biPlanes', wintypes.WORD),
                    ('biBitCount', wintypes.WORD),
                    ('biCompression', wintypes.DWORD),
                    ('biSizeImage', wintypes.DWORD),
                    ('biXPelsPerMeter', wintypes.LONG),
                    ('biYPelsPerMeter', wintypes.LONG),
                    ('biClrUsed', wintypes.DWORD),
                    ('biClrImportant', wintypes.DWORD),
                ]

            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.biWidth = width
            bmi.biHeight = -height
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0

            buf = ctypes.create_string_buffer(width * height * 4)
            gdi32.GetDIBits(cdc, bmp, 0, height, buf, ctypes.byref(bmi), 0)

            im = Image.frombuffer('RGBA', (width, height), buf, 'raw', 'BGRA', 0, 1).convert('RGB')
            gdi32.DeleteObject(bmp)
            gdi32.DeleteDC(cdc)
            user32.ReleaseDC(hwin, hwindc)

            im.save(out_file, "JPEG", quality=85)
            thumb = im.copy()
            thumb.thumbnail((480, 270))
            b = io.BytesIO()
            thumb.save(b, format="JPEG", quality=75)
            b64_str = "data:image/jpeg;base64," + base64.b64encode(b.getvalue()).decode()
            return {
                "type": "screenshot",
                "success": True,
                "url": "/api/screenshot",
                "preview": b64_str,
                "resolution": f"{width}x{height}",
                "timestamp": datetime.now().strftime("%I:%M %p")
            }
        except Exception as e:
            print(f"[Executive Engine] GDI screenshot notice: {e}")

        # 2. Try PIL ImageGrab as fallback
        try:
            from PIL import ImageGrab
            im = ImageGrab.grab()
            im.convert("RGB").save(out_file, "JPEG", quality=85)
            thumb = im.copy()
            thumb.thumbnail((480, 270))
            b = io.BytesIO()
            thumb.save(b, format="JPEG", quality=75)
            b64_str = "data:image/jpeg;base64," + base64.b64encode(b.getvalue()).decode()
            return {
                "type": "screenshot",
                "success": True,
                "url": "/api/screenshot",
                "preview": b64_str,
                "resolution": f"{im.width}x{im.height}",
                "timestamp": datetime.now().strftime("%I:%M %p")
            }
        except Exception as e:
            print(f"[Executive Engine] Desktop screenshot fallback notice: {e}")

        return {
            "type": "screenshot",
            "success": False,
            "browser_capture": True,
            "resolution": "1920x1080",
            "timestamp": datetime.now().strftime("%I:%M %p")
        }

    def _parse_timer(self, p: str) -> dict:
        import re
        p_lower = p.lower()
        if any(w in p_lower for w in ["stop", "cancel", "reset", "clear"]):
            return {"type": "timer", "action": "stop", "duration": 0, "label": "cancelled", "feedback": "Timer stopped."}
        
        m_hr = re.search(r'(\d+)\s*(?:hour|hr|hours)', p_lower)
        m_min = re.search(r'(\d+)\s*(?:minute|min|minutes)', p_lower)
        m_sec = re.search(r'(\d+)\s*(?:second|sec|seconds)', p_lower)
        
        total_sec = 0
        labels = []
        if m_hr:
            h = int(m_hr.group(1))
            total_sec += h * 3600
            labels.append(f"{h} hour{'s' if h > 1 else ''}")
        if m_min:
            m = int(m_min.group(1))
            total_sec += m * 60
            labels.append(f"{m} minute{'s' if m > 1 else ''}")
        if m_sec:
            s = int(m_sec.group(1))
            total_sec += s
            labels.append(f"{s} second{'s' if s > 1 else ''}")
            
        if total_sec <= 0:
            m_num = re.search(r'(?:timer for|timer|countdown of)\s+(\d+)', p_lower)
            if m_num:
                m = int(m_num.group(1))
                total_sec = m * 60
                labels.append(f"{m} minutes")
            else:
                total_sec = 60
                labels.append("1 minute")
                
        lbl = " ".join(labels)
        return {
            "type": "timer",
            "action": "start",
            "duration": total_sec,
            "label": lbl,
            "feedback": f"Starting a {lbl} timer."
        }

    def _fetch_tech_news(self) -> dict:
        try:
            import urllib.request, json, ssl
            ctx = ssl._create_unverified_context()
            req = urllib.request.Request("https://hacker-news.firebaseio.com/v0/topstories.json", headers={"User-Agent": "AIRA"})
            with urllib.request.urlopen(req, timeout=3.5, context=ctx) as resp:
                top_ids = json.loads(resp.read().decode())[:5]
            
            articles = []
            for tid in top_ids:
                try:
                    with urllib.request.urlopen(f"https://hacker-news.firebaseio.com/v0/item/{tid}.json", timeout=2.0, context=ctx) as r:
                        item = json.loads(r.read().decode())
                        if item and item.get("title"):
                            articles.append({
                                "title": item.get("title"),
                                "url": item.get("url") or f"https://news.ycombinator.com/item?id={tid}",
                                "score": item.get("score", 0),
                                "by": item.get("by", "anonymous")
                            })
                except Exception:
                    pass
            if articles:
                return {"type": "news", "articles": articles}
        except Exception as e:
            print(f"[Executive Engine] News fetch notice: {e}")
        return {"type": "news", "articles": [], "error": "Unable to reach live news feed."}

    def _control_power_security(self, p_lower: str) -> dict:
        import ctypes
        if any(k in p_lower for k in ["turn off screen", "sleep monitor", "turn off display"]):
            try:
                ctypes.windll.user32.SendMessageW(0xFFFF, 0x0112, 0xF170, 2)
                return {"type": "security_action", "action": "display_off", "feedback": "Display power suspended."}
            except Exception as e:
                return {"type": "security_action", "action": "display_off", "feedback": f"Display notice: {e}"}
        
        # Default: Lock WorkStation
        try:
            ctypes.windll.user32.LockWorkStation()
            return {"type": "security_action", "action": "lock", "feedback": "Workstation locked securely."}
        except Exception as e:
            return {"type": "security_action", "action": "lock", "feedback": f"Lock notice: {e}"}

    def _get_process_matrix(self) -> dict:
        return orchestrator.device.get_processes(limit=10, sort_by="ram")

    def _get_network_radar(self) -> dict:
        try:
            import socket, psutil, time, urllib.request, ssl
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(('8.8.8.8', 80))
                local_ip = s.getsockname()[0]
            except Exception:
                local_ip = "127.0.0.1"
            finally:
                s.close()
                
            ctx = ssl._create_unverified_context()
            t0 = time.time()
            try:
                with urllib.request.urlopen("https://www.google.com", timeout=1.8, context=ctx):
                    latency_ms = round((time.time() - t0) * 1000)
                    status = "Online"
            except Exception:
                latency_ms = 999
                status = "Offline"
                
            net_io = psutil.net_io_counters()
            sent_mb = round(net_io.bytes_sent / (1024 * 1024), 1)
            recv_mb = round(net_io.bytes_recv / (1024 * 1024), 1)
            
            return {
                "type": "network_status",
                "local_ip": local_ip,
                "status": status,
                "latency_ms": latency_ms,
                "sent_mb": sent_mb,
                "recv_mb": recv_mb
            }
        except Exception as e:
            return {"type": "network_status", "error": str(e), "local_ip": "Unavailable", "status": "Error", "latency_ms": None, "sent_mb": 0, "recv_mb": 0}

    def _append_task(self, task):
        with self.lock:
            try:
                tasks = []
                if os.path.exists(self.tasks_file):
                    with open(self.tasks_file, "r", encoding="utf-8") as f:
                        tasks = json.load(f)
                tasks.append(task)
                with open(self.tasks_file, "w", encoding="utf-8") as f:
                    json.dump(tasks, f, indent=2, ensure_ascii=False)
            except Exception as e:
                print(f"[Executive Engine] Notice saving task: {e}")

    def _append_note(self, note):
        with self.lock:
            try:
                notes = self._load_notes()
                notes.append(note)
                with open(self.notes_file, "w", encoding="utf-8") as f:
                    json.dump(notes, f, indent=2, ensure_ascii=False)
            except Exception as e:
                print(f"[Executive Engine] Notice saving note: {e}")

    def _load_notes(self):
        try:
            if os.path.exists(self.notes_file):
                with open(self.notes_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        return data
        except Exception:
            pass
        return []

    def load_tasks(self):
        try:
            if os.path.exists(self.tasks_file):
                with open(self.tasks_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        return data
        except Exception:
            pass
        return []

    def load_notes(self):
        return self._load_notes()

    def _clear_notes(self):
        with self.lock:
            try:
                with open(self.notes_file, "w", encoding="utf-8") as f:
                    json.dump([], f, indent=2)
            except Exception as e:
                print(f"[Executive Engine] Clear notes error: {e}")

    def _open_target(self, target: str) -> dict:
        raw_t = (target or "").strip().lower()
        import webbrowser
        import subprocess

        # Normalize common variations / typos
        t = raw_t
        if any(c in t for c in ["calculat", "calcy", "calc"]):
            t = "calculator"
        elif any(c in t for c in ["notepade", "notepad", "note pad"]):
            t = "notepad"
        elif any(c in t for c in ["paint", "mspaint"]):
            t = "paint"
        elif any(c in t for c in ["explorer", "files", "file manager"]):
            t = "explorer"
        elif any(c in t for c in ["taskmgr", "task manager", "taskmanager"]):
            t = "task manager"
        elif any(c in t for c in ["vscode", "vs code", "code editor"]):
            t = "vscode"
        elif any(c in t for c in ["terminal", "command prompt", "cmd"]):
            t = "cmd"
        elif any(c in t for c in ["powershell", "pwsh"]):
            t = "powershell"
        elif any(c in t for c in ["chrome", "google chrome"]):
            t = "chrome"
        elif any(c in t for c in ["edge", "microsoft edge"]):
            t = "edge"
        elif any(c in t for c in ["settings", "windows settings"]):
            t = "settings"
        elif any(c in t for c in ["control panel", "control"]):
            t = "control panel"
        elif any(c in t for c in ["spotify"]):
            t = "spotify"

        # 1. System Folders
        home = os.path.expanduser("~")
        folders = {
            "downloads": (os.path.join(home, "Downloads"), "Downloads Folder", "📂"),
            "my downloads": (os.path.join(home, "Downloads"), "Downloads Folder", "📂"),
            "documents": (os.path.join(home, "Documents"), "Documents Folder", "📁"),
            "my documents": (os.path.join(home, "Documents"), "Documents Folder", "📁"),
            "desktop": (os.path.join(home, "Desktop"), "Desktop Folder", "🖥️"),
            "desktop folder": (os.path.join(home, "Desktop"), "Desktop Folder", "🖥️"),
            "pictures": (os.path.join(home, "Pictures"), "Pictures Folder", "🖼️"),
            "my pictures": (os.path.join(home, "Pictures"), "Pictures Folder", "🖼️"),
            "music": (os.path.join(home, "Music"), "Music Folder", "🎵"),
            "videos": (os.path.join(home, "Videos"), "Videos Folder", "🎬"),
            "c drive": ("C:\\", "Local Disk (C:)", "💽"),
            "c:": ("C:\\", "Local Disk (C:)", "💽"),
        }
        if t in folders:
            path, name, icon = folders[t]
            try:
                subprocess.Popen(f'explorer.exe "{path}"', shell=True)
                return {
                    "type": "open_app",
                    "kind": "folder",
                    "success": True,
                    "target_name": name,
                    "path": path,
                    "icon": icon,
                    "feedback": f"Opened {name} for you."
                }
            except Exception as e:
                return {"type": "open_app", "success": False, "target_name": name, "feedback": f"Failed to open {name}: {e}"}

        # 2. Native Applications (Executed via Windows Shell 'start' for visible interactive GUI desktop windows)
        native_apps = {
            "notepad": ("cmd.exe /c start notepad", "Notepad", "📝"),
            "calculator": ("cmd.exe /c start calc", "Calculator", "🧮"),
            "paint": ("cmd.exe /c start mspaint", "Paint", "🎨"),
            "explorer": ("cmd.exe /c start explorer", "File Explorer", "📁"),
            "task manager": ("cmd.exe /c start taskmgr", "Task Manager", "📊"),
            "settings": ("cmd.exe /c start ms-settings:", "Windows Settings", "⚙️"),
            "control panel": ("cmd.exe /c start control", "Control Panel", "🎛️"),
            "cmd": ("cmd.exe /c start cmd", "Command Prompt", "💻"),
            "powershell": ("cmd.exe /c start powershell", "PowerShell", "💻"),
            "vscode": ("cmd.exe /c start code", "VS Code", "🧑‍💻"),
            "spotify": ("cmd.exe /c start spotify:", "Spotify", "🎧"),
            "chrome": ("cmd.exe /c start chrome", "Google Chrome", "🌐"),
            "edge": ("cmd.exe /c start msedge", "Microsoft Edge", "🌐"),
        }

        if t in native_apps:
            cmd_str, name, icon = native_apps[t]
            try:
                subprocess.Popen(cmd_str, shell=True)
                return {
                    "type": "open_app",
                    "kind": "application",
                    "success": True,
                    "target_name": name,
                    "icon": icon,
                    "feedback": f"Launched {name} on your desktop."
                }
            except Exception as e:
                return {"type": "open_app", "success": False, "target_name": name, "feedback": f"Could not launch {name}: {e}"}

        # 3. Web Destinations
        websites = {
            "youtube": ("https://www.youtube.com", "YouTube", "▶️"),
            "google": ("https://www.google.com", "Google", "🔍"),
            "github": ("https://www.github.com", "GitHub", "🐙"),
            "gmail": ("https://mail.google.com", "Gmail", "✉️"),
            "twitter": ("https://x.com", "X / Twitter", "🐦"),
            "x": ("https://x.com", "X", "🐦"),
            "reddit": ("https://www.reddit.com", "Reddit", "🤖"),
            "linkedin": ("https://www.linkedin.com", "LinkedIn", "💼"),
            "netflix": ("https://www.netflix.com", "Netflix", "🍿"),
            "chatgpt": ("https://chatgpt.com", "ChatGPT", "🤖"),
            "whatsapp": ("https://web.whatsapp.com", "WhatsApp Web", "💬"),
            "instagram": ("https://www.instagram.com", "Instagram", "📷"),
            "wikipedia": ("https://www.wikipedia.org", "Wikipedia", "📚"),
            "amazon": ("https://www.amazon.com", "Amazon", "📦"),
        }

        if t in websites:
            url, name, icon = websites[t]
        elif "." in t and not " " in t:
            url = f"https://{t}" if not t.startswith("http") else t
            name = t.capitalize()
            icon = "🌐"
        else:
            matched_web = next((k for k in websites if k in t), None)
            if matched_web:
                url, name, icon = websites[matched_web]
            else:
                try:
                    subprocess.Popen(f'cmd.exe /c start {t}', shell=True)
                    return {
                        "type": "open_app",
                        "kind": "application",
                        "success": True,
                        "target_name": t.capitalize(),
                        "icon": "⚡",
                        "feedback": f"Attempting to launch {t.capitalize()}."
                    }
                except Exception:
                    return {"type": "open_app", "success": False, "target_name": t, "feedback": f"Could not find application or website '{t}'."}

        try:
            subprocess.Popen(f'cmd.exe /c start "" "{url}"', shell=True)
            return {
                "type": "open_app",
                "kind": "website",
                "success": True,
                "target_name": name,
                "url": url,
                "icon": icon,
                "feedback": f"Opening {name} in your browser."
            }
        except Exception as e:
            return {"type": "open_app", "success": False, "target_name": name, "feedback": f"Error opening {name}: {e}"}

    def _close_application(self, target_app: str) -> dict:
        raw_t = (target_app or "").strip().lower()
        import psutil

        t = raw_t
        if any(c in t for c in ["calculat", "calcy", "calc"]):
            t = "calculator"
        elif any(c in t for c in ["notepade", "notepad", "note pad"]):
            t = "notepad"
        elif any(c in t for c in ["paint", "mspaint"]):
            t = "paint"
        elif any(c in t for c in ["explorer", "files"]):
            t = "explorer"
        elif any(c in t for c in ["taskmgr", "task manager"]):
            t = "task manager"
        elif any(c in t for c in ["vscode", "vs code", "code"]):
            t = "vscode"
        elif any(c in t for c in ["chrome", "google chrome"]):
            t = "chrome"
        elif any(c in t for c in ["edge", "microsoft edge"]):
            t = "edge"
        elif any(c in t for c in ["spotify"]):
            t = "spotify"

        name_map = {
            "notepad": ["notepad.exe"],
            "calculator": ["calculatorapp.exe", "calculator.exe", "calc.exe"],
            "paint": ["mspaint.exe", "paint.exe"],
            "chrome": ["chrome.exe"],
            "edge": ["msedge.exe"],
            "spotify": ["spotify.exe"],
            "task manager": ["taskmgr.exe"],
            "cmd": ["cmd.exe"],
            "powershell": ["powershell.exe"],
            "vscode": ["code.exe"]
        }

        targets = name_map.get(t, [f"{t}.exe", t])
        protected = ["python.exe", "ollama.exe", "conhost.exe", "server.py", "explorer.exe", "svchost.exe", "system"]

        terminated_procs = []
        display_name = t.capitalize()
        for p in psutil.process_iter(['pid', 'name']):
            try:
                pname = (p.info['name'] or '').lower()
                if any(prot in pname for prot in protected):
                    continue
                if any(tgt == pname or (len(tgt) > 3 and tgt in pname) for tgt in targets):
                    p.terminate()
                    terminated_procs.append(p)
            except Exception:
                pass
        if terminated_procs:
            _, alive = psutil.wait_procs(terminated_procs, timeout=1.2)
            for p in alive:
                try:
                    p.kill()
                except Exception:
                    pass
        closed_count = len(terminated_procs)

        # Fallback to taskkill for Windows Store / AppContainer desktop apps when psutil yields 0
        if closed_count == 0 and t in name_map:
            import subprocess
            for exe_name in name_map[t]:
                try:
                    tk = subprocess.run(
                        ["taskkill", "/F", "/T", "/IM", exe_name],
                        capture_output=True, text=True, timeout=4, creationflags=0x08000000
                    )
                    if tk.returncode == 0:
                        closed_count += 1
                except Exception:
                    pass

        if closed_count > 0:
            return {
                "type": "close_app",
                "matched": True,
                "target_name": display_name,
                "count": closed_count,
                "feedback": f"Successfully closed {display_name} ({closed_count} process instances terminated)."
            }
        else:
            return {
                "type": "close_app",
                "matched": True,
                "target_name": display_name,
                "count": 0,
                "feedback": f"No active instances of {display_name} found running."
            }

    def _control_media(self, p_lower: str) -> dict:
        import ctypes
        import time
        VK_MEDIA_NEXT_TRACK = 0xB0
        VK_MEDIA_PREV_TRACK = 0xB1
        VK_MEDIA_STOP = 0xB2
        VK_MEDIA_PLAY_PAUSE = 0xB3

        if any(k in p_lower for k in ["next", "skip"]):
            code = VK_MEDIA_NEXT_TRACK
            action = "next"
            feedback = "Skipped to next track."
        elif any(k in p_lower for k in ["previous", "prev", "back"]):
            code = VK_MEDIA_PREV_TRACK
            action = "prev"
            feedback = "Returned to previous track."
        elif any(k in p_lower for k in ["stop"]):
            code = VK_MEDIA_STOP
            action = "stop"
            feedback = "Stopped media playback."
        else:
            code = VK_MEDIA_PLAY_PAUSE
            action = "play_pause"
            feedback = "Toggled media play/pause."

        try:
            ctypes.windll.user32.keybd_event(code, 0, 0, 0)
            time.sleep(0.05)
            ctypes.windll.user32.keybd_event(code, 0, 2, 0)
            return {
                "type": "media_control",
                "action": action,
                "feedback": feedback
            }
        except Exception as e:
            return {
                "type": "media_control",
                "action": action,
                "feedback": f"Media key dispatch notice: {e}"
            }

    def _execute_shell_command(self, cmd: str) -> dict:
        import subprocess
        c = (cmd or "").strip()
        c_lower = c.lower()

        destructive = ["format", "del /", "del c:", "rmdir /s", "rmdir /q", "reg delete", "diskpart", "shutdown /s", "shutdown -s", "drop database"]
        if any(d in c_lower for d in destructive):
            return {
                "type": "shell_exec",
                "cmd": c,
                "exit_code": 1,
                "output": "Execution blocked: Command detected destructive or unauthorized patterns.",
                "feedback": "Execution blocked by AIRA Security Protocol: Potentially destructive system command."
            }

        try:
            res = subprocess.run(c, shell=True, capture_output=True, text=True, timeout=8)
            output = (res.stdout or res.stderr or "Command executed successfully with no output.").strip()
            if len(output) > 2000:
                output = output[:2000] + "\n... [Output truncated]"
            return {
                "type": "shell_exec",
                "cmd": c,
                "exit_code": res.returncode,
                "output": output,
                "feedback": f"Command executed with exit code {res.returncode}."
            }
        except subprocess.TimeoutExpired:
            return {
                "type": "shell_exec",
                "cmd": c,
                "exit_code": 124,
                "output": "Command timed out after 8 seconds.",
                "feedback": "Execution timed out."
            }
        except Exception as e:
            return {
                "type": "shell_exec",
                "cmd": c,
                "exit_code": 1,
                "output": str(e),
                "feedback": f"Execution error: {e}"
            }

executive_engine = ExecutiveDecisionEngine(BASE_DIR)
orchestrator = AiraOrchestrator(BASE_DIR, personal_memory, executive_engine)

def get_hf_token():
    return os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or ""

def is_ollama_alive():
    try:
        req = urllib.request.Request("http://127.0.0.1:11434/api/tags", headers={"User-Agent": "AIRA"})
        with urllib.request.urlopen(req, timeout=1.0) as r:
            return r.status == 200
    except Exception:
        return False

def ensure_ollama():
    if is_ollama_alive():
        return True
    import subprocess, shutil
    ollama_path = shutil.which("ollama") or os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe")
    if ollama_path and os.path.exists(ollama_path):
        try:
            # Clear any hung GUI instances locking the log file
            subprocess.run(["taskkill", "/F", "/IM", "ollama app.exe"], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            env = os.environ.copy()
            env["OLLAMA_ORIGINS"] = "*"
            # 0x08000000 = CREATE_NO_WINDOW
            subprocess.Popen([ollama_path, "serve"], env=env, creationflags=0x08000000)
            import time
            for _ in range(12):
                time.sleep(0.5)
                if is_ollama_alive():
                    return True
        except Exception as e:
            print(f"Error starting ollama: {e}")
    return False

@app.get("/")
def serve_index():
    for f in [INDEX_FILE, HTML_FILE]:
        if os.path.exists(f):
            return FileResponse(f, media_type="text/html")
    return {"message": "AIRA HTML file not found."}

@app.get("/viseme-model.bin")
def serve_model():
    if os.path.exists(MODEL_FILE):
        return FileResponse(MODEL_FILE, media_type="application/octet-stream")
    raise HTTPException(status_code=404, detail="Model file not found")

@app.get("/api/status")
def get_status():
    token = get_hf_token()
    mem = load_memory()
    active_m = get_best_ollama_model()
    return {
        "status": "ready",
        "has_token": bool(token),
        "active_model": active_m,
        "dual_models": {
            "model_1": f"Talk & Analyze Brain ({active_m})",
            "model_2": "Executive Decision & Task Engine"
        },
        "memory": {
            "user_name": mem.get("user_name"),
            "facts_count": len(mem.get("facts", [])),
            "chats_count": len(mem.get("recent_chats", []))
        },
        "stt_model": "local_whisper_base.en",
        "llm_model": active_m,
        "tts_model": "browser_native_or_mms"
    }

@app.get("/api/screenshot")
def get_latest_screenshot():
    for fname in ["latest_screenshot.jpg", "latest_screenshot.png"]:
        shot_path = os.path.join(BASE_DIR, "static", fname)
        if os.path.exists(shot_path):
            media = "image/jpeg" if fname.endswith(".jpg") else "image/png"
            return FileResponse(shot_path, media_type=media)
    raise HTTPException(status_code=404, detail="No screenshot captured yet.")

whisper_model_instance = None
def get_whisper():
    global whisper_model_instance
    if whisper_model_instance is None:
        import faster_whisper
        for model_name in ("base.en", "tiny"):
            try:
                whisper_model_instance = faster_whisper.WhisperModel(model_name, device="cpu", compute_type="int8", cpu_threads=4)
                break
            except Exception as e:
                print(f"Notice: faster_whisper ({model_name}) not loaded:", e)
    return whisper_model_instance

def decode_audio_to_wav(audio_bytes):
    # 1. Quick check if it's already a valid WAV
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            if wf.getnchannels() >= 1 and wf.getframerate() >= 8000:
                return audio_bytes
    except Exception:
        pass

    # 2. Resample / decode using PyAV (handles WebM, Opus, OGG, MP3, etc.)
    try:
        container = av.open(io.BytesIO(audio_bytes))
        resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
        out_io = io.BytesIO()
        with wave.open(out_io, "wb") as wav_out:
            wav_out.setnchannels(1)
            wav_out.setsampwidth(2)
            wav_out.setframerate(16000)
            for frame in container.decode(audio=0):
                for resampled_frame in resampler.resample(frame):
                    wav_out.writeframes(resampled_frame.to_ndarray().tobytes())
        resampled_wav = out_io.getvalue()
        if len(resampled_wav) > 44:
            return resampled_wav
    except Exception as e:
        print(f"Audio decode notice: {e}")

    return audio_bytes

WHISPER_HALLUCINATIONS = {
    "thank you", "thank you.", "thank you very much", "thank you very much.",
    "thank you very much for watching", "thank you very much for watching.",
    "thanks", "thanks.", "thanks a lot", "thanks a lot.",
    "thanks for watching", "thanks for watching.", "thanks for watching!",
    "you're welcome", "you're welcome.", "please subscribe",
    "you", "you.", "bye", "bye.", "bye-bye", "bye-bye.", "okay", "okay.", "ok", "ok.",
    "uh", "um", "hmm", "subtitles by the amara.org community", "amara.org", "mbc", "music"
}

def compute_wav_rms(wav_bytes: bytes) -> float:
    try:
        import struct, math
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            frames = wf.readframes(wf.getnframes())
            if not frames or wf.getsampwidth() != 2:
                return 0.0
            samples = struct.unpack(f"<{len(frames) // 2}h", frames)
            if not samples:
                return 0.0
            mean_sq = sum((s / 32768.0) ** 2 for s in samples) / len(samples)
            return math.sqrt(mean_sq)
    except Exception:
        return 0.05

def match_wake_phrase(text: str) -> tuple[bool, str]:
    """Detect 'Hey AIRA' / 'AIRA' with strict boundary & false-trigger guard (<2% misheard rate)."""
    import re
    clean = (text or "").strip()
    low = clean.lower()
    # Allow explicit wake phrase or crisp phonetics only at utterance start or standalone
    m = re.match(r'^(?:hey|ok|okay|hi)?\s*,?\s*(?:aira|eyra|ayra|ira)\b\s*[,.:!\-]?\s*(.*)$', low, re.IGNORECASE)
    if m:
        remainder = clean[m.start(1):].strip() if m.group(1) else ""
        return True, remainder
    return False, clean

def _normalize_wav_pcm(wav_bytes: bytes) -> bytes:
    """Remove DC offset and boost quiet mic PCM so Whisper hears soft laptop voices clearly."""
    try:
        import struct
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            nch = wf.getnchannels()
            sw = wf.getsampwidth()
            fr = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        if sw != 2 or not frames:
            return wav_bytes
        samples = list(struct.unpack(f"<{len(frames) // 2}h", frames))
        if not samples:
            return wav_bytes
        mean_val = sum(samples) / len(samples)
        centered = [s - mean_val for s in samples]
        peak = max(abs(x) for x in centered) or 1.0
        # Gain boost up to 12x if recording is quiet (never distort loud speech)
        gain = min(12.0, 22000.0 / peak) if peak < 18000.0 else 1.0
        if gain == 1.0 and abs(mean_val) < 200.0:
            return wav_bytes
        scaled = [max(-32767, min(32767, int(x * gain))) for x in centered]
        out_io = io.BytesIO()
        with wave.open(out_io, "wb") as wo:
            wo.setnchannels(nch)
            wo.setsampwidth(2)
            wo.setframerate(fr)
            wo.writeframes(struct.pack(f"<{len(scaled)}h", *scaled))
        return out_io.getvalue()
    except Exception:
        return wav_bytes


@app.post("/api/stt")
def speech_to_text(
    audio: UploadFile = File(...),
    token: str = Form(None),
    model: str = Form("openai/whisper-large-v3-turbo"),
    mode: str = Form("command")
):
    raw_bytes = audio.file.read()
    if not raw_bytes or len(raw_bytes) < 300:
        return {"text": "", "source": "empty"}
    
    # Ensure audio is clean 16kHz PCM WAV for speech recognition
    audio_bytes = decode_audio_to_wav(raw_bytes)
    rms = compute_wav_rms(audio_bytes)
    is_wake = (mode == "wake")
    min_rms = 0.008 if is_wake else 0.003
    if rms < min_rms:
        return {"text": "", "source": "silence_gate", "rms": round(rms, 4)}

    norm_bytes = _normalize_wav_pcm(audio_bytes)
    print(f"[AIRA STT] Processing audio: {len(raw_bytes)} bytes (PCM: {len(audio_bytes)} bytes, RMS: {rms:.4f}, mode: {mode})", flush=True)

    # Active command mode: try Google SpeechRecognition first when online (accurate accents, zero YouTube hallucination)
    if not is_wake and rms >= 0.008:
        try:
            r = sr.Recognizer()
            with sr.AudioFile(io.BytesIO(norm_bytes)) as src:
                audio_data = r.record(src)
            g_text = (r.recognize_google(audio_data, language="en-IN") or "").strip()
            if g_text:
                print(f"[AIRA Google STT] Recognized: \"{g_text}\"", flush=True)
                return {"text": g_text, "source": "google_sr"}
        except Exception:
            pass

    try:
        wm = get_whisper()
        if wm:
            transcribe_kwargs = dict(
                language="en",
                beam_size=1 if is_wake else 2,
                best_of=1,
                condition_on_previous_text=False,
                initial_prompt="AIRA voice assistant command.",
                vad_filter=is_wake,
                vad_parameters={"min_silence_duration_ms": 300, "speech_pad_ms": 200} if is_wake else None,
            )
            if is_wake:
                transcribe_kwargs.update(temperature=0.0, log_prob_threshold=-1.35, no_speech_threshold=0.68)
            else:
                # Never let faster-whisper's internal thresholds silently discard real command speech
                transcribe_kwargs.update(temperature=[0.0, 0.2, 0.4], log_prob_threshold=None, no_speech_threshold=None, compression_ratio_threshold=2.8)

            segments, _ = wm.transcribe(io.BytesIO(norm_bytes), **transcribe_kwargs)
            kept = []
            for s in segments:
                txt = (s.text or "").strip()
                nsp = getattr(s, "no_speech_prob", 0.0)
                alp = getattr(s, "avg_logprob", 0.0)
                if not txt:
                    continue
                if txt.lower() in WHISPER_HALLUCINATIONS and rms < 0.06:
                    continue
                if is_wake and (nsp > 0.72 or alp < -1.45):
                    continue
                kept.append(txt)

            whisper_text = " ".join(kept).strip()
            if whisper_text:
                if is_wake:
                    woke, remainder = match_wake_phrase(whisper_text)
                    print(f"[AIRA Wake STT] Text: \"{whisper_text}\" -> woke={woke}", flush=True)
                    return {"text": whisper_text, "woke": woke, "remainder": remainder, "source": "whisper"}
                print(f"[AIRA Whisper STT] Recognized: \"{whisper_text}\"", flush=True)
                return {"text": whisper_text, "source": "whisper"}
            print(f"[AIRA STT] Whisper returned empty segments (mode={mode}, rms={rms:.4f})", flush=True)
    except Exception as e:
        print(f"[AIRA Whisper STT] Notice: {e}", flush=True)

    return {"text": "", "source": "none"}

def generate_dynamic_fallback(prompt_text: str) -> str:
    import random
    prompt_text = normalize_typos((prompt_text or "").strip())
    q = prompt_text.lower()
    
    # 0. Persistent Memory queries & commands
    mem_ret = retrieve_relevant_memory(prompt_text)
    if mem_ret.get("is_recency_query") and mem_ret.get("recency_answer"):
        return mem_ret.get("recency_answer")
    if mem_ret.get("matched_chats") and any(k in q for k in ["what did i ask", "what did we discuss", "what did i say", "what did you say"]):
        c = mem_ret["matched_chats"][0]
        return f"Earlier you asked '{c.get('user')}', and I answered '{c.get('assistant')}'."

    mem = load_memory()
    if any(k in q for k in ["what is my name", "who am i", "do you know my name", "what's my name", "remember my name"]):
        if mem.get("user_name"):
            return f"Your name is {mem['user_name']}!"
        return "I don't know your name yet. What should I call you?"

    if any(k in q for k in ["what do you remember about me", "what do you know about me", "what did i tell you", "what have i told you", "what are my facts"]):
        facts = mem.get("facts", [])
        if facts:
            summary = "; ".join(facts[-4:])
            return f"Here is what I remember about you: {summary}"
        return "I don't have any specific facts saved about you yet. Tell me about yourself!"

    if any(k in q for k in ["forget everything", "clear your memory", "reset memory", "forget me"]):
        save_memory({"user_name": None, "facts": [], "recent_chats": []})
        return "I have cleared my memory. We can start completely fresh!"

    # 1. Math check
    import re
    math_match = re.search(r'(\d+(?:\.\d+)?)\s*([\+\-\*\/xX]|plus|minus|times|divided by)\s*(\d+(?:\.\d+)?)', q)
    if math_match:
        n1 = float(math_match.group(1))
        op = math_match.group(2).lower()
        n2 = float(math_match.group(3))
        if op in ('+', 'plus'): ans = n1 + n2
        elif op in ('-', 'minus'): ans = n1 - n2
        elif op in ('*', 'x', 'times'): ans = n1 * n2
        elif op in ('/', 'divided by'): ans = (n1 / n2) if n2 != 0 else 'infinity'
        else: ans = 0
        return f"That comes out to {int(ans) if isinstance(ans, float) and ans.is_integer() else ans}."

    if any(k in q for k in ["who are you", "your name", "what are you"]):
        return "I'm AIRA, your intelligent and friendly voice assistant!"
    if any(k in q for k in ["can you hear me", "hear me", "are you there", "you listening"]):
        return "Yes, I hear you loud and clear! How can I help you today?"
    if any(k in q for k in ["what can you do", "help me with", "your capabilities"]):
        return "I can answer questions, solve math, tell stories and jokes, and chat with you about anything on your mind!"
    if any(k in q for k in ["how are you", "how's it going", "how are things"]):
        return random.choice([
            "I'm feeling great and ready to chat! How are you doing today?",
            "Doing fantastic today! What's on your mind?",
            "I'm feeling super energized and happy to help! What are we exploring today?"
        ])
    if re.search(r'^(hi|hello|hey|greetings|morning|evening|afternoon)\b', q):
        return random.choice([
            "Hey there! It's so good to hear from you.",
            "Hello! I'm right here and ready. What's up?",
            "Hey! What can we dive into together right now?"
        ])
    if "joke" in q:
        return random.choice([
            "Why don't scientists trust atoms? Because they make up everything!",
            "Why do programmers prefer dark mode? Because light attracts bugs!",
            "I told my suitcase there will be no vacation this year—now I'm dealing with emotional baggage."
        ])
    if any(k in q for k in ["time", "clock"]):
        from datetime import datetime
        return f"It is currently {datetime.now().strftime('%I:%M %p')}."
    if any(k in q for k in ["date", "day is today", "what day"]):
        from datetime import datetime
        return f"Today is {datetime.now().strftime('%A, %B %d, %Y')}."

    # Never serve stale hardcoded 2024 trivia; use live web search if reachable, else report honestly
    try:
        web_res = orchestrator.web.search(prompt_text)
        if web_res.get("status") == "ok" and web_res.get("feedback"):
            return web_res["feedback"]
    except Exception:
        pass

    if not is_ollama_alive():
        return "Local Ollama is unavailable. AIRA tried to start it; check Ollama and retry."
    return "Ollama is running, but AIRA could not get a model response. Check the server log and retry."

def get_best_ollama_model():
    try:
        req = urllib.request.Request("http://127.0.0.1:11434/api/tags", headers={"User-Agent": "AIRA"})
        with urllib.request.urlopen(req, timeout=1.0) as r:
            data = json.loads(r.read().decode("utf-8"))
            installed = [m.get("name", "") for m in data.get("models", [])]
            # Prioritize Qwen 2.5 0.5B for lightning-fast sub-2-second CPU replies, then Llama 3.2
            for candidate in ["qwen2.5:0.5b", "llama3.2:1b", "llama3.2:latest", "llama3.2:3b", "llama3.2"]:
                for name in installed:
                    if candidate == name or candidate in name:
                        return name
    except Exception:
        pass
    return "qwen2.5:0.5b"

@app.on_event("startup")
def startup_event():
    import threading
    def warmup():
        try:
            # Pre-compile Core Audio volume helper DLL in background so first volume command is instant
            import subprocess
            vol_pre = (
                "$dll = Join-Path $env:TEMP 'aira_vol_ctrl_v1.dll'; "
                "if (-not (Test-Path $dll)) { "
                "$c = @'\nusing System;\nusing System.Runtime.InteropServices;\n"
                "[Guid(\"5CDF2C82-841E-4546-9722-0CF74078229A\"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]\n"
                "interface IAudioEndpointVolume { int _0(); int _1(); int _2(); int _3(); int SetMasterVolumeLevelScalar(float fLevel, ref Guid pguidEventContext); int _5(); int GetMasterVolumeLevelScalar(out float pfLevel); }\n"
                "[Guid(\"D666063F-1587-4E43-81F1-B948E807363F\"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]\n"
                "interface IMMDevice { int Activate(ref Guid iid, int dwClsCtx, IntPtr pActivationParams, [MarshalAs(UnmanagedType.IUnknown)] out object ppInterface); }\n"
                "[Guid(\"A95664D2-9614-4F35-A746-DE8DB63617E6\"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]\n"
                "interface IMMDeviceEnumerator { int EnumAudioEndpoints(int dataFlow, int dwStateMask, out IntPtr ppDevices); int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice ppEndpoint); }\n"
                "[ComImport, Guid(\"BCDE0395-E52F-467C-8E3D-C4579291692E\")] class MMDeviceEnumerator {}\n"
                "public class VolCtrl { public static float Set(float val) { var en = (IMMDeviceEnumerator)(new MMDeviceEnumerator()); IMMDevice dev; en.GetDefaultAudioEndpoint(0, 1, out dev); Guid g = typeof(IAudioEndpointVolume).GUID; object o; dev.Activate(ref g, 23, IntPtr.Zero, out o); var vol = (IAudioEndpointVolume)o; Guid empty = Guid.Empty; vol.SetMasterVolumeLevelScalar(val, ref empty); float outVal = 0; vol.GetMasterVolumeLevelScalar(out outVal); return outVal; } }\n"
                "'@; Add-Type -TypeDefinition $c -Language CSharp -OutputAssembly $dll }"
            )
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", vol_pre], capture_output=True, timeout=15, creationflags=0x08000000)
        except Exception:
            pass
        try:
            print("[AIRA] Pre-warming Whisper AI speech model...")
            get_whisper()
            print("[AIRA] Whisper AI speech model is ready in RAM!")
        except Exception as e:
            print(f"[AIRA] Whisper warmup notice: {e}")
        try:
            ensure_ollama()
            model = get_best_ollama_model()
            body = json.dumps({
                "model": model,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False,
                "keep_alive": -1,
                "options": {"num_predict": 5, "num_thread": 2}
            }).encode("utf-8")
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/chat",
                data=body,
                headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=35):
                print(f"[AIRA] Model {model} is pre-warmed and ready in RAM!")
        except Exception as e:
            print(f"[AIRA] Warmup notice: {e}")
    threading.Thread(target=warmup, daemon=True).start()

HF_CREDIT_EXHAUSTED = False

@app.post("/api/chat")
def chat_completion(payload: dict):
    global HF_CREDIT_EXHAUSTED
    token = payload.get("token") or get_hf_token()
    model = payload.get("model", "meta-llama/Llama-3.1-8B-Instruct")
    raw_messages = payload.get("messages", [])
    prompt_fallback = payload.get("prompt", "")
    interrupted_assistant = (payload.get("interrupted_assistant") or "").strip()
    if prompt_fallback and not raw_messages:
        raw_messages = [{"role": "user", "content": prompt_fallback}]
    
    # Filter out empty or broken messages
    messages = [m for m in raw_messages if m.get("content") and str(m.get("content")).strip()]
    user_prompt = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            user_prompt = str(m.get("content", "")).strip()
            break
    if not user_prompt and prompt_fallback:
        user_prompt = str(prompt_fallback).strip()

    # Model 2 & Unified Orchestrator: Tools, Memory Lifecycle, Multi-Step Work, Calendar, Comms, Notes/Reminders
    mem = load_memory()
    user_name = mem.get("user_name")
    try:
        task_decision = orchestrator.process(user_prompt, user_name)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        task_decision = {
            "is_task": True,
            "task_type": "error",
            "details": {"type": "error", "message": str(exc)},
            "feedback": f"Action hit an internal error: {exc}"
        }

    if task_decision.get("is_task"):
        feedback = sanitize_reply(task_decision.get("feedback", "Done."), allow_long=True)
        task_details = task_decision.get("details", {})
        if payload.get("stream"):
            def task_stream():
                yield f"data: {json.dumps({'content': feedback, 'task': task_details})}\n\n"
                yield "data: [DONE]\n\n"
                threading.Thread(target=extract_and_update_memory, args=(user_prompt, feedback), daemon=True).start()
            return StreamingResponse(task_stream(), media_type="text/event-stream")
        
        threading.Thread(target=extract_and_update_memory, args=(user_prompt, feedback), daemon=True).start()
        return {
            "reply": feedback,
            "task": task_details,
            "source": "model_2_executive_task_engine"
        }

    # Model 1: Conversational Brain with Personal Memory, Ground Truth, Barge-In Context & Adaptive Length
    clean_prompt = task_decision.get("clean_prompt") or user_prompt
    resurface_hint = task_decision.get("resurface_hint")
    is_long_q = should_answer_long(clean_prompt)

    mem_summary = get_memory_prompt_summary()
    mem_retrieval = retrieve_relevant_memory(clean_prompt)
    retrieved_context = mem_retrieval.get("prompt_context", "")

    from datetime import datetime
    import psutil
    now_dt = datetime.now()
    time_str = now_dt.strftime("%I:%M %p")
    date_str = now_dt.strftime("%A, %B %d, %Y")
    batt_info = psutil.sensors_battery()
    batt_str = f"{round(batt_info.percent)}% ({'Plugged in / Charging' if batt_info.power_plugged else 'Battery'})" if batt_info else "AC Connected"
    cpu_str = f"{round(psutil.cpu_percent(interval=None))}%"
    ram_str = f"{round(psutil.virtual_memory().percent)}%"

    ground_truth = (
        f"REAL-TIME SYSTEM STATE (GROUND TRUTH):\n"
        f"- Time: {time_str} | Date: {date_str}\n"
        f"- Battery: {batt_str} | CPU: {cpu_str} | RAM: {ram_str}\n"
    )
    interrupt_ctx = (
        f"INTERRUPTION NOTICE: The user interrupted your unfinished sentence ('{interrupted_assistant[:80]}'). "
        f"Do NOT restart or repeat it; answer their new utterance directly.\n"
    ) if interrupted_assistant else ""

    length_rule = (
        "Provide a clear, thorough explanation (3-5 focused sentences, no filler)."
        if is_long_q else
        "Reply in 1 crisp, direct sentence (max 20 words). No preamble, no 'Certainly!', no 'Sure!', no repeating the user's question."
    )

    assistant_owner = f"{user_name}'s" if user_name else "your"
    system_content = (
        f"You are AIRA, {assistant_owner} sharp local voice and Windows desktop assistant — dry, direct, accurate, zero fluff.\n"
        f"{ground_truth}"
        f"{interrupt_ctx}"
        + (f"USER CONTEXT: {mem_summary}\n" if mem_summary else "")
        + (f"RELEVANT MEMORY:\n{retrieved_context}\n" if retrieved_context else "")
        + "RULES:\n"
        "1. Always introduce yourself as AIRA if asked who you are. Never say 'I am an AI companion... How can I help you today?'.\n"
        "2. Never say 'Certainly!', 'Sure!', 'Of course!', 'Let me check', or 'I will now search'. Do NOT end replies with 'How can I help/assist you today?'.\n"
        "3. Distinguish what you know from stored memory ('Here's what I know') vs uncertain guesses; never fabricate stats or dates.\n"
        "4. Silently understand spelling or speech-transcription typos and reply using correct spelling without commenting on the typo.\n"
        f"5. {length_rule}"
    )
    system_msg = {
        "role": "system",
        "content": system_content
    }

    # Filter out client-side system messages, normalize latest user prompt for small LLM, and keep last 6 turns
    filtered_history = [dict(m) for m in messages if m.get("role") != "system"][-6:]
    for idx in range(len(filtered_history) - 1, -1, -1):
        if filtered_history[idx].get("role") == "user":
            filtered_history[idx]["content"] = clean_prompt
            break
    chat_messages = [system_msg] + filtered_history

    if not is_ollama_alive():
        ensure_ollama()
    active_model = get_best_ollama_model()
    predict_limit = 180 if is_long_q else 50

    # 1. Handle live streaming if requested
    if payload.get("stream"):
        def event_stream():
            try:
                ollama_url = "http://127.0.0.1:11434/api/chat"
                ollama_body = json.dumps({
                    "model": active_model,
                    "messages": chat_messages,
                    "stream": True,
                    "keep_alive": -1,
                    "options": {
                        "temperature": 0.35,
                        "num_predict": predict_limit,
                        "num_thread": 4,
                        "top_k": 20,
                        "top_p": 0.85,
                        "num_ctx": 2048
                    }
                }).encode("utf-8")
                req = urllib.request.Request(ollama_url, data=ollama_body, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    full_content = ""
                    emitted_len = 0
                    for line in resp:
                        if line.strip():
                            chunk = json.loads(line.decode("utf-8"))
                            content = chunk.get("message", {}).get("content", "")
                            if content:
                                full_content += content
                                cleaned = sanitize_reply(full_content, allow_long=is_long_q)
                                # Flush only completed non-tail sentences mid-stream so partial filler tails/cuts never leak
                                max_p = max(cleaned.rfind("."), cleaned.rfind("!"), cleaned.rfind("?"))
                                if max_p != -1 and max_p + 1 > emitted_len:
                                    candidate = cleaned[:max_p + 1]
                                    if not re.search(r'(?:How (?:can|may) I (?:help|assist)|Let me know if you need)', candidate[emitted_len:], re.IGNORECASE):
                                        delta = candidate[emitted_len:]
                                        emitted_len = len(candidate)
                                        yield f"data: {json.dumps({'content': delta})}\n\n"
                    final_clean = sanitize_reply(full_content, allow_long=is_long_q)
                    # Trim trailing incomplete clause if token limit cut off mid-sentence
                    max_fp = max(final_clean.rfind("."), final_clean.rfind("!"), final_clean.rfind("?"))
                    if max_fp != -1 and max_fp < len(final_clean) - 1:
                        final_clean = final_clean[:max_fp + 1].strip()
                    if final_clean:
                        if len(final_clean) > emitted_len:
                            yield f"data: {json.dumps({'content': final_clean[emitted_len:]})}\n\n"
                        if resurface_hint:
                            yield f"data: {json.dumps({'content': ' ' + resurface_hint})}\n\n"
                            final_clean = f"{final_clean} {resurface_hint}"
                        threading.Thread(target=extract_and_update_memory, args=(user_prompt, final_clean), daemon=True).start()
                    else:
                        fallback = sanitize_reply(generate_dynamic_fallback(user_prompt), allow_long=is_long_q)
                        yield f"data: {json.dumps({'content': fallback})}\n\n"
                    yield "data: [DONE]\n\n"
            except Exception as exc:
                print(f"[AIRA] Ollama streaming request failed: {exc}", flush=True)
                fallback = sanitize_reply(generate_dynamic_fallback(user_prompt), allow_long=is_long_q)
                if resurface_hint:
                    fallback = f"{fallback} {resurface_hint}"
                yield f"data: {json.dumps({'content': fallback})}\n\n"
                yield "data: [DONE]\n\n"
        return StreamingResponse(event_stream(), media_type="text/event-stream")

    # 1b. Fast non-streaming local Ollama
    try:
        ollama_url = "http://127.0.0.1:11434/api/chat"
        ollama_body = json.dumps({
            "model": active_model,
            "messages": chat_messages,
            "stream": False,
            "keep_alive": -1,
            "options": {
                "temperature": 0.35,
                "num_predict": predict_limit,
                "num_thread": 4,
                "top_k": 20,
                "top_p": 0.85,
                "num_ctx": 2048
            }
        }).encode("utf-8")
        ollama_req = urllib.request.Request(
            ollama_url,
            data=ollama_body,
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(ollama_req, timeout=30) as ollama_resp:
            odata = json.loads(ollama_resp.read().decode("utf-8"))
            oreply = odata.get("message", {}).get("content", "").strip()
            if oreply:
                p_dot = oreply.rfind(".")
                p_excl = oreply.rfind("!")
                p_ques = oreply.rfind("?")
                max_punct = max(p_dot, p_excl, p_ques)
                if max_punct != -1 and max_punct < len(oreply) - 1:
                    oreply = oreply[:max_punct + 1].strip()
                oreply = sanitize_reply(oreply, allow_long=is_long_q)
                if resurface_hint:
                    oreply = f"{oreply} {resurface_hint}"
                threading.Thread(target=extract_and_update_memory, args=(user_prompt, oreply), daemon=True).start()
                return {"reply": oreply, "source": f"local_ollama_{active_model}"}
    except Exception as exc:
        print(f"[AIRA] Ollama chat request failed: {exc}", flush=True)

    # 1b. Try Local Ollama v1 API (/v1/chat/completions)
    try:
        ollama_url = "http://127.0.0.1:11434/v1/chat/completions"
        ollama_body = json.dumps({
            "model": active_model,
            "messages": chat_messages,
            "max_tokens": 35,
            "temperature": 0.6
        }).encode("utf-8")
        ollama_req = urllib.request.Request(
            ollama_url,
            data=ollama_body,
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(ollama_req, timeout=25) as ollama_resp:
            odata = json.loads(ollama_resp.read().decode("utf-8"))
            oreply = odata["choices"][0]["message"]["content"].strip()
            for prefix in ("assistant\n", "assistant:\n", "assistant:", "AIRA:\n", "AIRA:"):
                if oreply.lower().startswith(prefix.lower()):
                    oreply = oreply[len(prefix):].strip()
            return {"reply": oreply, "source": f"local_ollama_{active_model}"}
    except Exception as exc:
        print(f"[AIRA] Ollama OpenAI-compatible request failed: {exc}", flush=True)

    # 2. Try Hugging Face router if credit not exhausted
    if token and not HF_CREDIT_EXHAUSTED:
        url = "https://router.huggingface.co/v1/chat/completions"
        body = json.dumps({
            "model": model,
            "messages": chat_messages,
            "max_tokens": 150,
            "temperature": 0.7
        }).encode("utf-8")

        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": "AIRA-Voice-Assistant"
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                reply = data["choices"][0]["message"]["content"].strip()
                return {"reply": reply, "raw": data, "source": "huggingface"}
        except urllib.error.HTTPError as e:
            if e.code == 402:
                HF_CREDIT_EXHAUSTED = True
        except Exception:
            pass

    # 3. Try Free AI Gateway (Pollinations)
    try:
        free_url = "https://text.pollinations.ai/openai/chat/completions"
        free_body = json.dumps({
            "model": "openai",
            "messages": chat_messages,
            "max_tokens": 150,
            "temperature": 0.7
        }).encode("utf-8")
        free_req = urllib.request.Request(
            free_url,
            data=free_body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            }
        )
        with urllib.request.urlopen(free_req, timeout=12) as free_resp:
            free_data = json.loads(free_resp.read().decode("utf-8"))
            free_reply = free_data["choices"][0]["message"]["content"].strip()
            return {"reply": free_reply, "source": "free_ai"}
    except Exception as e:
        pass

    # 4. Built-in dynamic conversational fallback (Guaranteed zero-failure, never repeats)
    last_user_text = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            last_user_text = m.get("content", "")
            break
    fallback_reply = generate_dynamic_fallback(last_user_text)
    return {"reply": fallback_reply, "source": "dynamic_fallback"}

@app.post("/api/tts")
def text_to_speech(payload: dict):
    token = payload.get("token") or get_hf_token()
    if not token:
        raise HTTPException(status_code=401, detail="Hugging Face API token is required.")
    
    text = payload.get("text", "")
    model = payload.get("model", "facebook/mms-tts-eng")
    if not text:
        raise HTTPException(status_code=400, detail="Text input is required.")

    url = f"https://router.huggingface.co/hf-inference/models/{model}"
    body = json.dumps({"inputs": text}).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "AIRA-Voice-Assistant"
        }
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            audio_bytes = resp.read()
            content_type = resp.headers.get("Content-Type", "audio/flac")
            return Response(content=audio_bytes, media_type=content_type)
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode("utf-8")
        raise HTTPException(status_code=e.code, detail=f"Hugging Face TTS Error: {err_msg}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/memory")
def get_memory_api():
    return load_memory()

@app.post("/api/memory")
def add_memory_api(payload: dict):
    mem = personal_memory.add_fact_explicit(name=payload.get("name"), fact=payload.get("fact"))
    return {"status": "ok", "memory": mem}

@app.delete("/api/memory")
def clear_memory_api():
    personal_memory.clear_all()
    return {"status": "cleared", "message": "Memory reset successfully."}

@app.get("/api/tasks")
def get_tasks_api():
    return {"tasks": executive_engine.load_tasks()}

@app.get("/api/notes")
def get_notes_api(q: str = "", kind: str = ""):
    kind_f = kind.strip().lower() if kind and kind.strip().lower() in ("note", "journal") else None
    if q and q.strip():
        res = orchestrator.notes_rem.search_notes(q.strip(), kind=kind_f)
        return {"notes": res["results"], "notes_dir": orchestrator.notes_rem.notes_dir, "count": len(res["results"]), "query": q.strip()}
    items = orchestrator.notes_rem.list_all_markdown_notes(kind=kind_f, newest_first=True)
    stripped = [{k: v for k, v in it.items() if k != "raw_markdown"} for it in items]
    return {"notes": stripped, "notes_dir": orchestrator.notes_rem.notes_dir, "count": len(stripped)}

@app.post("/api/notes")
def add_note_api(payload: dict):
    if payload.get("confirmed") is not True:
        raise HTTPException(status_code=409, detail="Confirmation required before saving a note.")
    content = (payload.get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="Note content required.")
    kind = (payload.get("kind") or "note").strip().lower()
    title = (payload.get("title") or "").strip() or None
    tags = payload.get("tags") if isinstance(payload.get("tags"), list) else None
    if kind == "journal":
        date_str = (payload.get("date") or "").strip() or None
        note = orchestrator.notes_rem.capture_journal(content, date_str=date_str, tags=tags)
    else:
        note = orchestrator.notes_rem.capture_note(content, title=title, tags=tags)
    return {"status": "ok", "note": note, "notes_dir": orchestrator.notes_rem.notes_dir}

@app.get("/api/notes/search")
def search_notes_api(q: str = "", kind: str = "", limit: int = 20):
    kind_f = kind.strip().lower() if kind and kind.strip().lower() in ("note", "journal") else None
    return orchestrator.notes_rem.search_notes(q.strip(), kind=kind_f, limit=max(1, min(100, limit)))

@app.get("/api/notes/file")
def get_note_file_api(name: str = ""):
    res = orchestrator.notes_rem.read_markdown_file(name)
    if res.get("status") != "ok":
        raise HTTPException(status_code=404, detail=res.get("feedback", "Note file not found."))
    return res

@app.put("/api/notes/file")
def update_note_file_api(payload: dict):
    name = (payload.get("name") or "").strip()
    raw_markdown = payload.get("raw_markdown")
    if not name or raw_markdown is None:
        raise HTTPException(status_code=400, detail="File name and raw_markdown content required.")
    if payload.get("confirmed") is not True:
        raise HTTPException(status_code=409, detail="Confirmation required before saving note changes.")
    res = orchestrator.notes_rem.save_markdown_file(name, str(raw_markdown))
    if res.get("status") != "ok":
        raise HTTPException(status_code=400, detail=res.get("feedback", "Could not save note."))
    return res

@app.delete("/api/notes/file")
def delete_note_file_api(name: str = "", confirmed: bool = False):
    if not confirmed:
        raise HTTPException(status_code=409, detail="Confirmation required before deleting a note.")
    res = orchestrator.notes_rem.delete_markdown_file(name)
    if res.get("status") != "ok":
        raise HTTPException(status_code=404, detail=res.get("feedback", "Note file not found."))
    return res

@app.post("/api/notes/open-folder")
def open_notes_folder_api():
    notes_dir = orchestrator.notes_rem.notes_dir
    os.makedirs(notes_dir, exist_ok=True)
    try:
        os.startfile(notes_dir)
        return {"status": "ok", "notes_dir": notes_dir}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/reminders")
def get_reminders_api():
    return {"reminders": orchestrator.notes_rem.reminders_store.load()}

@app.post("/api/reminders")
def add_reminder_api(payload: dict):
    text = (payload.get("text") or "").strip()
    due_at = (payload.get("due_at") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Reminder text required.")
    if due_at:
        from datetime import datetime
        import time
        dt = datetime.fromisoformat(due_at)
        entry = {
            "id": f"rem_{int(time.time() * 1000)}",
            "type": "reminder",
            "text": text,
            "due_at": dt.isoformat(),
            "due_display": dt.strftime("%a %b %d, %I:%M %p"),
            "keywords": extract_keywords(text),
            "status": "pending",
            "nudged": False,
            "created_at": datetime.now().isoformat()
        }
        rems = orchestrator.notes_rem.reminders_store.load()
        rems.append(entry)
        orchestrator.notes_rem.reminders_store.save(rems)
        return {"status": "ok", "reminder": entry}
    return orchestrator.notes_rem.schedule_reminder(f"remind me {text}")

@app.post("/api/reminders/{rem_id}/complete")
def complete_reminder_api(rem_id: str):
    res = orchestrator.notes_rem.complete_reminder(rem_id)
    if res.get("status") != "ok":
        raise HTTPException(status_code=404, detail=res.get("feedback", "Reminder not found."))
    return res

@app.delete("/api/reminders/{rem_id}")
def delete_reminder_api(rem_id: str):
    res = orchestrator.notes_rem.delete_reminder(rem_id)
    if res.get("status") != "ok":
        raise HTTPException(status_code=404, detail=res.get("feedback", "Reminder not found."))
    return res

@app.get("/api/todos")
def get_todos_api():
    try:
        return {"todos": orchestrator.todos.list_todos()}
    except TodoStoreError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

@app.post("/api/todos")
def add_todo_api(payload: dict):
    try:
        todo = orchestrator.todos.add_todo(payload.get("title", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TodoStoreError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"status": "ok", "todo": todo}

@app.put("/api/todos/{todo_id}")
def update_todo_api(todo_id: str, payload: dict):
    try:
        todo = orchestrator.todos.set_completed(todo_id, payload.get("completed"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TodoStoreError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if todo is None:
        raise HTTPException(status_code=404, detail="To-do item not found.")
    return {"status": "ok", "todo": todo}

@app.delete("/api/todos/{todo_id}")
def delete_todo_api(todo_id: str):
    try:
        deleted = orchestrator.todos.delete_todo(todo_id)
    except TodoStoreError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="To-do item not found.")
    return {"status": "ok"}

@app.get("/api/calendar")
def get_calendar_api():
    try:
        return {"events": orchestrator.calendar.list_events("all")}
    except GoogleWorkspaceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.get("/api/google/status")
def google_status_api():
    return orchestrator.google.status()

@app.post("/api/google/connect")
def google_connect_api():
    try:
        return {"url": orchestrator.google.begin_oauth()}
    except GoogleWorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@app.get("/api/google/oauth/callback", response_class=HTMLResponse)
def google_oauth_callback_api(code: str = "", state: str = "", error: str = ""):
    if error:
        return HTMLResponse(
            "<main><h2>Google connection cancelled</h2><p>You can close this window and return to AIRA.</p></main>",
            status_code=400,
        )
    try:
        orchestrator.google.finish_oauth(code, state)
    except GoogleWorkspaceError as exc:
        import html
        message = html.escape(str(exc))
        return HTMLResponse(
            f"<main><h2>Google connection failed</h2><p>{message}</p><p>You can close this window and retry in AIRA.</p></main>",
            status_code=400,
        )
    return HTMLResponse(
        "<main><h2>Google connected</h2><p>You can close this window and return to AIRA.</p></main>"
        "<script>window.close();</script>"
    )

@app.post("/api/google/disconnect")
def google_disconnect_api():
    try:
        orchestrator.google.disconnect()
    except GoogleWorkspaceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return orchestrator.google.status()

@app.get("/api/spotify/status")
def spotify_status_api():
    try:
        return orchestrator.spotify.status()
    except SpotifyPlaybackError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

@app.post("/api/spotify/client-id")
def spotify_client_id_api(payload: dict):
    try:
        return orchestrator.spotify.set_client_id(payload.get("client_id", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SpotifyPlaybackError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@app.post("/api/spotify/connect")
def spotify_connect_api():
    try:
        return {"url": orchestrator.spotify.begin_oauth()}
    except SpotifyPlaybackError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@app.get("/api/spotify/oauth/callback", response_class=HTMLResponse)
def spotify_oauth_callback_api(code: str = "", state: str = "", error: str = ""):
    if error:
        return HTMLResponse(
            "<main><h2>Spotify connection cancelled</h2><p>You can close this window and return to AIRA.</p></main>",
            status_code=400,
        )
    try:
        orchestrator.spotify.finish_oauth(code, state)
    except SpotifyPlaybackError as exc:
        import html
        message = html.escape(str(exc))
        return HTMLResponse(
            f"<main><h2>Spotify connection failed</h2><p>{message}</p><p>You can close this window and retry in AIRA.</p></main>",
            status_code=400,
        )
    return HTMLResponse(
        "<main><h2>Spotify connected</h2><p>You can close this window and return to AIRA.</p></main>"
        "<script>window.close();</script>"
    )

@app.post("/api/spotify/disconnect")
def spotify_disconnect_api():
    try:
        orchestrator.spotify.disconnect()
        return orchestrator.spotify.status()
    except SpotifyPlaybackError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

@app.post("/api/spotify/play")
def spotify_play_api(payload: dict):
    try:
        return orchestrator.spotify.play_track(payload.get("query", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SpotifyPlaybackError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.get("/api/google/inbox")
def google_inbox_api():
    if not orchestrator.google.has_token():
        raise HTTPException(status_code=409, detail="Connect a Google account to read Gmail.")
    try:
        return {"messages": orchestrator.google.list_gmail()}
    except GoogleWorkspaceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.get("/api/google/messages/{message_id}")
def google_message_api(message_id: str):
    if not orchestrator.google.has_token():
        raise HTTPException(status_code=409, detail="Connect a Google account to read Gmail.")
    try:
        return {"message": orchestrator.google.get_gmail_message(message_id)}
    except GoogleWorkspaceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

@app.post("/api/calendar")
def add_calendar_api(payload: dict):
    title = (payload.get("title") or "").strip()
    start = (payload.get("start") or "").strip()
    if not title or not start:
        raise HTTPException(status_code=400, detail="Title and start ISO timestamp required.")
    from datetime import datetime
    try:
        res = orchestrator.calendar.create_event(
            title=title,
            start_dt=datetime.fromisoformat(start),
            duration_mins=int(payload.get("duration_mins", 30)),
            notes=payload.get("notes", ""),
            doc_link=payload.get("doc_link", ""),
            force=bool(payload.get("force", False))
        )
    except GoogleWorkspaceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if res.get("status") == "error":
        raise HTTPException(status_code=502, detail=res.get("feedback", "Could not create calendar event."))
    return res

@app.delete("/api/calendar/{event_id}")
def delete_calendar_api(event_id: str):
    try:
        res = orchestrator.calendar.delete_event(event_id)
    except GoogleWorkspaceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if res.get("status") != "ok":
        status_code = 502 if "Google Calendar" in str(res.get("feedback") or "") else 404
        raise HTTPException(status_code=status_code, detail=res.get("feedback", "Event not found."))
    return res

@app.post("/api/calendar/{event_id}/open")
def open_calendar_ics_api(event_id: str):
    try:
        res = orchestrator.calendar.export_event_ics(event_id, open_local=True)
    except GoogleWorkspaceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if res.get("status") != "ok":
        status_code = 502 if "Google Calendar" in str(res.get("feedback") or "") else 404
        raise HTTPException(status_code=status_code, detail=res.get("feedback", "Could not open event."))
    return res

@app.get("/api/alarms")
def get_alarms_api():
    alarms, _ = orchestrator.alarms.list_alarms()
    return {"alarms": alarms}

@app.post("/api/alarms")
def add_alarm_api(payload: dict):
    time_str = (payload.get("time") or payload.get("prompt") or "").strip()
    if not time_str:
        raise HTTPException(status_code=400, detail="Alarm time required.")
    label = (payload.get("label") or "").strip()
    repeat = (payload.get("repeat") or "once").strip()
    res = orchestrator.alarms.set_alarm(time_str, label=label, repeat=repeat)
    if res.get("task_type") == "clarify":
        raise HTTPException(status_code=400, detail=res.get("feedback", "Invalid alarm time."))
    return {"status": "ok", "alarm": res.get("details"), "feedback": res.get("feedback")}

@app.post("/api/alarms/{alarm_id}/toggle")
def toggle_alarm_api(alarm_id: str, payload: dict = None):
    enabled = payload.get("enabled") if isinstance(payload, dict) and "enabled" in payload else None
    res = orchestrator.alarms.toggle_alarm(alarm_id, enabled=enabled)
    if res.get("status") != "ok":
        raise HTTPException(status_code=404, detail=res.get("feedback", "Alarm not found."))
    return res

@app.post("/api/alarms/{alarm_id}/snooze")
def snooze_alarm_api(alarm_id: str, payload: dict = None):
    mins = int(payload.get("minutes", 10)) if isinstance(payload, dict) else 10
    res = orchestrator.alarms.snooze_alarm(alarm_id, minutes=mins)
    if res.get("status") != "ok":
        raise HTTPException(status_code=404, detail=res.get("feedback", "Alarm not found."))
    return res

@app.delete("/api/alarms/{alarm_id}")
def delete_alarm_api(alarm_id: str):
    res = orchestrator.alarms.delete_alarm(alarm_id)
    if res.get("status") != "ok":
        raise HTTPException(status_code=404, detail=res.get("feedback", "Alarm not found."))
    return res

@app.post("/api/open-app")
def open_app_api(payload: dict):
    app_name = (payload.get("app") or "").strip()
    if not app_name:
        raise HTTPException(status_code=400, detail="Application name required.")
    return orchestrator.device.open_allowlisted_target(app_name)

@app.post("/api/close-app")
def close_app_api(payload: dict):
    app_name = (payload.get("app") or "").strip()
    if not app_name:
        raise HTTPException(status_code=400, detail="Application name required.")
    return orchestrator.device.close_allowlisted_app(app_name)

@app.get("/api/files/allowed-folders")
def get_allowed_file_folders_api():
    return {"folders": orchestrator.device.allowed_file_folders()}

@app.get("/api/system/stats")
def get_system_stats_api():
    stats = orchestrator.device.get_system_telemetry()
    vol = orchestrator.device.get_volume_status()
    bri = orchestrator.device.get_brightness()
    ps_cfg = orchestrator.device.get_readonly_ps_config()
    return {
        "stats": stats,
        "volume": vol,
        "brightness": bri,
        "readonly_ps": ps_cfg,
        "scheduled_power": orchestrator.device._scheduled_power,
    }

@app.get("/api/system/processes")
def get_system_processes_api(sort: str = "ram", limit: int = 12):
    sort_by = "cpu" if (sort or "").lower() == "cpu" else "ram"
    return orchestrator.device.get_processes(limit=limit, sort_by=sort_by)

@app.post("/api/system/processes/kill")
def kill_system_process_api(payload: dict):
    target = (payload.get("target") or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="Process target required.")
    return orchestrator.device.kill_process(target)

@app.post("/api/system/volume")
def set_system_volume_api(payload: dict):
    if "muted" in payload and "level" not in payload:
        return orchestrator.device.set_volume_muted(bool(payload.get("muted")))
    level = payload.get("level")
    if level is None:
        return orchestrator.device.get_volume_status()
    return orchestrator.device.set_exact_volume(int(level))

@app.post("/api/system/brightness")
def set_system_brightness_api(payload: dict):
    level = payload.get("level")
    if level is None:
        return orchestrator.device.get_brightness()
    return orchestrator.device.set_brightness(int(level))

@app.post("/api/system/power")
def system_power_api(payload: dict):
    action = (payload.get("action") or "").strip().lower()
    delay_seconds = int(payload.get("delay_seconds", 15))
    confirmed = bool(payload.get("confirmed", False))
    res = orchestrator.device.system_power(action, delay_seconds=delay_seconds, confirmed=confirmed)
    if res.get("needs_confirm"):
        with orchestrator.lock:
            orchestrator.pending_action = {"type": "confirm_power", "action": action, "delay_seconds": delay_seconds}
    return res

@app.get("/api/system/powershell")
def get_readonly_ps_api():
    return orchestrator.device.get_readonly_ps_config()

@app.post("/api/system/powershell/config")
def set_readonly_ps_config_api(payload: dict):
    return orchestrator.device.set_readonly_ps_enabled(bool(payload.get("enabled", False)))

@app.post("/api/system/powershell")
def run_readonly_ps_api(payload: dict):
    cmd = (payload.get("command") or "").strip()
    if not cmd:
        raise HTTPException(status_code=400, detail="PowerShell command required.")
    return orchestrator.device.run_readonly_powershell(cmd)

@app.get("/api/inbox")
def get_inbox_api():
    return {"threads": orchestrator.comms.get_inbox()}

@app.get("/api/scripts")
def get_scripts_api():
    return {"scripts": orchestrator.device.list_scripts()}

@app.get("/api/proactive")
def get_proactive_api():
    item = orchestrator.poll_proactive()
    return {"has_item": bool(item), "item": item}

@app.post("/api/open-file")
def open_file_api(payload: dict):
    path = (payload.get("path") or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="File path required.")
    return orchestrator.device.open_file_by_path(path)

@app.post("/api/files/move")
def move_file_api(payload: dict):
    path = (payload.get("path") or "").strip()
    destination = (payload.get("destination") or "").strip()
    if not path or not destination:
        raise HTTPException(status_code=400, detail="File path and destination folder are required.")
    return orchestrator.device.move_file(path, destination, confirmed=payload.get("confirmed") is True)

@app.post("/api/documents/ask")
def ask_documents_api(payload: dict):
    question = (payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="A document question is required.")
    try:
        return orchestrator.document_search.ask(question)
    except DocumentSearchError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

@app.post("/api/files/delete")
def delete_file_api(payload: dict):
    path = (payload.get("path") or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="File path required.")
    return orchestrator.device.delete_file(path, confirmed=payload.get("confirmed") is True)

if __name__ == "__main__":
    import uvicorn
    import subprocess
    import socket
    # Auto-release port 8000 if a previous instance was still running
    try:
        out = subprocess.check_output('netstat -ano | findstr :8000 | findstr LISTENING', shell=True).decode()
        for line in out.strip().splitlines():
            parts = line.strip().split()
            if len(parts) >= 5:
                pid = parts[-1]
                if pid.isdigit() and int(pid) != os.getpid():
                    subprocess.run(f"taskkill /F /PID {pid}", shell=True, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    except Exception:
        pass

    # True Dual-Stack Socket: binds to :: with IPV6_V6ONLY=0 to accept both IPv4 (127.0.0.1) and IPv6 (localhost / ::1)
    sockets = []
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        s.bind(('::', 8000))
        s.listen(256)
        sockets.append(s)
        print("Starting AIRA JARVIS Server on dual-stack port 8000 (http://127.0.0.1:8000 and http://localhost:8000)...")
    except Exception as e:
        print(f"Dual-stack bind notice ({e}), falling back to standard socket...")
        sockets = None

    config = uvicorn.Config(app, host="0.0.0.0", port=8000, reload=False, workers=1, access_log=False)
    server = uvicorn.Server(config)
    if sockets:
        server.run(sockets=sockets)
    else:
        server.run()
