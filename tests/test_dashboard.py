import unittest
from datetime import date, datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw

from dashboard import (TaskRow, TimeBlock, fit, habit_titles, next_block_change,
                       next_update_label, next_work_hours_change, render, task_rows, time_blocks)


class DashboardTests(unittest.TestCase):
    def test_task_order_and_midnight(self):
        def task(title, sort, due, **fields):
            return dict(title=title, sortOrder=sort, dueDate=due, status=0) | fields

        tasks = [
            task("today", 2, "2026-11-19T05:59:00Z"),
            task("tomorrow", 0, "2026-11-19T06:00:00Z"),
            task("overdue", 3, "2026-11-17T12:00:00Z"),
            task("all day", 1, "2026-11-18T00:00:00Z", isAllDay=True),
            task("done", 0, "2026-11-18T00:00:00Z", status=2),
            task("undated", 0, None),
        ]
        self.assertEqual(task_rows(tasks, date(2026, 11, 18), ZoneInfo("Etc/GMT+6")),
                         [TaskRow("all day"), TaskRow("today"), TaskRow("overdue")])

    def test_first_three_active_unfinished_habits_today(self):
        start = date(2026, 11, 1)

        def habit(name, rule="FREQ=DAILY", active=True):
            return dict(id=name, title=name, rule=rule, active=active, start=start)

        habits = [habit("archived", active=False), habit("Tuesday", "FREQ=WEEKLY;BYDAY=TU"),
                  habit("done"), habit("first"), habit("second"), habit("third"), habit("fourth")]
        self.assertEqual(habit_titles(habits, {"done"}, date(2026, 11, 18)),
                         ["first", "second", "third"])

    def test_habit_slots_keep_their_positions_and_leave_unused_space_blank(self):
        titles = ["Read", "Stretch", "Walk"]
        with Image.open(BytesIO(render(habits=titles))) as full:
            heading = full.crop((20, 439, 166, 462)).tobytes()
            for count in range(len(titles) + 1):
                with self.subTest(count=count), Image.open(
                    BytesIO(render(habits=titles[:count]))
                ) as image:
                    self.assertEqual(image.crop((20, 439, 166, 462)).tobytes(), heading)
                    for index, left in enumerate((166, 368, 570)):
                        bounds = (left, 439, left + 202, 462)
                        slot = image.crop(bounds)
                        if index < count:
                            self.assertLessEqual(slot.getextrema()[0], 85)
                            self.assertEqual(slot.tobytes(), full.crop(bounds).tobytes())
                        else:
                            self.assertEqual(slot.getextrema(), (255, 255))

    def test_png_format_determinism_and_distinct_states(self):
        images = [render(), render([TaskRow("Long title " * 200)] * 9), render(outage=True),
                  render([TaskRow("Long title " * 200)] * 18, work=None),
                  render(sleep_until=datetime(2026, 11, 24, 7))]
        for encoded in images:
            with Image.open(BytesIO(encoded)) as image:
                image.load()
                self.assertEqual((image.size, image.mode), ((800, 480), "L"))
                self.assertTrue(set(image.get_flattened_data()) <= {0, 85, 170, 255})
            self.assertEqual(encoded[24:26], bytes((2, 0)))  # IHDR bit depth and grayscale type.
            self.assertLessEqual(len(encoded), 90_000)
        with Image.open(BytesIO(images[1])) as image:
            # A text-only crop retains gray coverage at glyph edges after quantization.
            self.assertEqual(set(image.crop((41, 140, 220, 156)).get_flattened_data()),
                             {0, 85, 170, 255})
        self.assertEqual(render(), images[0])
        self.assertEqual(len(set(images)), len(images))
        self.assertTrue(fit(ImageDraw.Draw(Image.new("L", (800, 480))),
                            "Long title " * 20, 200, 21).endswith("…"))

    def test_todos_heading_has_no_large_interletter_gap(self):
        with Image.open(BytesIO(render())) as image:
            heading = image.crop((59, 108, 105, 130))
        dark_columns = [
            x for x in range(heading.width)
            if heading.crop((x, 0, x + 1, heading.height)).getextrema()[0] <= 85
        ]
        # The previous native-size render left three empty columns after the d.
        self.assertLessEqual(max(right - left - 1
                                 for left, right in zip(dark_columns, dark_columns[1:])), 2)

    def test_next_update_appears_only_in_the_todos_header(self):
        options = dict(habits=["Read"], current=TimeBlock("Planning", "6:00pm - 7:00pm"))
        for work in ((), None):
            with self.subTest(work=work):
                plain = render([TaskRow("Fixture task")] * 20, work, **options)
                stamped = render([TaskRow("Fixture task")] * 20, work, **options,
                                 next_update=datetime(2026, 11, 24, 16, 42, 59))
                self.assertNotEqual(plain, stamped)
                with (Image.open(BytesIO(plain)) as before,
                      Image.open(BytesIO(stamped)) as after):
                    header = (600, 105, 786, 134)
                    self.assertEqual(before.crop(header).getextrema()[0], 170)  # Rounded corner
                    self.assertEqual(after.crop(header).getextrema()[0], 85)
                    before, after = before.convert("L"), after.convert("L")
                    before.paste(255, header)
                    after.paste(255, header)
                    self.assertEqual(before.tobytes(), after.tobytes())

    def test_next_update_label(self):
        self.assertEqual(next_update_label(datetime(2026, 11, 24, 16, 42, 59)),
                         "Next update 4:42pm")
        self.assertEqual(next_update_label(datetime(2026, 11, 24, 0, 5)), "Next update 12:05am")

    def test_overflow_count_changes_render(self):
        self.assertNotEqual(render([TaskRow("Same task")] * 9), render([TaskRow("Same task")] * 10))

    def test_overflow_keeps_parent_with_first_checklist_item(self):
        first = TaskRow("First parent", ("Checklist item",))
        second = TaskRow("Second parent", first.checklist)
        for work, preceding_rows in (((), 5), (None, 14)):
            with self.subTest(work=work):
                visible = [TaskRow("Visible task")] * preceding_rows
                self.assertNotEqual(render([*visible, first], work=work),
                                    render([*visible, second], work=work))
                self.assertEqual(render([*visible, first, TaskRow("Another task")], work=work),
                                 render([*visible, second, TaskRow("Another task")], work=work))

    def test_expanded_todos_uses_work_space_and_preserves_header_and_habits(self):
        rows = [TaskRow("Fixture task")] * 7
        added = TaskRow("An extra Todo")
        self.assertNotEqual(render(rows, work=None), render([*rows, added], work=None))
        options = dict(habits=["Read"], upcoming=TimeBlock("Planning", "6:00pm - 7:00pm"))
        with (Image.open(BytesIO(render([*rows, added], work=None, **options))) as expanded,
              Image.open(BytesIO(render([*rows, added], **options))) as stacked):
            for region in ((0, 0, 800, 104), (0, 431, 800, 480)):
                self.assertEqual(expanded.crop(region).tobytes(), stacked.crop(region).tobytes())
            # The second card's heading is replaced by Todo rows.
            self.assertNotEqual(expanded.crop((28, 269, 200, 291)).tobytes(),
                                stacked.crop((28, 269, 200, 291)).tobytes())

    def test_open_checklist_rows_are_nested_and_sorted(self):
        today = date(2026, 11, 18)
        zone = ZoneInfo("Etc/UTC")
        parent = dict(title="Parent task", sortOrder=0, status=0, dueDate="2026-11-18",
                      isAllDay=True, items=[
                          dict(title="Item B", sortOrder=2, status=0),
                          dict(title="Done", sortOrder=0, status=1),
                          dict(title="Item A", sortOrder=1, status=0),
                      ])
        self.assertEqual(task_rows([parent], today, zone),
                         [TaskRow("Parent task", ("Item A", "Item B"))])

    def test_time_blocks_boundaries_overlap_and_local_hours(self):
        zone = ZoneInfo("Etc/GMT+6")
        now = datetime(2026, 11, 18, 17, 30, tzinfo=zone)

        def task(title, start, end, **fields):
            return dict(title=title, startDate=start, dueDate=end, status=0) | fields

        tasks = [
            task("Ended", "2026-11-18T22:00:00Z", "2026-11-18T23:30:00Z"),
            task("Long overlap", "2026-11-18T23:00:00Z", "2026-11-19T02:00:00Z"),
            task("Starts now", "2026-11-18T23:30:00Z", "2026-11-19T00:15:00Z"),
            task("Upcoming", "2026-11-19T00:15:00Z", "2026-11-19T01:00:00Z"),
            task("All day", "2026-11-18T23:35:00Z", "2026-11-19T00:00:00Z", isAllDay=True),
            task("Done", "2026-11-18T23:36:00Z", "2026-11-19T00:00:00Z", status=2),
            task("No end", "2026-11-18T23:38:00Z", None),
        ]
        self.assertEqual(time_blocks(tasks, now),
                         (TimeBlock("Starts now", "5:30pm - 6:15pm"),
                          TimeBlock("Upcoming", "6:15pm - 7:00pm")))
        tomorrow = task("Tomorrow", "2026-11-19T15:00:00Z", "2026-11-19T16:00:00Z")
        self.assertEqual(time_blocks([tomorrow], now),
                         (None, TimeBlock("Tomorrow", "Thu 9:00am - 10:00am")))
        self.assertEqual(time_blocks([], now), (None, None))

    def test_next_block_change_is_the_earliest_future_start_or_end(self):
        zone = ZoneInfo("Etc/GMT+6")
        now = datetime(2026, 11, 18, 17, 30, tzinfo=zone)

        def task(start, end, **fields):
            return dict(title="Block", startDate=start, dueDate=end, status=0) | fields

        def at(value):
            return datetime.fromisoformat(value).timestamp()

        long_block = task("2026-11-18T23:00:00Z", "2026-11-19T02:00:00Z")
        current = task("2026-11-18T23:30:00Z", "2026-11-19T00:15:00Z")
        later = task("2026-11-19T00:45:00Z", "2026-11-19T01:00:00Z")
        ignored = [
            task("2026-11-18T23:40:00Z", "2026-11-19T00:00:00Z", isAllDay=True),
            task("2026-11-18T23:40:00Z", "2026-11-19T00:00:00Z", status=2),
            task("2026-11-18T23:40:00Z", None),
            task("2026-11-18T22:00:00Z", "2026-11-18T23:30:00Z"),  # Ends now
        ]
        # The block in progress ends before the next one starts.
        self.assertEqual(next_block_change([long_block, current, later, *ignored], now),
                         at("2026-11-19T00:15:00Z"))
        # An overlapping block ending changes Current even when another block remains.
        self.assertEqual(next_block_change([long_block, later], now),
                         at("2026-11-19T00:45:00Z"))
        self.assertEqual(next_block_change([long_block], now), at("2026-11-19T02:00:00Z"))
        # A block starting now has already changed the display.
        self.assertEqual(next_block_change([task("2026-11-18T23:30:00Z",
                                                 "2026-11-19T03:00:00Z")], now),
                         at("2026-11-19T03:00:00Z"))
        self.assertIsNone(next_block_change(ignored, now))

    def test_next_work_hours_change_skips_weekends(self):
        zone = ZoneInfo("America/Chicago")
        cases = (
            (datetime(2026, 11, 20, 7, 59, tzinfo=zone), datetime(2026, 11, 20, 8, tzinfo=zone)),
            (datetime(2026, 11, 20, 8, tzinfo=zone), datetime(2026, 11, 20, 17, tzinfo=zone)),
            (datetime(2026, 11, 20, 17, tzinfo=zone), datetime(2026, 11, 23, 8, tzinfo=zone)),
            (datetime(2026, 11, 22, 23, tzinfo=zone), datetime(2026, 11, 23, 8, tzinfo=zone)),
        )
        for now, expected in cases:
            with self.subTest(now=now):
                self.assertEqual(next_work_hours_change(now), expected.timestamp())
