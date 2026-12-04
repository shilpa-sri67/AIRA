import threading
import unittest
from unittest.mock import Mock

from aira_orchestrator import AiraOrchestrator


class AiraOrchestratorActionTests(unittest.TestCase):
    def setUp(self):
        self.aira = AiraOrchestrator.__new__(AiraOrchestrator)
        self.aira.memory = Mock()
        self.aira.memory.correct_fact.return_value = None
        self.aira.comms = Mock()
        self.aira.comms.active_draft = None
        self.aira.notes_rem = Mock()
        self.aira.notes_rem._derive_title.return_value = "Call mom"
        self.aira.notes_rem.capture_note.return_value = {"filename": "call-mom.md"}
        self.aira.device = Mock()
        self.aira.lock = threading.Lock()
        self.aira.pending_action = None
        self.aira.legacy_engine = None

    def test_note_requires_confirmation_before_saving(self):
        proposed = self.aira.process("make a note that call mom about Friday")

        self.assertEqual(proposed["task_type"], "clarify")
        self.assertEqual(proposed["details"]["confirm_kind"], "note_save")
        self.aira.notes_rem.capture_note.assert_not_called()

        saved = self.aira.process("yes")

        self.aira.notes_rem.capture_note.assert_called_once_with(
            "call mom about Friday",
            title=None,
        )
        self.assertEqual(saved["task_type"], "note")

    def test_cancelling_note_does_not_save(self):
        self.aira.process("make a note that call mom")

        cancelled = self.aira.process("no")

        self.aira.notes_rem.capture_note.assert_not_called()
        self.assertEqual(cancelled["task_type"], "cancelled")

    def test_file_explorer_search_uses_local_allowed_file_finder(self):
        self.aira.device.find_files.return_value = {"files": [], "feedback": "No files found."}

        for prompt in (
            "search in File Explorer for budget",
            "search for a file named budget in File Explorer",
            "search for budget in File Explorer",
        ):
            with self.subTest(prompt=prompt):
                result = self.aira.process(prompt)
                self.assertEqual(result["task_type"], "file_search")
                self.assertEqual(self.aira.device.find_files.call_args.args[0], "budget")
        self.assertEqual(self.aira.device.find_files.call_count, 3)

    def test_file_move_waits_for_confirmation(self):
        path = r"C:\allowed\report.txt"
        self.aira.device.find_files.return_value = {
            "files": [{"path": path, "name": "report.txt"}],
            "feedback": "Found report.txt.",
        }
        self.aira.device.move_file.side_effect = [
            {"needs_confirm": True, "destination": r"C:\allowed\Desktop", "feedback": "Confirm move."},
            {"success": True, "feedback": "Moved report.txt."},
        ]

        proposed = self.aira.process("move file report to Desktop")

        self.assertEqual(proposed["details"]["confirm_kind"], "file_move")
        self.aira.device.move_file.assert_called_once_with(path, "Desktop")

        moved = self.aira.process("yes")

        self.aira.device.move_file.assert_called_with(path, "Desktop", confirmed=True)
        self.assertEqual(moved["task_type"], "file_action")

    def test_send_email_collects_missing_recipient_and_message(self):
        self.aira.comms.start_or_reply_draft.return_value = {
            "is_task": True,
            "task_type": "email",
            "details": {},
        }

        recipient_prompt = self.aira.process("send email")
        self.assertIn("Who should I email", recipient_prompt["feedback"])

        body_prompt = self.aira.process("alex@example.com")
        self.assertIn("What should the email say", body_prompt["feedback"])

        result = self.aira.process("Tell Alex I will be late.")

        self.aira.comms.start_or_reply_draft.assert_called_once_with(
            "send email to alex@example.com saying Tell Alex I will be late.",
            None,
        )
        self.assertEqual(result["task_type"], "email")


if __name__ == "__main__":
    unittest.main()
