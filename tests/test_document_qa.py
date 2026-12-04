import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from document_qa import DocumentSearchManager
from docx import Document


class DocumentSearchTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.allowed_dir = os.path.join(self.temp_dir.name, "allowed")
        self.outside_dir = os.path.join(self.temp_dir.name, "outside")
        os.makedirs(self.allowed_dir)
        os.makedirs(self.outside_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_questions_use_only_allowed_local_documents_and_return_citations(self):
        relevant_path = os.path.join(self.allowed_dir, "project-notes.txt")
        with open(relevant_path, "w", encoding="utf-8") as file:
            file.write("The project deadline is April 10.")
        with open(os.path.join(self.outside_dir, "private.txt"), "w", encoding="utf-8") as file:
            file.write("The private password is not relevant.")

        answerer = Mock(return_value="The project deadline is April 10.")
        search = DocumentSearchManager(
            self.temp_dir.name,
            lambda: [{"name": "Allowed", "path": self.allowed_dir}],
            answerer,
        )

        def fake_embeddings(texts, is_query=False):
            if is_query:
                return [[1.0, 0.0] for _ in texts]
            return [[1.0, 0.0] if "deadline" in text.lower() else [0.0, 1.0] for text in texts]

        with patch.object(search, "_embed_texts", side_effect=fake_embeddings):
            result = search.ask("When is the project deadline?")

        self.assertEqual(result["answer"], "The project deadline is April 10.")
        self.assertEqual(result["sources"][0]["name"], "project-notes.txt")
        self.assertEqual(result["sources"][0]["path"], relevant_path)
        answerer.assert_called_once()

    def test_extracts_pdf_pages_and_word_document_text(self):
        pdf_path = os.path.join(self.allowed_dir, "deadline.pdf")
        stream = b"BT /F1 12 Tf 72 720 Td (The project deadline is April 10.) Tj ET"
        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
        ]
        pdf = b"%PDF-1.4\n"
        offsets = [0]
        for number, content in enumerate(objects, start=1):
            offsets.append(len(pdf))
            pdf += f"{number} 0 obj\n".encode("ascii") + content + b"\nendobj\n"
        xref_offset = len(pdf)
        pdf += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
        pdf += b"0000000000 65535 f \n"
        pdf += b"".join(f"{offset:010d} 00000 n \n".encode("ascii") for offset in offsets[1:])
        pdf += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
        with open(pdf_path, "wb") as file:
            file.write(pdf)

        word_path = os.path.join(self.allowed_dir, "meeting.docx")
        document = Document()
        document.add_paragraph("The meeting moved to Friday.")
        document.save(word_path)

        pdf_blocks = DocumentSearchManager._extract_document(pdf_path)
        word_blocks = DocumentSearchManager._extract_document(word_path)
        self.assertIn(("page 1", "The project deadline is April 10."), pdf_blocks)
        self.assertIn(("document", "The meeting moved to Friday."), word_blocks)


if __name__ == "__main__":
    unittest.main()
