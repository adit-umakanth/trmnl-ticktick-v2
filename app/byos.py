"""REST API proxy entry point for a single TRMNL OG."""

import base64
import json
import logging
import os
import random
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
from math import ceil
from zoneinfo import ZoneInfo

from dateutil.tz import resolve_imaginary

from dashboard import next_work_hours_change, render
from snapshots import Snapshots
from ticktick import TickTick, TickTickError

LOG = logging.getLogger(__name__)
LOG.setLevel(logging.INFO)
# Wake about 30 seconds after every scheduled time, with a few seconds of random jitter, so
# requests avoid the exact :00 and :30 marks when the TickTick API is slow, and a device that
# wakes a little early still sees the change.
REFRESH_DELAY_SECONDS = 30
REFRESH_JITTER_SECONDS = 5
# Skip an aligned wake this close to now and use the following one.
MIN_ALIGNED_SECONDS = 60


def respond(status, data):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(data),
    }


def png(payload):
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "image/png", "Content-Length": str(len(payload)),
                    "Cache-Control": "private, no-store"},
        "body": base64.b64encode(payload).decode("ascii"),
        "isBase64Encoded": True,
    }


def aligned_refresh(local, period):
    """Seconds until the next dashboard-local wall time that is a multiple of period after
    midnight, such as :00 and :30 for 1,800 seconds."""
    instant = local.timestamp()
    midnight = datetime.combine(local.date(), time(), local.tzinfo)
    elapsed = (local.replace(tzinfo=None) - midnight.replace(tzinfo=None)).total_seconds()
    # Wall times can repeat for up to an hour when clocks fall back, so scan from an hour
    # earlier and keep the soonest instant that is far enough ahead.
    first = max(0, int((elapsed - 3600) // period))
    last = int((elapsed + 7200) // period) + 2
    ahead = []
    for step in range(first, last + 1):
        # Aware datetime arithmetic is wall-clock. Move skipped times forward by the gap.
        wall = midnight + timedelta(seconds=step * period)
        for fold in (0, 1):
            seconds = resolve_imaginary(wall.replace(fold=fold)).timestamp() - instant
            if seconds >= MIN_ALIGNED_SECONDS:
                ahead.append(seconds)
    return ceil(min(ahead))


def display_timing(local, settings):
    refresh = aligned_refresh(local, int(settings["REFRESH_SECONDS"]))
    bedtime = time.fromisoformat(settings["BEDTIME"])
    wake_time = time.fromisoformat(settings["WAKE_TIME"])
    if bedtime == wake_time:
        return None, refresh

    instant = local.timestamp()

    def next_occurrence(wall_time):
        day = local.date()
        # Use the first occurrence of repeated times and move skipped times forward by the gap.
        target = resolve_imaginary(datetime.combine(day, wall_time, local.tzinfo))
        if target.timestamp() <= instant:
            target = resolve_imaginary(datetime.combine(day + timedelta(days=1),
                                                        wall_time, local.tzinfo))
        return target

    next_bedtime = next_occurrence(bedtime).timestamp()
    next_wake = next_occurrence(wake_time)
    if next_wake.timestamp() < next_bedtime:
        return next_wake, ceil(next_wake.timestamp() - instant)
    return None, min(refresh, ceil(next_bedtime - instant))


def refresh_delay():
    """Seconds to add after a scheduled wake time: 30 seconds, plus or minus up to 5."""
    return REFRESH_DELAY_SECONDS + random.randint(-REFRESH_JITTER_SECONDS,
                                                  REFRESH_JITTER_SECONDS)


def refresh_before_changes(local, refresh, changes):
    """Wake at the next scheduled dashboard change when it comes no later than the planned
    wake. The caller adds the delay after either time."""
    instant = local.timestamp()
    upcoming = [ceil(change - instant) for change in changes
                if change is not None and change > instant]
    if upcoming and min(upcoming) <= refresh:
        return min(upcoming)
    return refresh


def byos(event, settings, credentials, snapshots, clock, ticktick=TickTick):
    route = event.get("resource"), event.get("httpMethod")
    if route == ("/images/{image}", "GET"):
        image = (event.get("pathParameters") or {}).get("image", "")
        if image == "setup.png":
            return png(render())
        if image.endswith(".png"):
            payload = snapshots.get(image[:-4])
            if payload is not None:
                return png(payload)
        return respond(404, {"message": "Image unavailable"})

    if route not in {("/api/setup", "GET"), ("/api/display", "GET"), ("/api/log", "POST")}:
        return respond(404, {"message": "Unknown route"})
    if route[0] == "/api/log":
        LOG.info(json.dumps({"event": "device_log_received"}))
        return respond(200, {"status": 200})

    context = event["requestContext"]
    # API Gateway supplies these values. Never build a URL from the caller's Host header.
    base = f"https://{context['domainName']}/{context['stage']}"
    if route[0] == "/api/setup":
        # The firmware stores these fields. API Gateway controls access by source IP.
        return respond(200, {"status": 200, "api_key": "byos-local",
                             "friendly_id": "000001",
                             "image_url": f"{base}/images/setup.png",
                             "message": "Device ready"})

    now = clock()
    local = now.astimezone(ZoneInfo(settings["DASHBOARD_TIMEZONE"]))
    sleep_until, refresh = display_timing(local, settings)
    delay = refresh_delay()
    if sleep_until is not None:
        refresh += delay
        payload = render(sleep_until=sleep_until)
    else:
        token = credentials()["ticktick_token"]
        try:
            *sections, block_change = ticktick(token).dashboard(
                settings["INBOX_ID"], settings["WORK_LIST_ID"],
                settings["TIME_BLOCKING_LIST_ID"], local
            )
            refresh = refresh_before_changes(local, refresh,
                                             (block_change, next_work_hours_change(local))) + delay
            payload = render(*sections, next_update=local + timedelta(seconds=refresh))
        except TickTickError as error:
            LOG.warning(json.dumps({"event": "ticktick_unavailable", "reason": str(error)}))
            refresh += delay
            payload = render(outage=True)
    filename = snapshots.publish(payload, int(now.timestamp()))
    return respond(200, {
        "status": 0, "image_url": f"{base}/images/{filename}.png", "filename": filename,
        "refresh_rate": refresh, "reset_firmware": False,
        "update_firmware": False, "firmware_url": None, "special_function": "none",
        "maximum_compatibility": False, "temperature_profile": "default",
    })


@lru_cache
def aws_clients():
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError

    config = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
    return (boto3.client("ssm", config=config),
            Snapshots(boto3.client("s3", config=config), os.environ["SNAPSHOT_BUCKET"],
                      ClientError))


def lambda_handler(event, _context):
    try:
        ssm, snapshots = aws_clients()

        def credentials():
            parameter = ssm.get_parameter(Name=os.environ["CREDENTIAL_PARAMETER"],
                                          WithDecryption=True)
            return json.loads(parameter["Parameter"]["Value"])

        return byos(event, os.environ, credentials, snapshots, lambda: datetime.now(timezone.utc))
    except Exception:
        LOG.error(json.dumps({"event": "dashboard_service_error"}))
        return respond(503, {"message": "Dashboard unavailable"})
