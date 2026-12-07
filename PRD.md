# TickTick dashboard for TRMNL OG

## Functional requirements

- A single configured TRMNL OG uses the stock BYOS setup, display, and log endpoints. It sees an 800×480 four-gray dashboard and refreshes at most every 1,800 seconds by default.
- The layout gives Current Block about 70% of the header, with a smaller Upcoming Block on the right. Use the same clock design at two sizes. Stack the Todos and Work Tasks cards above a Daily Habits strip with a leaf icon during work hours. Outside work hours, expand Todos into the space normally occupied by Work Tasks.
- Read the configured TickTick Time Blocking project. Use each open timed task’s start and due date as its block bounds. The current block includes its start and excludes its end. For overlaps, show the latest start, then manual order. The upcoming block is the earliest future start, including later days. Show times in the dashboard time zone and show explicit empty states. Ignore all-day tasks and tasks without both bounds.
- Todos (Inbox) shows open TickTick tasks due today or earlier in manual order, with indented hollow bullets for unchecked checklist entries.
- Work Tasks shows only open, top-level tasks in the section named `Active` in the configured Work list, in manual order. Include overdue, due-today, future-dated, and undated tasks. Each eligible task contributes one row. Exclude tasks with a parent, checklist entries, unsectioned tasks, and tasks in other sections. An empty or absent `Active` section in a valid section list shows “No active tasks.”
- Read and show Work Tasks Monday through Friday from 8:00 a.m. inclusive to 5:00 p.m. exclusive in the configured IANA dashboard time zone. Apply the schedule at each display refresh. Skip the Work list read outside that window.
- Use filled bullets for tasks. Long titles are ellipsized and overflow counts hidden rows.
- Habits shows the first three active habits scheduled for today in TickTick order, excluding habits completed or skipped today. Partial check-ins stay eligible until they reach their goal. Unused habit slots stay blank, and reminder times are ignored. Other empty sections are labeled.
- Today is calculated in the configured IANA dashboard time zone.
- A failed or incomplete TickTick read produces a readable outage screen. The next wake attempts a fresh read.
- [Issue #3](https://github.com/adit-umakanth/trmnl-ticktick-v2/issues/3) adds a daily sleep window with configurable bedtime and wake-up time in the dashboard time zone. Default to 10:00 p.m. and 7:00 a.m. The window can end the same day or cross midnight. Setting both times to the same value disables the window. From bedtime inclusive to wake-up exclusive, show a sleep screen with the next refresh time and skip credential and TickTick reads. Each request during that window returns the remaining time until wake-up in elapsed seconds, accounting for daylight-saving changes. Outside the window, use the normal cadence and shorten the last interval if it would extend past bedtime.
- [Issue #1](https://github.com/adit-umakanth/trmnl-ticktick-v2/issues/1) picks each awake refresh interval from upcoming dashboard changes. The configured refresh, 1,800 seconds by default, is the longest daytime wait. Wake 30 seconds after the next of these if it comes sooner: the end of any Time Blocking block in progress, the start of the next block, or the weekday 8:00 a.m. or 5:00 p.m. Work Tasks change. Wake exactly at bedtime as before. An outage screen uses the longest wait, capped at bedtime. Intervals use elapsed seconds.

## Nonfunctional requirements

- Use the configured home public IPv4 /32 as the sole access gate for the entire REST API. Enforce it in API Gateway before Lambda invocation.
- Keep credentials out of code, URLs, and logs. Store snapshots privately with automatic expiry. Log sanitized operational events with finite retention.
- Bound upstream time and use on-demand infrastructure without a scheduler or database.

## Acceptance criteria

- Local tests verify filtering across midnight, ordering, habit completion, overflow, empty states, checklist rows, time block boundaries and overlap, and outage behavior. The PNG decodes as 800×480 at two grayscale bits per pixel, uses levels 0, 85, 170, and 255, preserves gray pixels along antialiased Source Sans 3 glyph edges, and fits within 90,000 bytes.
- Synthetic Work project responses verify section membership by ID, all four due-date cases, manual order, and the exclusion of completed tasks, subtasks, and checklist entries. Missing or ambiguous section metadata uses the existing outage path.
- Fixture tests verify the work window at its boundaries, on weekends, and across seasonal UTC offsets. They verify that after-hours refreshes skip the Work list read and that Todos gains room for more rows while preserving checklist grouping, overflow counts, and the Daily Habits strip.
- BYOS tests cover provisioning and requests with absent or arbitrary device headers, refresh timing, repeat filenames, and retrieval of an earlier snapshot after a newer publication.
- For issue #3, fixture tests verify bedtime, midnight, wake-up, weekend behavior, daylight-saving transitions, no upstream reads during sleep, and the return to a fresh dashboard at wake-up. The sleep screen meets the existing PNG constraints. The owner verified the sleep screen and automatic refresh on the physical OG with a 10:00–10:15 p.m. sleep window.
- For issue #1, fixture tests verify that the refresh shortens to 30 seconds after the next block start or end, including overlapping blocks, and after weekday work-hours changes. They verify that it never exceeds the configured maximum, that bedtime still wins when it comes first, and that ignored blocks do not shorten it. The owner verifies on the physical OG that the display updates shortly after a block boundary.
- Live verification covers official TickTick reads, allowed and denied source networks, the display on physical hardware, and recovery from a controlled TickTick failure.

The owner confirmed normal dashboard behavior in the live preview and on the physical OG, including Work Tasks from `Active`, BYOS setup, rendering, and repeated refreshes. The allowed and denied source-network checks also passed. Live outage rendering and recovery from a controlled TickTick failure remain pending.
