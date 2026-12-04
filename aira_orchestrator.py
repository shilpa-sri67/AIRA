"""
AIRA Unified Orchestrator:
- Multi-step work pipelines ("get me ready for the three o'clock")
- Proactive brief & once-only reminder nudges
- Confirmation & draft revision state machine
- Strict personality & anti-pattern enforcement
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import urllib.parse
from datetime import datetime
from typing import Any, Dict, List, Optional

from aira_memory import PersonalMemoryEngine
from document_qa import DocumentSearchError, DocumentSearchManager
from google_workspace import GoogleWorkspaceManager
from aira_tools import (
    AlarmManager,
    CalendarManager,
    CommunicationManager,
    DeviceSystemManager,
    JsonStore,
    NotesRemindersManager,
    TodoListManager,
    TodoStoreError,
    WebInformationEngine,
    call_local_llm_short,
    extract_keywords,
    normalize_typos,
    parse_natural_datetime,
)
from spotify_playback import SpotifyPlaybackError, SpotifyPlaybackManager


FILLER_OPENERS = [
    r"^(?:certainly|sure|of course|absolutely|definitely|great question|good question|no problem)[!.,:\s\-]+",
    r"^(?:i'd be happy to|i would be happy to|happy to|glad to|i can certainly|i can help with that)[!.,:\s\-]*",
    r"^(?:i will now|let me|allow me to)\s+(?:search the web|check that|look that up|find that|open that|draft that)[^.!?\n]*[.!?\s]*",
    r"^(?:as an ai(?: assistant)?|as aira)[,:\s]+",
]


def sanitize_reply(text: str, allow_long: bool = False) -> str:
    """Enforce direct, dry personality: strip filler preambles and trim bloat when brevity is right."""
    r = (text or "").strip()
    if not r:
        return r

    for prefix in ("assistant\n", "assistant:\n", "assistant:", "AIRA:\n", "AIRA:"):
        if r.lower().startswith(prefix.lower()):
            r = r[len(prefix):].strip()

    for pat in FILLER_OPENERS:
        r = re.sub(pat, "", r, flags=re.IGNORECASE).strip()

    # Strip generic chatbot tails when directness applies
    r = re.sub(r'\s*(?:How (?:can|may) I (?:help|assist) you[^.?!]*\??|Let me know if you need anything else[^.?!]*\.?)$', '', r, flags=re.IGNORECASE).strip()

    # Capitalize cleanly if stripping left lowercase start
    if r and r[0].islower() and not r.startswith(("http", "/")):
        r = r[0].upper() + r[1:]

    if not allow_long:
        # Keep to 2 crisp sentences unless it's structured data
        sents = re.split(r'(?<=[.!?])\s+', r)
        if len(sents) > 2:
            r = " ".join(sents[:2]).strip()

    return r


def should_answer_long(prompt: str) -> bool:
    low = (prompt or "").lower()
    return bool(re.search(
        r'\b(explain|in detail|deep dive|walk me through|how does|why does|compare|pros and cons|architecture|step by step|break down)\b',
        low
    ))


class AiraOrchestrator:
    """Routes commands, multi-step tasks, confirmations, and personal context cleanly."""

    def __init__(self, base_dir: str, memory: PersonalMemoryEngine, legacy_engine: Any = None):
        self.base_dir = base_dir
        self.memory = memory
        self.legacy_engine = legacy_engine  # Reuse weather, screenshot, timer, news, security, process, network
        self.web = WebInformationEngine()
        self.google = GoogleWorkspaceManager(base_dir)
        self.comms = CommunicationManager(base_dir, self.google)
        self.notes_rem = NotesRemindersManager(base_dir)
        self.todos = TodoListManager(base_dir)
        self.spotify = SpotifyPlaybackManager(base_dir)
        self.calendar = CalendarManager(base_dir, self.google)
        self.alarms = AlarmManager(base_dir)
        self.device = DeviceSystemManager(base_dir)
        self.document_search = DocumentSearchManager(
            base_dir,
            self.device.allowed_file_folders,
            call_local_llm_short,
        )
        self.proactive_state_store = JsonStore(os.path.join(base_dir, "aira_proactive_state.json"), dict)

        self.pending_action: Optional[Dict[str, Any]] = None
        self.active_topic: Optional[str] = None
        self.last_found_files: List[Dict[str, Any]] = []
        self.lock = threading.Lock()

    def process(self, user_prompt: str, user_name: Optional[str] = None) -> Dict[str, Any]:
        p = (user_prompt or "").strip()
        # Strip leading wake phrase if spoken in same breath ("Hey AIRA, what's the weather?")
        p_clean = re.sub(r'^(?:hey|ok|okay|hi)?\s*,?\s*aira\s*[,.:!\-]?\s*', '', p, flags=re.IGNORECASE).strip()
        if not p_clean:
            p_clean = p
        p_clean = normalize_typos(p_clean)
        p_lower = p_clean.lower()

        # Confirmation and active drafts take precedence over new commands.
        with self.lock:
            pending = self.pending_action

        if pending:
            resolved = self._handle_pending(pending, p_clean, p_lower)
            if resolved is not None:
                return resolved

        if self.comms.active_draft:
            conf_res = self.comms.handle_draft_confirmation(p_clean)
            if conf_res:
                return conf_res
            rev_res = self.comms.revise_active_draft(p_clean, user_name)
            if rev_res:
                return rev_res

        # Local to-do list commands
        todo_add = re.match(
            r'^(?:please\s+)?(?:add|put|create)\s+(.+?)\s+(?:to|onto|in)\s+(?:my\s+)?(?:to[- ]?do(?:\s+list)?|task\s+list)$',
            p_clean,
            re.IGNORECASE,
        )
        if not todo_add:
            todo_add = re.match(
                r'^(?:please\s+)?(?:add|put|create)\s+(?:a\s+)?(?:to[- ]?do|task)(?:\s+item)?(?:\s+(?:called|named))?\s+(.+)$',
                p_clean,
                re.IGNORECASE,
            )
        if todo_add:
            try:
                todo = self.todos.add_todo(todo_add.group(1).strip(" .!?"))
                feedback = f"Added to your to-do list: {todo['title']}."
                return {"is_task": True, "task_type": "todo", "details": {"action": "added", "todo": todo}, "feedback": feedback}
            except (TodoStoreError, ValueError) as exc:
                return {"is_task": True, "task_type": "todo", "details": {"success": False}, "feedback": str(exc)}

        if re.search(r"\b(?:show|list|view)\b.*\b(?:to[- ]?dos?|tasks?)\b|\bwhat(?:'s| is)\s+(?:on\s+)?my\s+to[- ]?do(?:s|\s+list)?\b|\bmy\s+to[- ]?do\s+list\b", p_lower):
            try:
                todos = self.todos.list_todos()
                open_items = [todo for todo in todos if not todo.get("completed")]
                if not open_items:
                    feedback = "Your to-do list is empty."
                else:
                    feedback = "Your to-do list: " + "; ".join(todo.get("title", "") for todo in open_items[:10]) + "."
                    if len(open_items) > 10:
                        feedback += f" And {len(open_items) - 10} more."
                return {"is_task": True, "task_type": "todo", "details": {"action": "listed", "todos": todos}, "feedback": feedback}
            except TodoStoreError as exc:
                return {"is_task": True, "task_type": "todo", "details": {"success": False}, "feedback": str(exc)}

        todo_complete = re.match(
            r'^(?:please\s+)?(?:complete|finish|check off|mark(?:\s+as)?)\s+(?:the\s+)?(?:to[- ]?do|task)?\s*(.+?)(?:\s+(?:as\s+)?done)?[.!?]*$',
            p_clean,
            re.IGNORECASE,
        )
        todo_delete = re.match(
            r'^(?:please\s+)?(?:delete|remove)\s+(?:the\s+)?(?:to[- ]?do|task)\s+(.+?)[.!?]*$',
            p_clean,
            re.IGNORECASE,
        )
        todo_action = "deleted" if todo_delete else ("completed" if todo_complete else "")
        todo_target = (todo_delete or todo_complete)
        if todo_action and todo_target:
            try:
                todos = self.todos.list_todos()
                requested = todo_target.group(1).strip(" .!?\"'").lower()
                matches = [todo for todo in todos if todo.get("title", "").lower() == requested]
                if not matches:
                    matches = [todo for todo in todos if requested and requested in todo.get("title", "").lower()]
                if len(matches) != 1:
                    feedback = "I couldn't find that to-do item." if not matches else "More than one to-do matches. Please give me the full task name."
                    return {"is_task": True, "task_type": "todo", "details": {"action": todo_action, "success": False}, "feedback": feedback}
                if todo_delete:
                    self.todos.delete_todo(matches[0]["id"])
                    detail = {"action": "deleted", "todo": matches[0]}
                    feedback = f"Removed from your to-do list: {matches[0]['title']}."
                else:
                    todo = self.todos.set_completed(matches[0]["id"], True)
                    detail = {"action": "completed", "todo": todo}
                    feedback = f"Completed: {matches[0]['title']}."
                return {"is_task": True, "task_type": "todo", "details": detail, "feedback": feedback}
            except (TodoStoreError, ValueError) as exc:
                return {"is_task": True, "task_type": "todo", "details": {"success": False}, "feedback": str(exc)}

        spotify_play = re.match(
            r'^(?:please\s+)?(?:play|listen to)\s+(.+?)(?:\s+on\s+spotify)?[.!?]*$',
            p_clean,
            re.IGNORECASE,
        )
        if spotify_play and re.search(r'\bspotify\b', p_lower):
            query = re.sub(r'\s+on\s+spotify[.!?]*$', '', spotify_play.group(1), flags=re.IGNORECASE).strip()
            if query.lower() in {"music", "some music", "a song", "song", "something"}:
                feedback = "Tell me a song or artist to play on Spotify."
                return {"is_task": True, "task_type": "spotify_playback", "details": {"success": False}, "feedback": feedback}
            try:
                result = self.spotify.play_track(query)
                return {"is_task": True, "task_type": "spotify_playback", "details": result, "feedback": result["feedback"]}
            except (SpotifyPlaybackError, ValueError) as exc:
                return {"is_task": True, "task_type": "spotify_playback", "details": {"success": False}, "feedback": str(exc)}

        # 2. Personal Context: Corrections, Selective Forget, Inspection, Deep Recall
        corr_msg = self.memory.correct_fact(p_clean)
        if corr_msg:
            return {
                "is_task": True,
                "task_type": "memory_update",
                "details": {"type": "memory_update", "message": corr_msg},
                "feedback": corr_msg
            }

        if any(k in p_lower for k in ["forget about", "forget that", "forget my", "delete the fact", "stop remembering", "forget everything", "clear your memory", "reset memory"]):
            f_msg = self.memory.forget_specific(p_clean)
            if f_msg:
                return {
                    "is_task": True,
                    "task_type": "memory_update",
                    "details": {"type": "memory_update", "message": f_msg},
                    "feedback": f_msg
                }

        if any(k in p_lower for k in ["what do you know about me", "what do you remember about me", "what are my facts", "tell me what you know about me"]):
            speech, details = self.memory.build_profile_report()
            return {"is_task": True, "task_type": "memory_recall", "details": details, "feedback": speech}

        # 3. Notes, Daily Journal & Markdown Search (Documents\JARVIS Notes)
        # 3a. Open JARVIS Notes folder explicitly
        if re.search(r'\b(?:open|launch|show)\s+(?:the\s+|my\s+)?(?:jarvis\s+notes(?:\s+folder)?|notes\s+folder)\b', p_lower):
            res = self.device.open_target("jarvis notes")
            return {"is_task": True, "task_type": res.get("type", "open_app"), "details": res, "feedback": res["feedback"]}

        # 3b. Search Notes / Journal
        if re.search(r'^\s*(?:search|find|look\s+up)\s+(?:in\s+)?(?:my\s+|jarvis\s+)?(?:notes?|journal)\s*$', p_lower):
            kind_filter = "journal" if "journal" in p_lower and "note" not in p_lower else None
            with self.lock:
                self.pending_action = {"type": "search_notes_query", "kind": kind_filter}
            return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": "What should I search your notes for?"}

        search_notes_m = re.search(
            r'^(?:(?:please\s+|can you\s+)?(?:search|find|look\s+up)\s+(?:in\s+)?(?:my\s+|jarvis\s+)?(?:notes?|journal)(?:\s+(?:for|about|on|matching))?|'
            r'(?:show|read|get|list)\s+(?:my\s+|jarvis\s+)?(?:notes?|journal(?:\s+entries)?)\s+(?:about|on|matching|for)|'
            r'(?:notes?|journal(?:\s+entries)?)\s+(?:about|on|matching))\s+(.+)',
            p_clean, re.IGNORECASE
        )
        if search_notes_m:
            q_str = search_notes_m.group(1).strip(" .?!\"'")
            kind_filter = "journal" if ("journal" in p_lower and "note" not in p_lower) else None
            sres = self.notes_rem.search_notes(q_str, kind=kind_filter)
            return {"is_task": True, "task_type": "search_notes", "details": sres, "feedback": sres["feedback"]}

        file_search_m = re.match(
            r'^\s*(?:please\s+)?(?:search|find|locate)\s+(?:in|on)\s+(?:the\s+)?(?:file\s+)?explorer(?:\s+(?:for|about))?\s*(.*?)\s*[.!?]*$',
            p_clean,
            re.IGNORECASE,
        )
        if not file_search_m:
            file_search_m = re.match(
                r'^\s*(?:please\s+)?(?:search|find|locate)\s+(?:for\s+)?(?:(?:the|my|a)\s+)?(?:files?|documents?|docs?|pdfs?|spreadsheets?|scripts?)\s+(.+?)\s*[.!?]*$',
                p_clean,
                re.IGNORECASE,
            )
        if not file_search_m:
            file_search_m = re.match(
                r'^\s*(?:please\s+)?(?:search|find|locate)\s+(?:for\s+)?(.+?)\s+(?:in|on)\s+(?:the\s+)?(?:file\s+)?explorer\s*[.!?]*$',
                p_clean,
                re.IGNORECASE,
            )
        if file_search_m:
            file_query = file_search_m.group(1).strip(" .?!\"'")
            file_query = re.sub(r'^(?:for|about|named|called)\s+', '', file_query, flags=re.IGNORECASE)
            file_query = re.sub(r'^(?:(?:the|my|a)\s+)?file\s+(?:named\s+|called\s+)?', '', file_query, flags=re.IGNORECASE)
            file_query = re.sub(
                r'\s+(?:in|on)\s+(?:the\s+)?(?:file\s+)?explorer$',
                '',
                file_query,
                flags=re.IGNORECASE,
            ).strip()
            if not file_query:
                with self.lock:
                    self.pending_action = {"type": "search_files_query"}
                return {
                    "is_task": True,
                    "task_type": "clarify",
                    "details": {"type": "clarify"},
                    "feedback": "What file should I search for in your allowed folders?",
                }
            file_results = self.device.find_files(file_query)
            return {"is_task": True, "task_type": "file_search", "details": file_results, "feedback": file_results["feedback"]}

        # 3c. Read Journal
        if any(k in p_lower for k in [
            "read my journal", "read journal", "show my journal", "show journal",
            "today's journal", "todays journal", "check my journal",
            "what's in my journal", "whats in my journal", "journal entries", "list journal"
        ]):
            d_filter = datetime.now().strftime("%Y-%m-%d") if "today" in p_lower else None
            latest, journals, msg = self.notes_rem.read_journal(date_str=d_filter)
            return {
                "is_task": True,
                "task_type": "read_journal",
                "details": {
                    "type": "read_journal",
                    "journal": latest,
                    "journals": [{k: v for k, v in j.items() if k != "raw_markdown"} for j in journals],
                    "notes_dir": self.notes_rem.notes_dir
                },
                "feedback": msg
            }

        # 3d. Bare Journal Trigger (two-turn capture)
        if re.search(r'^\s*(?:new\s+|add\s+to\s+(?:my\s+)?|write\s+in\s+(?:my\s+)?|log\s+in\s+(?:my\s+)?|daily\s+)?journal(?:\s+entry)?\s*[:\-]?\s*$', p_lower):
            with self.lock:
                self.pending_action = {"type": "capture_journal_content"}
            return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": "What would you like to add to today's journal?"}

        # 3e. Journal Entry Capture
        journal_m = re.search(
            r'(?:(?:^|\b(?:oh|btw|also|quick)[,\s]+)(?:add\s+to\s+(?:my\s+)?journal|write\s+in\s+(?:my\s+)?journal|log\s+in\s+(?:my\s+)?journal|add\s+(?:a\s+)?journal\s+entry|journal\s+entry|daily\s+journal|dear\s+diary|diary\s+entry|journal)\s*(?:that|:|-)?\s+)(.+)',
            p_clean, re.IGNORECASE
        )
        if journal_m and not any(k in p_lower[:journal_m.start(1)] for k in ["read", "show", "search", "find", "clear", "delete", "open"]):
            j_content = re.sub(r'^(?:to|that)\s+', '', journal_m.group(1).strip(), flags=re.IGNORECASE).strip(" .")
            if j_content:
                with self.lock:
                    self.pending_action = {"type": "confirm_capture_journal", "content": j_content}
                return {
                    "is_task": True,
                    "task_type": "clarify",
                    "details": {
                        "type": "clarify",
                        "confirm_kind": "journal_save",
                        "message": f"Add this journal entry: {j_content[:100]}?",
                    },
                    "feedback": "Add this to today's journal? Reply yes to save or no to cancel.",
                }

        # 3f. Bare Note Trigger (two-turn capture)
        if re.search(r'^\s*(?:take\s+a\s+note|make\s+a\s+note|create\s+a\s+note|save\s+a\s+note|add\s+a\s+note|new\s+note|quick\s+note|jot\s+down|write\s+a\s+note)\s*[:\-]?\s*$', p_lower):
            with self.lock:
                self.pending_action = {"type": "capture_note_content"}
            return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": "What should the note say?"}

        # 3g. Mid-sentence Note Capture (does not break flow)
        note_m = re.search(
            r'(?:(?:^|\b(?:oh|btw|by the way|also|quick)[,\s]+)(?:take a note|make a note|create a note|save a note|add a note|write a note|jot down|quick note|note to self|note)\s*(?:that|:)?\s+|(?:take a note|make a note|save a note|jot down|note that)\s+)(.+)',
            p_clean, re.IGNORECASE
        )
        if note_m and not any(k in p_lower[:note_m.start(1)] for k in ["read", "show", "today's notes", "clear", "delete", "open notepad", "search", "find"]):
            raw_body = re.sub(r'^(?:to|that)\s+', '', note_m.group(1).strip(), flags=re.IGNORECASE).strip(" .")
            note_title = None
            title_m = re.match(r'^(?:titled|title|called|about)\s+([^:]{2,60}):\s*(.+)$', raw_body, re.IGNORECASE | re.DOTALL)
            if title_m:
                note_title = title_m.group(1).strip()
                raw_body = title_m.group(2).strip()
            if raw_body:
                with self.lock:
                    self.pending_action = {
                        "type": "confirm_capture_note",
                        "content": raw_body,
                        "title": note_title,
                    }
                return {
                    "is_task": True,
                    "task_type": "clarify",
                    "details": {
                        "type": "clarify",
                        "confirm_kind": "note_save",
                        "title": note_title or self.notes_rem._derive_title(raw_body),
                        "message": f"Save note '{note_title or self.notes_rem._derive_title(raw_body)}'?",
                    },
                    "feedback": f"Save note '{note_title or self.notes_rem._derive_title(raw_body)}'? Reply yes to save or no to cancel.",
                }

        # 4. Read Notes (All or Today's) & Clear Notes (with confirmation!)
        if any(k in p_lower for k in ["today's notes", "todays notes", "notes from today", "notes today", "read my notes", "what are my notes", "show my notes", "check my notes", "list my notes", "recent notes", "open my notes"]):
            today_only = "today" in p_lower
            notes, msg = self.notes_rem.read_notes(today_only=today_only)
            return {
                "is_task": True,
                "task_type": "read_notes",
                "details": {"type": "read_notes", "notes": notes, "today_only": today_only, "notes_dir": self.notes_rem.notes_dir},
                "feedback": msg
            }

        if any(k in p_lower for k in ["clear notes", "clear my notes", "delete my notes", "delete all notes", "erase notes"]):
            notes, _ = self.notes_rem.read_notes()
            if not notes:
                return {"is_task": True, "task_type": "clear_notes", "details": {"type": "clear_notes"}, "feedback": "Notes are already empty."}
            with self.lock:
                self.pending_action = {"type": "confirm_clear_notes", "count": len(notes)}
            return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": f"Delete {len(notes)} note{'s' if len(notes) != 1 else ''}?"}

        # 5. Scheduled Reminders
        if re.search(r'^\s*(?:open|launch)\s+(?:the\s+)?(?:reminders?\s+app|to\s*do|microsoft\s+to\s*do)\s*$', p_lower):
            res = self.device.open_target("microsoft to do")
            return {"is_task": True, "task_type": res.get("type", "open_app"), "details": res, "feedback": res["feedback"]}

        if re.search(r'^\s*(?:set\s+(?:a\s+)?reminder|create\s+(?:a\s+)?reminder|add\s+(?:a\s+)?reminder|new\s+reminder|remind\s+me)\s*$', p_lower):
            with self.lock:
                self.pending_action = {"type": "capture_reminder_full"}
            return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": "What should I remind you about, and when?"}

        if re.search(r'\b(?:remind me|set\s+(?:a\s+)?reminder|create\s+(?:a\s+)?reminder|add\s+(?:a\s+)?reminder)\b', p_lower):
            norm_rem = re.sub(r'^(?:please\s+)?(?:set|create|add)\s+(?:a\s+)?reminder\s*(?:to|for|about|:)?\s*', 'remind me ', p_clean, flags=re.IGNORECASE)
            rem_res = self.notes_rem.schedule_reminder(norm_rem)
            if rem_res.get("task_type") == "clarify":
                with self.lock:
                    self.pending_action = rem_res["details"]
            return rem_res

        m_rem_done = re.search(r'\b(?:complete|finish|mark\s+done|dismiss|check\s+off)\s+(?:the\s+|my\s+)?reminder\s*(.+)?', p_lower)
        if m_rem_done:
            q_rem = (m_rem_done.group(1) or "").strip(" .?!")
            res = self.notes_rem.complete_reminder(q_rem)
            return {"is_task": True, "task_type": "reminder_action", "details": {"type": "reminder_action", **res}, "feedback": res["feedback"]}

        if any(k in p_lower for k in ["clear reminders", "clear my reminders", "delete all reminders"]):
            rems, _ = self.notes_rem.list_reminders()
            if not rems:
                return {"is_task": True, "task_type": "reminder_action", "details": {"type": "reminder_action"}, "feedback": "No pending reminders to clear."}
            with self.lock:
                self.pending_action = {"type": "confirm_clear_reminders", "count": len(rems)}
            return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": f"Clear {len(rems)} reminder{'s' if len(rems) != 1 else ''}?"}

        if any(k in p_lower for k in ["my reminders", "pending reminders", "what reminders", "show reminders", "check reminders", "list reminders"]):
            rems, msg = self.notes_rem.list_reminders()
            return {"is_task": True, "task_type": "reminders_list", "details": {"type": "reminders_list", "reminders": rems}, "feedback": msg}

        # 5b. Alarms & Local Windows Clock
        if re.search(r'^\s*(?:open|launch)\s+(?:the\s+)?(?:windows\s+)?(?:clock|alarms?(?:\s+app)?|timers?\s+app)\s*$', p_lower):
            res = self.device.open_target("clock")
            return {"is_task": True, "task_type": res.get("type", "open_app"), "details": res, "feedback": res["feedback"]}

        if any(k in p_lower for k in ["clear alarms", "clear my alarms", "delete all alarms"]):
            alarms, _ = self.alarms.list_alarms()
            if not alarms:
                return {"is_task": True, "task_type": "alarm_action", "details": {"type": "alarm_action"}, "feedback": "No alarms to clear."}
            with self.lock:
                self.pending_action = {"type": "confirm_clear_alarms", "count": len(alarms)}
            return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": f"Delete {len(alarms)} alarm{'s' if len(alarms) != 1 else ''}?"}

        m_alm_del = re.search(r'\b(?:delete|cancel|remove|turn\s+off|disable)\s+(?:the\s+|my\s+)?alarm\s*(.*)$', p_lower)
        if m_alm_del:
            q_alm = m_alm_del.group(1).strip(" .?!")
            alarms, _ = self.alarms.list_alarms()
            if not q_alm and len(alarms) == 1:
                q_alm = alarms[0]["id"]
            res = self.alarms.delete_alarm(q_alm) if "turn off" not in p_lower and "disable" not in p_lower else (
                self.alarms.toggle_alarm(alarms[0]["id"], enabled=False) if alarms else {"status": "error", "feedback": "No alarms set."}
            )
            return {"is_task": True, "task_type": "alarm_action", "details": {"type": "alarm_action", **res}, "feedback": res["feedback"]}

        if re.search(r'^\s*(?:snooze(?:\s+alarm)?)\s*$', p_lower):
            alarms, _ = self.alarms.list_alarms()
            if alarms:
                res = self.alarms.snooze_alarm(alarms[0]["id"], 10)
                return {"is_task": True, "task_type": "alarm_action", "details": {"type": "alarm_action", **res}, "feedback": res["feedback"]}
            return {"is_task": True, "task_type": "alarm_action", "details": {"type": "alarm_action"}, "feedback": "No alarm to snooze."}

        if any(k in p_lower for k in ["my alarms", "list alarms", "show alarms", "what alarms", "check alarms", "active alarms"]):
            alarms, msg = self.alarms.list_alarms()
            return {"is_task": True, "task_type": "alarms_list", "details": {"type": "alarms_list", "alarms": alarms}, "feedback": msg}

        if re.search(r'^\s*(?:set\s+(?:an\s+)?alarm|create\s+(?:an\s+)?alarm|add\s+(?:an\s+)?alarm|new\s+alarm|wake\s+me\s+up)\s*$', p_lower):
            with self.lock:
                self.pending_action = {"type": "alarm_time", "raw_prompt": ""}
            return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": "What time should I set the alarm for?"}

        if re.search(r'\b(?:set\s+(?:an\s+)?alarm|create\s+(?:an\s+)?alarm|add\s+(?:an\s+)?alarm|wake\s+me\s+up)\b', p_lower) or re.search(r'^alarm\s+(?:for|at)\s+', p_lower):
            alm_res = self.alarms.set_alarm(p_clean)
            if alm_res.get("task_type") == "clarify":
                with self.lock:
                    self.pending_action = alm_res["details"]
            return alm_res

        # 6. Multi-Step Work: "Get me ready for the three o'clock" / "Prep for next meeting"
        if re.search(r'\b(get me ready for|prep(?:are)?(?: me)? for)\b', p_lower):
            return self._run_meeting_prep(p_clean)

        # 7. Proactive Morning Brief on demand
        if any(k in p_lower for k in ["morning brief", "daily brief", "brief me", "start my day"]):
            return self.build_morning_brief(mark_sent=True)

        # 8. Scheduling / Calendar
        if re.search(r'^\s*(?:open|launch)\s+(?:the\s+|my\s+)?(?:windows\s+|outlook\s+)?calendar(?:\s+app)?\s*$', p_lower):
            res = self.device.open_target("calendar")
            return {"is_task": True, "task_type": res.get("type", "open_app"), "details": res, "feedback": res["feedback"]}

        if any(k in p_lower for k in ["what's next", "whats next", "next meeting", "next event", "how long until"]):
            ev, msg = self.calendar.whats_next()
            return {"is_task": True, "task_type": "calendar_view", "details": {"type": "calendar_view", "events": [ev] if ev else [], "mode": "next"}, "feedback": msg}

        if any(k in p_lower for k in ["today's calendar", "todays calendar", "on my calendar", "my schedule", "read calendar", "check calendar", "show calendar", "what meetings", "list calendar", "my calendar"]):
            evs, msg = self.calendar.read_today_speech()
            all_evs = self.calendar.list_events("all")
            return {"is_task": True, "task_type": "calendar_view", "details": {"type": "calendar_view", "events": evs or all_evs[:6], "mode": "today"}, "feedback": msg}

        m_cal_del = re.search(r'\b(?:cancel|delete|remove)\s+(?:the\s+|my\s+)?(?:meeting|event|appointment)\s*(.+)?', p_lower)
        if m_cal_del:
            q_cal = (m_cal_del.group(1) or "").strip(" .?!")
            res = self.calendar.delete_event(q_cal)
            return {"is_task": True, "task_type": "calendar_action", "details": {"type": "calendar_action", **res}, "feedback": res["feedback"]}

        if re.search(r'^(?:move|reschedule)\s+', p_lower) and any(w in p_lower for w in ["meeting", "event", "sync", "call", "o'clock", "pm", "am", "tomorrow", "today", "thursday", "monday", "tuesday", "wednesday", "friday"]):
            mv = self.calendar.move_event(p_clean)
            if mv.get("conflict"):
                with self.lock:
                    self.pending_action = {"type": "confirm_calendar_move", "move": mv}
            return {"is_task": True, "task_type": "calendar_action", "details": {"type": "calendar_action", **mv}, "feedback": mv["feedback"]}

        if re.search(r'\b(schedule|book|add to calendar|create event|set up a meeting|set calendar|set a calendar|am i free)\b', p_lower):
            return self._handle_schedule_request(p_clean, p_lower)

        # 9. Communication (Draft / Reply)
        send_email_command = re.match(
            r'^\s*(?:please\s+)?(?:send|compose|write)\s+(?:an?\s+)?email\b',
            p_clean,
            re.IGNORECASE,
        )
        if send_email_command:
            recipient_match = re.search(
                r'\bto\s+([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+|[A-Z][a-z]+)',
                p_clean,
                re.IGNORECASE,
            )
            message_match = re.search(
                r'\b(?:saying|that|body|message|about|subject|regarding)\s+\S',
                p_clean,
                re.IGNORECASE,
            )
            if not recipient_match:
                with self.lock:
                    self.pending_action = {"type": "email_compose_recipient", "user_name": user_name}
                return {
                    "is_task": True,
                    "task_type": "clarify",
                    "details": {"type": "clarify"},
                    "feedback": "Who should I email?",
                }
            if not message_match:
                with self.lock:
                    self.pending_action = {
                        "type": "email_compose_body",
                        "recipient": recipient_match.group(1),
                        "user_name": user_name,
                    }
                return {
                    "is_task": True,
                    "task_type": "clarify",
                    "details": {"type": "clarify"},
                    "feedback": "What should the email say?",
                }
            return self.comms.start_or_reply_draft(p_clean, user_name)

        if any(k in p_lower for k in ["draft email", "draft an email", "compose email", "email to", "mail to", "reply to", "respond to"]):
            return self.comms.start_or_reply_draft(p_clean, user_name)

        document_command = re.match(
            r'^(?:ask|search)\s+(?:my\s+)?(?:files|documents|pdfs?|word\s+(?:docs?|documents?)|text\s+files?)\b',
            p_clean,
            re.IGNORECASE,
        )
        document_reference = re.search(
            r'\b(?:my|this|that|these|the|the attached)\s+(?:files|documents?|pdfs?|word\s+(?:docs?|documents?)|text\s+files?)\b'
            r'|\b(?:in|from|inside|within)\s+(?:the\s+)?(?:files|documents?|pdfs?|word\s+(?:docs?|documents?)|text\s+files?)\b',
            p_lower,
        )
        if document_command or (
            document_reference
            and re.match(r'^(?:what|who|when|where|why|how|summari[sz]e|explain|read|answer)\b', p_lower)
        ):
            question = p_clean
            if document_command:
                question = p_clean[document_command.end():].strip(" :,-")
                question = re.sub(r'^(?:about|for|to)\s+', '', question, flags=re.IGNORECASE)
            if not question:
                return {
                    "is_task": True,
                    "task_type": "clarify",
                    "details": {"type": "clarify"},
                    "feedback": "What would you like to know about your local documents?",
                }
            try:
                result = self.document_search.ask(question)
            except DocumentSearchError as exc:
                return {
                    "is_task": True,
                    "task_type": "document_search_error",
                    "details": {"type": "document_search_error", "message": str(exc)},
                    "feedback": str(exc),
                }
            return {
                "is_task": True,
                "task_type": "document_answer",
                "details": result,
                "feedback": result["answer"],
            }

        m_file_delete = re.search(r'^\s*(?:please\s+)?(?:delete|remove|trash)\s+(?:the\s+)?file\s+(.+?)\s*$', p_clean, re.IGNORECASE)
        if m_file_delete:
            res = self.device.find_files(m_file_delete.group(1).strip())
            files = res.get("files", [])
            if len(files) == 1:
                target = files[0]
                with self.lock:
                    self.pending_action = {"type": "confirm_file_delete", "path": target["path"], "name": target["name"]}
                details = {
                    "type": "clarify",
                    "confirm_kind": "file_delete",
                    "name": target["name"],
                    "message": f"Move {target['name']} to the Recycle Bin?",
                }
                return {"is_task": True, "task_type": "clarify", "details": details, "feedback": f"Move {target['name']} to the Recycle Bin? Confirm or cancel."}
            return {"is_task": True, "task_type": "file_search", "details": res, "feedback": res["feedback"]}

        m_file_move = re.search(r'^\s*move\s+(?:the\s+)?file\s+(.+?)\s+to\s+(.+?)\s*[.!?]*$', p_clean, re.IGNORECASE)
        if m_file_move:
            res = self.device.find_files(m_file_move.group(1).strip())
            files = res.get("files", [])
            if len(files) == 1:
                destination = m_file_move.group(2).strip()
                preview = self.device.move_file(files[0]["path"], destination)
                if preview.get("needs_confirm"):
                    with self.lock:
                        self.pending_action = {
                            "type": "confirm_file_move",
                            "path": files[0]["path"],
                            "destination": destination,
                        }
                    details = {
                        "type": "clarify",
                        "confirm_kind": "file_move",
                        "name": files[0]["name"],
                        "destination": os.path.basename(preview["destination"]),
                        "message": f"Move {files[0]['name']} to {os.path.basename(preview['destination'])}?",
                    }
                    return {
                        "is_task": True,
                        "task_type": "clarify",
                        "details": details,
                        "feedback": f"Move {files[0]['name']} to {details['destination']}? Reply yes to move or no to cancel.",
                    }
                return {"is_task": True, "task_type": "file_action", "details": preview, "feedback": preview["feedback"]}
            return {"is_task": True, "task_type": "file_search", "details": res, "feedback": res["feedback"]}

        m_file_open = re.search(r'^\s*(?:please\s+)?(?:open|launch)\s+(?:the\s+)?file\s+(.+?)\s*$', p_clean, re.IGNORECASE)
        if m_file_open:
            res = self.device.find_files(m_file_open.group(1).strip())
            files = res.get("files", [])
            if len(files) == 1:
                opened = self.device.open_file_by_path(files[0]["path"])
                return {"is_task": True, "task_type": "file_action", "details": opened, "feedback": opened["feedback"]}
            return {"is_task": True, "task_type": "file_search", "details": res, "feedback": res["feedback"]}

        # 10. File Finder by description
        if re.search(r'\b(find|locate)\s+(?:the\s+|my\s+)?(?:file|doc|document|spreadsheet|script|pdf|notes?)\b', p_lower) or re.search(r'^find\s+(?!out\b)([a-zA-Z0-9_\-\.\s]+)$', p_lower):
            desc = re.sub(r'^(?:find|locate)\s+(?:the\s+|my\s+)?', '', p_clean, flags=re.IGNORECASE).strip()
            res = self.device.find_files(desc)
            return {"is_task": True, "task_type": "file_search", "details": res, "feedback": res["feedback"]}

        # 10b. Recent Files & Downloads (from Jarvis OS backend)
        m_rec = re.search(r'\b(?:recent|latest)\s+(?:files|downloads|documents)\b', p_lower)
        if m_rec:
            folder = os.path.join(os.path.expanduser("~"), "Documents") if "document" in p_lower else os.path.join(os.path.expanduser("~"), "Downloads")
            res = self.device.get_recent_files(folder=folder)
            return {"is_task": True, "task_type": "file_search", "details": res, "feedback": res["feedback"]}

        # 11. System Telemetry (CPU/RAM/Disk/Battery), Processes, Power Actions, Saved Scripts & Optional Read-Only PowerShell
        if re.search(r'\b(cpu usage|cpu load|processor load|ram usage|memory usage|disk usage|disk space|free space|storage space|check disk|check storage|check cpu|check ram|battery|charging|battery level|battery status|system status|system stats|hardware status|pc stats)\b', p_lower):
            st = self.device.get_system_telemetry()
            if st.get("error"):
                return {"is_task": True, "task_type": "system_status", "details": st, "feedback": "Couldn't read system telemetry."}
            parts = []
            if "cpu" in p_lower or "system" in p_lower or "hardware" in p_lower or "pc stats" in p_lower:
                parts.append(f"CPU {st['cpu']}%")
            if "ram" in p_lower or "memory" in p_lower or "system" in p_lower or "hardware" in p_lower or "pc stats" in p_lower:
                parts.append(f"RAM {st['ram']}% ({st['ram_used_gb']}/{st['ram_total_gb']} GB)")
            if "disk" in p_lower or "storage" in p_lower or "space" in p_lower or "system" in p_lower or "hardware" in p_lower or "pc stats" in p_lower:
                parts.append(f"Disk {st['disk_drive']} {st['disk']}% used ({st['disk_free_gb']} GB free)")
            if "battery" in p_lower or "charging" in p_lower or "system" in p_lower or "hardware" in p_lower or "pc stats" in p_lower:
                if st.get("battery") is not None:
                    parts.append(f"Battery {st['battery']}% ({'charging' if st.get('charging') else 'on battery'})")
                elif "battery" in p_lower:
                    parts.append("AC power (no battery)")
            fb = ", ".join(parts) + "." if parts else f"CPU {st['cpu']}%, RAM {st['ram']}%, Disk {st['disk']}%."
            return {"is_task": True, "task_type": "system_status", "details": st, "feedback": fb}

        m_kill_proc = re.search(r'^(?:please\s+|can you\s+)?(?:kill|end|terminate)\s+(?:the\s+)?process\s+([a-zA-Z0-9_.\-\s]+)$', p_lower)
        if m_kill_proc:
            kres = self.device.kill_process(m_kill_proc.group(1).strip())
            return {"is_task": True, "task_type": "close_app", "details": kres, "feedback": kres["feedback"]}

        m_close_app = re.search(r'^\s*(?:please\s+|can you\s+|could you\s+)?(?:close|quit|exit|terminate|kill|shut\s+down)\s+(?:the\s+)?(.+?)\s*$', p_clean, re.IGNORECASE)
        if m_close_app:
            target = re.sub(r'\b(?:please|now|for me)\b', '', m_close_app.group(1), flags=re.IGNORECASE).strip()
            target = re.sub(r'\s+(?:app|application|program)$', '', target, flags=re.IGNORECASE)
            if not re.match(r'^(?:(?:the|my)\s+)?(?:pc|computer|laptop|system|workstation)\b', target, re.IGNORECASE):
                cres = self.device.close_allowlisted_app(target)
                return {"is_task": True, "task_type": "close_app", "details": cres, "feedback": cres["feedback"]}

        if any(k in p_lower for k in ["what apps are running", "running apps", "running processes", "active processes", "active tasks", "process list", "check processes", "top processes", "top cpu processes", "ram usage per app", "active applications"]):
            sort_by = "cpu" if "cpu" in p_lower else "ram"
            pm = self.device.get_processes(limit=10, sort_by=sort_by)
            return {"is_task": True, "task_type": "process_matrix", "details": pm, "feedback": f"Showing top {len(pm.get('processes', []))} running processes by {sort_by.upper()}."}

        if re.search(r'\b(cancel shutdown|abort shutdown|cancel restart|abort restart|stop shutdown|stop restart)\b', p_lower):
            pres = self.device.system_power("cancel", confirmed=True)
            return {"is_task": True, "task_type": "security_action", "details": pres, "feedback": pres["feedback"]}

        if re.search(r'^(?:please\s+|can you\s+)?lock(?:\s+(?:the\s+|my\s+)?(?:pc|computer|laptop|screen|workstation|system))?$', p_lower):
            pres = self.device.system_power("lock", confirmed=True)
            return {"is_task": True, "task_type": "security_action", "details": pres, "feedback": pres["feedback"]}

        if re.search(r'^(?:please\s+|can you\s+)?(?:sleep|put\s+(?:the\s+|my\s+)?(?:pc|computer|laptop)\s+to\s+sleep)(?:\s+(?:pc|computer|laptop))?$', p_lower):
            pres = self.device.system_power("sleep", confirmed=True)
            return {"is_task": True, "task_type": "security_action", "details": pres, "feedback": pres["feedback"]}

        m_pwr = re.search(r'^(?:please\s+|can you\s+)?(shut\s*down|shutdown|restart|reboot)(?:\s+(?:the\s+|my\s+)?(?:pc|computer|laptop|system))?(?:\s+in\s+(\d+)\s*(seconds?|secs?|minutes?|mins?))?$', p_lower)
        if m_pwr:
            act = "restart" if m_pwr.group(1) in ("restart", "reboot") else "shutdown"
            delay_s = 15
            if m_pwr.group(2):
                val = int(m_pwr.group(2))
                unit = (m_pwr.group(3) or "sec").lower()
                delay_s = max(5, val * 60 if unit.startswith("min") else val)
            pres = self.device.system_power(act, delay_seconds=delay_s, confirmed=False)
            if pres.get("needs_confirm"):
                with self.lock:
                    self.pending_action = {"type": "confirm_power", "action": act, "delay_seconds": delay_s}
            return {"is_task": True, "task_type": pres.get("type", "clarify"), "details": pres, "feedback": pres["feedback"]}

        if re.search(r'\b(enable|turn on|activate)\s+(?:optional\s+)?(?:read[\-\s]?only\s+)?powershell\b', p_lower):
            ps_res = self.device.set_readonly_ps_enabled(True)
            return {"is_task": True, "task_type": "shell_exec", "details": ps_res, "feedback": ps_res["feedback"]}

        if re.search(r'\b(disable|turn off|deactivate)\s+(?:optional\s+)?(?:read[\-\s]?only\s+)?powershell\b', p_lower):
            ps_res = self.device.set_readonly_ps_enabled(False)
            return {"is_task": True, "task_type": "shell_exec", "details": ps_res, "feedback": ps_res["feedback"]}

        m_ps = re.search(r'^(?:please\s+)?(?:run\s+)?(?:read[\-\s]?only\s+)?(?:powershell|ps)\s*[:\-]?\s+(.+)$', p_clean, re.IGNORECASE)
        if m_ps and not re.search(r'^(?:open|launch|start)\s+', p_lower):
            ps_cmd = m_ps.group(1).strip()
            ps_res = self.device.run_readonly_powershell(ps_cmd)
            return {"is_task": True, "task_type": "shell_exec", "details": ps_res, "feedback": ps_res["feedback"]}

        if any(k in p_lower for k in ["list scripts", "saved scripts", "what scripts"]):
            scripts = self.device.list_scripts()
            names = ", ".join([s["display_name"] for s in scripts]) or "none"
            return {"is_task": True, "task_type": "shell_exec", "details": {"type": "shell_exec", "cmd": "list scripts", "exit_code": 0, "output": names}, "feedback": f"Saved scripts: {names}."}

        m_script = re.search(r'\brun\s+(?:saved\s+)?(?:the\s+|my\s+)?([a-zA-Z0-9_\-\.]+)\s+script\b|\brun\s+script\s+([a-zA-Z0-9_\-\.\s]+)', p_lower)
        if m_script:
            sname = (m_script.group(1) or m_script.group(2)).strip()
            sres = self.device.run_saved_script(sname, confirmed=False)
            if sres.get("needs_confirm"):
                with self.lock:
                    self.pending_action = {"type": "confirm_script", "script_name": sname}
            return {"is_task": True, "task_type": sres.get("type", "shell_exec"), "details": sres, "feedback": sres["feedback"]}

        # 12. Deterministic Windows Volume & Screen Brightness Control
        vol_res = self.device.handle_volume_command(p_clean)
        if vol_res:
            return {"is_task": True, "task_type": "volume_control", "details": vol_res, "feedback": vol_res["feedback"]}

        bri_res = self.device.handle_brightness_command(p_clean)
        if bri_res:
            return {"is_task": True, "task_type": "brightness_control", "details": bri_res, "feedback": bri_res["feedback"]}

        # 13. Flexible App / Folder / Site Launcher (handles "can you open X please", trailing punctuation)
        m_open = re.search(r'(?:^|\b)(?:can you |please |could you )?(?:open|launch|start)\s+(?:up\s+)?(.+)$', p_lower)
        if m_open and not any(k in p_lower for k in ["open url", "open link"]) and not re.search(r'\byoutube\b.*\b(?:play|search|listen)\b', p_lower):
            target = re.sub(r'\b(please|now|for me)\b', '', m_open.group(1)).strip(" .!?")
            res = self.device.open_allowlisted_target(target)
            return {"is_task": True, "task_type": res.get("type", "open_app"), "details": res, "feedback": res["feedback"]}

        # 14. Summarization (URL or long text)
        if re.search(r'^(?:summarize|summarise|tldr|tl;dr|give me the gist of)\s+(.+)', p_lower, re.DOTALL):
            target = re.sub(r'^(?:summarize|summarise|tldr|tl;dr|give me the gist of)\s+', '', p_clean, flags=re.IGNORECASE).strip()
            sres = self.web.summarize(target)
            return {"is_task": True, "task_type": "summary", "details": sres, "feedback": sres["feedback"]}

        # 15. Live Web Search & Spoken Synthesis (answers in speech, NOT just opening a URL!)
        m_search = re.search(r'^(?:search(?:\s+the)?\s+web\s+for|search\s+for|google(?:\s+for)?|look\s+up|find\s+out(?:\s+about)?)\s+(.+)', p_lower)
        if m_search:
            q = re.sub(r'^(?:search(?:\s+the)?\s+web\s+for|search\s+for|google(?:\s+for)?|look\s+up|find\s+out(?:\s+about)?)\s+', '', p_clean, flags=re.IGNORECASE).strip()
            wres = self.web.search(q)
            return {"is_task": True, "task_type": "web_answer", "details": wres, "feedback": wres["feedback"]}

        # 16. Deep Personal Memory Recall (two weeks ago / topic / last turn)
        mem_ret = self.memory.retrieve_relevant(p_clean)
        if mem_ret.get("is_recency_query") and mem_ret.get("recency_answer"):
            return {
                "is_task": True,
                "task_type": "memory_recall",
                "details": {"type": "memory_recall", "subtype": "recent_chat", "recent_turn": mem_ret.get("recent_turn")},
                "feedback": mem_ret["recency_answer"]
            }

        if any(k in p_lower for k in ["two weeks ago", "2 weeks ago", "last week", "what did i ask", "what did we discuss", "what did i say about", "what do you know about my"]) and (mem_ret.get("matched_facts") or mem_ret.get("matched_chats")):
            parts = []
            if mem_ret.get("matched_facts"):
                parts.append(mem_ret["matched_facts"][0]["text"])
            if mem_ret.get("matched_chats"):
                c = mem_ret["matched_chats"][0]
                parts.append(f"On {c.get('time', '')[:10]} you said '{c.get('user')}' and I replied '{c.get('assistant', '')}'.")
            return {
                "is_task": True,
                "task_type": "memory_recall",
                "details": {"type": "memory_recall", "subtype": "topic_chat", "matched_chat": mem_ret["matched_chats"][0] if mem_ret.get("matched_chats") else None},
                "feedback": "Here's what I know: " + " ".join(parts)
            }

        # 17. Delegate remaining existing hardware/system/media/weather/screenshot/timer/news/security to legacy engine
        if self.legacy_engine:
            leg = self.legacy_engine.analyze_and_execute(p_clean, user_name)
            if leg.get("is_task"):
                # Do NOT auto-launch mailto if email hit legacy path accidentally
                if leg.get("details", {}).get("awaiting") == "weather_city":
                    with self.lock:
                        self.pending_action = {"type": "weather_city"}
                leg["feedback"] = sanitize_reply(leg.get("feedback", ""))
                return leg

        # 18. Fresh / Current Events / Officeholder / Geography / Travel Web Routing (prevents outdated 2024 LLM weights from guessing)
        is_personal_loc = any(k in p_lower for k in ["my file", "my folder", "my phone", "my keys", "my wallet"])
        is_travel_q = bool(re.search(r'\b(how do i go to|how to go to|how to reach|directions to|route to|find trains|trains to|trains from|buses to|flights to)\b', p_lower))
        if re.search(r'\b(right now|currently|today|latest news on|current price|stock price|who won|score of|exchange rate|release date of|president of|prime minister of|chief minister of|ceo of|governor of|who is the current)\b', p_lower) or is_travel_q or (re.search(r'^(?:where is|where are)\s+', p_lower) and not is_personal_loc):
            wres = self.web.search(p_clean)
            if wres.get("status") == "ok":
                return {"is_task": True, "task_type": "web_answer", "details": wres, "feedback": wres["feedback"]}
            if is_travel_q:
                dest_m = re.search(r'\b(?:to|for|reach)\s+([a-zA-Z0-9\s,.\-]+)', p_clean, re.IGNORECASE)
                dest = dest_m.group(1).strip() if dest_m else p_clean
                maps_url = f"https://www.google.com/maps/search/?api=1&query={urllib.parse.quote(dest)}"
                return {
                    "is_task": True,
                    "task_type": "web_search",
                    "details": {"type": "web_search", "query": p_clean, "url": maps_url},
                    "feedback": f"I couldn't pull live transit listings right now, so I prepared a route search link for {dest}."
                }

        # Otherwise let Conversational Brain (Model 1) handle with personal memory + topic resurfacing
        resurface = self.notes_rem.resurface_for_topic(p_clean)
        return {"is_task": False, "resurface_hint": resurface, "clean_prompt": p_clean}

    def _handle_pending(self, pending: Dict[str, Any], p_clean: str, p_lower: str) -> Optional[Dict[str, Any]]:
        low = p_lower.rstrip(".!?")
        yes_words = {"yes", "yeah", "yep", "confirm", "do it", "go ahead", "book anyway", "move anyway", "ok", "okay", "sure"}
        no_words = {"no", "nope", "cancel", "abort", "never mind", "skip", "don't"}

        ptype = pending.get("type")

        if ptype == "capture_note_content":
            with self.lock:
                self.pending_action = None
            if low in no_words:
                return {"is_task": True, "task_type": "cancelled", "details": {"type": "cancelled"}, "feedback": "Note cancelled."}
            title = self.notes_rem._derive_title(p_clean)
            with self.lock:
                self.pending_action = {"type": "confirm_capture_note", "content": p_clean, "title": None}
            return {
                "is_task": True,
                "task_type": "clarify",
                "details": {"type": "clarify", "confirm_kind": "note_save", "title": title, "message": f"Save note '{title}'?"},
                "feedback": f"Save note '{title}'? Reply yes to save or no to cancel.",
            }

        if ptype == "capture_journal_content":
            with self.lock:
                self.pending_action = None
            if low in no_words:
                return {"is_task": True, "task_type": "cancelled", "details": {"type": "cancelled"}, "feedback": "Journal entry cancelled."}
            with self.lock:
                self.pending_action = {"type": "confirm_capture_journal", "content": p_clean}
            return {
                "is_task": True,
                "task_type": "clarify",
                "details": {
                    "type": "clarify",
                    "confirm_kind": "journal_save",
                    "message": f"Add this journal entry: {p_clean[:100]}?",
                },
                "feedback": "Add this to today's journal? Reply yes to save or no to cancel.",
            }

        if ptype == "search_files_query":
            with self.lock:
                self.pending_action = None
            if low in no_words:
                return {"is_task": True, "task_type": "cancelled", "details": {"type": "cancelled"}, "feedback": "File search cancelled."}
            file_results = self.device.find_files(p_clean)
            return {"is_task": True, "task_type": "file_search", "details": file_results, "feedback": file_results["feedback"]}

        if ptype == "email_compose_recipient":
            with self.lock:
                self.pending_action = None
            if low in no_words:
                return {"is_task": True, "task_type": "email_cancelled", "details": {"type": "email_cancelled"}, "feedback": "Email draft cancelled."}
            with self.lock:
                self.pending_action = {
                    "type": "email_compose_body",
                    "recipient": p_clean,
                    "user_name": pending.get("user_name"),
                }
            return {
                "is_task": True,
                "task_type": "clarify",
                "details": {"type": "clarify"},
                "feedback": "What should the email say?",
            }

        if ptype == "email_compose_body":
            with self.lock:
                self.pending_action = None
            if low in no_words:
                return {"is_task": True, "task_type": "email_cancelled", "details": {"type": "email_cancelled"}, "feedback": "Email draft cancelled."}
            email_prompt = f"send email to {pending['recipient']} saying {p_clean}"
            return self.comms.start_or_reply_draft(email_prompt, pending.get("user_name"))

        if ptype == "search_notes_query":
            with self.lock:
                self.pending_action = None
            if low in no_words:
                return {"is_task": True, "task_type": "cancelled", "details": {"type": "cancelled"}, "feedback": "Search cancelled."}
            sres = self.notes_rem.search_notes(p_clean, kind=pending.get("kind"))
            return {"is_task": True, "task_type": "search_notes", "details": sres, "feedback": sres["feedback"]}

        if ptype == "weather_city":
            with self.lock:
                self.pending_action = None
            if low in no_words:
                return {"is_task": True, "task_type": "cancelled", "details": {"type": "cancelled"}, "feedback": "Cancelled."}
            # If user switched topic to a new command/question, fall through cleanly
            if len(p_clean.split()) <= 3 and not re.search(r'^(?:open|close|remember|remind|schedule|search|what|who|hi|hello)\b', low) and self.legacy_engine:
                wdata = self.legacy_engine._fetch_weather(p_clean)
                if wdata:
                    return {
                        "is_task": True,
                        "task_type": "weather",
                        "details": wdata,
                        "feedback": f"In {wdata['city']}, it's {wdata['temperature']}°C, {wdata['condition']}, {wdata['humidity']}% humidity."
                    }
                return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": f"Couldn't fetch live weather for {p_clean} right now."}
            return None

        if ptype == "capture_reminder_full":
            with self.lock:
                self.pending_action = None
            if low in no_words:
                return {"is_task": True, "task_type": "cancelled", "details": {"type": "cancelled"}, "feedback": "Reminder cancelled."}
            rem_res = self.notes_rem.schedule_reminder(f"remind me {p_clean}")
            if rem_res.get("task_type") == "clarify":
                with self.lock:
                    self.pending_action = rem_res["details"]
            return rem_res

        if ptype == "alarm_time":
            if low in no_words:
                with self.lock:
                    self.pending_action = None
                return {"is_task": True, "task_type": "cancelled", "details": {"type": "cancelled"}, "feedback": "Alarm cancelled."}
            combined = f"{pending.get('raw_prompt', '')} {p_clean}".strip()
            alm_res = self.alarms.set_alarm(combined)
            if alm_res.get("task_type") != "clarify":
                with self.lock:
                    self.pending_action = None
            return alm_res

        if ptype == "schedule_details":
            with self.lock:
                self.pending_action = None
            if low in no_words:
                return {"is_task": True, "task_type": "cancelled", "details": {"type": "cancelled"}, "feedback": "Scheduling cancelled."}
            return self._handle_schedule_request(f"schedule {p_clean}", f"schedule {p_lower}")

        if ptype == "reminder_time":
            if low in no_words:
                with self.lock:
                    self.pending_action = None
                return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": "Reminder cancelled."}
            combined = f"{pending.get('raw_prompt', '')} {p_clean}"
            if parse_natural_datetime(combined):
                with self.lock:
                    self.pending_action = None
                return self.notes_rem.schedule_reminder(combined)

        if low in no_words:
            with self.lock:
                self.pending_action = None
            return {"is_task": True, "task_type": "cancelled", "details": {"type": "cancelled"}, "feedback": "Cancelled."}

        if low in yes_words:
            with self.lock:
                self.pending_action = None
            if ptype == "confirm_clear_notes":
                self.notes_rem.clear_notes()
                return {"is_task": True, "task_type": "clear_notes", "details": {"type": "clear_notes"}, "feedback": "Cleared all notes."}
            if ptype == "confirm_capture_note":
                note_entry = self.notes_rem.capture_note(pending["content"], title=pending.get("title"))
                return {
                    "is_task": True,
                    "task_type": "note",
                    "details": note_entry,
                    "feedback": f"Saved note in {note_entry['filename']}.",
                }
            if ptype == "confirm_capture_journal":
                journal_entry = self.notes_rem.capture_journal(pending["content"])
                return {
                    "is_task": True,
                    "task_type": "journal",
                    "details": journal_entry,
                    "feedback": f"Added entry to today's journal ({journal_entry['filename']}).",
                }
            if ptype == "confirm_clear_reminders":
                self.notes_rem.clear_reminders()
                return {"is_task": True, "task_type": "reminder_action", "details": {"type": "reminder_action"}, "feedback": "Cleared all reminders."}
            if ptype == "confirm_clear_alarms":
                self.alarms.clear_alarms()
                return {"is_task": True, "task_type": "alarm_action", "details": {"type": "alarm_action"}, "feedback": "Cleared all alarms."}
            if ptype == "confirm_script":
                sres = self.device.run_saved_script(pending["script_name"], confirmed=True)
                return {"is_task": True, "task_type": sres.get("type", "shell_exec"), "details": sres, "feedback": sres["feedback"]}
            if ptype == "confirm_power":
                pres = self.device.system_power(pending["action"], delay_seconds=pending.get("delay_seconds", 15), confirmed=True)
                return {"is_task": True, "task_type": "security_action", "details": pres, "feedback": pres["feedback"]}
            if ptype == "confirm_file_delete":
                deleted = self.device.delete_file(pending["path"], confirmed=True)
                return {"is_task": True, "task_type": "file_action", "details": deleted, "feedback": deleted["feedback"]}
            if ptype == "confirm_file_move":
                moved = self.device.move_file(pending["path"], pending["destination"], confirmed=True)
                return {"is_task": True, "task_type": "file_action", "details": moved, "feedback": moved["feedback"]}
            if ptype == "confirm_calendar_create":
                prop = pending["proposed"]
                st = datetime.fromisoformat(prop["start"])
                res = self.calendar.create_event(prop["title"], st, prop.get("duration_mins", 30), prop.get("notes", ""), prop.get("doc_link", ""), force=True)
                return {"is_task": True, "task_type": "calendar_action", "details": {"type": "calendar_action", **res}, "feedback": res["feedback"]}
            if ptype == "confirm_calendar_move":
                mv = pending["move"]
                res = self.calendar.confirm_move(mv)
                return {"is_task": True, "task_type": "calendar_action", "details": {"type": "calendar_action", **res}, "feedback": res["feedback"]}

        # User ignored confirmation and moved on to a different command -> clear pending
        with self.lock:
            self.pending_action = None
        return None

    def _handle_schedule_request(self, p_clean: str, p_lower: str) -> Dict[str, Any]:
        parsed = parse_natural_datetime(p_clean)
        if not parsed:
            with self.lock:
                self.pending_action = {"type": "schedule_details"}
            return {"is_task": True, "task_type": "clarify", "details": {"type": "clarify"}, "feedback": "What event should I schedule, and for what day and time?"}
        start_dt, disp = parsed

        # Free/conflict query without creating
        if "am i free" in p_lower or "check conflict" in p_lower:
            from datetime import timedelta
            conflicts = self.calendar.find_conflicts(start_dt, start_dt + timedelta(minutes=30))
            if conflicts:
                c = conflicts[0]
                return {"is_task": True, "task_type": "calendar_view", "details": {"type": "calendar_view", "events": conflicts}, "feedback": f"Busy then: '{c['title']}'."}
            return {"is_task": True, "task_type": "calendar_view", "details": {"type": "calendar_view", "events": []}, "feedback": f"You're free on {disp}."}

        title = re.sub(r'^(?:please\s+)?(?:schedule|book|add to calendar|create event|set(?:\s+up)?\s+(?:a\s+|an\s+)?(?:calendar(?:\s+event)?|meeting))\s*(?:for|about|on|:)?\s*(?:a\s+|an\s+)?', '', p_clean, flags=re.IGNORECASE)
        title = re.sub(r'\b(?:tomorrow|today|tonight|next\s+\w+|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b', '', title, flags=re.IGNORECASE)
        title = re.sub(r'\b(?:at|for|on)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm|o\'clock)?\b', '', title, flags=re.IGNORECASE).strip(" .,-")
        if not title or len(title) < 2:
            title = "Meeting"

        res = self.calendar.create_event(title, start_dt)
        if res.get("conflict"):
            with self.lock:
                self.pending_action = {"type": "confirm_calendar_create", "proposed": res["proposed"]}
        return {"is_task": True, "task_type": "calendar_action", "details": {"type": "calendar_action", **res}, "feedback": res["feedback"]}

    def _run_meeting_prep(self, p_clean: str) -> Dict[str, Any]:
        """Multi-step workflow: pull calendar event, matching notes, open doc, draft 2-line agenda, report in 1 line."""
        ev = self.calendar.find_event_for_prep(p_clean)
        if not ev:
            return {
                "is_task": True,
                "task_type": "meeting_prep",
                "details": {"type": "meeting_prep", "status": "empty"},
                "feedback": "No matching meeting found on your calendar to prep for."
            }

        title = ev.get("title", "Meeting")
        try:
            t_disp = datetime.fromisoformat(ev["start"]).strftime("%I:%M %p").lstrip("0")
        except Exception:
            t_disp = "upcoming"

        # 1. Pull matching notes & reminders
        ev_kws = set(extract_keywords(title + " " + ev.get("notes", "")))
        notes, _ = self.notes_rem.read_notes()
        pulled_notes = [n for n in notes if ev_kws.intersection(set(n.get("keywords") or extract_keywords(n.get("content", ""))))]
        if not pulled_notes and notes:
            pulled_notes = notes[-2:]

        # 2. Locate or open doc / link
        doc_link = ev.get("doc_link", "")
        opened_doc = None
        if doc_link:
            if doc_link.startswith("http"):
                subprocess.Popen(f'cmd.exe /c start "" "{doc_link}"', shell=True)
                opened_doc = doc_link
            elif os.path.exists(doc_link):
                os.startfile(doc_link)
                opened_doc = os.path.basename(doc_link)

        if not opened_doc:
            fres = self.device.find_files(title)
            files = fres.get("files", [])
            if files:
                opened_doc = files[0]["name"]
                doc_link = files[0]["path"]
                try:
                    os.startfile(doc_link)
                except Exception:
                    pass

        # 3. Draft 2-line agenda
        notes_ctx = "; ".join([n.get("content", "") for n in pulled_notes[:3]]) or "No prior notes"
        agenda = call_local_llm_short(
            f"Meeting: {title}\nEvent notes: {ev.get('notes', '')}\nPulled notes: {notes_ctx}",
            "Write a tight 2-line agenda (two short numbered bullets). No intro text.",
            max_tokens=80,
            timeout=6.0
        )
        if not agenda:
            agenda = f"1. Review status and key blockers for {title}.\n2. Align on owners and next deadlines."

        details = {
            "type": "meeting_prep",
            "event": ev,
            "time_display": t_disp,
            "pulled_notes": pulled_notes[:3],
            "doc_name": opened_doc,
            "doc_link": doc_link,
            "agenda": agenda
        }

        doc_part = f"opened {opened_doc}" if opened_doc else "no doc attached"
        one_line = f"Ready for {t_disp} {title}: pulled {len(pulled_notes[:3])} note(s), {doc_part}, and drafted a 2-line agenda on screen."
        return {
            "is_task": True,
            "task_type": "meeting_prep",
            "details": details,
            "feedback": one_line
        }

    def build_morning_brief(self, mark_sent: bool = True) -> Dict[str, Any]:
        today_str = datetime.now().strftime("%Y-%m-%d")
        evs, cal_msg = self.calendar.read_today_speech()
        mem = self.memory.load()
        loc_fact = next((sf.get("value") for sf in mem.get("structured_facts", []) if sf.get("active", True) and sf.get("category") == "location"), None)
        weather = self.legacy_engine._fetch_weather(loc_fact) if (self.legacy_engine and loc_fact) else None
        if weather:
            w_str = f"{weather['temperature']}°C, {weather['condition']} in {weather['city']}"
        elif not loc_fact:
            w_str = "City not saved yet (tell me your city for local forecast)"
        else:
            w_str = f"Weather unavailable for {loc_fact}"

        rems, _ = self.notes_rem.list_reminders()
        top_decision = rems[0]["text"] + f" ({rems[0]['due_display']})" if rems else (
            f"Confirm prep for {evs[0]['title']}" if evs else "Nothing urgent needing a decision."
        )

        if mark_sent:
            st = self.proactive_state_store.load()
            st["last_brief_date"] = today_str
            self.proactive_state_store.save(st)

        speech = f"{cal_msg} Weather: {w_str}. Decision needed: {top_decision}."
        return {
            "is_task": True,
            "task_type": "morning_brief",
            "details": {
                "type": "morning_brief",
                "calendar": cal_msg,
                "events": evs,
                "weather": w_str,
                "decision": top_decision
            },
            "feedback": speech
        }

    def poll_proactive(self) -> Optional[Dict[str, Any]]:
        """Check for ONE non-nagging proactive item: due alarm, due reminder, 15-min nudge, or morning brief."""
        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        st = self.proactive_state_store.load()

        # 0. Due alarms take top priority (ring immediately!)
        due_alarms = self.alarms.check_due_alarms()
        if due_alarms:
            alm = due_alarms[0]
            return {
                "kind": "alarm_triggered",
                "feedback": f"Alarm ({alm['time_display']}): {alm['label']}.",
                "details": {**alm, "type": "alarm_triggered"}
            }

        # 0b. Reminders due right now
        due_rems = self.notes_rem.get_due_reminders()
        if due_rems:
            rem = due_rems[0]
            return {
                "kind": "reminder_due",
                "feedback": f"Reminder due now: {rem['text']}.",
                "details": {**rem, "type": "reminder_due"}
            }

        # 1. Lapsing reminder nudge takes next priority (said once, never nags)
        nudge = self.notes_rem.get_lapsing_nudge()
        if nudge:
            return {
                "kind": "reminder_nudge",
                "feedback": f"Reminder coming up ({nudge['due_display']}): {nudge['text']}.",
                "details": nudge
            }

        # 2. Morning brief once per morning if user has calendar items or reminders
        if 6 <= now.hour <= 11 and st.get("last_brief_date") != today_str:
            evs = self.calendar.list_events("today")
            rems, _ = self.notes_rem.list_reminders()
            if evs or rems:
                brief = self.build_morning_brief(mark_sent=True)
                return {"kind": "morning_brief", "feedback": brief["feedback"], "details": brief["details"]}

        return None
