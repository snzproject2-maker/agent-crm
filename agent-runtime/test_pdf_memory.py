import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pdf_memory import Document


class PageMemoryTests(unittest.TestCase):
    def test_existing_attachment_and_another_session(self):
        att = {'id': 8, 'filename': 'plan.pdf'}
        download = Mock(return_value=(b'%PDF-test', 'application/pdf'))
        with tempfile.TemporaryDirectory() as tmp, patch('pdf_memory.convert') as convert:
            convert.return_value = 'План   здания\f\fРазрез 2-2\f'.encode()
            for sid in (1, 1, 2):
                document = Document.load(Path(tmp), 'crm', sid, att, download)
                self.assertEqual(len(document.pages), 3)
                self.assertEqual(document.search('РАЗРЕЗ')[0]['page'], 3)
                self.assertEqual(document.read(2, 0, False)[0]['text'], '')
                self.assertIn('PDF стр. 3', document.overview(1000))
            self.assertEqual(download.call_count, 2)

    def test_long_page_read_to_end(self):
        document = Document(None, 'plan.pdf', ['а' * 5100])
        first, _ = document.read(1, 0, False)
        tail, _ = document.read(1, first['next_offset'], False)
        self.assertEqual(len(tail['text']), 100)
        self.assertIsNone(tail['next_offset'])
        with self.assertRaises(ValueError):
            document.read(2, 0, False)
