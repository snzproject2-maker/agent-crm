import unittest
from types import SimpleNamespace

from structural_register import register, requested


class RegisterTests(unittest.TestCase):
    def test_values_come_from_document_and_keep_pdf_page(self):
        doc = SimpleNamespace(filename='Эскиз.pdf', pages=['Обложка',
            '4 Дом. План этажа\n8 Мастерская. Разрез\n'
            'Таблица 100 м² Наружные несущие стены: Камень толщиной 420 мм.\n'
            'Внутренние стены: Кладка толщиной 180 мм.'])
        result = register({3:doc})
        for text in ['420 мм» (PDF стр. 2)', '180 мм» (PDF стр. 2)', 'Дом —', 'Мастерская —',
                     'Схемы армирования и чертежи КЖ — выходные']:
            self.assertIn(text, result)
        self.assertNotIn('380 мм', result)

    def test_empty_scan_has_no_invented_properties(self):
        self.assertFalse(register({1: SimpleNamespace(filename='scan.pdf', pages=[''])}))
        self.assertTrue(requested('Выдай расчёт фундаментов'))
        self.assertFalse(requested('Привет'))
