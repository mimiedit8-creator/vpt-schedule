import unittest
from datetime import date
from app.services.schedule import _rows_to_days, _date_from_text, GROUP_RE


class ScheduleParsingTests(unittest.TestCase):
    def test_group_match_is_not_substring(self):
        self.assertIsNotNone(GROUP_RE.search("РКЛ-3"))
        self.assertIsNotNone(GROUP_RE.search("Группа РКЛ 3"))
        self.assertIsNone(GROUP_RE.search("РКЛ-30"))

    def test_weekday_context_assigns_only_matching_day(self):
        monday = date(2026, 12, 7)
        rows = [
            ["Понедельник"],
            ["1 пара", "РКЛ-3", "История"],
            ["Вторник"],
            ["2 пара", "РКЛ-3", "Обществознание"],
        ]
        result = _rows_to_days(rows, "РКЛ-3", monday)
        self.assertEqual(set(result), {date(2026, 12, 7), date(2026, 12, 8)})
        self.assertEqual(len(result[date(2026, 12, 7)]), 1)
        self.assertEqual(len(result[date(2026, 12, 8)]), 1)

    def test_no_day_means_no_cache_candidate(self):
        rows = [["РКЛ-3", "Предмет", "Преподаватель"]]
        self.assertEqual(_rows_to_days(rows, "РКЛ-3", date(2026, 12, 7)), {})

    def test_explicit_date(self):
        self.assertEqual(
            _date_from_text("Расписание на 10.12.2026", date(2026, 12, 7)),
            date(2026, 12, 10),
        )


if __name__ == "__main__":
    unittest.main()
