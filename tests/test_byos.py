import base64
import json
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from io import BytesIO
from unittest.mock import Mock, patch

from byos import byos, lambda_handler, refresh_delay
from dashboard import TaskRow, TimeBlock, render
from snapshots import Snapshots
from ticktick import TickTick, TickTickError

CONFIG = {
    "DASHBOARD_TIMEZONE": "Etc/UTC",
    "INBOX_ID": "inbox", "WORK_LIST_ID": "work", "REFRESH_SECONDS": "900",
    "TIME_BLOCKING_LIST_ID": "blocks",
    "BEDTIME": "22:00", "WAKE_TIME": "07:00",
}
CREDENTIALS = {"ticktick_token": "test-token"}


class StorageError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class MemoryS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, ContentType, Metadata):
        assert IfNoneMatch == "*" and ContentType == "image/png"
        if Key in self.objects:
            raise StorageError("PreconditionFailed")
        self.objects[Key] = Body, Metadata

    def head_object(self, *, Bucket, Key):
        return {"Metadata": self.objects[Key][1]}

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise StorageError("NoSuchKey")
        body, metadata = self.objects[Key]
        return {"Body": BytesIO(body), "Metadata": metadata}


class Feed:
    def __init__(self):
        self.sections = ([TaskRow("Test task")], [], [], TimeBlock("Test block", "4:00pm - 5:30pm"), None)
        self.block_change = None
        self.failure = None
        self.calls = 0

    def dashboard(self, inbox, work, blocks, now):
        assert blocks == "blocks"
        self.calls += 1
        if self.failure:
            raise TickTickError(self.failure)
        return (*self.sections, self.block_change)


class ByosTests(unittest.TestCase):
    def setUp(self):
        self.storage = Snapshots(MemoryS3(), "private", StorageError)
        self.feed = Feed()
        self.time = 1_794_999_000
        self.credentials = Mock(return_value=CREDENTIALS)
        # Fix the jittered delay at its 30-second midpoint so expected intervals are exact.
        delay = patch("byos.refresh_delay", return_value=30)
        delay.start()
        self.addCleanup(delay.stop)

    def event(self, route, method="GET", *, headers=None, image=None):
        event = {
            "resource": route, "httpMethod": method,
            "requestContext": {"domainName": "api.example.test", "stage": "byos"},
            "pathParameters": {"image": image} if image else None,
        }
        if headers is not None:
            event["headers"] = headers
        return event

    def request(self, route, method="GET", **kwargs):
        return byos(self.event(route, method, **kwargs), CONFIG, self.credentials, self.storage,
                    lambda: datetime.fromtimestamp(self.time, timezone.utc),
                    lambda token: self.feed)

    def test_setup_log_and_setup_image_ignore_headers_and_skip_credentials(self):
        arbitrary = {"ID": "arbitrary-id", "Access-Token": "arbitrary-token", "Host": "untrusted.test"}
        for headers in (None, arbitrary):
            with self.subTest(headers=headers):
                response = self.request("/api/setup", headers=headers)
                self.assertEqual(response["statusCode"], 200)
                setup = json.loads(response["body"])
                self.assertEqual(setup["status"], 200)
                self.assertEqual(setup["api_key"], "byos-local")
                self.assertEqual(setup["friendly_id"], "000001")
                self.assertEqual(setup["image_url"], "https://api.example.test/byos/images/setup.png")
                self.assertEqual(self.request("/api/log", "POST", headers=headers)["statusCode"], 200)
                image = self.request("/images/{image}", headers=headers, image="setup.png")
                self.assertEqual(image["statusCode"], 200)
        self.credentials.assert_not_called()
        self.assertEqual(self.feed.calls, 0)

    def test_display_reads_legacy_or_token_only_ssm_json(self):
        ssm = Mock()
        settings = {**CONFIG, "CREDENTIAL_PARAMETER": "/test/credentials"}
        arbitrary = {"ID": "arbitrary-id", "Access-Token": "arbitrary-token"}
        with (patch.dict("os.environ", settings),
              patch("byos.datetime", wraps=datetime) as clock,
              patch("byos.aws_clients", return_value=(ssm, self.storage)),
              patch("byos.TickTick.dashboard", autospec=True, return_value=self.feed.sections) as dashboard):
            clock.now.return_value = datetime.fromtimestamp(self.time, timezone.utc)
            for credentials in (CREDENTIALS, {**CREDENTIALS, "device_key": "legacy-test-key"}):
                ssm.get_parameter.return_value = {"Parameter": {"Value": json.dumps(credentials)}}
                for headers in (None, arbitrary):
                    with self.subTest(fields=sorted(credentials), headers=headers):
                        ssm.reset_mock()
                        dashboard.reset_mock()
                        response = lambda_handler(self.event("/api/display", headers=headers), None)
                        self.assertEqual(response["statusCode"], 200)
                        display = json.loads(response["body"])
                        self.assertEqual(display["status"], 0)
                        self.assertEqual(dashboard.call_args.args[0].token, "test-token")
                        ssm.get_parameter.assert_called_once_with(Name="/test/credentials", WithDecryption=True)

    def test_unchanged_and_overlapping_snapshots(self):
        first = json.loads(self.request("/api/display")["body"])
        same = json.loads(self.request("/api/display")["body"])
        self.assertEqual(first, same)
        self.assertEqual(first["refresh_rate"], 630)  # 10:50 waits for 11:00, plus 30 seconds
        # The next-update time changes the image even when the TickTick data does not.
        self.time += 900
        later = json.loads(self.request("/api/display")["body"])
        self.assertNotEqual(first["filename"], later["filename"])
        self.assertFalse(first["update_firmware"])
        self.assertFalse(first["reset_firmware"])
        self.feed.sections = ([TaskRow("New task")], [], [], None, None)
        new = json.loads(self.request("/api/display")["body"])
        self.assertNotEqual(first["filename"], new["filename"])
        old_image = self.request("/images/{image}", image=first["filename"] + ".png")
        self.assertTrue(old_image["isBase64Encoded"])
        decoded = base64.b64decode(old_image["body"])
        self.assertEqual(int(old_image["headers"]["Content-Length"]), len(decoded))
        self.assertEqual(old_image["headers"]["Content-Type"], "image/png")
        first_update = datetime.fromtimestamp(1_794_999_000 + 630, timezone.utc)
        self.assertEqual(decoded, render([TaskRow("Test task")],
                                         current=TimeBlock("Test block", "4:00pm - 5:30pm"),
                                         next_update=first_update))
        self.assertEqual(self.feed.calls, 4)

    def test_dashboard_shows_the_next_update_in_the_dashboard_time_zone(self):
        settings = CONFIG | {"DASHBOARD_TIMEZONE": "America/Chicago", "REFRESH_SECONDS": "1800"}
        # Sunday at 2:12:47 p.m. CST, with a block change at 2:30 p.m. CST.
        now = datetime.fromisoformat("2026-11-22T20:12:47Z")
        self.feed.block_change = datetime.fromisoformat("2026-11-22T20:30:00Z").timestamp()
        display = json.loads(byos(self.event("/api/display"), settings, self.credentials,
                                  self.storage, lambda: now, lambda token: self.feed)["body"])
        self.assertEqual(display["refresh_rate"], 1063)
        image = self.request("/images/{image}", image=display["filename"] + ".png")
        expected = now.astimezone(ZoneInfo("America/Chicago")) + timedelta(seconds=1063)
        self.assertEqual(expected.strftime("%H:%M:%S"), "14:30:30")
        self.assertEqual(base64.b64decode(image["body"]),
                         render(*self.feed.sections, next_update=expected))

    def test_display_switches_work_layout_in_dashboard_time_zone(self):
        settings = CONFIG | {"DASHBOARD_TIMEZONE": "America/Chicago"}
        work_task = dict(title="Work task", sortOrder=0, status=0, columnId="active")
        responses = {
            "/task/filter": [],
            "/project/work/data": {
                "project": {"id": "work"},
                "columns": [{"id": "active", "name": "Active"}],
                "tasks": [work_task],
            },
            "/project/blocks/data": {"project": {"id": "blocks"}, "tasks": []},
            "/habit": [],
        }
        # Refreshes wake 30 seconds after the next work-hours change when it comes first.
        cases = (
            ("2026-11-20T13:59:59Z", False, 31),  # Friday just before 8 a.m. CST
            ("2026-11-20T14:00:00Z", True, 930),
            ("2026-11-20T22:59:59Z", True, 31),
            ("2026-11-20T23:00:00Z", False, 930),  # Friday at 5 p.m. CST
            ("2026-11-21T16:00:00Z", False, 930),  # Saturday
            ("2026-11-22T16:00:00Z", False, 930),  # Sunday
            ("2026-11-23T14:00:00Z", True, 930),   # Monday at 8 a.m. CST
            ("2026-11-23T13:50:00Z", False, 630),  # Monday at 7:50 a.m. CST
            ("2026-07-10T13:00:00Z", True, 930),   # Friday at 8 a.m. CDT
            ("2026-07-10T21:55:00Z", True, 330),   # Friday at 4:55 p.m. CDT
            ("2026-07-10T22:00:00Z", False, 930),  # Friday at 5 p.m. CDT
        )
        for instant, show_work, refresh in cases:
            with self.subTest(instant=instant), patch.object(
                TickTick, "read", side_effect=lambda path, query=None: responses[path]
            ) as read:
                result = byos(self.event("/api/display"), settings, self.credentials, self.storage,
                              lambda: datetime.fromisoformat(instant))
                display = json.loads(result["body"])
                image = self.request("/images/{image}", image=display["filename"] + ".png")
                expected_work = [TaskRow("Work task")] if show_work else None
                local = datetime.fromisoformat(instant).astimezone(ZoneInfo("America/Chicago"))
                self.assertEqual(base64.b64decode(image["body"]),
                                 render(work=expected_work,
                                        next_update=local + timedelta(seconds=refresh)))
                paths = [call.args[0] for call in read.call_args_list]
                self.assertEqual("/project/work/data" in paths, show_work)
                self.assertEqual(display["refresh_rate"], refresh)

    def test_overnight_display_and_morning_resume(self):
        settings = CONFIG | {"DASHBOARD_TIMEZONE": "America/Chicago",
                             "BEDTIME": "22:15", "WAKE_TIME": "06:30"}
        ticktick = Mock(return_value=self.feed)
        wake = datetime.fromisoformat("2026-11-22T06:30:00-06:00")
        sleeping_image = render(sleep_until=wake)
        cases = (
            ("2026-11-22T04:14:59.500Z", 31, False),  # Just before Saturday bedtime
            ("2026-11-22T04:15:00Z", 29_730, True),  # Saturday bedtime
            ("2026-11-22T06:00:00Z", 23_430, True),  # Sunday midnight
            ("2026-11-22T12:29:59.500Z", 31, True),  # Just before Sunday wake-up
            ("2026-11-22T12:30:00Z", 930, False),  # Sunday wake-up
        )
        for instant, refresh, sleeping in cases:
            with self.subTest(instant=instant):
                self.credentials.reset_mock()
                ticktick.reset_mock()
                response = byos(self.event("/api/display"), settings, self.credentials,
                                self.storage, lambda: datetime.fromisoformat(instant), ticktick)
                self.assertEqual(response["statusCode"], 200)
                display = json.loads(response["body"])
                self.assertEqual(display["status"], 0)
                self.assertEqual(display["refresh_rate"], refresh)
                self.assertEqual(display["special_function"], "none")
                image = self.request("/images/{image}", image=display["filename"] + ".png")
                local = datetime.fromisoformat(instant).astimezone(ZoneInfo("America/Chicago"))
                awake_image = render(*self.feed.sections,
                                     next_update=local + timedelta(seconds=refresh))
                self.assertEqual(base64.b64decode(image["body"]),
                                 sleeping_image if sleeping else awake_image)
                if sleeping:
                    self.credentials.assert_not_called()
                    ticktick.assert_not_called()
                else:
                    self.credentials.assert_called_once_with()
                    ticktick.assert_called_once_with("test-token")
        self.assertEqual(self.feed.calls, 2)

    def test_sleep_refresh_uses_elapsed_seconds_across_daylight_saving_changes(self):
        settings = CONFIG | {"DASHBOARD_TIMEZONE": "America/Chicago"}
        cases = (
            ("2026-03-08T04:00:00Z", "07:00", 8 * 3600 + 30),
            ("2026-11-01T03:00:00Z", "07:00", 10 * 3600 + 30),
            ("2026-03-08T04:00:00Z", "02:30", 4.5 * 3600 + 30),  # Skipped, occurs at 3:30 CDT
            ("2026-11-01T03:00:00Z", "01:30", 3.5 * 3600 + 30),  # First 1:30, in CDT
            ("2026-11-01T07:00:00Z", "01:30", 930),  # Second 1:00, after wake-up
        )
        for instant, wake_time, expected in cases:
            with self.subTest(instant=instant, wake_time=wake_time):
                response = byos(self.event("/api/display"), settings | {"WAKE_TIME": wake_time},
                                self.credentials, self.storage,
                                lambda: datetime.fromisoformat(instant), lambda token: self.feed)
                self.assertEqual(json.loads(response["body"])["refresh_rate"], expected)
        self.assertEqual(self.feed.calls, 1)

    def test_equal_times_disable_sleep(self):
        response = byos(self.event("/api/display"), CONFIG | {"WAKE_TIME": "22:00"},
                        self.credentials, self.storage,
                        lambda: datetime.fromisoformat("2026-11-22T23:00:00Z"),
                        lambda token: self.feed)
        self.assertEqual(json.loads(response["body"])["refresh_rate"], 930)
        self.assertEqual(self.feed.calls, 1)

    def test_refresh_wakes_just_after_the_next_block_change(self):
        # 2026-11-22 is a Sunday, so work hours do not apply.
        settings = CONFIG | {"REFRESH_SECONDS": "1800"}
        now = datetime.fromisoformat("2026-11-22T15:00:00Z")
        cases = (
            (None, 1830),  # No blocks: the next half hour, plus 30 seconds
            ("2026-11-22T15:10:00Z", 630),  # Ten minutes away, plus 30 seconds
            ("2026-11-22T15:29:31Z", 1801),  # Before the half hour, so wake just after it
            ("2026-11-22T15:30:00Z", 1830),  # On the half hour, so wake just after it
            ("2026-11-22T15:45:00Z", 1830),  # After the half hour
            ("2026-11-22T14:00:00Z", 1830),  # Stale values are ignored
        )
        for change, expected in cases:
            with self.subTest(change=change):
                self.feed.block_change = change and datetime.fromisoformat(change).timestamp()
                response = byos(self.event("/api/display"), settings, self.credentials,
                                self.storage, lambda: now, lambda token: self.feed)
                self.assertEqual(json.loads(response["body"])["refresh_rate"], expected)

    def test_default_refresh_aligns_to_the_next_half_hour(self):
        # Sundays in Chicago, so work hours do not apply.
        settings = CONFIG | {"DASHBOARD_TIMEZONE": "America/Chicago", "REFRESH_SECONDS": "1800"}
        cases = (
            ("2026-11-22T15:12:00Z", 1110),  # 9:12 a.m. waits for 9:30:30
            ("2026-11-22T15:30:00Z", 1830),  # 9:30 a.m. waits for 10:00:30
            ("2026-11-22T15:45:20.500Z", 910),  # Rounds partial seconds up
            ("2026-11-22T15:59:30Z", 1860),  # Under a minute away, so skip to 10:30:30
            ("2026-11-22T15:59:00Z", 90),
            ("2026-11-22T03:45:00Z", 930),  # 9:45 p.m. waits for 10:00:30 p.m., after bedtime
        )
        for instant, expected in cases:
            with self.subTest(instant=instant):
                response = byos(self.event("/api/display"), settings, self.credentials,
                                self.storage, lambda: datetime.fromisoformat(instant),
                                lambda token: self.feed)
                self.assertEqual(json.loads(response["body"])["refresh_rate"], expected)

    def test_aligned_refresh_uses_wall_time_across_daylight_saving_changes(self):
        # Sleep disabled to reach the transitions while awake.
        settings = CONFIG | {"DASHBOARD_TIMEZONE": "America/Chicago", "REFRESH_SECONDS": "1800",
                             "BEDTIME": "12:00", "WAKE_TIME": "12:00"}
        cases = (
            ("2026-03-08T07:45:00Z", 930),  # 1:45 CST, next is 3:00 CDT
            ("2026-11-01T06:10:00Z", 1230),  # First 1:10 CDT, next is 1:30 CDT
            ("2026-11-01T06:45:00Z", 930),  # First 1:45 CDT, next is the repeated 1:00 CST
            ("2026-11-01T07:15:00Z", 930),  # Second 1:15 CST, next is 1:30 CST
        )
        for instant, expected in cases:
            with self.subTest(instant=instant):
                response = byos(self.event("/api/display"), settings, self.credentials,
                                self.storage, lambda: datetime.fromisoformat(instant),
                                lambda token: self.feed)
                self.assertEqual(json.loads(response["body"])["refresh_rate"], expected)

    def test_bedtime_wins_when_it_comes_before_a_block_change(self):
        settings = CONFIG | {"REFRESH_SECONDS": "1800"}
        self.feed.block_change = datetime.fromisoformat("2026-11-22T22:05:00Z").timestamp()
        response = byos(self.event("/api/display"), settings, self.credentials, self.storage,
                        lambda: datetime.fromisoformat("2026-11-22T21:50:00Z"),
                        lambda token: self.feed)
        self.assertEqual(json.loads(response["body"])["refresh_rate"], 630)
        self.feed.block_change = datetime.fromisoformat("2026-11-22T21:55:00Z").timestamp()
        response = byos(self.event("/api/display"), settings, self.credentials, self.storage,
                        lambda: datetime.fromisoformat("2026-11-22T21:50:00Z"),
                        lambda token: self.feed)
        self.assertEqual(json.loads(response["body"])["refresh_rate"], 330)

    def test_outage_and_recovery(self):
        for reason in ("timeout", "http_503"):
            self.feed.failure = reason
            with self.assertLogs("byos", "WARNING") as logs:
                display = json.loads(self.request("/api/display")["body"])
            self.assertIn(reason, logs.output[0])
            self.assertEqual(display["status"], 0)
            image = self.request("/images/{image}", image=display["filename"] + ".png")
            self.assertEqual(base64.b64decode(image["body"]), render(outage=True))
        self.feed.failure = None
        recovered = json.loads(self.request("/api/display")["body"])
        self.assertNotEqual(recovered["filename"], display["filename"])

    def test_unknown_image(self):
        self.assertEqual(self.request("/images/{image}", image="unknown.png")["statusCode"], 404)

    def test_refresh_delay_is_thirty_seconds_plus_or_minus_five(self):
        with patch("byos.random.randint", side_effect=lambda low, high: low):
            self.assertEqual(refresh_delay(), 25)
        with patch("byos.random.randint", side_effect=lambda low, high: high):
            self.assertEqual(refresh_delay(), 35)
        self.assertTrue(all(25 <= refresh_delay() <= 35 for _ in range(200)))

    def test_every_scheduled_wake_uses_the_jittered_delay(self):
        # Sunday in Chicago, so work hours do not apply.
        settings = CONFIG | {"DASHBOARD_TIMEZONE": "America/Chicago", "REFRESH_SECONDS": "1800"}
        cases = (
            ("2026-11-22T15:12:00Z", None, 1080),  # Aligned 9:30 a.m.
            ("2026-11-22T15:12:00Z", "2026-11-22T15:15:00Z", 180),  # Block change on :15
            ("2026-11-22T03:45:00Z", None, 900),  # 10:00 p.m. bedtime
            ("2026-11-22T06:00:00Z", None, 25_200),  # 7:00 a.m. wake-up
        )
        for delay in (25, 35):
            for instant, change, base in cases:
                with self.subTest(delay=delay, instant=instant, change=change), \
                     patch("byos.refresh_delay", return_value=delay):
                    self.feed.block_change = change and datetime.fromisoformat(change).timestamp()
                    response = byos(self.event("/api/display"), settings, self.credentials,
                                    self.storage, lambda: datetime.fromisoformat(instant),
                                    lambda token: self.feed)
                    self.assertEqual(json.loads(response["body"])["refresh_rate"], base + delay)
        # An outage screen uses the same delay after the aligned wake.
        self.feed.failure = "timeout"
        with patch("byos.refresh_delay", return_value=27), self.assertLogs("byos", "WARNING"):
            response = byos(self.event("/api/display"), settings, self.credentials, self.storage,
                            lambda: datetime.fromisoformat("2026-11-22T15:12:00Z"),
                            lambda token: self.feed)
        self.assertEqual(json.loads(response["body"])["refresh_rate"], 1107)
