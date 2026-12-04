"""
AIRA Verified Tools, Multi-Step Pipelines, Calendar, Reminders, Communication & Web Synthesis.

Design principles:
- Zero unreported failures: every external action verifies success/existence.
- Confirmation gates for external writes, ambiguous targets, and calendar conflicts.
- Epistemic distinction: "Here's what I found" (web) vs "Here's what I know" (local/memory).
- Never narrate internal steps; short, direct outputs by default.
"""

from __future__ import annotations

import ctypes
import glob
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from google_workspace import GoogleWorkspaceError, GoogleWorkspaceManager


class JsonStore:
    """Thread-safe JSON list/dict persistence helper."""

    def __init__(self, path: str, default_factory):
        self.path = path
        self.default_factory = default_factory
        self.lock = threading.Lock()

    def load(self) -> Any:
        with self.lock:
            if os.path.exists(self.path):
                try:
                    with open(self.path, "r", encoding="utf-8") as f:
                        return json.load(f)
                except Exception as e:
                    print(f"[JsonStore] Error reading {self.path}: {e}")
            return self.default_factory()

    def save(self, data: Any) -> None:
        with self.lock:
            tmp_path = self.path + ".tmp"
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                    f.flush()
                os.replace(tmp_path, self.path)
            except Exception as e:
                print(f"[JsonStore] Error writing {self.path}: {e}")


class TodoStoreError(RuntimeError):
    pass


class TodoListManager:
    """Persistent local to-do items shared by chat and the Planner UI."""

    def __init__(self, base_dir: str):
        self.path = os.path.join(base_dir, "aira_todos.json")
        self.lock = threading.Lock()

    def _load_unlocked(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.path):
            return []
        try:
            with open(self.path, "r", encoding="utf-8") as file:
                data = json.load(file)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise TodoStoreError(f"Could not read the to-do list: {exc}") from exc
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise TodoStoreError("The saved to-do list has an invalid format.")
        return data

    def _save_unlocked(self, todos: List[Dict[str, Any]]) -> None:
        temp_path = self.path + ".tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as file:
                json.dump(todos, file, indent=2, ensure_ascii=False)
                file.flush()
            os.replace(temp_path, self.path)
        except (OSError, TypeError) as exc:
            raise TodoStoreError(f"Could not save the to-do list: {exc}") from exc

    def list_todos(self) -> List[Dict[str, Any]]:
        with self.lock:
            todos = self._load_unlocked()
        return sorted(todos, key=lambda item: (bool(item.get("completed")), str(item.get("created_at", ""))))

    def add_todo(self, title: str) -> Dict[str, Any]:
        if not isinstance(title, str):
            raise ValueError("A task title is required.")
        clean_title = " ".join(title.split())
        if not clean_title:
            raise ValueError("A task title is required.")
        if len(clean_title) > 240:
            raise ValueError("Task titles must be 240 characters or fewer.")
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        todo = {
            "id": f"todo_{uuid.uuid4().hex}",
            "title": clean_title,
            "completed": False,
            "created_at": now,
            "completed_at": None,
        }
        with self.lock:
            todos = self._load_unlocked()
            todos.append(todo)
            self._save_unlocked(todos)
        return todo

    def set_completed(self, todo_id: str, completed: bool) -> Optional[Dict[str, Any]]:
        if not isinstance(completed, bool):
            raise ValueError("Task completion must be true or false.")
        with self.lock:
            todos = self._load_unlocked()
            target = next((item for item in todos if item.get("id") == todo_id), None)
            if target is None:
                return None
            target["completed"] = completed
            target["completed_at"] = datetime.now().astimezone().isoformat(timespec="seconds") if completed else None
            self._save_unlocked(todos)
            return dict(target)

    def delete_todo(self, todo_id: str) -> bool:
        with self.lock:
            todos = self._load_unlocked()
            remaining = [item for item in todos if item.get("id") != todo_id]
            if len(remaining) == len(todos):
                return False
            self._save_unlocked(remaining)
            return True


def parse_natural_datetime(text: str, now: Optional[datetime] = None) -> Optional[Tuple[datetime, str]]:
    """
    Parse natural date/time expressions like:
    - "in 15 minutes", "in 2 hours"
    - "Thursday", "Thursday at 3pm", "next Monday at 10:30am"
    - "tomorrow at 9am", "today at 4:30 pm", "at 3 o'clock"
    Returns (target_datetime, human_display) or None if no time expression found.
    """
    now = now or datetime.now()
    low = (text or "").lower()

    # 1. Relative offset: "in X minutes/hours/days"
    m_rel = re.search(r'\bin\s+(\d+)\s*(minute|min|minutes|mins|hour|hr|hours|hrs|day|days)\b', low)
    if m_rel:
        val = int(m_rel.group(1))
        unit = m_rel.group(2)
        if unit.startswith("min"):
            dt = now + timedelta(minutes=val)
        elif unit.startswith(("hour", "hr")):
            dt = now + timedelta(hours=val)
        else:
            dt = now + timedelta(days=val)
        return dt, dt.strftime("%a %b %d, %I:%M %p")

    # Extract explicit time if present
    hour, minute = 9, 0
    has_explicit_time = False

    m_time = re.search(r'\b(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm|o\'clock)\b', low)
    if not m_time:
        m_time = re.search(r'\b(?:at|for|to)\s+(\d{1,2}):(\d{2})\b', low)
    if not m_time:
        m_time = re.search(r'\b([01]?\d|2[0-3]):([0-5]\d)\b', low)
    if not m_time:
        m_time = re.search(r'\b(\d{1,2})\s+o\'clock\b', low)

    m_words_time = re.search(r'\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+o\'?clock\b', low)
    word_to_num = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
        "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12
    }

    if m_time:
        has_explicit_time = True
        hour = int(m_time.group(1))
        minute = int(m_time.group(2)) if len(m_time.groups()) >= 2 and m_time.group(2) else 0
        ampm = m_time.group(3).lower() if len(m_time.groups()) >= 3 and m_time.group(3) else ""
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        elif ampm == "o'clock" and hour < 8:
            hour += 12
    elif m_words_time:
        has_explicit_time = True
        hour = word_to_num[m_words_time.group(1)]
        if hour < 8:
            hour += 12
        minute = 0

    # Determine date component
    target_date = None
    has_date = False

    if "today" in low or "tonight" in low:
        target_date = now.date()
        has_date = True
        if "tonight" in low and not has_explicit_time:
            hour, minute = 20, 0
    elif "tomorrow" in low:
        target_date = (now + timedelta(days=1)).date()
        has_date = True
    else:
        weekdays = {
            "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6
        }
        for day_name, day_idx in weekdays.items():
            if re.search(rf'\b{day_name}\b', low):
                has_date = True
                days_ahead = (day_idx - now.weekday()) % 7
                if days_ahead == 0:
                    days_ahead = 7
                if f"next {day_name}" in low and days_ahead < 7:
                    days_ahead += 7
                target_date = (now + timedelta(days=days_ahead)).date()
                break

    if not has_date and not has_explicit_time:
        return None

    if not has_date:
        target_date = now.date()
        candidate = datetime.combine(target_date, datetime.min.time().replace(hour=hour, minute=minute))
        # If no explicit AM/PM and hour < 12 and already passed as AM, try PM for today
        if candidate < now and m_time and (len(m_time.groups()) < 3 or not m_time.group(3)) and hour < 12:
            candidate_pm = candidate + timedelta(hours=12)
            if candidate_pm > now:
                candidate = candidate_pm
        return candidate, candidate.strftime("%a %b %d, %I:%M %p")

    dt = datetime.combine(target_date, datetime.min.time().replace(hour=hour, minute=minute))
    return dt, dt.strftime("%a %b %d, %I:%M %p")


def extract_keywords(text: str) -> List[str]:
    stop = {
        "the", "and", "for", "with", "that", "this", "what", "when", "where", "how",
        "from", "about", "today", "tomorrow", "note", "notes", "remind", "reminder",
        "schedule", "meeting", "event", "calendar", "open", "find", "file", "please",
        "aira", "want", "need", "have", "you", "your", "are", "was", "were", "can"
    }
    words = re.findall(r'[a-zA-Z0-9_\-]{3,}', (text or "").lower())
    return list(dict.fromkeys([w for w in words if w not in stop]))


SHORT_TYPO_MAP = {
    "wat": "what",
    "wht": "what",
    "waht": "what",
    "hwat": "what",
    "teh": "the",
    "hte": "the",
    "th": "the",
    "opne": "open",
    "opn": "open",
    "oepn": "open",
    "clos": "close",
    "clsoe": "close",
    "clse": "close",
    "wether": "weather",
    "wheather": "weather",
    "waether": "weather",
    "weathr": "weather",
    "wethr": "weather",
    "remid": "remind",
    "rmind": "remind",
    "remnd": "remind",
    "remin": "remind",
    "thursdy": "thursday",
    "thurday": "thursday",
    "thrsday": "thursday",
    "tomorow": "tomorrow",
    "tommorow": "tomorrow",
    "tomorrw": "tomorrow",
    "tmrw": "tomorrow",
    "tody": "today",
    "tday": "today",
    "calculater": "calculator",
    "calculatr": "calculator",
    "calclator": "calculator",
    "notpad": "notepad",
    "notepd": "notepad",
    "chorme": "chrome",
    "chrom": "chrome",
    "gogle": "google",
    "googl": "google",
    "youtbe": "youtube",
    "utube": "youtube",
    "spotfy": "spotify",
    "schedual": "schedule",
    "scheduel": "schedule",
    "scedule": "schedule",
    "calendr": "calendar",
    "calender": "calendar",
    "calandar": "calendar",
    "emial": "email",
    "emal": "email",
    "mesage": "message",
    "messge": "message",
    "serch": "search",
    "seach": "search",
    "sreach": "search",
    "playbak": "playback",
    "volum": "volume",
    "volme": "volume",
    "brightnes": "brightness",
    "screnshot": "screenshot",
    "screensht": "screenshot",
    "batery": "battery",
    "battry": "battery",
    "systm": "system",
    "staus": "status",
    "statsu": "status",
    "pls": "please",
    "plz": "please",
    "plese": "please",
    "pleas": "please",
    "abotu": "about",
    "abut": "about",
    "knw": "know",
    "konw": "know",
    "rember": "remember",
    "remembr": "remember",
    "rememeber": "remember",
    "forgt": "forgot",
    "fnd": "find",
    "fnid": "find",
    "fle": "file",
    "fiels": "files",
    "fils": "files",
    "sumarize": "summarize",
    "summrize": "summarize",
    "sumarise": "summarize",
    "explian": "explain",
    "explan": "explain",
    "defin": "define",
    "defne": "define",
    "capial": "capital",
    "captial": "capital",
    "captal": "capital",
    "tempurature": "temperature",
    "temprature": "temperature",
    "temparature": "temperature",
    "frnce": "france",
    "indai": "india",
    "idnia": "india",
    "englad": "england",
    "amerca": "america",
    "presdent": "president",
    "presidnt": "president",
    "prme": "prime",
    "minstr": "minister",
    "miniser": "minister",
    "latst": "latest",
    "curnt": "current",
    "curent": "current",
    "crickte": "cricket",
    "criket": "cricket",
    "scroe": "score",
    "scroes": "scores",
    "invoce": "invoice",
    "invocie": "invoice",
    "meetng": "meeting",
    "meting": "meeting",
    "mornng": "morning",
    "moring": "morning",
    "bref": "brief",
    "breif": "brief",
    "delte": "delete",
    "delet": "delete",
    "draf": "draft",
    "drft": "draft",
    "repy": "reply",
    "rply": "reply",
    "forml": "formal",
    "shorterr": "shorter",
    "shroter": "shorter",
    "lok": "lock",
    "scren": "screen",
    "mte": "mute",
    "unmte": "unmute",
    "paus": "pause",
    "resum": "resume",
    "nxt": "next",
    "histry": "history",
    "scince": "science",
    "physic": "physics",
    "biolog": "biology",
    "chemsitry": "chemistry",
    "maths": "math",
    "delih": "delhi",
    "londn": "london",
    "tokoyo": "tokyo",
    "xhennai": "chennai",
}

_VALID_ENGLISH_WORDS = frozenset({
    "about", "above", "actually", "after", "again", "against", "almost", "alone", "along",
    "already", "always", "among", "another", "around", "asked", "asking", "based", "became",
    "become", "before", "began", "begin", "behind", "being", "below", "better", "between",
    "beyond", "black", "books", "bought", "bring", "brown", "build", "built", "called",
    "calls", "cannot", "carry", "cause", "changed", "changes", "check", "checked", "child",
    "cities", "clear", "closed", "closes", "comes", "coming", "common", "complete", "could",
    "country", "course", "cover", "created", "daily", "dated", "dates", "death", "different",
    "doing", "dollars", "early", "earth", "eight", "either", "enough", "entered", "every",
    "example", "family", "father", "feeling", "fields", "fifty", "final", "finally", "first",
    "follow", "forced", "forms", "forty", "found", "fourth", "friend", "friends", "front",
    "fully", "funny", "future", "games", "general", "getting", "given", "gives", "giving",
    "going", "gotten", "great", "green", "ground", "group", "growing", "guess", "happened",
    "happy", "having", "health", "heard", "heart", "heavy", "hello", "helped", "hence",
    "higher", "hours", "house", "human", "hundred", "ideas", "image", "important", "inside",
    "instead", "interest", "issues", "items", "known", "knows", "large", "larger", "later",
    "laugh", "learn", "learned", "least", "leave", "leaving", "letter", "letters", "level",
    "light", "liked", "likely", "likes", "lines", "linked", "listed", "listen", "little",
    "lived", "lives", "living", "local", "longer", "looked", "looking", "looks", "lower",
    "making", "march", "matter", "maybe", "means", "meant", "meets", "might", "miles",
    "million", "minutes", "model", "money", "month", "months", "mostly", "mother", "moved",
    "moves", "moving", "named", "names", "nearly", "needed", "needs", "never", "newer",
    "newest", "newly", "night", "ninth", "north", "nothing", "notice", "number", "numbers",
    "often", "older", "oldest", "opened", "opens", "order", "other", "others", "ought",
    "outside", "paper", "parts", "party", "passed", "people", "perhaps", "period", "person",
    "phone", "place", "placed", "places", "plain", "planned", "plans", "played", "playing",
    "plays", "point", "points", "power", "present", "pretty", "price", "prices", "probably",
    "problem", "public", "quite", "rather", "reached", "reads", "ready", "really", "reason",
    "recent", "recently", "record", "remembered", "report", "result", "return", "right",
    "river", "rivers", "rooms", "round", "rules", "running", "saved", "saves", "saying",
    "school", "second", "seconds", "seeing", "seems", "seemed", "sense", "served", "server",
    "service", "seven", "several", "shall", "short", "shorter", "should", "showed", "shown",
    "shows", "sides", "since", "single", "sister", "sixth", "sleep", "small", "smaller",
    "smart", "smile", "smoke", "solid", "solved", "somebody", "someone", "something",
    "sometimes", "somewhat", "songs", "sound", "sounds", "south", "space", "speak", "special",
    "spend", "spent", "spoke", "stand", "started", "starts", "state", "states", "stayed",
    "still", "stock", "stood", "stopped", "stops", "store", "story", "street", "strong",
    "study", "stuff", "style", "subject", "summer", "super", "support", "supposed", "table",
    "taken", "takes", "taking", "talked", "talking", "talks", "teach", "terms", "thanks",
    "their", "theirs", "there", "these", "thing", "things", "think", "thinks", "third",
    "thirty", "those", "though", "thought", "three", "through", "thrown", "times", "tired",
    "title", "together", "total", "touch", "toward", "towards", "track", "train", "tried",
    "tries", "truly", "trust", "truth", "trying", "turned", "turns", "twelve", "twenty",
    "twice", "under", "unless", "until", "usually", "value", "values", "various", "video",
    "videos", "visit", "voice", "voices", "waited", "waiting", "walked", "walks", "wanted",
    "wants", "water", "watch", "watched", "weeks", "weight", "where", "which", "while",
    "white", "whole", "whose", "window", "windows", "winter", "within", "without", "woman",
    "women", "worked", "working", "works", "world", "worth", "would", "write", "writes",
    "writing", "written", "wrong", "wrote", "years", "young",
})

FUZZY_VOCAB = tuple(sorted({
    "open", "close", "launch", "start", "quit", "exit", "kill", "search", "find",
    "remember", "forget", "correct", "update", "change", "remind", "reminder",
    "schedule", "calendar", "meeting", "event", "cancel", "reschedule", "move",
    "draft", "email", "reply", "send", "inbox", "read", "summarize", "explain",
    "weather", "forecast", "temperature", "news", "headlines", "latest",
    "calculator", "notepad", "chrome", "edge", "firefox", "spotify", "youtube",
    "whatsapp", "discord", "telegram", "explorer", "terminal", "powershell",
    "settings", "paint", "camera", "clock", "photos", "outlook", "teams",
    "zoom", "slack", "vscode", "code", "excel", "word", "powerpoint",
    "screenshot", "volume", "brightness", "battery", "system", "network",
    "status", "lock", "mute", "unmute", "pause", "resume", "playback", "music",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "today", "tomorrow", "yesterday", "morning", "brief", "invoice", "notes",
    "capital", "president", "minister", "cricket", "score", "scores", "match",
    "history", "science", "physics", "chemistry", "biology", "geography",
    "france", "india", "england", "america", "germany", "japan", "china",
    "australia", "canada", "russia", "brazil", "spain", "italy",
}))

CITY_VOCAB = {
    "hyderabad": "Hyderabad",
    "bengaluru": "Bengaluru",
    "bangalore": "Bangalore",
    "mumbai": "Mumbai",
    "delhi": "Delhi",
    "new delhi": "New Delhi",
    "chennai": "Chennai",
    "kolkata": "Kolkata",
    "pune": "Pune",
    "ahmedabad": "Ahmedabad",
    "jaipur": "Jaipur",
    "lucknow": "Lucknow",
    "kochi": "Kochi",
    "cochin": "Cochin",
    "visakhapatnam": "Visakhapatnam",
    "vizag": "Vizag",
    "vijayawada": "Vijayawada",
    "chandigarh": "Chandigarh",
    "indore": "Indore",
    "bhopal": "Bhopal",
    "surat": "Surat",
    "nagpur": "Nagpur",
    "patna": "Patna",
    "trivandrum": "Thiruvananthapuram",
    "thiruvananthapuram": "Thiruvananthapuram",
    "coimbatore": "Coimbatore",
    "mysore": "Mysore",
    "noida": "Noida",
    "gurgaon": "Gurgaon",
    "gurugram": "Gurugram",
    "london": "London",
    "paris": "Paris",
    "tokyo": "Tokyo",
    "new york": "New York",
    "san francisco": "San Francisco",
    "los angeles": "Los Angeles",
    "chicago": "Chicago",
    "seattle": "Seattle",
    "boston": "Boston",
    "toronto": "Toronto",
    "vancouver": "Vancouver",
    "sydney": "Sydney",
    "melbourne": "Melbourne",
    "singapore": "Singapore",
    "dubai": "Dubai",
    "abu dhabi": "Abu Dhabi",
    "berlin": "Berlin",
    "munich": "Munich",
    "amsterdam": "Amsterdam",
    "rome": "Rome",
    "madrid": "Madrid",
    "barcelona": "Barcelona",
    "moscow": "Moscow",
    "beijing": "Beijing",
    "shanghai": "Shanghai",
    "hong kong": "Hong Kong",
    "seoul": "Seoul",
    "bangkok": "Bangkok",
    "doha": "Doha",
    "riyadh": "Riyadh",
    "cairo": "Cairo",
    "istanbul": "Istanbul",
    "zurich": "Zurich",
    "dublin": "Dublin",
}


def fuzzy_fix_city(city: str) -> str:
    """Resolve misspelled city names against major cities before geocoding."""
    import difflib
    clean = re.sub(r'[?.,!]+$', '', (city or "").strip())
    if not clean:
        return clean
    low = clean.lower()
    if low in CITY_VOCAB:
        return CITY_VOCAB[low]
    # Check close matches only for >= 4 chars so short words aren't hijacked
    if len(low) >= 4:
        matches = difflib.get_close_matches(low, list(CITY_VOCAB.keys()), n=1, cutoff=0.75)
        if matches:
            return CITY_VOCAB[matches[0]]
    return clean


def normalize_typos(text: str) -> str:
    """Fix common spelling and Whisper phonetic typos without corrupting emails, URLs, paths, or names."""
    import difflib
    if not text or not isinstance(text, str):
        return text or ""

    def _preserve_case(orig: str, fixed: str) -> str:
        if orig.isupper() and len(orig) > 1:
            return fixed.upper()
        if orig[0].isupper():
            return fixed[0].upper() + fixed[1:]
        return fixed

    tokens = re.split(r'(\s+)', text)
    out = []
    for tok in tokens:
        if not tok or tok.isspace():
            out.append(tok)
            continue
        # Never touch emails, URLs, Windows/Unix paths, flags, or tokens containing digits
        if any(ch in tok for ch in ('@', '/', '\\', ':', '_', '=')) or '://' in tok or any(ch.isdigit() for ch in tok):
            out.append(tok)
            continue
        m = re.match(r'^([^A-Za-z]*)([A-Za-z]+(?:\'[A-Za-z]+)?)([^A-Za-z]*)$', tok)
        if not m:
            out.append(tok)
            continue
        lead, core, trail = m.groups()
        low = core.lower()
        # Preserve contractions, exact vocab words, or known valid English words/inflections
        if "'" in core or low in FUZZY_VOCAB or low in CITY_VOCAB or low in _VALID_ENGLISH_WORDS:
            out.append(tok)
            continue
        if low in SHORT_TYPO_MAP:
            out.append(lead + _preserve_case(core, SHORT_TYPO_MAP[low]) + trail)
            continue
        # Preserve morphological inflections of known vocab words (e.g. "opened", "moves", "searching")
        if any(
            low.endswith(suf) and low[:-len(suf)] in FUZZY_VOCAB
            for suf in ("s", "es", "d", "ed", "ing", "er", "ly")
        ):
            out.append(tok)
            continue
        # Only fuzzy-match lowercase words >= 6 chars (skip proper nouns & short words handled above)
        if len(low) >= 6 and core[0].islower():
            city_matches = difflib.get_close_matches(low, list(CITY_VOCAB.keys()), n=1, cutoff=0.84)
            if city_matches:
                out.append(lead + CITY_VOCAB[city_matches[0]].lower() + trail)
                continue
            vocab_matches = difflib.get_close_matches(low, FUZZY_VOCAB, n=1, cutoff=0.84)
            if vocab_matches:
                out.append(lead + vocab_matches[0] + trail)
                continue
        out.append(tok)
    return "".join(out)


def call_local_llm_short(prompt: str, system_prompt: str, max_tokens: int = 120, timeout: float = 4.5) -> Optional[str]:
    """Optional fast local Ollama helper (uses warmed qwen2.5:0.5b model for <1.5s latency)."""
    try:
        req_tags = urllib.request.Request("http://127.0.0.1:11434/api/tags", headers={"User-Agent": "AIRA"})
        with urllib.request.urlopen(req_tags, timeout=0.8) as r:
            models = [m.get("name", "") for m in json.loads(r.read().decode()).get("models", [])]
        model = next((c for c in ["qwen2.5:0.5b", "llama3.2:1b", "llama3.2:latest"] if any(c in m for m in models)), None)
        if not model:
            return None

        body = json.dumps({
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt}
            ],
            "stream": False,
            "keep_alive": -1,
            "options": {"temperature": 0.25, "num_predict": max_tokens, "num_ctx": 2048, "num_thread": 4}
        }).encode("utf-8")
        req = urllib.request.Request("http://127.0.0.1:11434/api/chat", data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return (data.get("message", {}).get("content") or "").strip() or None
    except Exception:
        return None


class WebInformationEngine:
    """Live web search, article summarization, and epistemic source checking."""

    def search(self, query: str, memory_facts: Optional[List[str]] = None) -> Dict[str, Any]:
        from concurrent.futures import ThreadPoolExecutor
        q = (query or "").strip().rstrip("?!.")
        if not q:
            return {"status": "error", "feedback": "Specify what to search for."}

        results: List[Dict[str, str]] = []

        # Clean query for search engines (remove conversational framing and leading articles)
        is_fresh_query = bool(re.search(r'\b(right now|currently|today|latest|recent|2025|2026|current)\b', q, re.IGNORECASE))
        is_office_query = bool(re.search(r'\b(president|prime minister|chief minister|governor|mayor|ceo|chancellor|monarch|king|incumbent|who is)\b', q, re.IGNORECASE))
        clean_search_q = re.sub(
            r'\b(?:who is|who was|what is|what was|where is|where are|when was|how is|right now|currently|today|please|tell me|can you)\b',
            '', q, flags=re.IGNORECASE
        ).strip(" ?.,")
        clean_search_q = re.sub(r'^(?:the|a|an)\s+', '', clean_search_q, flags=re.IGNORECASE).strip() or q

        # Run Wikipedia + Google News RSS concurrently for low latency & cross-source corroboration
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_wiki = pool.submit(self._wiki_search, clean_search_q)
            f_news = pool.submit(self._google_news_rss_search, clean_search_q)
            wiki_res = []
            news_res = []
            try:
                wiki_res = f_wiki.result(timeout=7.5) or []
            except Exception:
                pass
            try:
                news_res = f_news.result(timeout=5.0) or []
            except Exception:
                pass
            if is_office_query and wiki_res:
                inc_hit = self._wiki_incumbent(wiki_res[0].get("title", clean_search_q))
                if inc_hit:
                    results.append(inc_hit)
            if is_fresh_query:
                results.extend(news_res)
                results.extend(wiki_res)
            else:
                results.extend(wiki_res)
                results.extend(news_res)

        if len(results) < 2:
            for fn in (self._ddg_instant_answer, self._hn_algolia_search):
                try:
                    results.extend(fn(q))
                except Exception:
                    pass
                if len(results) >= 2:
                    break

        # Deduplicate by URL/snippet
        deduped = []
        seen_urls = set()
        for r in results:
            u = r.get("url", "").split("#")[0]
            if r.get("snippet") and u not in seen_urls:
                seen_urls.add(u)
                deduped.append(r)

        if not deduped:
            return {
                "type": "web_answer",
                "status": "error",
                "query": q,
                "sources": [],
                "feedback": "Live web search returned no reachable results; verify internet connection."
            }

        # Rank sources by query keyword relevance and exact canonical title match
        q_kws = set(extract_keywords(clean_search_q))
        csq_low = clean_search_q.lower()
        def _rank_source(r: Dict[str, str]) -> int:
            t_low = r.get("title", "").lower()
            s_low = r.get("snippet", "").lower()
            score = 0
            if t_low.startswith("current "):
                score += 20
            if t_low == csq_low:
                score += 12
            elif r.get("domain") == "en.wikipedia.org" and csq_low in t_low:
                score += 4
            if q_kws:
                score += sum(2 if kw in t_low else (1 if kw in s_low else 0) for kw in q_kws)
            return score

        deduped.sort(key=_rank_source, reverse=True)

        # Analyze agreement / thinness across sources
        disagreement_note = self._detect_source_disagreement(deduped)
        thin_note = len(deduped) == 1

        # Build spoken synthesis (prefer direct authoritative infobox/canonical sentence when unambiguous)
        is_exact_canon = (
            not is_fresh_query
            and not disagreement_note
            and deduped[0].get("domain") == "en.wikipedia.org"
            and deduped[0].get("title", "").lower() == csq_low
        )
        if deduped[0].get("title", "").startswith("Current ") or is_exact_canon:
            sents = [s.strip() for s in re.split(r'(?<=[.!?])\s+', deduped[0]["snippet"]) if s.strip()]
            core_answer = " ".join(sents[:2]) if sents else deduped[0]["snippet"]
            if core_answer and core_answer[-1] not in ".!?":
                core_answer += "."
        else:
            top_snippets = "\n".join([f"- [{r['domain']}] {r['title']}: {r['snippet']}" for r in deduped[:4]])
            sys_msg = (
                "Synthesize the search snippets into a direct, spoken answer in 1 short sentence. "
                "ONLY state people, names, and numbers explicitly written in the Snippets below — NEVER use outside or old knowledge. "
                "Do NOT start with 'Certainly', 'Sure', or narrate searching."
            )
            llm_answer = call_local_llm_short(f"Question: {q}\nSnippets:\n{top_snippets}", sys_msg, max_tokens=70, timeout=4.5)

            # Grounding verification: reject any LLM reply that introduces proper names/entities NOT in the snippets
            if llm_answer:
                snippets_blob = (top_snippets + " " + q).lower()
                ignore_caps = {"The", "This", "That", "There", "These", "Those", "Here", "Currently", "Today", "Based", "According", "United", "States", "President", "Prime", "Minister"}
                caps = re.findall(r'\b([A-Z][a-z]{2,})\b', llm_answer)
                ungrounded = [c for c in caps if c not in ignore_caps and c.lower() not in snippets_blob]
                if ungrounded:
                    llm_answer = None

            if llm_answer:
                core_answer = llm_answer
            else:
                # Grounded snippet fallback without hallucination
                lead = deduped[0]
                clean_snip = re.sub(r'\s*\([A-Z][a-z]{2},\s+\d{2}\s+[A-Z][a-z]{2}\s+\d{4}\)$', '', lead["snippet"]).strip()
                sents = [s.strip() for s in re.split(r'(?<=[.!?])\s+', clean_snip) if s.strip()]
                core_answer = " ".join(sents[:2]) if sents else clean_snip
                if core_answer and core_answer[-1] not in ".!?":
                    core_answer += "."
        # Clean trailing incomplete sentence
        if core_answer and core_answer[-1] not in ".!?":
            last_p = max(core_answer.rfind("."), core_answer.rfind("!"), core_answer.rfind("?"))
            if last_p > 20:
                core_answer = core_answer[:last_p + 1]

        # Prefix with epistemic clarity: "Here's what I found"
        epistemic_prefix = "Here's what I found"
        flags = []
        if disagreement_note:
            flags.append(disagreement_note)
        if thin_note:
            flags.append("only one thin source available")

        if flags:
            feedback = f"{epistemic_prefix} ({'; '.join(flags)}): {core_answer}"
        else:
            feedback = f"{epistemic_prefix}: {core_answer}"

        return {
            "type": "web_answer",
            "status": "ok",
            "epistemic": "found_web",
            "query": q,
            "answer": core_answer,
            "thin_sources": thin_note,
            "disagreement": disagreement_note,
            "sources": deduped[:4],
            "feedback": feedback
        }

    def summarize(self, target: str) -> Dict[str, Any]:
        t = (target or "").strip()
        is_url = bool(re.match(r'^https?://', t, re.IGNORECASE))
        raw_text = t
        source_title = "Provided Text"

        if is_url and parsed_url is not None:
            try:
                from bs4 import BeautifulSoup
                ctx = ssl._create_unverified_context()
                req = urllib.request.Request(t, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
                with urllib.request.urlopen(req, timeout=6.0, context=ctx) as resp:
                    html = resp.read().decode("utf-8", errors="ignore")
                soup = BeautifulSoup(html, "html.parser")
                for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
                    tag.decompose()
                if soup.title and soup.title.string:
                    source_title = soup.title.string.strip()[:80]
                paras = [p.get_text(" ", strip=True) for p in soup.find_all(["p", "li", "h1", "h2"]) if len(p.get_text(strip=True)) > 35]
                raw_text = " ".join(paras[:18])
            except Exception as e:
                return {"type": "summary", "status": "error", "feedback": f"Couldn't fetch that page ({e})."}

        if len(raw_text.split()) < 8:
            return {"type": "summary", "status": "error", "feedback": "Not enough readable text to summarize."}

        sys_msg = (
            "Summarize this down to the decision-relevant points in 2 crisp sentences maximum. "
            "No preamble, no filler, no repeating the prompt."
        )
        llm_sum = call_local_llm_short(raw_text[:2800], sys_msg, max_tokens=100, timeout=10.0)
        if not llm_sum:
            # Decision-relevant extractive fallback
            sents = [s.strip() for s in re.split(r'(?<=[.!?])\s+', raw_text) if len(s.split()) >= 5]
            decision_kws = ("recommend", "decision", "approve", "blocker", "risk", "action", "deadline", "before", "however", "therefore", "cost", "budget", "spend", "must", "need to", "next step")
            scored = []
            for idx, s in enumerate(sents):
                sl = s.lower()
                sc = sum(3 for kw in decision_kws if kw in sl) + (1 if re.search(r'\d+(?:\.\d+)?%|\$\d+', sl) else 0)
                scored.append((sc, idx, s))
            top = sorted(scored, key=lambda x: (x[0], -x[1]), reverse=True)[:2]
            top.sort(key=lambda x: x[1])
            llm_sum = " ".join(x[2] for x in top) if top else raw_text[:240]

        return {
            "type": "summary",
            "status": "ok",
            "title": source_title,
            "url": t if is_url else None,
            "summary": llm_sum,
            "feedback": llm_sum
        }

    def _google_news_rss_search(self, query: str) -> List[Dict[str, str]]:
        from bs4 import BeautifulSoup
        ctx = ssl._create_unverified_context()
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-US&gl=US&ceid=US:en"
        req = urllib.request.Request(url, headers={"User-Agent": "AIRA/1.0"})
        with urllib.request.urlopen(req, timeout=4.5, context=ctx) as resp:
            xml_text = resp.read().decode("utf-8", errors="ignore")
        soup = BeautifulSoup(xml_text, "xml")
        out = []
        for item in soup.select("item")[:4]:
            title = item.find("title").get_text(" ", strip=True) if item.find("title") else ""
            link = item.find("link").get_text(strip=True) if item.find("link") else ""
            src_tag = item.find("source")
            domain = src_tag.get_text(strip=True) if src_tag else "news.google.com"
            pub = item.find("pubDate").get_text(strip=True)[:16] if item.find("pubDate") else ""
            if title and link:
                out.append({
                    "title": title,
                    "url": link,
                    "domain": domain,
                    "snippet": f"{title}" + (f" ({pub})" if pub else "")
                })
        return out

    def _hn_algolia_search(self, query: str) -> List[Dict[str, str]]:
        ctx = ssl._create_unverified_context()
        url = f"https://hn.algolia.com/api/v1/search?query={urllib.parse.quote(query)}&hitsPerPage=3"
        req = urllib.request.Request(url, headers={"User-Agent": "AIRA/1.0"})
        with urllib.request.urlopen(req, timeout=3.5, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        out = []
        for h in data.get("hits", []):
            title = h.get("title") or ""
            link = h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID', '')}"
            if title:
                out.append({
                    "title": title,
                    "url": link,
                    "domain": urllib.parse.urlparse(link).netloc.replace("www.", "") or "news.ycombinator.com",
                    "snippet": title
                })
        return out

    def _ddg_instant_answer(self, query: str) -> List[Dict[str, str]]:
        ctx = ssl._create_unverified_context()
        url = f"https://api.duckduckgo.com/?q={urllib.parse.quote(query)}&format=json&no_html=1&skip_disambig=1"
        req = urllib.request.Request(url, headers={"User-Agent": "AIRA/1.0"})
        with urllib.request.urlopen(req, timeout=3.5, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        out = []
        if data.get("AbstractText"):
            src_url = data.get("AbstractURL") or "https://duckduckgo.com"
            out.append({
                "title": data.get("Heading") or query,
                "url": src_url,
                "domain": data.get("AbstractSource") or "DuckDuckGo",
                "snippet": data["AbstractText"]
            })
        return out

    def _wiki_incumbent(self, title: str) -> Optional[Dict[str, str]]:
        """Read current incumbent/officeholder from Wikipedia section-0 infobox when available."""
        try:
            ctx = ssl._create_unverified_context()
            url = (
                f"https://en.wikipedia.org/w/api.php?action=query&prop=revisions"
                f"&rvprop=content&rvslots=main&titles={urllib.parse.quote(title)}&rvsection=0&format=json"
            )
            req = urllib.request.Request(url, headers={"User-Agent": "AIRA/1.0"})
            with urllib.request.urlopen(req, timeout=3.0, context=ctx) as resp:
                pages = json.loads(resp.read().decode("utf-8")).get("query", {}).get("pages", {})
            for page in pages.values():
                revs = page.get("revisions") or []
                if not revs:
                    continue
                wt = revs[0].get("slots", {}).get("main", {}).get("*", "")
                for field in ("incumbent", "officeholder", "monarch", "leader_name", "ceo"):
                    m = re.search(rf'\|\s*{field}\s*=\s*([^\n]+)', wt, re.IGNORECASE)
                    if not m:
                        continue
                    raw = re.sub(r'<ref[^>]*>.*?</ref>|<ref[^/]*/>', '', m.group(1))
                    # Extract wiki link target/display like [[Donald Trump]] or [[Name|Display]]
                    link_m = re.search(r'\[\[([^\]|]+)(?:\|([^\]]+))?\]\]', raw)
                    name = (link_m.group(2) or link_m.group(1)) if link_m else re.sub(r'\{\{[^}]+\}\}|<!--.*?-->|<[^>]+>', '', raw)
                    name = re.sub(r'\s+', ' ', name).strip(" ,;.")
                    if name and 2 <= len(name) <= 60 and not name.lower().startswith(("file:", "image:", "see ", "none")):
                        return {
                            "title": f"Current {title}",
                            "url": f"https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}",
                            "domain": "en.wikipedia.org",
                            "snippet": f"{name} is the current {title}."
                        }
        except Exception:
            pass
        return None

    def _wiki_search(self, query: str, _retried: bool = False) -> List[Dict[str, str]]:
        ctx = ssl._create_unverified_context()
        out = []
        seen_t = set()
        # 1. Fast path: OpenSearch limit=1 + single REST summary (~1s total)
        try:
            os_url = f"https://en.wikipedia.org/w/api.php?action=opensearch&search={urllib.parse.quote(query)}&limit=1&format=json"
            req_os = urllib.request.Request(os_url, headers={"User-Agent": "AIRA/1.0"})
            with urllib.request.urlopen(req_os, timeout=2.5, context=ctx) as resp_os:
                arr = json.loads(resp_os.read().decode("utf-8"))
                top_title = arr[1][0] if len(arr) >= 2 and isinstance(arr[1], list) and arr[1] else None
            if top_title:
                sum_url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(top_title.replace(' ', '_'))}"
                sreq = urllib.request.Request(sum_url, headers={"User-Agent": "AIRA/1.0"})
                with urllib.request.urlopen(sreq, timeout=3.0, context=ctx) as sresp:
                    sdata = json.loads(sresp.read().decode("utf-8"))
                if sdata.get("extract") and sdata.get("type") != "disambiguation":
                    out.append({
                        "title": sdata.get("title", top_title),
                        "url": sdata.get("content_urls", {}).get("desktop", {}).get("page", f"https://en.wikipedia.org/wiki/{urllib.parse.quote(top_title.replace(' ', '_'))}"),
                        "domain": "en.wikipedia.org",
                        "snippet": sdata["extract"]
                    })
                    return out
        except Exception:
            pass

        # 2. Fallback path: full Search API + spelling suggestion retry
        search_url = f"https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch={urllib.parse.quote(query)}&srinfo=suggestion&srlimit=2&format=json"
        req = urllib.request.Request(search_url, headers={"User-Agent": "AIRA/1.0"})
        with urllib.request.urlopen(req, timeout=3.5, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        q_block = data.get("query", {})
        hits = q_block.get("search", [])
        suggestion = (q_block.get("searchinfo", {}) or {}).get("suggestion", "")
        if not hits and suggestion and not _retried and suggestion.lower() != query.lower():
            return self._wiki_search(suggestion, _retried=True)
        for idx, hit in enumerate(hits[:2]):
            title = hit.get("title", "")
            if not title or title.lower() in seen_t:
                continue
            snippet = re.sub(r'<[^>]+>', '', hit.get("snippet", "")).strip()
            page_url = f"https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
            if idx == 0 and not out:
                try:
                    sum_url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(title.replace(' ', '_'))}"
                    sreq = urllib.request.Request(sum_url, headers={"User-Agent": "AIRA/1.0"})
                    with urllib.request.urlopen(sreq, timeout=3.5, context=ctx) as sresp:
                        sdata = json.loads(sresp.read().decode("utf-8"))
                    if sdata.get("extract"):
                        snippet = sdata["extract"]
                        page_url = sdata.get("content_urls", {}).get("desktop", {}).get("page", page_url)
                except Exception:
                    pass
            if snippet:
                out.append({
                    "title": title,
                    "url": page_url,
                    "domain": "en.wikipedia.org",
                    "snippet": snippet
                })
        return out[:3]

    def _detect_source_disagreement(self, sources: List[Dict[str, str]]) -> Optional[str]:
        if len(sources) < 2:
            return None
        # Compare extracted figures across sources while ignoring appended RSS pubDates
        num_sets = []
        for s in sources[:3]:
            snip = re.sub(r'\([A-Z][a-z]{2},\s+\d{2}\s+[A-Z][a-z]{2}\s+\d{4}\)$', '', s.get("snippet", ""))
            nums = set(re.findall(r'\b(?:19\d{2}|20\d{2}|\d+(?:\.\d+)?%|\$?\d+(?:,\d{3})*(?:\.\d+)?)\b', snip))
            if nums:
                num_sets.append(nums)
        if len(num_sets) >= 2:
            if not num_sets[0].intersection(num_sets[1]) and len(num_sets[0]) >= 1 and len(num_sets[1]) >= 1:
                return "sources cite differing figures"
        return None


class CommunicationManager:
    """Stateful email & thread reply drafter with in-place revisions and mandatory send confirmation."""

    def __init__(self, base_dir: str, google_workspace: Optional[GoogleWorkspaceManager] = None):
        self.tasks_store = JsonStore(os.path.join(base_dir, "aira_tasks.json"), list)
        self.inbox_store = JsonStore(os.path.join(base_dir, "aira_inbox.json"), self._default_inbox)
        self.google_workspace = google_workspace
        self.active_draft: Optional[Dict[str, Any]] = None
        self.lock = threading.Lock()
        if not os.path.exists(self.inbox_store.path):
            self.inbox_store.save(self._default_inbox())

    def _default_inbox(self) -> List[Dict[str, Any]]:
        # Never seed fake emails; start genuinely empty until user imports/adds real threads
        return []

    def get_inbox(self) -> List[Dict[str, Any]]:
        if self.google_workspace and self.google_workspace.has_token():
            return self.google_workspace.list_gmail()
        return self.inbox_store.load()

    def start_or_reply_draft(self, prompt: str, user_name: Optional[str] = None) -> Dict[str, Any]:
        p = (prompt or "").strip()
        low = p.lower()
        sender_signoff = user_name or "Shilpa"

        # Check if replying to an existing thread
        is_reply = any(k in low for k in ["reply to", "respond to", "answer thread", "reply on"])
        threads = self.get_inbox()
        matched_thread = None
        if is_reply:
            for th in threads:
                if th["sender_name"].lower() in low or any(w in low for w in extract_keywords(th["subject"])):
                    matched_thread = th
                    break
            if not matched_thread and len(threads) == 1:
                matched_thread = threads[0]

        if is_reply and not matched_thread:
            if not threads:
                return {
                    "is_task": True,
                    "task_type": "clarify",
                    "details": {"type": "clarify"},
                    "feedback": "No email threads imported yet. Import a thread first or draft a new email."
                }
            names = ", ".join([f"{t['sender_name']} ({t['subject']})" for t in threads[:3]])
            return {
                "is_task": True,
                "task_type": "clarify",
                "details": {"type": "clarify", "options": threads[:3]},
                "feedback": f"Which thread should I reply to: {names}?"
            }

        if matched_thread:
            recipient = matched_thread["email"]
            recipient_name = matched_thread["sender_name"]
            subject = matched_thread["subject"] if matched_thread["subject"].lower().startswith("re:") else f"Re: {matched_thread['subject']}"
            intent_m = re.search(r'(?:saying|that|with)\s+(.*)', p, re.IGNORECASE)
            intent = intent_m.group(1).strip() if intent_m else p
            body = self._compose_body(recipient_name, intent, sender_signoff, tone="neutral", thread_context=matched_thread["last_message"])
        else:
            recipient_pattern = r'([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+|[A-Z][a-z]+)'
            to_m = re.search(r'\bto\s+' + recipient_pattern, p, re.IGNORECASE)
            if not to_m:
                to_m = re.search(r'\b(?:email|mail)\s+' + recipient_pattern, p, re.IGNORECASE)
            recipient = to_m.group(1).strip() if to_m else ""
            if not recipient or recipient.lower() in {"someone", "him", "her", "them", "email", "an"}:
                return {
                    "is_task": True,
                    "task_type": "clarify",
                    "details": {"type": "clarify"},
                    "feedback": "Who should I address the email to?"
                }
            # Resolve bare first name against inbox if available
            recipient_name = recipient.split("@")[0].capitalize()
            if "@" not in recipient:
                for th in threads:
                    if th["sender_name"].lower() == recipient.lower():
                        recipient = th["email"]
                        recipient_name = th["sender_name"]
                        break

            intent_m = re.search(r'(?:saying|that|body|message)\s+(.*)', p, re.IGNORECASE)
            subj_m = re.search(r'(?:about|subject|regarding)\s+([^,.]+?)(?:\s+saying|\s+that|$)', p, re.IGNORECASE)
            intent = intent_m.group(1).strip() if intent_m else (subj_m.group(1).strip() if subj_m else "Quick follow-up")
            subject = subj_m.group(1).strip().capitalize() if subj_m else intent[:40].strip().capitalize()
            body = self._compose_body(recipient_name, intent, sender_signoff, tone="neutral")

        draft = {
            "id": f"draft_{int(time.time())}",
            "type": "email",
            "mode": "reply" if matched_thread else "new",
            "thread_id": matched_thread["thread_id"] if matched_thread else None,
            "message_id": matched_thread.get("message_id") if matched_thread else None,
            "references": matched_thread.get("references") if matched_thread else None,
            "recipient": recipient,
            "recipient_name": recipient_name,
            "subject": subject,
            "body": body,
            "intent": intent,
            "tone": "neutral",
            "revision": 1,
            "status": "pending_confirmation",
            "mailto_url": self._build_mailto(recipient, subject, body),
            "gmail_url": self._build_gmail_url(recipient, subject, body),
            "created_at": datetime.now().isoformat()
        }
        if self.google_workspace and self.google_workspace.has_token():
            try:
                draft["google_draft_id"] = self.google_workspace.create_gmail_draft(
                    recipient=recipient,
                    subject=subject,
                    body=body,
                    thread_id=matched_thread.get("thread_id") if matched_thread else None,
                    message_id=matched_thread.get("message_id") if matched_thread else None,
                    references=matched_thread.get("references") if matched_thread else None,
                )
                draft["provider"] = "gmail"
                draft["gmail_url"] = self._build_gmail_url(
                    recipient,
                    subject,
                    body,
                    draft_id=draft["google_draft_id"],
                )
            except GoogleWorkspaceError as exc:
                message = f"Could not save this draft in Gmail: {exc}"
                return {
                    "is_task": True,
                    "task_type": "gmail_error",
                    "details": {"type": "gmail_error", "message": message},
                    "feedback": message,
                }
        with self.lock:
            self.active_draft = draft

        return {
            "is_task": True,
            "task_type": "email",
            "details": draft,
            "feedback": f"Draft to {recipient_name}, subject '{subject}': \"{body}\" Review it, then confirm sending or revise."
        }

    def revise_active_draft(self, prompt: str, user_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self.lock:
            draft = self.active_draft
        if not draft:
            return None

        low = (prompt or "").strip().lower()
        sender_signoff = user_name or "Shilpa"
        revised = dict(draft)
        revised["revision"] = draft.get("revision", 1) + 1

        if any(k in low for k in ["shorter", "concise", "brief", "trim", "cut it down"]):
            revised["tone"] = "short"
            revised["body"] = self._rewrite_draft_body(draft["body"], "Make this email half as long, crisp and direct, preserving core intent.", sender_signoff, "short")
        elif any(k in low for k in ["warmer", "friendlier", "friendly", "nicer", "softer"]):
            revised["tone"] = "warm"
            revised["body"] = self._rewrite_draft_body(draft["body"], "Make this email warmer and friendlier without adding fluff.", sender_signoff, "warm")
        elif any(k in low for k in ["more formal", "formal", "professional", "polished"]):
            revised["tone"] = "formal"
            revised["body"] = self._rewrite_draft_body(draft["body"], "Make this email formal and executive-ready.", sender_signoff, "formal")
        elif any(k in low for k in ["more casual", "casual", "relaxed"]):
            revised["tone"] = "casual"
            revised["body"] = self._rewrite_draft_body(draft["body"], "Make this email relaxed and casual.", sender_signoff, "casual")
        elif "change subject" in low or "subject to" in low:
            m = re.search(r'subject(?:\s+to)?\s+(.+)', prompt, re.IGNORECASE)
            if m:
                revised["subject"] = m.group(1).strip().strip('"\'.')
        elif any(low.startswith(k) for k in ["add ", "also mention ", "include "]):
            extra = re.sub(r'^(?:add|also mention|include)\s+(?:that\s+)?', '', prompt, flags=re.IGNORECASE).strip()
            revised["body"] = self._append_to_body(draft["body"], extra)
        elif "recipient" in low or "change to" in low or "send to" in low:
            m = re.search(r'(?:to|recipient\s+to)\s+([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+|[A-Z][a-z]+)', prompt, re.IGNORECASE)
            if m:
                revised["recipient"] = m.group(1).strip()
                revised["recipient_name"] = revised["recipient"].split("@")[0].capitalize()
        else:
            return None

        revised["mailto_url"] = self._build_mailto(revised["recipient"], revised["subject"], revised["body"])
        revised["gmail_url"] = self._build_gmail_url(
            revised["recipient"],
            revised["subject"],
            revised["body"],
            draft_id=revised.get("google_draft_id"),
        )
        if revised.get("google_draft_id") and self.google_workspace:
            try:
                self.google_workspace.update_gmail_draft(
                    draft_id=revised["google_draft_id"],
                    recipient=revised["recipient"],
                    subject=revised["subject"],
                    body=revised["body"],
                    thread_id=revised.get("thread_id"),
                    message_id=revised.get("message_id"),
                    references=revised.get("references"),
                )
            except GoogleWorkspaceError as exc:
                return {
                    "is_task": True,
                    "task_type": "email",
                    "details": draft,
                    "feedback": f"Could not update the Gmail draft; your previous version is unchanged: {exc}",
                }
        with self.lock:
            self.active_draft = revised

        return {
            "is_task": True,
            "task_type": "email",
            "details": revised,
            "feedback": f"Revised (v{revised['revision']}): \"{revised['body']}\" Send it, or change anything else?"
        }

    def handle_draft_confirmation(self, prompt: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            draft = self.active_draft
        if not draft:
            return None

        low = (prompt or "").strip().lower().rstrip(".!?")
        if low in {"yes", "send", "send it", "confirm", "go ahead", "looks good", "do it", "yes send it", "send email", "ship it"}:
            sent_entry = dict(draft)
            sent_entry["status"] = "sent"
            sent_entry["sent_at"] = datetime.now().isoformat()

            if draft.get("google_draft_id") and self.google_workspace:
                try:
                    sent_message = self.google_workspace.send_gmail_draft(draft["google_draft_id"])
                except GoogleWorkspaceError as exc:
                    return {
                        "is_task": True,
                        "task_type": "email",
                        "details": draft,
                        "feedback": f"Gmail did not send the message; your draft is still available for review: {exc}",
                    }
                sent_entry["gmail_message_id"] = sent_message.get("id")
                sent_entry["gmail_url"] = (
                    "https://mail.google.com/mail/u/0/#sent/"
                    + urllib.parse.quote(str(sent_message["id"]), safe="")
                )
                open_error = None
                try:
                    if not webbrowser.open(sent_entry["gmail_url"], new=2):
                        open_error = "Gmail could not be opened in the browser."
                except Exception as exc:
                    open_error = str(exc)
                tasks = self.tasks_store.load()
                tasks.append(sent_entry)
                self.tasks_store.save(tasks)
                with self.lock:
                    self.active_draft = None
                return {
                    "is_task": True,
                    "task_type": "email",
                    "details": sent_entry,
                    "feedback": (
                        f"Sent to {sent_entry['recipient']} from Gmail after your approval."
                        + (f" {open_error}" if open_error else "")
                    ),
                }

            try:
                if not webbrowser.open(draft["gmail_url"], new=2):
                    raise OSError("No browser accepted the Gmail URL.")
            except Exception as exc:
                return {
                    "is_task": True,
                    "task_type": "email",
                    "details": draft,
                    "feedback": f"Could not open Gmail, so the email was not sent. The draft is still available: {exc}",
                }

            sent_entry["status"] = "opened_in_gmail"
            tasks = self.tasks_store.load()
            tasks.append(sent_entry)
            self.tasks_store.save(tasks)
            with self.lock:
                self.active_draft = None

            return {
                "is_task": True,
                "task_type": "email",
                "details": sent_entry,
                "feedback": "Gmail is open with the prepared draft. Click Send in Gmail; AIRA cannot verify delivery without Google account access."
            }

        if low in {"no", "cancel", "discard", "scrap it", "don't send", "abort", "never mind"}:
            if draft.get("google_draft_id") and self.google_workspace:
                try:
                    self.google_workspace.discard_gmail_draft(draft["google_draft_id"])
                except GoogleWorkspaceError as exc:
                    message = f"Could not discard the Gmail draft: {exc}"
                    return {
                        "is_task": True,
                        "task_type": "gmail_error",
                        "details": {"type": "gmail_error", "message": message},
                        "feedback": message,
                    }
            with self.lock:
                self.active_draft = None
            return {
                "is_task": True,
                "task_type": "email_cancelled",
                "details": {"type": "email_cancelled"},
                "feedback": "Draft discarded."
            }

        return None

    def _build_mailto(self, recipient: str, subject: str, body: str) -> str:
        return f"mailto:{urllib.parse.quote(recipient)}?subject={urllib.parse.quote(subject)}&body={urllib.parse.quote(body)}"

    @staticmethod
    def _build_gmail_url(
        recipient: str,
        subject: str,
        body: str,
        draft_id: Optional[str] = None,
    ) -> str:
        if draft_id:
            safe_id = urllib.parse.quote(draft_id, safe="")
            return f"https://mail.google.com/mail/u/0/#drafts/{safe_id}"
        params = {
            "view": "cm",
            "fs": "1",
            "to": recipient,
            "su": subject,
            "body": body,
        }
        return f"https://mail.google.com/mail/?{urllib.parse.urlencode(params)}"

    def _compose_body(self, name: str, intent: str, signoff: str, tone: str = "neutral", thread_context: Optional[str] = None) -> str:
        clean_intent = intent.strip().rstrip(".")
        if clean_intent:
            clean_intent = clean_intent[0].upper() + clean_intent[1:] + "."
        ctx_note = f"Thread they sent: {thread_context}\n" if thread_context else ""
        llm = call_local_llm_short(
            f"Recipient: {name}\n{ctx_note}Intent: {intent}\nSign-off: {signoff}\nTone: {tone}",
            "Draft a concise, natural email body (2-4 lines max). Output ONLY the email body text, no subject line, no quotes, no commentary.",
            max_tokens=110,
            timeout=6.0
        )
        if llm and len(llm) >= 12:
            return llm
        return f"Hi {name},\n\n{clean_intent}\n\nBest,\n{signoff}"

    def _rewrite_draft_body(self, body: str, instruction: str, signoff: str, tone: str) -> str:
        llm = call_local_llm_short(
            f"Original email:\n{body}\n\nInstruction: {instruction}",
            "Rewrite ONLY the email body as instructed. Keep the recipient and core meaning. Output only the body.",
            max_tokens=100,
            timeout=6.0
        )
        if llm and len(llm) >= 10:
            return llm

        lines = [l.strip() for l in body.splitlines() if l.strip()]
        core = lines[1] if len(lines) >= 3 else body.strip()
        recip = lines[0].replace("Hi ", "").replace("Hello ", "").replace("Dear ", "").rstrip(",") if lines else ""
        if tone == "short":
            first_sent = core.split(".")[0].strip()
            return f"{recip + ': ' if recip else ''}{first_sent}. — {signoff}"
        if tone == "warm":
            return f"Hi {recip or 'there'} — hope your week is going smoothly! {core}\n\nWarmly,\n{signoff}"
        if tone == "formal":
            return f"Dear {recip or 'Colleague'},\n\nPlease note: {core}\n\nSincerely,\n{signoff}"
        return f"Hey {recip or 'there'}, {core.lower() if len(core) > 1 else core} — {signoff}"

    def _append_to_body(self, body: str, extra: str) -> str:
        lines = body.splitlines()
        if len(lines) >= 2 and any(s in lines[-2].lower() for s in ["best", "regards", "sincerely", "warmly"]):
            lines.insert(-2, extra.strip().rstrip(".") + ".")
            return "\n".join(lines)
        return body.rstrip() + "\n" + extra.strip().rstrip(".") + "."


def get_default_notes_dir() -> str:
    """Default Markdown notes & journal vault inside Documents\\JARVIS Notes."""
    return os.path.join(os.path.expanduser("~"), "Documents", "JARVIS Notes")


class NotesRemindersManager:
    """Markdown notes & daily journal in Documents\\JARVIS Notes, full-text search, reminders, and topic resurfacing."""

    def __init__(self, base_dir: str, notes_dir: Optional[str] = None):
        self.base_dir = base_dir
        self.notes_dir = os.path.abspath(notes_dir or get_default_notes_dir())
        os.makedirs(self.notes_dir, exist_ok=True)
        self.notes_store = JsonStore(os.path.join(base_dir, "aira_notes.json"), list)
        self.reminders_store = JsonStore(os.path.join(base_dir, "aira_reminders.json"), list)
        self.surfaced_ids: set = set()

    def _resolve_safe_note_path(self, rel_or_name: str) -> Optional[str]:
        raw = (rel_or_name or "").strip().lstrip("/\\")
        if not raw:
            return None
        candidate = os.path.abspath(os.path.join(self.notes_dir, raw))
        try:
            if os.path.commonpath([self.notes_dir, candidate]) != self.notes_dir:
                return None
        except ValueError:
            return None
        if not candidate.lower().endswith(".md"):
            return None
        return candidate

    @staticmethod
    def _slugify_title(text: str, max_len: int = 44) -> str:
        cleaned = re.sub(r'[<>:"/\\|?*\r\n]+', ' ', (text or "").strip())
        cleaned = re.sub(r'[^a-zA-Z0-9\s\-_]+', '', cleaned).strip().lower()
        slug = re.sub(r'[\s_]+', '-', cleaned).strip('-')
        if len(slug) > max_len:
            slug = slug[:max_len].rstrip('-')
        return slug or "note"

    @staticmethod
    def _derive_title(content: str, explicit_title: Optional[str] = None) -> str:
        if explicit_title and explicit_title.strip():
            return explicit_title.strip()[:80]
        first_line = (content or "").strip().splitlines()[0] if (content or "").strip() else "Quick Note"
        first_line = re.sub(r'^#+\s*', '', first_line).strip()
        words = first_line.split()
        title = " ".join(words[:7])
        if len(words) > 7 or len(title) > 52:
            title = title[:52].rstrip(" ,.;:-") + "..."
        return title or "Quick Note"

    @staticmethod
    def _parse_frontmatter(raw: str) -> Tuple[Dict[str, Any], str]:
        text = raw or ""
        meta: Dict[str, Any] = {}
        body = text
        m = re.match(r'^---\s*\r?\n(.*?)\r?\n---\s*\r?\n?(.*)$', text, flags=re.DOTALL)
        if m:
            fm_block, body = m.group(1), m.group(2)
            for line in fm_block.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                key = k.strip().lower()
                val = v.strip()
                if val.startswith("[") and val.endswith("]"):
                    items = [x.strip().strip("'\"") for x in val[1:-1].split(",") if x.strip()]
                    meta[key] = items
                else:
                    meta[key] = val.strip("'\"")
        return meta, body.strip()

    @staticmethod
    def _format_frontmatter(meta: Dict[str, Any]) -> str:
        lines = ["---"]
        for k, v in meta.items():
            if v is None:
                continue
            if isinstance(v, list):
                joined = ", ".join(str(x) for x in v if str(x).strip())
                lines.append(f"{k}: [{joined}]")
            else:
                safe_v = str(v).replace("\n", " ").strip()
                lines.append(f"{k}: {safe_v}")
        lines.append("---")
        return "\n".join(lines)

    def _parse_markdown_file(self, fpath: str) -> Optional[Dict[str, Any]]:
        try:
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read()
        except Exception:
            return None

        meta, body = self._parse_frontmatter(raw)
        rel_path = os.path.relpath(fpath, self.notes_dir)
        filename = os.path.basename(fpath)
        fn_lower = filename.lower()

        kind = str(meta.get("type") or "").lower().strip()
        if kind not in ("note", "journal"):
            kind = "journal" if ("journal" in fn_lower or "journal" in rel_path.lower().split(os.sep)) else "note"

        h1_m = re.search(r'^#\s+(.+)$', body, flags=re.MULTILINE)
        title = meta.get("title") or (h1_m.group(1).strip() if h1_m else os.path.splitext(filename)[0])

        # Clean plain content (strip top H1 heading if it duplicates title)
        content_body = body
        if h1_m and body.startswith(h1_m.group(0)):
            content_body = body[len(h1_m.group(0)):].strip()
        plain_text = re.sub(r'\s+', ' ', re.sub(r'[#*_`>\[\]]', '', content_body)).strip()

        stat_mtime = datetime.fromtimestamp(os.path.getmtime(fpath)).isoformat()
        created_at = meta.get("created_at") or stat_mtime
        updated_at = meta.get("updated_at") or stat_mtime
        tags = meta.get("tags") if isinstance(meta.get("tags"), list) else extract_keywords(f"{title} {plain_text}")[:6]

        return {
            "id": meta.get("id") or f"md_{self._slugify_title(rel_path, 60)}",
            "type": kind,
            "kind": kind,
            "title": title,
            "content": content_body or plain_text or title,
            "plain_text": plain_text,
            "raw_markdown": raw,
            "tags": tags,
            "keywords": extract_keywords(f"{title} {plain_text}"),
            "file_path": fpath,
            "filename": filename,
            "rel_path": rel_path.replace("\\", "/"),
            "notes_dir": self.notes_dir,
            "date": meta.get("date") or str(created_at)[:10],
            "created_at": created_at,
            "updated_at": updated_at,
        }

    def _sync_json_entry(self, entry: Dict[str, Any]) -> None:
        """Keep aira_notes.json synchronized with Markdown notes for backward compatibility."""
        notes = self.notes_store.load()
        entry_copy = {k: v for k, v in entry.items() if k != "raw_markdown"}
        idx = next((i for i, n in enumerate(notes) if n.get("id") == entry_copy.get("id") or (entry_copy.get("file_path") and n.get("file_path") == entry_copy.get("file_path"))), None)
        if idx is not None:
            notes[idx] = entry_copy
        else:
            notes.append(entry_copy)
        self.notes_store.save(notes)

    def capture_note(self, content: str, title: Optional[str] = None, tags: Optional[List[str]] = None) -> Dict[str, Any]:
        c = (content or "").strip()
        now = datetime.now()
        note_title = self._derive_title(c, title)
        slug = self._slugify_title(note_title)
        stamp = now.strftime("%Y-%m-%d_%H%M%S")
        os.makedirs(self.notes_dir, exist_ok=True)

        filename = f"{stamp}_{slug}.md"
        fpath = os.path.join(self.notes_dir, filename)
        suffix = 2
        while os.path.exists(fpath):
            filename = f"{stamp}_{slug}_{suffix}.md"
            fpath = os.path.join(self.notes_dir, filename)
            suffix += 1

        note_id = f"note_{int(time.time() * 1000)}"
        kws = extract_keywords(f"{note_title} {c}")
        clean_tags = [str(t).strip().lstrip("#") for t in (tags or kws[:5]) if str(t).strip()]
        created_iso = now.isoformat(timespec="seconds")

        frontmatter = self._format_frontmatter({
            "id": note_id,
            "type": "note",
            "title": note_title,
            "created_at": created_iso,
            "updated_at": created_iso,
            "tags": clean_tags,
        })
        md_text = f"{frontmatter}\n\n# {note_title}\n\n{c}\n"
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(md_text)

        note_entry = {
            "id": note_id,
            "type": "note",
            "kind": "note",
            "title": note_title,
            "content": c,
            "tags": clean_tags,
            "keywords": kws,
            "file_path": fpath,
            "filename": filename,
            "rel_path": filename,
            "notes_dir": self.notes_dir,
            "created_at": created_iso,
            "updated_at": created_iso,
        }
        self._sync_json_entry(note_entry)
        return note_entry

    def capture_journal(self, content: str, date_str: Optional[str] = None, tags: Optional[List[str]] = None) -> Dict[str, Any]:
        c = (content or "").strip()
        now = datetime.now()
        day_str = (date_str or now.strftime("%Y-%m-%d")).strip()
        time_label = now.strftime("%I:%M %p").lstrip("0")
        os.makedirs(self.notes_dir, exist_ok=True)

        filename = f"{day_str} - Journal.md"
        fpath = os.path.join(self.notes_dir, filename)
        journal_id = f"journal_{day_str}"
        now_iso = now.isoformat(timespec="seconds")
        kws = extract_keywords(c)

        if os.path.exists(fpath):
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                existing_raw = f.read()
            meta, body = self._parse_frontmatter(existing_raw)
            existing_tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []
            merged_tags = list(dict.fromkeys(existing_tags + [t for t in (tags or kws[:4]) if t]))[:8]
            meta.update({
                "id": meta.get("id") or journal_id,
                "type": "journal",
                "title": meta.get("title") or f"Daily Journal — {day_str}",
                "date": day_str,
                "created_at": meta.get("created_at") or now_iso,
                "updated_at": now_iso,
                "tags": merged_tags,
            })
            if not body:
                body = f"# Daily Journal — {day_str}"
            new_body = f"{body.rstrip()}\n\n## {time_label}\n{c}\n"
            md_text = f"{self._format_frontmatter(meta)}\n\n{new_body}"
        else:
            merged_tags = [str(t).strip().lstrip("#") for t in (tags or kws[:4]) if str(t).strip()]
            meta = {
                "id": journal_id,
                "type": "journal",
                "title": f"Daily Journal — {day_str}",
                "date": day_str,
                "created_at": now_iso,
                "updated_at": now_iso,
                "tags": merged_tags,
            }
            md_text = f"{self._format_frontmatter(meta)}\n\n# Daily Journal — {day_str}\n\n## {time_label}\n{c}\n"

        with open(fpath, "w", encoding="utf-8") as f:
            f.write(md_text)

        entry = {
            "id": journal_id,
            "type": "journal",
            "kind": "journal",
            "date": day_str,
            "time_label": time_label,
            "title": f"Daily Journal — {day_str}",
            "content": c,
            "entry": c,
            "tags": merged_tags,
            "keywords": kws,
            "file_path": fpath,
            "filename": filename,
            "rel_path": filename,
            "notes_dir": self.notes_dir,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        self._sync_json_entry(entry)
        return entry

    def list_all_markdown_notes(
        self,
        kind: Optional[str] = None,
        today_only: bool = False,
        newest_first: bool = True,
    ) -> List[Dict[str, Any]]:
        """Load all Markdown notes/journal entries from Documents\\JARVIS Notes plus any legacy JSON-only notes."""
        items: List[Dict[str, Any]] = []
        seen_paths = set()
        seen_ids = set()

        if os.path.exists(self.notes_dir):
            for dirpath, dirnames, filenames in os.walk(self.notes_dir):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fn in filenames:
                    if not fn.lower().endswith(".md"):
                        continue
                    fpath = os.path.join(dirpath, fn)
                    parsed = self._parse_markdown_file(fpath)
                    if not parsed:
                        continue
                    norm_p = os.path.normcase(os.path.abspath(fpath))
                    seen_paths.add(norm_p)
                    seen_ids.add(parsed["id"])
                    items.append(parsed)

        # Include any legacy JSON entries whose Markdown file doesn't exist
        for jn in self.notes_store.load():
            jid = jn.get("id")
            jpath = jn.get("file_path")
            if jpath and os.path.normcase(os.path.abspath(jpath)) in seen_paths:
                continue
            if jid and jid in seen_ids:
                continue
            j_copy = dict(jn)
            j_copy.setdefault("kind", j_copy.get("type", "note"))
            j_copy.setdefault("title", self._derive_title(j_copy.get("content", "")))
            j_copy.setdefault("notes_dir", self.notes_dir)
            items.append(j_copy)

        if kind in ("note", "journal"):
            items = [it for it in items if (it.get("kind") or it.get("type")) == kind]

        if today_only:
            today_str = datetime.now().strftime("%Y-%m-%d")
            items = [
                it for it in items
                if str(it.get("created_at", "")).startswith(today_str)
                or str(it.get("updated_at", "")).startswith(today_str)
                or str(it.get("date", "")) == today_str
            ]

        items.sort(
            key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""),
            reverse=newest_first,
        )
        return items

    def read_journal(self, date_str: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], str]:
        journals = self.list_all_markdown_notes(kind="journal", newest_first=True)
        if date_str:
            target = next((j for j in journals if j.get("date") == date_str or date_str in (j.get("filename") or "")), None)
            if not target:
                return None, journals, f"No journal entry found for {date_str}."
            preview = re.sub(r'\s+', ' ', target.get("plain_text") or target.get("content") or "").strip()[:180]
            return target, journals, f"Journal for {date_str}: {preview}"

        if not journals:
            return None, [], "You don't have any journal entries yet."
        latest = journals[0]
        preview = re.sub(r'\s+', ' ', latest.get("plain_text") or latest.get("content") or "").strip()[:180]
        return latest, journals, f"{len(journals)} journal file{'s' if len(journals) != 1 else ''}. Latest ({latest.get('date', '')}): {preview}"

    def search_notes(self, query: str, kind: Optional[str] = None, limit: int = 10) -> Dict[str, Any]:
        q = (query or "").strip()
        items = self.list_all_markdown_notes(kind=kind, newest_first=True)
        if not q:
            return {
                "type": "search_notes",
                "query": "",
                "kind": kind or "all",
                "results": items[:limit],
                "notes_dir": self.notes_dir,
                "feedback": f"Showing {min(len(items), limit)} of {len(items)} saved Markdown notes."
            }

        q_low = q.lower()
        q_tokens = extract_keywords(q) or [w for w in re.findall(r'[a-zA-Z0-9_\-]{2,}', q_low)]
        scored: List[Tuple[int, Dict[str, Any]]] = []

        for it in items:
            title_l = str(it.get("title", "")).lower()
            fn_l = str(it.get("filename", "")).lower()
            body_raw = str(it.get("content", ""))
            body_l = body_raw.lower()
            tags_l = " ".join(str(t).lower() for t in (it.get("tags") or []))

            score = 0
            if q_low in title_l:
                score += 10
            if q_low in fn_l:
                score += 8
            if q_low in body_l:
                score += 6
            if q_low in tags_l:
                score += 6

            for tok in q_tokens:
                if tok in title_l:
                    score += 4
                if tok in tags_l:
                    score += 4
                if tok in fn_l:
                    score += 3
                if tok in body_l:
                    score += 2

            if score > 0:
                snippet = self._extract_snippet(body_raw, q_low, q_tokens)
                entry_out = {k: v for k, v in it.items() if k != "raw_markdown"}
                entry_out["score"] = score
                entry_out["snippet"] = snippet
                scored.append((score, entry_out))

        scored.sort(key=lambda pair: (pair[0], str(pair[1].get("updated_at") or "")), reverse=True)
        results = [pair[1] for pair in scored[:limit]]

        if not results:
            return {
                "type": "search_notes",
                "query": q,
                "kind": kind or "all",
                "results": [],
                "notes_dir": self.notes_dir,
                "feedback": f"No notes or journal entries matched '{q}'."
            }

        top_summary = "; ".join([f"{r['title']}: {r['snippet'][:80]}" for r in results[:2]])
        return {
            "type": "search_notes",
            "query": q,
            "kind": kind or "all",
            "results": results,
            "notes_dir": self.notes_dir,
            "feedback": f"Found {len(results)} match{'es' if len(results) != 1 else ''} for '{q}': {top_summary}."
        }

    @staticmethod
    def _extract_snippet(body: str, q_low: str, q_tokens: List[str], max_len: int = 160) -> str:
        clean = re.sub(r'\s+', ' ', body or "").strip()
        if not clean:
            return ""
        low = clean.lower()
        pos = low.find(q_low)
        if pos == -1:
            for tok in q_tokens:
                pos = low.find(tok)
                if pos != -1:
                    break
        if pos == -1:
            return clean[:max_len] + ("..." if len(clean) > max_len else "")
        start = max(0, pos - 40)
        end = min(len(clean), start + max_len)
        snip = clean[start:end].strip()
        if start > 0:
            snip = "..." + snip
        if end < len(clean):
            snip = snip + "..."
        return snip

    def read_markdown_file(self, rel_or_name: str) -> Dict[str, Any]:
        fpath = self._resolve_safe_note_path(rel_or_name)
        if not fpath or not os.path.exists(fpath):
            return {"status": "error", "feedback": "Markdown note file not found."}
        parsed = self._parse_markdown_file(fpath)
        if not parsed:
            return {"status": "error", "feedback": "Could not read Markdown file."}
        return {"status": "ok", "note": parsed}

    def save_markdown_file(self, rel_or_name: str, raw_markdown: str) -> Dict[str, Any]:
        fpath = self._resolve_safe_note_path(rel_or_name)
        if not fpath:
            return {"status": "error", "feedback": "Invalid Markdown note path."}
        os.makedirs(os.path.dirname(fpath), exist_ok=True)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(raw_markdown or "")
        parsed = self._parse_markdown_file(fpath)
        if parsed:
            self._sync_json_entry(parsed)
        return {"status": "ok", "note": parsed}

    def delete_markdown_file(self, rel_or_name: str) -> Dict[str, Any]:
        fpath = self._resolve_safe_note_path(rel_or_name)
        if not fpath or not os.path.exists(fpath):
            return {"status": "error", "feedback": "Markdown note file not found."}
        norm_target = os.path.normcase(os.path.abspath(fpath))
        os.remove(fpath)
        notes = [
            n for n in self.notes_store.load()
            if not (n.get("file_path") and os.path.normcase(os.path.abspath(n["file_path"])) == norm_target)
            and n.get("filename") != os.path.basename(fpath)
        ]
        self.notes_store.save(notes)
        return {"status": "ok", "deleted": os.path.basename(fpath)}

    def read_notes(self, today_only: bool = False) -> Tuple[List[Dict[str, Any]], str]:
        notes = self.list_all_markdown_notes(today_only=today_only, newest_first=False)
        if today_only:
            if not notes:
                return [], "No notes saved today."
            joined = "; ".join([n.get("content", "")[:100] for n in notes[-5:]])
            return [{k: v for k, v in n.items() if k != "raw_markdown"} for n in notes], f"Today's notes ({len(notes)}): {joined}."

        if not notes:
            return [], "No saved notes."
        joined = "; ".join([n.get("content", "")[:100] for n in notes[-4:]])
        return [{k: v for k, v in n.items() if k != "raw_markdown"} for n in notes], f"{len(notes)} note{'s' if len(notes) != 1 else ''}. Latest: {joined}."

    def clear_notes(self) -> None:
        self.notes_store.save([])
        if os.path.exists(self.notes_dir):
            for dirpath, _, filenames in os.walk(self.notes_dir):
                for fn in filenames:
                    if fn.lower().endswith(".md"):
                        try:
                            os.remove(os.path.join(dirpath, fn))
                        except Exception:
                            pass

    def schedule_reminder(self, prompt: str) -> Dict[str, Any]:
        parsed = parse_natural_datetime(prompt)
        if not parsed:
            return {
                "is_task": True,
                "task_type": "clarify",
                "details": {"type": "clarify", "pending_type": "reminder_time", "raw_prompt": prompt},
                "feedback": "When should I remind you?"
            }

        due_dt, due_disp = parsed
        # Strip trigger and time boilerplate to get clean action text
        task_text = re.sub(r'^(?:please\s+)?remind\s+me\s+', '', prompt, flags=re.IGNORECASE)
        task_text = re.sub(r'\b(?:in\s+\d+\s*(?:minutes?|mins?|hours?|hrs?|days?)|next\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|(?:on\s+)?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|tomorrow|today|tonight)\b', '', task_text, flags=re.IGNORECASE)
        task_text = re.sub(r'\b(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm|o\'clock)?\b', '', task_text, flags=re.IGNORECASE)
        task_text = re.sub(r'^(?:to|about|that)\s+', '', task_text.strip(), flags=re.IGNORECASE).strip(" ,.-")
        if not task_text:
            task_text = prompt.strip()

        entry = {
            "id": f"rem_{int(time.time() * 1000)}",
            "type": "reminder",
            "text": task_text,
            "due_at": due_dt.isoformat(),
            "due_display": due_disp,
            "keywords": extract_keywords(task_text),
            "status": "pending",
            "nudged": False,
            "created_at": datetime.now().isoformat()
        }
        rems = self.reminders_store.load()
        rems.append(entry)
        self.reminders_store.save(rems)

        return {
            "is_task": True,
            "task_type": "reminder",
            "details": entry,
            "feedback": f"Reminder set for {due_disp}: {task_text}."
        }

    def list_reminders(self, include_done: bool = False) -> Tuple[List[Dict[str, Any]], str]:
        all_rems = self.reminders_store.load()
        rems = all_rems if include_done else [r for r in all_rems if r.get("status") == "pending"]
        rems.sort(key=lambda r: r.get("due_at", ""))
        if not rems:
            return [], "No pending reminders."
        parts = [f"{r['text']} ({r['due_display']})" for r in rems[:4]]
        return rems, f"{len(rems)} pending reminder{'s' if len(rems) != 1 else ''}: {'; '.join(parts)}."

    def complete_reminder(self, rem_id_or_query: str) -> Dict[str, Any]:
        q = (rem_id_or_query or "").strip().lower()
        rems = self.reminders_store.load()
        target = None
        for r in rems:
            if r.get("id") == rem_id_or_query:
                target = r
                break
        if not target and q:
            for r in rems:
                if r.get("status") == "pending" and q in r.get("text", "").lower():
                    target = r
                    break
        if not target:
            return {"status": "error", "feedback": "Matching reminder not found."}
        target["status"] = "completed"
        target["completed_at"] = datetime.now().isoformat()
        self.reminders_store.save(rems)
        return {"status": "ok", "reminder": target, "feedback": f"Marked reminder done: {target['text']}."}

    def delete_reminder(self, rem_id: str) -> Dict[str, Any]:
        rems = self.reminders_store.load()
        filtered = [r for r in rems if r.get("id") != rem_id]
        if len(filtered) == len(rems):
            return {"status": "error", "feedback": "Reminder not found."}
        self.reminders_store.save(filtered)
        return {"status": "ok", "deleted": rem_id, "feedback": "Reminder deleted."}

    def clear_reminders(self) -> None:
        self.reminders_store.save([])

    def get_due_reminders(self) -> List[Dict[str, Any]]:
        """Return pending reminders whose due time has arrived (within last 24h) and mark fired once."""
        rems = self.reminders_store.load()
        now = datetime.now()
        changed = False
        due_items: List[Dict[str, Any]] = []
        for r in rems:
            if r.get("status") != "pending" or r.get("fired"):
                continue
            try:
                due_dt = datetime.fromisoformat(r["due_at"])
                delta_sec = (now - due_dt).total_seconds()
                if 0 <= delta_sec <= 86400:
                    r["fired"] = True
                    r["nudged"] = True
                    changed = True
                    due_items.append(r)
            except Exception:
                pass
        if changed:
            self.reminders_store.save(rems)
        return due_items

    def resurface_for_topic(self, prompt: str) -> Optional[str]:
        """Unobtrusively resurface ONE matching note or pending reminder when its topic comes up."""
        kws = set(extract_keywords(prompt))
        if not kws:
            return None

        # Check pending reminders first
        rems = self.reminders_store.load()
        for r in reversed(rems):
            if r.get("status") != "pending" or r["id"] in self.surfaced_ids:
                continue
            r_kws = set(r.get("keywords") or extract_keywords(r.get("text", "")))
            if kws.intersection(r_kws):
                self.surfaced_ids.add(r["id"])
                return f"Heads up — reminder for {r['due_display']}: {r['text']}."

        # Check notes & journal entries (Markdown vault + legacy store)
        notes = self.list_all_markdown_notes(newest_first=True)
        for n in notes:
            nid = n.get("id") or n.get("filename")
            if nid in self.surfaced_ids:
                continue
            n_kws = set(n.get("keywords") or extract_keywords(n.get("content", "")))
            if len(kws.intersection(n_kws)) >= 1:
                self.surfaced_ids.add(nid)
                d_str = str(n.get("created_at", ""))[:10]
                snip = (n.get("plain_text") or n.get("content") or "")[:140]
                return f"Note from {d_str}: {snip}."

        return None

    def get_lapsing_nudge(self) -> Optional[Dict[str, Any]]:
        """Return ONE reminder due within 15 mins (or overdue < 2h) that hasn't been nudged yet; mark nudged once."""
        rems = self.reminders_store.load()
        now = datetime.now()
        changed = False
        chosen = None
        for r in rems:
            if r.get("status") != "pending" or r.get("nudged"):
                continue
            try:
                due_dt = datetime.fromisoformat(r["due_at"])
                delta_min = (due_dt - now).total_seconds() / 60.0
                if -120 <= delta_min <= 15:
                    r["nudged"] = True
                    changed = True
                    chosen = r
                    break
            except Exception:
                pass
        if changed:
            self.reminders_store.save(rems)
        return chosen


class CalendarManager:
    """Local persistent calendar with conflict detection, move/create, countdowns, and .ics import."""

    def __init__(self, base_dir: str, google_workspace: Optional[GoogleWorkspaceManager] = None):
        self.cal_store = JsonStore(os.path.join(base_dir, "aira_calendar.json"), list)
        self.google_workspace = google_workspace

    def list_events(self, scope: str = "today") -> List[Dict[str, Any]]:
        events = self.cal_store.load()
        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        out = []
        for ev in events:
            if ev.get("status") == "cancelled":
                continue
            start_str = ev.get("start", "")
            if scope == "today" and not start_str.startswith(today_str):
                continue
            out.append(ev)
        if self.google_workspace and self.google_workspace.has_token():
            out.extend(self.google_workspace.list_calendar_events(scope))
        out.sort(key=lambda e: e.get("start", ""))
        return out

    def read_today_speech(self) -> Tuple[List[Dict[str, Any]], str]:
        evs = self.list_events("today")
        if not evs:
            return [], "Your calendar is clear today."
        parts = []
        for ev in evs:
            try:
                t_disp = datetime.fromisoformat(ev["start"]).strftime("%I:%M %p").lstrip("0")
            except Exception:
                t_disp = ev.get("start", "")
            parts.append(f"{t_disp} {ev['title']}")
        return evs, f"Today: {', '.join(parts)}."

    def whats_next(self) -> Tuple[Optional[Dict[str, Any]], str]:
        now = datetime.now()
        evs = self.list_events("all")
        upcoming = []
        for ev in evs:
            try:
                st = datetime.fromisoformat(ev["start"])
                if st >= now:
                    upcoming.append((st, ev))
            except Exception:
                pass
        upcoming.sort(key=lambda x: x[0])
        if not upcoming:
            return None, "Nothing upcoming on your calendar."

        st, ev = upcoming[0]
        diff_min = max(1, round((st - now).total_seconds() / 60))
        if diff_min >= 60:
            hrs, mins = divmod(diff_min, 60)
            cd = f"in {hrs} hour{'s' if hrs != 1 else ''}" + (f" {mins} minutes" if mins else "")
        else:
            cd = f"in {diff_min} minute{'s' if diff_min != 1 else ''}"
        t_disp = st.strftime("%I:%M %p").lstrip("0")
        return ev, f"Next: {ev['title']} at {t_disp} — {cd}."

    def find_conflicts(self, start_dt: datetime, end_dt: datetime, exclude_id: Optional[str] = None) -> List[Dict[str, Any]]:
        conflicts = []
        for ev in self.list_events("all"):
            if ev.get("status") == "cancelled" or ev.get("id") == exclude_id:
                continue
            try:
                s = datetime.fromisoformat(ev["start"])
                e = datetime.fromisoformat(ev["end"])
                if start_dt < e and end_dt > s:
                    conflicts.append(ev)
            except Exception:
                pass
        return conflicts

    def create_event(self, title: str, start_dt: datetime, duration_mins: int = 30, notes: str = "", doc_link: str = "", force: bool = False) -> Dict[str, Any]:
        end_dt = start_dt + timedelta(minutes=duration_mins)
        conflicts = self.find_conflicts(start_dt, end_dt)
        if conflicts and not force:
            c = conflicts[0]
            c_start = datetime.fromisoformat(c["start"]).strftime("%I:%M %p").lstrip("0")
            c_end = datetime.fromisoformat(c["end"]).strftime("%I:%M %p").lstrip("0")
            return {
                "conflict": True,
                "existing": c,
                "proposed": {"title": title, "start": start_dt.isoformat(), "end": end_dt.isoformat(), "duration_mins": duration_mins, "notes": notes, "doc_link": doc_link},
                "feedback": f"Conflict: '{c['title']}' runs from {c_start} to {c_end}. Book anyway, or choose another time?"
            }

        ev = {
            "id": f"ev_{int(time.time() * 1000)}",
            "title": title.strip() or "Meeting",
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "notes": notes,
            "doc_link": doc_link,
            "status": "confirmed",
            "created_at": datetime.now().isoformat()
        }
        if self.google_workspace and self.google_workspace.has_token():
            try:
                google_event = self.google_workspace.create_calendar_event(
                    ev["title"], start_dt, end_dt, notes=notes
                )
            except GoogleWorkspaceError as exc:
                return {"status": "error", "feedback": f"Could not create Google Calendar event: {exc}"}
            disp = start_dt.strftime("%a %b %d at %I:%M %p").replace(" 0", " ")
            return {
                "conflict": False,
                "event": google_event,
                "feedback": f"Scheduled '{ev['title']}' in Google Calendar for {disp}.",
            }
        evs = self.cal_store.load()
        evs.append(ev)
        self.cal_store.save(evs)
        disp = start_dt.strftime("%a %b %d at %I:%M %p").replace(" 0", " ")
        return {
            "conflict": False,
            "event": ev,
            "feedback": f"Scheduled '{ev['title']}' for {disp}."
        }

    def move_event(self, prompt: str, force: bool = False) -> Dict[str, Any]:
        evs = [e for e in self.list_events("all") if e.get("status") != "cancelled"]
        if not evs:
            return {"status": "error", "feedback": "No calendar events to move."}

        # Identify target event by hour mention ("three o'clock" / "3pm") or title keywords
        low = prompt.lower()
        target_ev = None

        # Match split pattern: "move my 3pm to 4pm" -> old part is before " to ", new part is after " to "
        parts = re.split(r'\s+to\s+', prompt, maxsplit=1, flags=re.IGNORECASE)
        if len(parts) != 2:
            return {"status": "clarify", "feedback": "Which event, and what time should I move it to?"}

        old_part, new_part = parts[0], parts[1]
        old_parsed = parse_natural_datetime(old_part)
        new_parsed = parse_natural_datetime(new_part)
        if not new_parsed:
            return {"status": "clarify", "feedback": "What new date or time should I move it to?"}

        if old_parsed:
            old_dt, _ = old_parsed
            for ev in evs:
                try:
                    st = datetime.fromisoformat(ev["start"])
                    if st.hour == old_dt.hour and st.date() == old_dt.date():
                        target_ev = ev
                        break
                except Exception:
                    pass
        if not target_ev:
            kws = extract_keywords(old_part)
            for ev in evs:
                if any(k in ev.get("title", "").lower() for k in kws):
                    target_ev = ev
                    break

        if not target_ev:
            return {"status": "error", "feedback": "Couldn't find a matching event to move."}

        old_s = datetime.fromisoformat(target_ev["start"])
        old_e = datetime.fromisoformat(target_ev["end"])
        dur = max(15, int((old_e - old_s).total_seconds() // 60))
        new_start, disp = new_parsed
        new_end = new_start + timedelta(minutes=dur)

        conflicts = self.find_conflicts(new_start, new_end, exclude_id=target_ev["id"])
        if conflicts and not force:
            c = conflicts[0]
            c_time = datetime.fromisoformat(c["start"]).strftime("%I:%M %p").lstrip("0")
            return {
                "conflict": True,
                "move_target_id": target_ev["id"],
                "new_start": new_start.isoformat(),
                "new_end": new_end.isoformat(),
                "existing": c,
                "feedback": f"Conflict at {disp}: '{c['title']}' starts at {c_time}. Move anyway?"
            }

        if target_ev["id"].startswith("gcal_") and self.google_workspace and self.google_workspace.has_token():
            try:
                moved_event = self.google_workspace.move_calendar_event(
                    target_ev["id"], new_start, new_end
                )
            except GoogleWorkspaceError as exc:
                return {"status": "error", "feedback": f"Could not move Google Calendar event: {exc}"}
            return {"status": "ok", "event": moved_event, "feedback": f"Moved '{target_ev['title']}' in Google Calendar to {disp}."}

        all_evs = self.cal_store.load()
        for ev in all_evs:
            if ev.get("id") == target_ev["id"]:
                ev["start"] = new_start.isoformat()
                ev["end"] = new_end.isoformat()
                break
        self.cal_store.save(all_evs)
        return {"status": "ok", "event": target_ev, "feedback": f"Moved '{target_ev['title']}' to {disp}."}

    def confirm_move(self, move: Dict[str, Any]) -> Dict[str, Any]:
        target_id = str(move.get("move_target_id") or "")
        try:
            new_start = datetime.fromisoformat(move["new_start"])
            new_end = datetime.fromisoformat(move["new_end"])
        except (KeyError, TypeError, ValueError) as exc:
            return {"status": "error", "feedback": f"Could not confirm the event move: {exc}"}

        target = next((event for event in self.list_events("all") if event.get("id") == target_id), None)
        if not target:
            return {"status": "error", "feedback": "The calendar event no longer exists."}

        disp = new_start.strftime("%a %b %d at %I:%M %p").replace(" 0", " ")
        if target_id.startswith("gcal_"):
            if not self.google_workspace or not self.google_workspace.has_token():
                return {"status": "error", "feedback": "Reconnect Google Calendar to move this event."}
            try:
                updated = self.google_workspace.move_calendar_event(target_id, new_start, new_end)
            except GoogleWorkspaceError as exc:
                return {"status": "error", "feedback": f"Could not move Google Calendar event: {exc}"}
            return {"status": "ok", "event": updated, "feedback": f"Moved '{target['title']}' in Google Calendar to {disp}."}

        events = self.cal_store.load()
        for event in events:
            if event.get("id") == target_id:
                event["start"] = new_start.isoformat()
                event["end"] = new_end.isoformat()
                break
        self.cal_store.save(events)
        target["start"] = new_start.isoformat()
        target["end"] = new_end.isoformat()
        return {"status": "ok", "event": target, "feedback": f"Moved '{target['title']}' to {disp}."}

    def find_event_for_prep(self, prompt: str) -> Optional[Dict[str, Any]]:
        evs = self.list_events("today") or self.list_events("all")
        if not evs:
            return None
        parsed = parse_natural_datetime(prompt)
        if parsed:
            dt, _ = parsed
            for ev in evs:
                try:
                    st = datetime.fromisoformat(ev["start"])
                    if st.hour == dt.hour:
                        return ev
                except Exception:
                    pass
        kws = extract_keywords(prompt)
        for ev in evs:
            if any(k in ev.get("title", "").lower() for k in kws):
                return ev
        # Default to next upcoming event
        nxt, _ = self.whats_next()
        return nxt or evs[0]

    def delete_event(self, event_id_or_query: str) -> Dict[str, Any]:
        q = (event_id_or_query or "").strip().lower()
        evs = self.cal_store.load()
        all_events = self.list_events("all")
        target = next((e for e in all_events if e.get("id") == event_id_or_query), None)
        if not target and q:
            target = next((e for e in all_events if e.get("status") != "cancelled" and q in e.get("title", "").lower()), None)
        if not target:
            return {"status": "error", "feedback": "No matching calendar event found."}
        if str(target.get("id", "")).startswith("gcal_"):
            if not self.google_workspace or not self.google_workspace.has_token():
                return {"status": "error", "feedback": "Reconnect Google Calendar to delete this event."}
            try:
                self.google_workspace.delete_calendar_event(target["id"])
            except GoogleWorkspaceError as exc:
                return {"status": "error", "feedback": f"Could not delete Google Calendar event: {exc}"}
            return {"status": "ok", "deleted": target, "feedback": f"Removed '{target.get('title', 'event')}' from Google Calendar."}
        filtered = [e for e in evs if e.get("id") != target.get("id")]
        self.cal_store.save(filtered)
        return {"status": "ok", "deleted": target, "feedback": f"Removed '{target.get('title', 'event')}' from your calendar."}

    def clear_events(self) -> None:
        self.cal_store.save([])

    def export_event_ics(self, event_id: str, out_dir: Optional[str] = None, open_local: bool = False) -> Dict[str, Any]:
        evs = self.list_events("all")
        ev = next((e for e in evs if e.get("id") == event_id), None)
        if not ev:
            return {"status": "error", "feedback": "Calendar event not found."}
        if open_local and ev.get("provider") == "google" and ev.get("htmlLink"):
            import webbrowser
            try:
                if webbrowser.open(ev["htmlLink"]):
                    return {"status": "ok", "event": ev, "feedback": f"Opened '{ev.get('title')}' in Google Calendar."}
                return {"status": "error", "event": ev, "feedback": "Could not open Google Calendar in your browser."}
            except Exception as exc:
                return {"status": "error", "event": ev, "feedback": f"Could not open Google Calendar: {exc}"}
        try:
            st = datetime.fromisoformat(ev["start"])
            en = datetime.fromisoformat(ev["end"])
        except Exception as e:
            return {"status": "error", "feedback": f"Invalid event timestamp: {e}"}

        target_dir = out_dir or os.path.join(get_default_notes_dir(), "Calendar")
        os.makedirs(target_dir, exist_ok=True)
        safe_title = re.sub(r'[<>:"/\\|?*]+', '', ev.get("title", "Event")).strip().replace(" ", "-")[:40] or "event"
        ics_path = os.path.join(target_dir, f"{st.strftime('%Y-%m-%d_%H%M')}_{safe_title}.ics")

        def _ics_dt(dt_obj: datetime) -> str:
            return dt_obj.strftime("%Y%m%dT%H%M%S")

        uid = f"{ev['id']}@aira.local"
        desc = (ev.get("notes") or "").replace("\n", "\\n")
        ics_content = "\r\n".join([
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//AIRA JARVIS//Calendar//EN",
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{_ics_dt(datetime.now())}",
            f"DTSTART:{_ics_dt(st)}",
            f"DTEND:{_ics_dt(en)}",
            f"SUMMARY:{ev.get('title', 'Meeting')}",
            f"DESCRIPTION:{desc}",
            "END:VEVENT",
            "END:VCALENDAR",
            ""
        ])
        with open(ics_path, "w", encoding="utf-8") as f:
            f.write(ics_content)
        if open_local:
            try:
                os.startfile(ics_path)
            except Exception as e:
                return {"status": "error", "path": ics_path, "feedback": f"Saved .ics but could not open: {e}"}
        return {"status": "ok", "path": ics_path, "event": ev, "feedback": f"Opened '{ev.get('title')}' in your local calendar app."}


class AlarmManager:
    """Persistent local alarms with natural-time parsing, repeat schedules, snooze, and trigger polling."""

    def __init__(self, base_dir: str):
        self.alarms_store = JsonStore(os.path.join(base_dir, "aira_alarms.json"), list)

    @staticmethod
    def _next_occurrence(dt: datetime, repeat: str, now: Optional[datetime] = None) -> datetime:
        now = now or datetime.now()
        candidate = dt
        if repeat == "weekdays":
            while candidate <= now or candidate.weekday() >= 5:
                candidate += timedelta(days=1)
        elif repeat == "daily":
            while candidate <= now:
                candidate += timedelta(days=1)
        else:
            while candidate <= now:
                candidate += timedelta(days=1)
        return candidate

    def set_alarm(self, prompt_or_time: str, label: str = "", repeat: str = "once") -> Dict[str, Any]:
        raw = (prompt_or_time or "").strip()
        low = raw.lower()
        rep = (repeat or "once").strip().lower()
        if rep not in ("once", "daily", "weekdays"):
            rep = "once"
        if re.search(r'\b(every\s*day|daily)\b', low):
            rep = "daily"
        elif re.search(r'\b(weekdays?|monday\s+to\s+friday|mon\s*-\s*fri)\b', low):
            rep = "weekdays"

        now = datetime.now()
        parsed = parse_natural_datetime(raw, now=now)
        if not parsed:
            return {
                "is_task": True,
                "task_type": "clarify",
                "details": {"type": "clarify", "pending_type": "alarm_time", "raw_prompt": raw},
                "feedback": "What time should I set the alarm for?"
            }

        target_dt, _ = parsed
        has_explicit_date = bool(re.search(r'\b(today|tonight|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday|in\s+\d+)\b', low))
        if not has_explicit_date and target_dt <= now:
            # If user wrote explicit AM/PM (e.g. "7:00 am" at 11pm), advance to tomorrow; otherwise check +12h first if sensible
            has_ampm = bool(re.search(r'\b(am|pm)\b', low))
            if not has_ampm and target_dt.hour < 12 and (target_dt + timedelta(hours=12)) > now:
                target_dt = target_dt + timedelta(hours=12)
            else:
                target_dt = self._next_occurrence(target_dt, rep, now=now)

        clean_label = (label or "").strip()
        if not clean_label:
            lbl_m = re.search(r'\b(?:called|named|labeled|label)\s+(.+)$', raw, flags=re.IGNORECASE)
            if not lbl_m:
                lbl_m = re.search(r'\b(?:for|to)\s+(.+)$', raw, flags=re.IGNORECASE)
            if lbl_m:
                cand = lbl_m.group(1).strip(" .!?")
                # Strip pure time expressions from candidate label
                cand = re.sub(r'^(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm|o\'clock)?\b', '', cand, flags=re.IGNORECASE).strip(" ,.-")
                cand = re.sub(r'\b(?:tomorrow|today|tonight|every\s*day|daily|weekdays?)\b', '', cand, flags=re.IGNORECASE).strip(" ,.-")
                if cand and len(cand) >= 2 and not re.match(r'^\d+$', cand):
                    clean_label = cand[0].upper() + cand[1:] if cand.islower() else cand
        if not clean_label:
            clean_label = "Alarm"

        time_disp = target_dt.strftime("%I:%M %p").lstrip("0")
        date_disp = target_dt.strftime("%a %b %d")
        entry = {
            "id": f"alm_{int(time.time() * 1000)}",
            "type": "alarm",
            "label": clean_label,
            "time_24": target_dt.strftime("%H:%M"),
            "time_display": time_disp,
            "date_display": date_disp,
            "trigger_at": target_dt.isoformat(),
            "repeat": rep,
            "enabled": True,
            "last_fired_at": None,
            "created_at": now.isoformat(),
        }
        alarms = self.alarms_store.load()
        alarms.append(entry)
        self.alarms_store.save(alarms)

        rep_txt = f" ({rep})" if rep != "once" else f" on {date_disp}"
        return {
            "is_task": True,
            "task_type": "alarm",
            "details": entry,
            "feedback": f"Alarm '{clean_label}' set for {time_disp}{rep_txt}."
        }

    def list_alarms(self, include_disabled: bool = True) -> Tuple[List[Dict[str, Any]], str]:
        alarms = self.alarms_store.load()
        if not include_disabled:
            alarms = [a for a in alarms if a.get("enabled", True)]
        alarms.sort(key=lambda a: a.get("trigger_at", ""))
        enabled_list = [a for a in alarms if a.get("enabled", True)]
        if not alarms:
            return [], "No alarms set."
        if not enabled_list:
            return alarms, f"{len(alarms)} saved alarm{'s' if len(alarms) != 1 else ''}, all disabled."
        parts = [f"{a['time_display']} ({a['label']})" for a in enabled_list[:4]]
        return alarms, f"{len(enabled_list)} active alarm{'s' if len(enabled_list) != 1 else ''}: {'; '.join(parts)}."

    def toggle_alarm(self, alarm_id: str, enabled: Optional[bool] = None) -> Dict[str, Any]:
        alarms = self.alarms_store.load()
        target = next((a for a in alarms if a.get("id") == alarm_id), None)
        if not target:
            return {"status": "error", "feedback": "Alarm not found."}
        new_state = (not target.get("enabled", True)) if enabled is None else bool(enabled)
        target["enabled"] = new_state
        if new_state:
            try:
                dt = datetime.fromisoformat(target["trigger_at"])
                now = datetime.now()
                if dt <= now:
                    dt = self._next_occurrence(dt, target.get("repeat", "once"), now=now)
                    target["trigger_at"] = dt.isoformat()
                    target["date_display"] = dt.strftime("%a %b %d")
            except Exception:
                pass
        self.alarms_store.save(alarms)
        return {"status": "ok", "alarm": target, "feedback": f"Alarm '{target['label']}' {'enabled' if new_state else 'disabled'}."}

    def snooze_alarm(self, alarm_id: str, minutes: int = 10) -> Dict[str, Any]:
        alarms = self.alarms_store.load()
        target = next((a for a in alarms if a.get("id") == alarm_id), None)
        if not target:
            return {"status": "error", "feedback": "Alarm not found."}
        nxt = datetime.now() + timedelta(minutes=max(1, int(minutes)))
        target["trigger_at"] = nxt.isoformat()
        target["time_24"] = nxt.strftime("%H:%M")
        target["time_display"] = nxt.strftime("%I:%M %p").lstrip("0")
        target["date_display"] = nxt.strftime("%a %b %d")
        target["enabled"] = True
        self.alarms_store.save(alarms)
        return {"status": "ok", "alarm": target, "feedback": f"Snoozed '{target['label']}' for {minutes} minutes until {target['time_display']}."}

    def delete_alarm(self, alarm_id_or_query: str) -> Dict[str, Any]:
        q = (alarm_id_or_query or "").strip().lower()
        alarms = self.alarms_store.load()
        target = next((a for a in alarms if a.get("id") == alarm_id_or_query), None)
        if not target and q:
            target = next((a for a in alarms if q in a.get("label", "").lower() or q in a.get("time_display", "").lower()), None)
        if not target:
            return {"status": "error", "feedback": "Matching alarm not found."}
        filtered = [a for a in alarms if a.get("id") != target.get("id")]
        self.alarms_store.save(filtered)
        return {"status": "ok", "deleted": target, "feedback": f"Deleted alarm '{target.get('label')}' ({target.get('time_display')})."}

    def clear_alarms(self) -> None:
        self.alarms_store.save([])

    def check_due_alarms(self) -> List[Dict[str, Any]]:
        alarms = self.alarms_store.load()
        now = datetime.now()
        changed = False
        due: List[Dict[str, Any]] = []
        for a in alarms:
            if not a.get("enabled", True):
                continue
            try:
                trig = datetime.fromisoformat(a["trigger_at"])
                delta_sec = (now - trig).total_seconds()
                if 0 <= delta_sec <= 3600:
                    a["last_fired_at"] = now.isoformat()
                    rep = a.get("repeat", "once")
                    if rep in ("daily", "weekdays"):
                        nxt = self._next_occurrence(trig, rep, now=now)
                        a["trigger_at"] = nxt.isoformat()
                        a["date_display"] = nxt.strftime("%a %b %d")
                    else:
                        a["enabled"] = False
                    changed = True
                    due.append(dict(a))
            except Exception:
                pass
        if changed:
            self.alarms_store.save(alarms)
        return due


class DeviceSystemManager:
    """Verified Windows app launcher, file finder, master volume setter, media keys, and saved script runner."""

    APP_PROCESS_ALLOWLIST = {
        "calculator": ("calculatorapp.exe", "calc.exe"),
        "notepad": ("notepad.exe",),
        "paint": ("mspaint.exe",),
        "task manager": ("taskmgr.exe",),
        "chrome": ("chrome.exe",),
        "edge": ("msedge.exe",),
        "vscode": ("code.exe",),
        "terminal": ("windowsterminal.exe",),
        "clock": ("time.exe",),
        "calendar": ("olk.exe", "hxoutlook.exe"),
        "microsoft to do": ("todo.exe",),
        "mail": ("olk.exe", "hxoutlook.exe"),
        "sticky notes": ("microsoft.notes.exe",),
        "outlook": ("outlook.exe", "olk.exe"),
        "snipping tool": ("snippingtool.exe",),
        "camera": ("windowscamera.exe",),
        "photos": ("photos.exe", "microsoft.photos.exe"),
        "store": ("winstore.app.exe",),
        "control panel": ("control.exe",),
        "settings": ("systemsettings.exe",),
    }

    APP_ALIASES = {
        "calculator": "calculator", "calc": "calculator", "calcy": "calculator",
        "notepad": "notepad", "note pad": "notepad",
        "paint": "paint", "mspaint": "paint",
        "task manager": "task manager", "taskmgr": "task manager", "taskmanager": "task manager",
        "explorer": "explorer", "file explorer": "explorer", "files": "explorer", "file manager": "explorer",
        "chrome": "chrome", "google chrome": "chrome",
        "edge": "edge", "microsoft edge": "edge",
        "vscode": "vscode", "vs code": "vscode", "visual studio code": "vscode", "code": "vscode",
        "terminal": "terminal", "windows terminal": "terminal",
        "clock": "clock", "windows clock": "clock", "alarms": "clock", "alarm": "clock", "alarms and clock": "clock", "stopwatch": "clock", "world clock": "clock",
        "calendar": "calendar", "windows calendar": "calendar", "outlook calendar": "calendar",
        "to do": "microsoft to do", "todo": "microsoft to do", "microsoft to do": "microsoft to do", "reminders": "microsoft to do",
        "sticky note": "sticky notes", "sticky notes": "sticky notes",
        "outlook": "outlook", "microsoft outlook": "outlook",
        "mail": "mail", "windows mail": "mail", "mail app": "mail",
        "spotify": "spotify", "chatgpt": "chatgpt", "whatsapp": "whatsapp",
        "snipping tool": "snipping tool", "snip and sketch": "snipping tool",
        "camera": "camera", "photos": "photos", "store": "store", "microsoft store": "store",
        "control panel": "control panel", "settings": "settings", "windows settings": "settings",
    }

    DYNAMIC_ALLOWLISTED_APP_NAMES = {
        "outlook": ("outlook", "microsoft outlook", "outlook (new)"),
        "mail": ("mail", "windows mail", "mail app"),
        "sticky notes": ("sticky notes", "sticky note"),
        "spotify": ("spotify",),
    }

    def __init__(self, base_dir: str):
        self.base_dir = base_dir
        self.scripts_store = JsonStore(os.path.join(base_dir, "aira_scripts.json"), self._default_scripts)
        self.settings_store = JsonStore(os.path.join(base_dir, "aira_settings.json"), lambda: {"readonly_powershell_enabled": False})
        self._shortcut_cache: Optional[Dict[str, str]] = None
        self._startapps_cache: Optional[Dict[str, Tuple[str, str]]] = None
        self._scheduled_power: Optional[Dict[str, Any]] = None
        if not os.path.exists(self.scripts_store.path):
            self.scripts_store.save(self._default_scripts())

    def allowed_file_folders(self) -> List[Dict[str, str]]:
        home = os.path.expanduser("~")
        folders = [
            ("AIRA Workspace", self.base_dir),
            ("Desktop", os.path.join(home, "Desktop")),
            ("Documents", os.path.join(home, "Documents")),
            ("Downloads", os.path.join(home, "Downloads")),
        ]
        result = []
        seen = set()
        for name, folder in folders:
            resolved = os.path.realpath(os.path.abspath(folder))
            key = os.path.normcase(resolved)
            if key not in seen and os.path.isdir(resolved):
                result.append({"name": name, "path": resolved})
                seen.add(key)
        return result

    def _resolve_allowed_path(self, path: str) -> Optional[str]:
        if not path or not isinstance(path, str) or "\0" in path:
            return None
        target = os.path.realpath(os.path.abspath(os.path.expanduser(path.strip())))
        for folder in self.allowed_file_folders():
            try:
                common = os.path.commonpath([target, folder["path"]])
                if os.path.normcase(common) == os.path.normcase(folder["path"]):
                    return target
            except ValueError:
                continue
        return None

    def open_allowlisted_target(self, raw_target: str) -> Dict[str, Any]:
        target = (raw_target or "").strip().lower().rstrip(".!?")
        target = re.sub(r"^(?:(?:the|my|app|application)\s+)+", "", target)
        target = re.sub(r"\s+(?:app|application|program|folder)$", "", target).strip()
        app = self.APP_ALIASES.get(target)
        allowed_folders = {
            "downloads", "documents", "desktop", "aira", "aira workspace",
            "jarvis notes", "notes",
        }
        websites = {"youtube", "google", "github", "gmail", "reddit", "linkedin", "chatgpt", "whatsapp"}
        if app:
            if app in self.DYNAMIC_ALLOWLISTED_APP_NAMES:
                accepted_names = self.DYNAMIC_ALLOWLISTED_APP_NAMES[app]
                shortcuts = self._index_start_menu_apps()
                shortcut = next((shortcuts[name] for name in accepted_names if name in shortcuts), None)
                try:
                    if shortcut:
                        os.startfile(shortcut)
                        return {"type": "open_app", "kind": "application", "success": True, "target_name": app.title(), "icon": "🚀", "feedback": f"Opened {app.title()}."}
                    start_apps = self._index_start_apps()
                    start_app = next((start_apps[name] for name in accepted_names if name in start_apps), None)
                    if start_app:
                        display_name, app_id = start_app
                        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"])
                        return {"type": "open_app", "kind": "application", "success": True, "target_name": display_name, "app_id": app_id, "icon": "🚀", "feedback": f"Opened {display_name}."}
                    if app == "spotify":
                        os.startfile("https://open.spotify.com")
                        return {"type": "open_app", "kind": "website", "success": True, "target_name": "Spotify Web Player", "url": "https://open.spotify.com", "icon": "🎵", "feedback": "Opened Spotify Web Player."}
                except Exception as e:
                    return {"type": "open_app", "success": False, "target_name": app.title(), "feedback": f"Could not open {app.title()}: {e}"}
                return {"type": "open_app", "success": False, "target_name": app.title(), "feedback": f"{app.title()} was not found in the allowlisted app list."}
            return self.open_target(app)
        if target in allowed_folders or target in {"file explorer", "explorer", "files", "file manager"}:
            return self.open_target(target)
        if target in websites:
            return self.open_target(target)
        try:
            parsed_url = urllib.parse.urlsplit(target if "://" in target else f"https://{target}")
        except ValueError:
            parsed_url = None
        is_url = (
            parsed_url is not None
            and ("://" in target or "." in target)
            and parsed_url.scheme in {"http", "https"}
            and bool(parsed_url.hostname)
            and not parsed_url.username
            and not parsed_url.password
            and not any(ch.isspace() for ch in target)
            and not any(ch in target for ch in ('"', "'", "`", ";", "|", "&", "<", ">", "\n", "\r"))
        )
        if is_url:
            url = target if "://" in target else f"https://{target}"
            try:
                os.startfile(url)
                return {"type": "open_app", "kind": "website", "success": True, "target_name": parsed_url.hostname, "url": url, "icon": "🌐", "feedback": f"Opened {parsed_url.hostname}."}
            except Exception as e:
                return {"type": "open_app", "success": False, "target_name": target, "feedback": f"Could not open website: {e}"}
        return {
            "type": "open_app",
            "success": False,
            "target_name": raw_target,
            "feedback": f"'{raw_target}' is not an allowlisted application, folder, or website.",
        }

    def close_allowlisted_app(self, raw_target: str) -> Dict[str, Any]:
        target = (raw_target or "").strip().lower().rstrip(".!?")
        target = re.sub(r"^(?:(?:the|my|app|application)\s+)+", "", target)
        target = re.sub(r"\s+(?:app|application|program)$", "", target).strip()
        canonical = self.APP_ALIASES.get(target)
        if not canonical or canonical not in self.APP_PROCESS_ALLOWLIST:
            return {
                "type": "close_app",
                "success": False,
                "target_name": raw_target,
                "feedback": f"'{raw_target}' is not an allowlisted application.",
            }

        allowed_processes = set(self.APP_PROCESS_ALLOWLIST[canonical])
        closed = 0
        try:
            import psutil
            for proc in psutil.process_iter(["name"]):
                try:
                    name = (proc.info.get("name") or "").lower()
                    if name in allowed_processes:
                        proc.terminate()
                        closed += 1
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        except Exception as e:
            return {"type": "close_app", "success": False, "target_name": canonical, "feedback": f"Could not close {canonical}: {e}"}
        message = f"Closed {closed} {canonical} instance(s)." if closed else f"No running {canonical} instance was found."
        return {"type": "close_app", "success": closed > 0, "target_name": canonical, "closed": closed, "feedback": message}

    def _default_scripts(self) -> List[Dict[str, Any]]:
        scripts = []
        for fname in ["verify_enhanced_memory.py", "Launch_AIRA.bat"]:
            fpath = os.path.join(self.base_dir, fname)
            if os.path.exists(fpath):
                scripts.append({
                    "name": os.path.splitext(fname)[0].lower(),
                    "display_name": fname,
                    "path": fpath,
                    "safe_readonly": "verify" in fname.lower()
                })
        return scripts

    def _index_start_menu_apps(self) -> Dict[str, str]:
        if self._shortcut_cache is not None:
            return self._shortcut_cache
        mapping: Dict[str, str] = {}
        roots = [
            os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), r"Microsoft\Windows\Start Menu\Programs"),
            os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs"),
        ]
        for r in roots:
            if not os.path.exists(r):
                continue
            for dirpath, _, filenames in os.walk(r):
                for fn in filenames:
                    if fn.lower().endswith((".lnk", ".url")):
                        key = os.path.splitext(fn)[0].lower().strip()
                        mapping.setdefault(key, os.path.join(dirpath, fn))
        self._shortcut_cache = mapping
        return mapping

    def _index_start_apps(self) -> Dict[str, Tuple[str, str]]:
        """Index locally installed Windows Store / UWP & Start apps via PowerShell Get-StartApps."""
        if self._startapps_cache is not None:
            return self._startapps_cache
        mapping: Dict[str, Tuple[str, str]] = {}
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", "Get-StartApps | ConvertTo-Json -Compress"],
                capture_output=True, text=True, timeout=25, creationflags=0x08000000
            )
            if res.returncode == 0 and res.stdout.strip():
                raw = json.loads(res.stdout.strip())
                rows = raw if isinstance(raw, list) else [raw]
                for row in rows:
                    name = str(row.get("Name") or "").strip()
                    appid = str(row.get("AppID") or "").strip()
                    if name and appid:
                        mapping.setdefault(name.lower(), (name, appid))
        except Exception as e:
            print(f"[StartApps] Index notice: {e}")
        if mapping:
            self._startapps_cache = mapping
        return mapping

    def open_target(self, raw_target: str) -> Dict[str, Any]:
        clean = (raw_target or "").strip().lower().rstrip(".!?")
        if clean == "spotify":
            return self.open_allowlisted_target("spotify")
        clean = re.sub(r'^(?:the\s+|my\s+)', '', clean)
        clean = re.sub(r'\s+(?:app|application|folder|program)$', '', clean).strip()

        if not clean or clean in {"it", "this", "that", "something"}:
            return {"type": "clarify", "success": False, "needs_clarify": True, "feedback": "What would you like me to open?"}

        # Fuzzy normalization for known apps
        aliases = {
            "calculator": ["calculat", "calcy", "calc"],
            "notepad": ["notepade", "notepad", "note pad"],
            "paint": ["mspaint", "paint"],
            "explorer": ["file explorer", "explorer", "files", "file manager"],
            "task manager": ["taskmgr", "task manager", "taskmanager"],
            "vscode": ["vscode", "vs code", "visual studio code", "code"],
            "cmd": ["cmd", "command prompt"],
            "powershell": ["powershell", "pwsh"],
            "terminal": ["terminal", "windows terminal"],
            "chrome": ["google chrome", "chrome"],
            "edge": ["microsoft edge", "edge"],
            "settings": ["windows settings", "settings"],
            "control panel": ["control panel"],
            "spotify": ["spotify"],
            "clock": ["alarms & clock", "alarms and clock", "windows clock", "alarms", "alarm", "clock", "stopwatch", "world clock"],
            "calendar": ["windows calendar", "outlook calendar", "calendar"],
            "microsoft to do": ["microsoft to do", "to do", "todo", "reminders"],
            "sticky notes": ["sticky notes", "sticky note"],
            "mail": ["windows mail", "mail app"],
            "outlook": ["microsoft outlook", "outlook"],
            "snipping tool": ["snipping tool", "snip & sketch", "screen snip"],
        }
        norm = clean
        for canonical, kws in aliases.items():
            if any(clean == k or k in clean for k in kws):
                norm = canonical
                break

        # 1. Exact Known Websites (checked BEFORE partial Start Menu shortcuts so "open google" doesn't open Chrome app instead of google.com)
        websites = {
            "youtube": ("https://www.youtube.com", "YouTube", "▶️"),
            "google": ("https://www.google.com", "Google", "🔍"),
            "github": ("https://www.github.com", "GitHub", "🐙"),
            "gmail": ("https://mail.google.com", "Gmail", "✉️"),
            "reddit": ("https://www.reddit.com", "Reddit", "🤖"),
            "linkedin": ("https://www.linkedin.com", "LinkedIn", "💼"),
            "chatgpt": ("https://chatgpt.com", "ChatGPT", "🤖"),
            "whatsapp": ("https://web.whatsapp.com", "WhatsApp Web", "💬"),
        }
        if clean in websites:
            url, name, icon = websites[clean]
            subprocess.Popen(f'cmd.exe /c start "" "{url}"', shell=True)
            return {"type": "open_app", "kind": "website", "success": True, "target_name": name, "url": url, "icon": icon, "feedback": f"Opened {name}."}
        if "." in clean and " " not in clean:
            url = clean if clean.startswith("http") else f"https://{clean}"
            subprocess.Popen(f'cmd.exe /c start "" "{url}"', shell=True)
            return {"type": "open_app", "kind": "website", "success": True, "target_name": clean, "url": url, "icon": "🌐", "feedback": f"Opened {clean}."}

        # 2. Folders
        home = os.path.expanduser("~")
        jarvis_notes_dir = get_default_notes_dir()
        os.makedirs(jarvis_notes_dir, exist_ok=True)
        folders = {
            "downloads": (os.path.join(home, "Downloads"), "Downloads", "📂"),
            "documents": (os.path.join(home, "Documents"), "Documents", "📁"),
            "desktop": (os.path.join(home, "Desktop"), "Desktop", "🖥️"),
            "pictures": (os.path.join(home, "Pictures"), "Pictures", "🖼️"),
            "music": (os.path.join(home, "Music"), "Music", "🎵"),
            "videos": (os.path.join(home, "Videos"), "Videos", "🎬"),
            "aira": (self.base_dir, "AIRA Workspace", "📁"),
            "aira workspace": (self.base_dir, "AIRA Workspace", "📁"),
            "jarvis notes": (jarvis_notes_dir, "JARVIS Notes", "📝"),
            "notes": (jarvis_notes_dir, "JARVIS Notes", "📝"),
        }
        if norm in folders:
            path, name, icon = folders[norm]
            if os.path.exists(path):
                subprocess.Popen(f'explorer.exe "{path}"', shell=True)
                return {"type": "open_app", "kind": "folder", "success": True, "target_name": name, "path": path, "icon": icon, "feedback": f"Opened {name}."}
            return {"type": "open_app", "success": False, "target_name": name, "feedback": f"Folder '{path}' does not exist."}

        # 3. Verified native Windows executables / URIs
        native = {
            "notepad": ("notepad.exe", "cmd.exe /c start notepad", "Notepad", "📝"),
            "calculator": ("calc.exe", "cmd.exe /c start calc", "Calculator", "🧮"),
            "paint": ("mspaint.exe", "cmd.exe /c start mspaint", "Paint", "🎨"),
            "explorer": ("explorer.exe", "cmd.exe /c start explorer", "File Explorer", "📁"),
            "task manager": ("taskmgr.exe", "cmd.exe /c start taskmgr", "Task Manager", "📊"),
            "cmd": ("cmd.exe", "cmd.exe /c start cmd", "Command Prompt", "💻"),
            "powershell": ("powershell.exe", "cmd.exe /c start powershell", "PowerShell", "💻"),
            "control panel": ("control.exe", "cmd.exe /c start control", "Control Panel", "🎛️"),
            "settings": (None, "cmd.exe /c start ms-settings:", "Windows Settings", "⚙️"),
        }
        if norm in native:
            exe_chk, launch_cmd, disp, icon = native[norm]
            if exe_chk is None or shutil.which(exe_chk):
                subprocess.Popen(launch_cmd, shell=True)
                # Brief yield for UWP apps like CalculatorApp.exe so immediate follow-up actions see it
                time.sleep(0.35)
                return {"type": "open_app", "kind": "application", "success": True, "target_name": disp, "icon": icon, "feedback": f"Opened {disp}."}
            return {"type": "open_app", "success": False, "target_name": disp, "feedback": f"{disp} executable was not found."}

        # 3b. Instant Built-in Windows URI protocols (no cold-start delay)
        uri_apps = {
            "clock": ("ms-clock:", "Windows Clock", "⏰"),
            "calendar": ("outlookcal:", "Calendar", "📅"),
            "mail": ("outlookmail:", "Mail", "✉️"),
            "microsoft to do": ("ms-todo:", "Microsoft To Do", "📝"),
            "camera": ("microsoft.windows.camera:", "Camera", "📷"),
            "photos": ("ms-photos:", "Photos", "🖼️"),
            "store": ("ms-windows-store:", "Microsoft Store", "🛍️"),
            "snipping tool": ("ms-screenclip:", "Snipping Tool", "✂️"),
        }
        if norm in uri_apps:
            uri, disp, icon = uri_apps[norm]
            subprocess.Popen(f'cmd.exe /c start "" "{uri}"', shell=True)
            time.sleep(0.35)
            return {"type": "open_app", "kind": "application", "success": True, "target_name": disp, "icon": icon, "feedback": f"Opened {disp}."}

        # 4. Check PATH / App Paths / Start Menu shortcuts
        exe_candidates = {
            "chrome": ("chrome.exe", "Google Chrome", "🌐"),
            "edge": ("msedge.exe", "Microsoft Edge", "🌐"),
            "vscode": ("code.cmd", "VS Code", "🧑‍💻"),
            "terminal": ("wt.exe", "Windows Terminal", "💻"),
        }
        if norm in exe_candidates:
            bin_name, disp, icon = exe_candidates[norm]
            resolved = shutil.which(bin_name) or shutil.which(bin_name.replace(".cmd", ".exe"))
            if resolved:
                subprocess.Popen(f'cmd.exe /c start "" "{resolved}"', shell=True)
                return {"type": "open_app", "kind": "application", "success": True, "target_name": disp, "icon": icon, "feedback": f"Opened {disp}."}

        # Check Windows Start Menu shortcuts
        shortcuts = self._index_start_menu_apps()
        if norm in shortcuts:
            lnk = shortcuts[norm]
            os.startfile(lnk)
            return {"type": "open_app", "kind": "application", "success": True, "target_name": norm.title(), "icon": "🚀", "feedback": f"Opened {norm.title()}."}

        partial = [(k, v) for k, v in shortcuts.items() if clean in k]
        if len(partial) == 1:
            k, lnk = partial[0]
            os.startfile(lnk)
            return {"type": "open_app", "kind": "application", "success": True, "target_name": k.title(), "icon": "🚀", "feedback": f"Opened {k.title()}."}
        elif len(partial) > 1:
            opts = ", ".join([k.title() for k, _ in partial[:3]])
            return {"type": "clarify", "success": False, "needs_clarify": True, "feedback": f"Multiple matches: {opts}. Which one?"}

        # Check PATH directly for explicit executable
        direct_bin = shutil.which(clean) or shutil.which(f"{clean}.exe")
        if direct_bin:
            subprocess.Popen(f'cmd.exe /c start "" "{direct_bin}"', shell=True)
            return {"type": "open_app", "kind": "application", "success": True, "target_name": clean.title(), "icon": "⚡", "feedback": f"Opened {clean.title()}."}

        # 5. Windows Store / UWP & StartApps fallback (Sticky Notes, Outlook, WhatsApp, etc.)
        start_apps = self._index_start_apps()
        app_match = start_apps.get(norm) or start_apps.get(clean)
        if not app_match:
            partial_uwp = [
                (k, v) for k, v in start_apps.items()
                if not k.startswith("uninstall ") and (norm in k or clean in k)
            ]
            if len(partial_uwp) == 1:
                app_match = partial_uwp[0][1]
            elif len(partial_uwp) > 1:
                word_hits = [v for k, v in partial_uwp if re.search(rf'\b{re.escape(norm)}\b', k)]
                if len(word_hits) == 1:
                    app_match = word_hits[0]

        if app_match:
            disp_name, app_id = app_match
            subprocess.Popen(f'explorer.exe shell:AppsFolder\\{app_id}', shell=True)
            time.sleep(0.35)
            return {"type": "open_app", "kind": "application", "success": True, "target_name": disp_name, "app_id": app_id, "icon": "🚀", "feedback": f"Opened {disp_name}."}

        # Honest unreported-failure prevention!
        return {
            "type": "open_app",
            "success": False,
            "target_name": raw_target,
            "feedback": f"I couldn't find an installed app, folder, or site matching '{raw_target}'."
        }

    def find_files(self, description: str) -> Dict[str, Any]:
        """Find files by description across workspace, Desktop, Documents, and Downloads."""
        kws = extract_keywords(description)
        ext_hints = []
        low = (description or "").lower()
        ext_map = {
            "python": ".py", "pdf": ".pdf", "word": ".docx", "doc": ".docx",
            "excel": ".xlsx", "spreadsheet": ".csv", "csv": ".csv",
            "markdown": ".md", "json": ".json", "text": ".txt", "html": ".html", "script": ".py"
        }
        for k, ext in ext_map.items():
            if k in low:
                ext_hints.append(ext)

        roots = [folder["path"] for folder in self.allowed_file_folders()]
        skip_dirs = {".git", "__pycache__", "node_modules", ".venv", "venv", "scratch"}
        matches = []

        for root in roots:
            base_depth = root.rstrip(os.sep).count(os.sep)
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [
                    d for d in dirnames
                    if d not in skip_dirs and not d.startswith(".")
                    and self._resolve_allowed_path(os.path.join(dirpath, d)) is not None
                ]
                if dirpath.count(os.sep) - base_depth > 2:
                    dirnames[:] = []
                for fn in filenames:
                    fpath = os.path.join(dirpath, fn)
                    if self._resolve_allowed_path(fpath) is None:
                        continue
                    fn_l = fn.lower()
                    score = 0
                    for kw in kws:
                        if kw in fn_l:
                            score += 4
                        elif kw in dirpath.lower():
                            score += 1
                    for eh in ext_hints:
                        if fn_l.endswith(eh):
                            score += 3
                    # Small text snippet inspection when needed
                    if score == 0 and kws and fn_l.endswith((".txt", ".md", ".py", ".json", ".csv")) and os.path.getsize(fpath) < 100_000:
                        try:
                            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                                head = f.read(1500).lower()
                            for kw in kws:
                                if kw in head:
                                    score += 2
                        except Exception:
                            pass
                    if score > 0:
                        try:
                            mtime = os.path.getmtime(fpath)
                        except Exception:
                            mtime = 0
                        matches.append({"name": fn, "path": fpath, "score": score, "mtime": mtime})

        # Deduplicate paths and sort
        seen_p = set()
        unique_matches = []
        for m in sorted(matches, key=lambda x: (x["score"], x["mtime"]), reverse=True):
            norm_p = os.path.normcase(os.path.abspath(m["path"]))
            if norm_p not in seen_p:
                seen_p.add(norm_p)
                unique_matches.append(m)
            if len(unique_matches) >= 5:
                break

        if not unique_matches:
            return {"type": "file_search", "files": [], "feedback": f"No files matched '{description}'."}

        top_names = ", ".join([m["name"] for m in unique_matches[:3]])
        return {
            "type": "file_search",
            "query": description,
            "files": unique_matches,
            "feedback": f"Found {len(unique_matches)} file{'s' if len(unique_matches) != 1 else ''}: {top_names}."
        }

    def open_file_by_path(self, path: str) -> Dict[str, Any]:
        """Open a file only from the workspace or explicitly allowed user folders."""
        target = self._resolve_allowed_path(path)
        if target is None:
            return {"type": "file_action", "success": False, "feedback": "Path outside allowed directories."}
        if not os.path.exists(target) or not os.path.isfile(target):
            return {"type": "file_action", "success": False, "feedback": "File does not exist."}
        try:
            os.startfile(target)
            return {"type": "file_action", "success": True, "path": target, "name": os.path.basename(target), "feedback": f"Opened {os.path.basename(target)}."}
        except Exception as e:
            return {"type": "file_action", "success": False, "feedback": f"Could not open file: {e}"}

    def move_file(self, path: str, destination: str, confirmed: bool = False) -> Dict[str, Any]:
        source = self._resolve_allowed_path(path)
        target_dir = None
        wanted = (destination or "").strip()
        for folder in self.allowed_file_folders():
            if wanted.casefold() == folder["name"].casefold():
                target_dir = folder["path"]
                break
        if target_dir is None:
            target_dir = self._resolve_allowed_path(wanted)
        if source is None or not os.path.isfile(source):
            return {"type": "file_action", "success": False, "feedback": "Source file is missing or outside allowed folders."}
        if target_dir is None or not os.path.isdir(target_dir):
            return {"type": "file_action", "success": False, "feedback": "Destination must be an existing allowed folder."}
        destination_path = os.path.join(target_dir, os.path.basename(source))
        if os.path.normcase(source) == os.path.normcase(destination_path):
            return {"type": "file_action", "success": False, "feedback": "The file is already in that folder."}
        if os.path.lexists(destination_path):
            return {"type": "file_action", "success": False, "feedback": "A file with that name already exists in the destination."}
        if not confirmed:
            return {
                "type": "file_action",
                "success": False,
                "needs_confirm": True,
                "path": source,
                "destination": target_dir,
                "name": os.path.basename(source),
                "feedback": f"Confirm moving {os.path.basename(source)} to {os.path.basename(target_dir)}.",
            }
        try:
            moved_to = shutil.move(source, destination_path)
            return {"type": "file_action", "success": True, "path": moved_to, "name": os.path.basename(moved_to), "feedback": f"Moved {os.path.basename(source)} to {os.path.basename(target_dir)}."}
        except Exception as e:
            return {"type": "file_action", "success": False, "feedback": f"Could not move file: {e}"}

    @staticmethod
    def _send_to_recycle_bin(path: str) -> None:
        if os.name != "nt":
            raise OSError("Recycle Bin deletion is only supported on Windows.")

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", ctypes.c_void_p),
                ("wFunc", ctypes.c_uint),
                ("pFrom", ctypes.c_wchar_p),
                ("pTo", ctypes.c_wchar_p),
                ("fFlags", ctypes.c_ushort),
                ("fAnyOperationsAborted", ctypes.c_int),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", ctypes.c_wchar_p),
            ]

        operation = SHFILEOPSTRUCTW()
        operation.wFunc = 3  # FO_DELETE
        operation.pFrom = path + "\0\0"
        operation.fFlags = 0x0054  # FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI
        result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
        if result != 0 or operation.fAnyOperationsAborted:
            raise OSError(result or "Recycle Bin operation was cancelled.")

    def delete_file(self, path: str, confirmed: bool = False) -> Dict[str, Any]:
        target = self._resolve_allowed_path(path)
        if target is None or not os.path.isfile(target):
            return {"type": "file_action", "success": False, "feedback": "File is missing or outside allowed folders."}
        if not confirmed:
            return {"type": "file_action", "success": False, "needs_confirm": True, "path": target, "name": os.path.basename(target), "feedback": f"Confirm moving {os.path.basename(target)} to the Recycle Bin."}
        try:
            self._send_to_recycle_bin(target)
            return {"type": "file_action", "success": True, "path": target, "name": os.path.basename(target), "feedback": f"Moved {os.path.basename(target)} to the Recycle Bin."}
        except Exception as e:
            return {"type": "file_action", "success": False, "feedback": f"Could not move file to the Recycle Bin: {e}"}

    def _with_endpoint_volume(self, fn):
        """Run fn(endpoint_volume) via in-process pycaw Core Audio COM with per-thread CoInitialize."""
        try:
            import comtypes
            from ctypes import cast, POINTER
            from comtypes import CLSCTX_ALL
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

            comtypes.CoInitialize()
            try:
                dev = AudioUtilities.GetSpeakers()
                vol = getattr(dev, "EndpointVolume", None)
                if vol is None:
                    iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                    vol = cast(iface, POINTER(IAudioEndpointVolume))
                return fn(vol)
            finally:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass
        except Exception as e:
            print(f"[Volume PyCAW] Notice: {e}")
            return None

    def _run_volume_ps(self, op: str, val: float = 0.0) -> Optional[Tuple[int, bool]]:
        """Read/set master volume & mute via Windows Core Audio COM DLL fallback when pycaw/comtypes is absent."""
        ps_call = {
            "get": "[VolCtrl2]::Get()",
            "set": f"[VolCtrl2]::Set({val})",
            "mute": "[VolCtrl2]::Mute(1)",
            "unmute": "[VolCtrl2]::Mute(0)",
        }.get(op)
        if not ps_call:
            return None

        ps_script = f"""
$code = @'
using System;
using System.Runtime.InteropServices;
[Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioEndpointVolume {{
    int _0(); int _1(); int _2(); int _3();
    int SetMasterVolumeLevelScalar(float fLevel, ref Guid pguidEventContext);
    int _5();
    int GetMasterVolumeLevelScalar(out float pfLevel);
    int _7(); int _8(); int _9(); int _10();
    int SetMute(int bMute, ref Guid pguidEventContext);
    int GetMute(out int pbMute);
}}
[Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDevice {{ int Activate(ref Guid iid, int dwClsCtx, IntPtr pActivationParams, [MarshalAs(UnmanagedType.IUnknown)] out object ppInterface); }}
[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDeviceEnumerator {{
    int EnumAudioEndpoints(int dataFlow, int dwStateMask, out IntPtr ppDevices);
    int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice ppEndpoint);
}}
[ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] class MMDeviceEnumerator {{}}
public class VolCtrl2 {{
    static IAudioEndpointVolume Ep() {{
        var en = (IMMDeviceEnumerator)(new MMDeviceEnumerator());
        IMMDevice dev; en.GetDefaultAudioEndpoint(0, 1, out dev);
        Guid g = typeof(IAudioEndpointVolume).GUID; object o;
        dev.Activate(ref g, 23, IntPtr.Zero, out o);
        return (IAudioEndpointVolume)o;
    }}
    public static string Get() {{
        var v = Ep(); float lvl = 0; int m = 0;
        v.GetMasterVolumeLevelScalar(out lvl); v.GetMute(out m);
        return Math.Round(lvl * 100) + ":" + (m != 0 ? "1" : "0");
    }}
    public static string Set(float val) {{
        var v = Ep(); Guid empty = Guid.Empty;
        if (val > 0) v.SetMute(0, ref empty);
        v.SetMasterVolumeLevelScalar(val, ref empty);
        return Get();
    }}
    public static string Mute(int m) {{
        var v = Ep(); Guid empty = Guid.Empty;
        v.SetMute(m, ref empty);
        return Get();
    }}
}}
'@
$dll = Join-Path $env:TEMP 'aira_vol_ctrl_v2.dll'
if (-not (Test-Path $dll)) {{
    Add-Type -TypeDefinition $code -Language CSharp -OutputAssembly $dll
}}
Add-Type -Path $dll
{ps_call}
"""
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True, text=True, timeout=15, creationflags=0x08000000
            )
            out = (res.stdout or "").strip()
            if res.returncode == 0 and ":" in out:
                lvl_s, mute_s = out.split(":", 1)
                if lvl_s.strip().isdigit():
                    return int(lvl_s.strip()), (mute_s.strip() == "1")
        except Exception as e:
            print(f"[Volume COM] Notice: {e}")
        return None

    def set_exact_volume(self, level_pct: int) -> Dict[str, Any]:
        """Set Windows master volume to exact percentage (0-100) via Core Audio IAudioEndpointVolume COM."""
        pct = max(0, min(100, int(level_pct)))
        scalar = pct / 100.0

        def _do_set(vol):
            if pct > 0:
                try:
                    vol.SetMute(0, None)
                except Exception:
                    pass
            vol.SetMasterVolumeLevelScalar(scalar, None)
            actual = round(float(vol.GetMasterVolumeLevelScalar()) * 100)
            muted = bool(vol.GetMute())
            return {"type": "volume_control", "action": "set", "level": actual, "muted": muted, "feedback": f"Volume set to {actual}%."}

        res_com = self._with_endpoint_volume(_do_set)
        if res_com:
            return res_com

        ps_res = self._run_volume_ps("set", scalar)
        if ps_res:
            actual, muted = ps_res
            return {"type": "volume_control", "action": "set", "level": actual, "muted": muted, "feedback": f"Volume set to {actual}%."}

        return {"type": "volume_control", "action": "error", "feedback": "Couldn't read or set volume on this audio device."}

    def handle_volume_command(self, command_text: str) -> Optional[Dict[str, Any]]:
        """Deterministic Core Audio volume control: query, set exact %, step up/down, mute, unmute, presets."""
        low = (command_text or "").strip().lower().rstrip(".!?")
        if not low:
            return None

        # 1. Status query
        if re.search(r'\b(what(?:\'s| is) (?:the |my )?volume|current volume|check volume|volume level|how loud is|is (?:sound|audio|it|volume) muted)\b', low):
            return self.get_volume_status()

        # 2. Explicit Unmute (check BEFORE mute because 'mute' is substring of 'unmute')
        if re.search(r'\b(unmute|turn on (?:the )?(?:sound|audio|volume)|restore sound)\b', low):
            return self.set_volume_muted(False)

        # 3. Explicit Mute
        if re.search(r'^(?:please |can you )?mute(?:\s+(?:the\s+)?(?:sound|audio|volume|pc|laptop))?$', low) or re.search(r'\b(mute (?:the )?(?:sound|audio|volume)|turn off (?:the )?(?:sound|audio)|silence (?:the )?(?:sound|audio))\b', low):
            return self.set_volume_muted(True)

        # 4. Presets: max / full / half / zero
        if re.search(r'\b(max volume|full volume|volume full|volume max|maximum volume)\b', low):
            return self.set_exact_volume(100)
        if re.search(r'\b(half volume|volume half)\b', low):
            return self.set_exact_volume(50)
        if re.search(r'\b(zero volume|volume zero|minimum volume|min volume)\b', low):
            return self.set_exact_volume(0)

        # 5. Relative delta ("increase volume by 15%", "turn down volume by 20", "volume up", "louder", "quieter")
        m_step_up = re.search(r'\b(?:increase|raise|turn up|boost)\s+(?:the\s+)?volume\s+by\s+(\d{1,3})\s*%?', low)
        m_step_dn = re.search(r'\b(?:decrease|lower|reduce|turn down)\s+(?:the\s+)?volume\s+by\s+(\d{1,3})\s*%?', low)
        is_rel_up = bool(m_step_up or re.search(r'\b(volume up|increase(?: the)? volume|raise(?: the)? volume|turn up(?: the)? volume|louder|make it louder)\b', low))
        is_rel_dn = bool(m_step_dn or re.search(r'\b(volume down|decrease(?: the)? volume|lower(?: the)? volume|reduce(?: the)? volume|turn down(?: the)? volume|quieter|softer|make it quieter)\b', low))
        has_target_pct = re.search(r'\bvolume\s+(?:to|at)\s+(\d{1,3})\b|\bvolume\s+(\d{1,3})\s*%?$', low)

        if m_step_up or (is_rel_up and not has_target_pct):
            delta = int(m_step_up.group(1)) if m_step_up else 10
            cur = self.get_volume_status()
            if cur.get("level") is None:
                return {"type": "volume_control", "action": "error", "feedback": "Couldn't increase volume on this audio device."}
            res = self.set_exact_volume(cur["level"] + delta)
            if res.get("action") == "set":
                res["action"] = "up"
                res["feedback"] = f"Volume increased to {res['level']}%."
            return res

        if m_step_dn or (is_rel_dn and not has_target_pct):
            delta = int(m_step_dn.group(1)) if m_step_dn else 10
            cur = self.get_volume_status()
            if cur.get("level") is None:
                return {"type": "volume_control", "action": "error", "feedback": "Couldn't decrease volume on this audio device."}
            res = self.set_exact_volume(cur["level"] - delta)
            if res.get("action") == "set":
                res["action"] = "down"
                res["feedback"] = f"Volume decreased to {res['level']}%."
            return res

        # 6. Exact target percentage ("set volume to 30%", "reduce volume to 35%", "volume 50")
        m_exact = re.search(r'\b(?:(?:set|reduce|lower|increase|raise|turn|change|put)\s+(?:the\s+)?)?volume\s+(?:(?:to|at)\s+)?(\d{1,3})\s*%?', low)
        if m_exact:
            return self.set_exact_volume(int(m_exact.group(1)))

        return None

    def get_volume_status(self) -> Dict[str, Any]:
        def _do_get(vol):
            lvl = round(float(vol.GetMasterVolumeLevelScalar()) * 100)
            muted = bool(vol.GetMute())
            return {"type": "volume_control", "action": "status", "level": lvl, "muted": muted, "feedback": f"Volume is at {lvl}% ({'muted' if muted else 'unmuted'})."}
        r = self._with_endpoint_volume(_do_get)
        if r:
            return r
        ps_res = self._run_volume_ps("get")
        if ps_res:
            lvl, muted = ps_res
            return {"type": "volume_control", "action": "status", "level": lvl, "muted": muted, "feedback": f"Volume is at {lvl}% ({'muted' if muted else 'unmuted'})."}
        return {"type": "volume_control", "action": "error", "level": None, "muted": False, "feedback": "Couldn't read audio volume."}

    def set_volume_muted(self, muted: bool) -> Dict[str, Any]:
        def _do_mute(vol):
            vol.SetMute(1 if muted else 0, None)
            lvl = round(float(vol.GetMasterVolumeLevelScalar()) * 100)
            is_m = bool(vol.GetMute())
            return {"type": "volume_control", "action": "mute" if is_m else "unmute", "level": lvl, "muted": is_m, "feedback": f"Volume {'muted' if is_m else 'unmuted'} at {lvl}%."}
        r = self._with_endpoint_volume(_do_mute)
        if r:
            return r
        ps_res = self._run_volume_ps("mute" if muted else "unmute")
        if ps_res:
            lvl, is_m = ps_res
            return {"type": "volume_control", "action": "mute" if is_m else "unmute", "level": lvl, "muted": is_m, "feedback": f"Volume {'muted' if is_m else 'unmuted'} at {lvl}%."}
        return {"type": "volume_control", "action": "error", "feedback": "Couldn't update mute state."}

    def get_brightness(self) -> Dict[str, Any]:
        """Read current display brightness via Windows WMI (WmiMonitorBrightness)."""
        ps = "try { $b = (Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | Select-Object -First 1).CurrentBrightness; if ($null -ne $b) { $b } else { 'UNSUPPORTED' } } catch { 'UNSUPPORTED' }"
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, timeout=15, creationflags=0x08000000
            )
            out = (res.stdout or "").strip()
            if res.returncode == 0 and out.isdigit():
                lvl = int(out)
                return {"type": "brightness_control", "action": "status", "supported": True, "level": lvl, "feedback": f"Screen brightness is at {lvl}%."}
        except Exception as e:
            print(f"[Brightness] Read notice: {e}")
        return {"type": "brightness_control", "action": "error", "supported": False, "level": None, "feedback": "Display brightness control is not supported on this monitor."}

    def set_brightness(self, level_pct: int) -> Dict[str, Any]:
        """Set display brightness (0-100) via Windows WMI WmiSetBrightness."""
        pct = max(0, min(100, int(level_pct)))
        ps = f"try {{ $m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop | Select-Object -First 1; if ($null -eq $m) {{ 'UNSUPPORTED' }} else {{ Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{{Timeout=1; Brightness={pct}}} | Out-Null; (Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | Select-Object -First 1).CurrentBrightness }} }} catch {{ 'UNSUPPORTED' }}"
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, timeout=15, creationflags=0x08000000
            )
            out = (res.stdout or "").strip()
            if res.returncode == 0 and out.isdigit():
                actual = int(out)
                return {"type": "brightness_control", "action": "set", "supported": True, "level": actual, "feedback": f"Brightness set to {actual}%."}
        except Exception as e:
            print(f"[Brightness] Set notice: {e}")
        return {"type": "brightness_control", "action": "error", "supported": False, "level": None, "feedback": "Could not adjust screen brightness on this display."}

    def handle_brightness_command(self, command_text: str) -> Optional[Dict[str, Any]]:
        """Deterministic Windows brightness control: query, set exact %, step up/down, presets."""
        low = (command_text or "").strip().lower().rstrip(".!?")
        if not low or "brightness" not in low and not re.search(r'\b(dim(?:mer)?(?: the)? screen|brighter(?: screen)?|make screen brighter|dim display)\b', low):
            return None

        if re.search(r'\b(what(?:\'s| is) (?:the |my )?brightness|current brightness|check brightness|brightness level)\b', low):
            return self.get_brightness()

        if re.search(r'\b(max brightness|full brightness|brightness max|brightness full|maximum brightness)\b', low):
            return self.set_brightness(100)
        if re.search(r'\b(half brightness|brightness half|medium brightness)\b', low):
            return self.set_brightness(50)
        if re.search(r'\b(min brightness|minimum brightness|lowest brightness|brightness min|brightness low)\b', low):
            return self.set_brightness(15)

        m_step_up = re.search(r'\b(?:increase|raise|turn up|boost)\s+(?:the\s+)?(?:screen\s+)?brightness\s+by\s+(\d{1,3})\s*%?', low)
        m_step_dn = re.search(r'\b(?:decrease|lower|reduce|turn down|dim)\s+(?:the\s+)?(?:screen\s+)?brightness\s+by\s+(\d{1,3})\s*%?', low)
        m_exact = re.search(r'\b(?:(?:set|reduce|lower|increase|raise|turn|change|put|adjust)\s+(?:the\s+)?(?:screen\s+)?)?brightness\s+(?:(?:to|at)\s+)?(\d{1,3})\s*%?', low)

        if m_step_up:
            cur = self.get_brightness()
            if not cur.get("supported"):
                return cur
            return self.set_brightness((cur.get("level") or 50) + int(m_step_up.group(1)))

        if m_step_dn:
            cur = self.get_brightness()
            if not cur.get("supported"):
                return cur
            return self.set_brightness((cur.get("level") or 50) - int(m_step_dn.group(1)))

        if m_exact:
            return self.set_brightness(int(m_exact.group(1)))

        if re.search(r'\b(brightness up|increase(?: the)?(?: screen)? brightness|raise(?: the)? brightness|turn up(?: the)? brightness|brighter)\b', low):
            cur = self.get_brightness()
            if not cur.get("supported"):
                return cur
            return self.set_brightness((cur.get("level") or 50) + 15)

        if re.search(r'\b(brightness down|decrease(?: the)?(?: screen)? brightness|lower(?: the)? brightness|reduce(?: the)? brightness|turn down(?: the)? brightness|dim(?:mer)?(?: the)?(?: screen|display)?)\b', low):
            cur = self.get_brightness()
            if not cur.get("supported"):
                return cur
            return self.set_brightness((cur.get("level") or 50) - 15)

        return None

    def get_system_telemetry(self) -> Dict[str, Any]:
        """Full hardware telemetry: CPU, RAM, Disk, Battery, and system uptime."""
        try:
            import psutil
            cpu = round(psutil.cpu_percent(interval=0.2))
            vm = psutil.virtual_memory()
            ram = round(vm.percent)
            ram_used_gb = round(vm.used / (1024 ** 3), 1)
            ram_total_gb = round(vm.total / (1024 ** 3), 1)

            drive_root = os.path.splitdrive(self.base_dir)[0] + "\\" if os.path.splitdrive(self.base_dir)[0] else "C:\\"
            du = psutil.disk_usage(drive_root)
            disk_pct = round(du.percent)
            disk_used_gb = round(du.used / (1024 ** 3), 1)
            disk_total_gb = round(du.total / (1024 ** 3), 1)
            disk_free_gb = round(du.free / (1024 ** 3), 1)

            battery = psutil.sensors_battery()
            batt_pct = round(battery.percent) if battery else None
            is_charging = bool(battery.power_plugged) if battery else False
            uptime_hrs = round((time.time() - psutil.boot_time()) / 3600.0, 1)

            return {
                "type": "system_status",
                "cpu": cpu,
                "cpu_cores": psutil.cpu_count(logical=True),
                "ram": ram,
                "ram_used_gb": ram_used_gb,
                "ram_total_gb": ram_total_gb,
                "disk": disk_pct,
                "disk_drive": drive_root.rstrip("\\"),
                "disk_used_gb": disk_used_gb,
                "disk_total_gb": disk_total_gb,
                "disk_free_gb": disk_free_gb,
                "battery": batt_pct,
                "charging": is_charging,
                "uptime_hours": uptime_hrs,
            }
        except Exception as e:
            return {"type": "system_status", "error": str(e), "cpu": None, "ram": None, "disk": None, "battery": None, "charging": False}

    def get_processes(self, limit: int = 12, sort_by: str = "ram") -> Dict[str, Any]:
        """Aggregate running Windows processes with RAM%, MB, CPU%, and instance count."""
        try:
            import psutil
            agg: Dict[str, Dict[str, Any]] = {}
            for p in psutil.process_iter(["pid", "name", "memory_percent", "memory_info", "cpu_percent"]):
                try:
                    info = p.info
                    name = info.get("name") or "unknown"
                    mem = float(info.get("memory_percent") or 0.0)
                    rss_mb = round((info.get("memory_info").rss if info.get("memory_info") else 0) / (1024 * 1024), 1)
                    cpu_p = float(info.get("cpu_percent") or 0.0)
                    if mem > 0.05 or rss_mb > 15:
                        if name not in agg:
                            agg[name] = {"name": name, "ram_pct": 0.0, "ram_mb": 0.0, "cpu_pct": 0.0, "count": 0, "pids": []}
                        agg[name]["ram_pct"] += mem
                        agg[name]["ram_mb"] += rss_mb
                        agg[name]["cpu_pct"] += cpu_p
                        agg[name]["count"] += 1
                        agg[name]["pids"].append(info.get("pid"))
                except Exception:
                    pass
            key_fn = (lambda x: x["cpu_pct"]) if sort_by == "cpu" else (lambda x: x["ram_pct"])
            sorted_procs = sorted(agg.values(), key=key_fn, reverse=True)[:max(1, min(30, limit))]
            for sp in sorted_procs:
                sp["ram_pct"] = round(sp["ram_pct"], 1)
                sp["ram_mb"] = round(sp["ram_mb"], 1)
                sp["cpu_pct"] = round(sp["cpu_pct"], 1)
            return {"type": "process_matrix", "processes": sorted_procs}
        except Exception as e:
            return {"type": "process_matrix", "processes": [], "error": str(e)}

    def kill_process(self, name_or_pid: str) -> Dict[str, Any]:
        """Safely terminate a non-protected user process by name or PID."""
        import psutil
        target = (name_or_pid or "").strip().lower()
        if not target:
            return {"type": "close_app", "success": False, "feedback": "Specify a process name or PID."}
        protected = {"system", "system idle process", "svchost.exe", "csrss.exe", "wininit.exe", "services.exe", "lsass.exe", "smss.exe", "explorer.exe", "python.exe", "ollama.exe", "conhost.exe", "dwm.exe"}
        if target in protected or target.rstrip(".exe") + ".exe" in protected:
            return {"type": "close_app", "success": False, "target_name": name_or_pid, "feedback": f"'{name_or_pid}' is a protected system process and cannot be terminated."}

        killed = 0
        for p in psutil.process_iter(["pid", "name"]):
            try:
                pname = (p.info.get("name") or "").lower()
                if pname in protected:
                    continue
                if (target.isdigit() and p.info.get("pid") == int(target)) or (not target.isdigit() and (pname == target or pname == f"{target}.exe" or target in pname)):
                    p.terminate()
                    killed += 1
            except Exception:
                pass
        if killed:
            return {"type": "close_app", "success": True, "target_name": name_or_pid, "killed": killed, "feedback": f"Terminated {killed} instance(s) of {name_or_pid}."}
        return {"type": "close_app", "success": False, "target_name": name_or_pid, "feedback": f"No running process matched '{name_or_pid}'."}

    def get_recent_files(self, folder: Optional[str] = None, count: int = 8) -> Dict[str, Any]:
        """Return recently modified files in Downloads, Desktop, or Documents (from Jarvis OS tools)."""
        requested = folder or os.path.join(os.path.expanduser("~"), "Downloads")
        target_dir = self._resolve_allowed_path(requested)
        if target_dir is None or not os.path.isdir(target_dir):
            return {"type": "file_search", "files": [], "feedback": f"Folder '{requested}' does not exist or is outside allowed folders."}
        items = []
        for fn in os.listdir(target_dir):
            full = os.path.join(target_dir, fn)
            resolved = self._resolve_allowed_path(full)
            if resolved is not None and os.path.isfile(resolved):
                try:
                    items.append((os.path.getmtime(resolved), {"name": fn, "path": resolved}))
                except Exception:
                    pass
        items.sort(key=lambda x: x[0], reverse=True)
        top = [it[1] for it in items[:count]]
        names = ", ".join(x["name"] for x in top[:3])
        return {
            "type": "file_search",
            "files": top,
            "feedback": f"Latest files in {os.path.basename(target_dir)}: {names}." if top else f"No files in {os.path.basename(target_dir)}."
        }

    def system_power(self, action: str, delay_seconds: int = 15, confirmed: bool = False) -> Dict[str, Any]:
        """Controlled Windows power actions with confirmation on shutdown/restart and instant abort support."""
        act = (action or "").lower().strip()
        if act in ("shutdown", "restart") and not confirmed:
            return {
                "type": "clarify",
                "needs_confirm": True,
                "confirm_kind": "power",
                "action": act,
                "delay_seconds": delay_seconds,
                "feedback": f"Confirm {act} in {delay_seconds} seconds?"
            }
        cmds = {
            "shutdown": ["shutdown", "/s", "/t", str(delay_seconds)],
            "restart": ["shutdown", "/r", "/t", str(delay_seconds)],
            "cancel": ["shutdown", "/a"],
            "lock": ["rundll32.exe", "user32.dll,LockWorkStation"],
            "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
        }
        if act not in cmds:
            return {"type": "security_action", "status": "error", "feedback": f"Unknown power action '{action}'."}
        try:
            if act == "cancel":
                res = subprocess.run(cmds[act], capture_output=True, text=True, creationflags=0x08000000)
                self._scheduled_power = None
                if res.returncode != 0 and "1116" in (res.stderr or res.stdout or ""):
                    return {"type": "security_action", "action": "cancel", "scheduled": False, "feedback": "No shutdown or restart is currently scheduled."}
                return {"type": "security_action", "action": "cancel", "scheduled": False, "feedback": "Cancelled scheduled shutdown or restart."}

            subprocess.Popen(cmds[act], creationflags=0x08000000)
            if act in ("shutdown", "restart"):
                self._scheduled_power = {"action": act, "delay_seconds": delay_seconds, "scheduled_at": datetime.now().isoformat()}
                msg = f"{act.capitalize()} scheduled in {delay_seconds}s. Say 'cancel shutdown' or click Cancel to abort."
                return {"type": "security_action", "action": act, "scheduled": True, "delay_seconds": delay_seconds, "feedback": msg}
            msg = f"Workstation locked securely." if act == "lock" else f"System {act} initiated."
            return {"type": "security_action", "action": act, "scheduled": False, "feedback": msg}
        except Exception as e:
            return {"type": "security_action", "status": "error", "feedback": f"Could not execute {act}: {e}"}

    READONLY_PS_ALLOWLIST = {
        "get-date", "get-process", "get-service", "get-childitem", "dir", "ls",
        "get-location", "pwd", "get-content", "gc", "cat", "get-ciminstance",
        "get-wmiobject", "get-netipaddress", "get-netadapter", "get-volume",
        "get-psdrive", "get-computerinfo", "get-hotfix", "get-uptime",
        "get-timezone", "test-connection", "test-netconnection", "resolve-dnsname",
        "select-object", "select", "where-object", "where", "sort-object", "sort",
        "measure-object", "measure", "group-object", "group", "format-table", "ft",
        "format-list", "fl", "out-string", "hostname", "whoami", "ipconfig", "systeminfo"
    }

    READONLY_PS_BLOCKED_RE = re.compile(
        r'(;|&&|\|\||>>|>|\$\(|`|invoke-expression|\biex\b|start-process|\bsaps\b|'
        r'invoke-webrequest|invoke-restmethod|\biwr\b|\birm\b|\bcurl\b|\bwget\b|'
        r'\b(?:set|new|remove|clear|stop|restart|rename|copy|move|add|out|export|'
        r'import|register|unregister|enable|disable|install|uninstall|write|format)-[a-z]+|'
        r'\b(?:kill|del|erase|rmdir|rd|mv|cp|rm|taskkill|shutdown|reg|net|sc|schtasks|icacls|takeown)\b)',
        re.IGNORECASE
    )

    def get_readonly_ps_config(self) -> Dict[str, Any]:
        cfg = self.settings_store.load()
        return {
            "enabled": bool(cfg.get("readonly_powershell_enabled", False)),
            "allowlist": sorted(self.READONLY_PS_ALLOWLIST),
        }

    def set_readonly_ps_enabled(self, enabled: bool) -> Dict[str, Any]:
        cfg = self.settings_store.load()
        cfg["readonly_powershell_enabled"] = bool(enabled)
        self.settings_store.save(cfg)
        state_s = "enabled" if cfg["readonly_powershell_enabled"] else "disabled"
        return {
            "type": "shell_exec",
            "cmd": f"Read-Only PowerShell {state_s}",
            "exit_code": 0,
            "enabled": cfg["readonly_powershell_enabled"],
            "output": f"Optional read-only PowerShell is now {state_s}.",
            "feedback": f"Optional read-only PowerShell {state_s}."
        }

    def validate_readonly_powershell(self, command: str) -> Tuple[bool, str]:
        cmd = (command or "").strip()
        if not cmd:
            return False, "Empty PowerShell command."
        if len(cmd) > 300:
            return False, "Command too long (max 300 chars)."
        if self.READONLY_PS_BLOCKED_RE.search(cmd):
            return False, "Blocked: command contains non-read-only or shell-chaining syntax."
        stages = [s.strip() for s in cmd.split("|") if s.strip()]
        if not stages:
            return False, "Invalid pipeline."
        for stage in stages:
            head = stage.split()[0].strip().lower()
            if head not in self.READONLY_PS_ALLOWLIST:
                return False, f"Blocked command '{head}': only allowlisted read-only cmdlets are permitted."
        return True, "ok"

    def run_readonly_powershell(self, command: str) -> Dict[str, Any]:
        """Execute an allowlisted, strictly read-only PowerShell command when opted in."""
        cfg = self.get_readonly_ps_config()
        cmd = (command or "").strip()
        if not cfg["enabled"]:
            return {
                "type": "shell_exec",
                "status": "disabled",
                "needs_enable": True,
                "cmd": cmd or "powershell",
                "exit_code": -1,
                "output": "Read-only PowerShell is disabled by default. Enable it in System Controls or say 'enable read-only powershell'.",
                "feedback": "Read-only PowerShell is disabled. Enable it in System Controls or say 'enable read-only powershell'."
            }
        ok, reason = self.validate_readonly_powershell(cmd)
        if not ok:
            return {
                "type": "shell_exec",
                "status": "blocked",
                "cmd": cmd,
                "exit_code": -1,
                "output": reason,
                "feedback": reason
            }
        try:
            wrapped = f"$ProgressPreference='SilentlyContinue'; {cmd} | Out-String -Width 120"
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Restricted", "-Command", wrapped],
                capture_output=True, text=True, timeout=8, cwd=self.base_dir, creationflags=0x08000000
            )
            out = (res.stdout or res.stderr or "(No output)").strip()[:1500]
            return {
                "type": "shell_exec",
                "readonly_ps": True,
                "cmd": cmd,
                "exit_code": res.returncode,
                "output": out,
                "feedback": f"Ran read-only PowerShell: {cmd}"
            }
        except Exception as e:
            return {"type": "shell_exec", "status": "error", "cmd": cmd, "exit_code": -1, "output": str(e), "feedback": f"PowerShell failed: {e}"}

    def list_scripts(self) -> List[Dict[str, Any]]:
        return self.scripts_store.load()

    def register_script(self, name: str, path: str, safe_readonly: bool = False) -> Dict[str, Any]:
        scripts = self.scripts_store.load()
        norm_name = name.strip().lower()
        scripts = [s for s in scripts if s["name"] != norm_name]
        entry = {"name": norm_name, "display_name": name.strip(), "path": path, "safe_readonly": safe_readonly}
        scripts.append(entry)
        self.scripts_store.save(scripts)
        return entry

    def run_saved_script(self, name_query: str, confirmed: bool = False) -> Dict[str, Any]:
        q = (name_query or "").strip().lower().rstrip(".!?")
        scripts = self.scripts_store.load()
        matches = [s for s in scripts if q == s["name"] or q in s["name"] or q in s["display_name"].lower()]
        if not matches:
            avail = ", ".join([s["name"] for s in scripts]) or "none"
            return {"type": "script_exec", "status": "error", "feedback": f"No saved script matched '{name_query}'. Available: {avail}."}
        if len(matches) > 1 and not any(s["name"] == q for s in matches):
            opts = ", ".join([s["name"] for s in matches[:3]])
            return {"type": "clarify", "needs_clarify": True, "feedback": f"Multiple scripts matched: {opts}. Which one?"}

        script = next((s for s in matches if s["name"] == q), matches[0])
        if not os.path.exists(script["path"]):
            return {"type": "script_exec", "status": "error", "feedback": f"Script file missing: {script['path']}."}

        if not script.get("safe_readonly") and not confirmed:
            return {
                "type": "confirm_script",
                "needs_confirm": True,
                "script": script,
                "feedback": f"Run '{script['display_name']}'? Confirm to execute."
            }

        try:
            ext = os.path.splitext(script["path"])[1].lower()
            if ext == ".py":
                cmd = ["python", script["path"]]
            elif ext == ".ps1":
                cmd = ["powershell", "-ExecutionPolicy", "Bypass", "-File", script["path"]]
            else:
                cmd = ["cmd.exe", "/c", script["path"]]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15, cwd=self.base_dir)
            out = (res.stdout or res.stderr or "Completed cleanly.").strip()[:1200]
            return {
                "type": "shell_exec",
                "cmd": script["display_name"],
                "exit_code": res.returncode,
                "output": out,
                "feedback": f"Ran {script['display_name']} (exit {res.returncode})."
            }
        except Exception as e:
            return {"type": "script_exec", "status": "error", "feedback": f"Script execution failed: {e}"}
