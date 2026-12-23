import unittest

from review_check import verify


class ReviewCheck(unittest.TestCase):
    spec = ("Участок, м² | 8560 | Решение № 3\n"
            "Покрытие, м² | 4314 | 3952,80 | ЭП.pdf стр. 2 | ГП.pdf стр. 3")
    report = ("Участок, м² | 8560 | Решение № 3\n"
              "Покрытие, м² | −361.20 | ЭП.pdf стр. 2 | ГП.pdf стр. 3")

    def test_correct(self):
        verify(self.spec, self.report)

    def test_invalid_reports(self):
        for bad in (self.report.replace("8560", "8686"), self.report.replace("−", "+"),
                    self.report.replace("стр. 2", "стр. 4"), self.report.splitlines()[0],
                    self.report + "\n" + self.report, self.report.replace("8560", "NaN")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify(self.spec, bad)
