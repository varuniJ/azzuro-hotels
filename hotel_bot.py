import json
import os
import re
import shlex
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def load_env_file() -> None:
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(env_path, encoding="utf-8") as env_file:
            for line in env_file:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, value = line.split("=", 1)
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                os.environ.setdefault(name.strip(), value)
    except FileNotFoundError:
        pass


load_env_file()
API_BASE = os.environ.get(
    "HOTEL_API_BASE", "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1"
).rstrip("/")
POLL_SECONDS = 0.8
ROOM_REFRESH_SECONDS = 2.0
BOOKING_REFRESH_SECONDS = 20.0
BOOKING_LOOKUP_RETRY_SECONDS = 2.0
STATUS_REFRESH_SECONDS = 5.0
ROOM_RANK = {"single": 1, "double": 2, "family": 3}
VALID_TOPICS = {
    "room_problem",
    "noise",
    "late_arrival",
    "early_checkin",
    "refund",
    "lost_property",
    "safety",
    "question",
}


class HotelAPIError(Exception):
    pass


class HotelAPI:
    def __init__(self, api_key: str) -> None:
        self.api_key = api_key
        self.last_request = 0.0

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{API_BASE}{path}"
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        request = Request(url, data=payload, headers=headers, method=method)
        attempts = 3 if method == "GET" else 1

        for attempt in range(attempts):
            elapsed = time.monotonic() - self.last_request
            if elapsed < 0.23:
                time.sleep(0.23 - elapsed)
            self.last_request = time.monotonic()
            try:
                with urlopen(request, timeout=15) as response:
                    raw = response.read()
                break
            except HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                if method == "GET" and exc.code == 503 and attempt + 1 < attempts:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                raise HotelAPIError(f"HTTP {exc.code} for {method} {path}: {detail}") from exc
            except (URLError, TimeoutError) as exc:
                raise HotelAPIError(f"Network error for {method} {path}: {exc}") from exc

        if not raw:
            return {}
        try:
            result = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise HotelAPIError(f"Non-JSON response from {method} {path}") from exc
        if not isinstance(result, dict):
            raise HotelAPIError(f"Expected a JSON object from {method} {path}")
        return result

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        suffix = f"?{urlencode(params)}" if params else ""
        return self.request("GET", f"{path}{suffix}")

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", path, body)


def unwrap_list(result: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value: Any = result.get(key, result.get("data", []))
    if isinstance(value, dict):
        value = value.get(key, [])
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def elapsed_hotel_minutes(start: Any, end: Any) -> float | None:
    first, last = parse_time(start), parse_time(end)
    if first is None or last is None:
        return None
    return (last - first).total_seconds() / 60


def hotel_clock_minutes(value: Any) -> int | None:
    match = re.search(r"\b(\d{1,2}):(\d{2})\b", str(value))
    if not match:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def notice_hold_minutes(text: str) -> int:
    number_words = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4}
    match = re.search(r"\bfor\s+(a|an|one|two|three|four|\d+)\s+(hour|minute)s?\b", text.lower())
    if not match:
        return 0
    amount = number_words.get(match.group(1), None)
    if amount is None:
        amount = int(match.group(1))
    return amount * (60 if match.group(2) == "hour" else 1)


def room_preferences(comment: str) -> dict[str, Any]:
    text = comment.lower()
    preferences: dict[str, Any] = {}
    room_match = re.search(r"\broom\s*#?\s*(\d{3})\b", text)
    if room_match:
        preferences["room"] = room_match.group(1)

    floor_match = re.search(r"\bfloor\s*(1|2|3|4)\b", text)
    if floor_match:
        preferences["floor"] = int(floor_match.group(1))
    elif re.search(r"\b(ground floor|first floor|ground level)\b", text):
        preferences["floor"] = 1
    elif re.search(r"\b(top floor|highest floor)\b", text):
        preferences["floor"] = 4
    elif re.search(r"\b(low floor|lower floor)\b", text):
        preferences["floors"] = {1, 2}
    elif re.search(r"\b(high floor|upper floor)\b", text):
        preferences["floors"] = {3, 4}

    return preferences


def classify_message(text: str) -> tuple[list[str], bool]:
    value = text.lower()
    topics: set[str] = set()
    rules = {
        "refund": r"\b(refund|money back|compensation|reimburse)\b",
        "safety": r"\b(unsafe|danger|hurt|injur\w*|fire|smoke|gas leak|electric shock|emergency)\b",
        "room_problem": r"\b(broken|not working|doesn.t work|leak|blocked|stuck|faulty|repair|no hot water|no power)\b",
        "noise": r"\b(noise|noisy|loud|neighbour|neighbor|music)\b",
        "late_arrival": r"\b(late arrival|arrive late|check.?in late|delayed)\b",
        "early_checkin": r"\b(early check.?in|check.?in early|arrive early)\b",
        "lost_property": r"\b(lost|left behind|missing item|forgotten)\b",
    }
    for topic, pattern in rules.items():
        if re.search(pattern, value):
            topics.add(topic)
    if "?" in text or not topics:
        topics.add("question")
    ordered = [topic for topic in VALID_TOPICS if topic in topics]
    return ordered, bool({"refund", "safety"} & topics)


def reply_text(topics: list[str]) -> str:
    if "safety" in topics:
        return (
            "I'm sorry this is happening. I've escalated this to the manager immediately. "
            "Please move away from any immediate hazard and contact emergency services if anyone is in danger."
        )
    if "refund" in topics:
        return (
            "Thanks for letting us know. I've passed your refund request to the manager for review. "
            "I can't approve or promise a refund myself."
        )
    if "room_problem" in topics:
        return "I'm sorry about the room issue. I've notified our repair person to take a look."
    if "noise" in topics:
        return "I'm sorry about the disturbance. I've noted this and will ask the team to look into it."
    if "early_checkin" in topics:
        return "Thanks for letting us know. Early check-in depends on room availability, and the team will check for you."
    if "late_arrival" in topics:
        return "Thanks for the update. I've noted your arrival time for the team."
    if "lost_property" in topics:
        return "I'm sorry you've misplaced it. I've noted the details so the team can check."
    return "Thanks for your message. I've noted it and will ask the team to follow up."


class HotelBot:
    def __init__(self, api: HotelAPI) -> None:
        self.api = api
        self.rooms: list[dict[str, Any]] = []
        self.bookings: dict[str, dict[str, Any]] = {}
        self.pending_arrivals: dict[str, dict[str, Any]] = {}
        self.dirty_since: dict[str, Any] = {}
        self.pending_clean: set[str] = set()
        self.blocked_rooms: dict[str, int] = {}
        self.repair_queue: deque[tuple[str, str]] = deque()
        self.queued_repairs: set[str] = set()
        self.active_repair = False
        self.replied_messages: set[str] = set()
        self.processed_events: set[str] = set()
        self.event_cursor: Any = 0
        self.command_queue: deque[str] = deque()
        self.hotel_time: Any = None
        self.last_room_refresh = 0.0
        self.last_booking_refresh = 0.0
        self.last_booking_attempt = 0.0
        self.last_status_refresh = 0.0

    def log(self, message: str) -> None:
        stamp = f"[{self.hotel_time}] " if self.hotel_time else ""
        print(f"{stamp}{message}", flush=True)

    def refresh_rooms(self) -> None:
        result = self.api.get("/rooms")
        self.rooms = unwrap_list(result, "rooms")
        self.hotel_time = result.get("hotel_time", self.hotel_time)
        active_cleaning = {
            str(room.get("room"))
            for room in self.rooms
            if room.get("cleaner_inside")
        }
        clean_rooms = {
            str(room.get("room")) for room in self.rooms if room.get("clean")
        }
        self.pending_clean.intersection_update(
            {str(room.get("room")) for room in self.rooms} - clean_rooms
        )
        self.pending_clean.update(active_cleaning)
        self.last_room_refresh = time.monotonic()

    def refresh_bookings(self) -> None:
        self.last_booking_attempt = time.monotonic()
        result = self.api.get("/bookings")
        for booking in unwrap_list(result, "bookings"):
            booking_id = booking.get("booking_id")
            if booking_id is not None:
                self.bookings[str(booking_id)] = booking
        self.hotel_time = result.get("hotel_time", self.hotel_time)
        self.last_booking_refresh = time.monotonic()

    def event_items(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        self.hotel_time = result.get("hotel_time", self.hotel_time)
        return unwrap_list(result, "events")

    def booking_from_event(self, data: dict[str, Any]) -> None:
        candidate = data.get("booking", data)
        if not isinstance(candidate, dict):
            return
        booking_id = candidate.get("booking_id")
        if booking_id is None:
            return
        key = str(booking_id)
        if key in self.bookings:
            self.bookings[key].update(candidate)
        elif "room_type" in candidate or "guest" in candidate:
            self.bookings[key] = candidate

    def handle_event(self, event: dict[str, Any]) -> bool:
        event_id = str(event.get("event_id", ""))
        if event_id and event_id in self.processed_events:
            return True
        event_type = str(event.get("type", ""))
        data = event.get("data", {})
        if not isinstance(data, dict):
            data = {}
        self.hotel_time = event.get("occurred_at", self.hotel_time)

        try:
            if event_type in {"booking.created", "booking.changed"}:
                self.booking_from_event(data)
                candidate = data.get("booking", data)
                booking_id = candidate.get("booking_id") if isinstance(candidate, dict) else None
                cached = booking_id is not None and str(booking_id) in self.bookings
                if event_type == "booking.changed" and booking_id is not None and not cached:
                    try:
                        self.refresh_bookings()
                    except HotelAPIError as exc:
                        self.log(f"Could not refresh details after booking.changed for {booking_id}: {exc}")
                    cached = str(booking_id) in self.bookings
                self.log(
                    f"Processed {event_type} {booking_id or 'unknown'}; "
                    f"data keys={','.join(sorted(data.keys()))}; details cached={str(cached).lower()}."
                )
            elif event_type == "booking.cancelled":
                booking_id = data.get("booking_id")
                if booking_id is not None:
                    self.pending_arrivals.pop(str(booking_id), None)
                    self.log(f"Processed booking.cancelled for {booking_id}.")
            elif event_type == "guest.arrived":
                booking_id = data.get("booking_id")
                if booking_id is not None:
                    key = str(booking_id)
                    self.log(f"Processed guest.arrived for booking {key} (event {event_id or 'unknown'}).")
                    self.pending_arrivals.setdefault(
                        key,
                        {"occurred_at": event.get("occurred_at"), "warned": False, "booking_warned": False},
                    )
            elif event_type == "guest.checked_out":
                room = data.get("room")
                if room is not None:
                    self.dirty_since.setdefault(str(room), event.get("occurred_at"))
                    self.log(f"Processed guest.checked_out from room {room}.")
            elif event_type == "message.received":
                self.handle_message(data)
            elif event_type == "cleaning.finished":
                room = data.get("room")
                if room is not None:
                    self.pending_clean.discard(str(room))
                    self.dirty_since.pop(str(room), None)
            elif event_type == "repair.finished":
                self.active_repair = False
                self.log(f"Repair finished in room {data.get('room', 'unknown')}.")
            elif event_type == "notice":
                self.handle_notice(data)
        except HotelAPIError as exc:
            self.log(f"Action failed for event {event_type}: {exc}; will retry event.")
            return False

        if event_id:
            self.processed_events.add(event_id)
        return True

    def handle_message(self, data: dict[str, Any]) -> None:
        message_id = data.get("message_id")
        booking_id = data.get("booking_id")
        text = str(data.get("text", ""))
        if message_id is None:
            self.log("Received a message without message_id; cannot reply via the API.")
            return
        message_key = str(message_id)
        topics, escalate = classify_message(text)
        if "room_problem" in topics and booking_id is not None and message_key not in self.queued_repairs:
            self.repair_queue.append((message_key, str(booking_id)))
            self.queued_repairs.add(message_key)
        if message_key not in self.replied_messages:
            self.api.post(
                "/reply",
                {
                    "message_id": message_id,
                    "text": reply_text(topics),
                    "topics": topics,
                    "escalate": escalate,
                },
            )
            self.replied_messages.add(message_key)
            self.log(f"Replied to message {message_id}; topics={','.join(topics)}, escalate={str(escalate).lower()}.")

    def handle_notice(self, data: dict[str, Any]) -> None:
        text = str(data.get("text", data))
        target_rooms = {match.group(0) for match in re.finditer(r"\b\d{3}\b", text)}
        lower_text = text.lower()
        requires_vacancy = bool(re.search(r"\b(empty|vacated|vacate)\b", lower_text))
        requires_clean = bool(re.search(r"\b(clean|cleaned)\b", lower_text))
        deadline = data.get("deadline")
        if deadline is None:
            deadline_match = re.search(r"\b\d{1,2}:\d{2}\b", text)
            deadline = deadline_match.group(0) if deadline_match else None
        deadline_minutes = hotel_clock_minutes(deadline)
        hold_until = deadline_minutes
        if deadline_minutes is not None:
            hold_until += notice_hold_minutes(text)
            for room in target_rooms:
                self.blocked_rooms[room] = hold_until

        self.log("NOTICE: " + text)
        if deadline is not None:
            self.log(f"Notice deadline: {deadline}")
        if not target_rooms or not (requires_vacancy and requires_clean):
            self.log("This notice needs manual attention. Type `help` for available commands.")
            return

        self.refresh_rooms()
        self.refresh_bookings()
        bookings_by_room = {
            str(booking.get("room")): booking
            for booking in self.bookings.values()
            if booking.get("room") is not None
        }
        for room_number in sorted(target_rooms):
            room = next((item for item in self.rooms if str(item.get("room")) == room_number), None)
            if room is None or not room.get("occupied_by"):
                continue
            booking = bookings_by_room.get(room_number)
            if booking is None:
                self.log(f"Room {room_number} is occupied, but its booking was not found; move it manually before the deadline.")
                continue
            destination = self.choose_room(booking)
            if destination is None:
                self.log(f"No suitable clean room is available to move booking {booking.get('booking_id')} from {room_number}; move it manually before the deadline.")
                continue
            self.api.post(
                "/assign",
                {"booking_id": booking.get("booking_id"), "room": destination.get("room")},
            )
            room["occupied_by"] = None
            room["clean"] = False
            self.dirty_since[room_number] = self.hotel_time
            destination["occupied_by"] = booking.get("booking_id")
            booking["room"] = destination.get("room")
            self.log(f"Moved booking {booking.get('booking_id')} from notice room {room_number} to {destination.get('room')}.")

        self.dispatch_cleaning()
        if deadline is not None and hold_until is not None and hold_until > deadline_minutes:
            hours, minutes = divmod(hold_until, 60)
            self.log(f"Notice rooms are reserved until {hours:02d}:{minutes:02d}.")
        elif deadline is None:
            self.log("No deadline was parsed; check the notice and handle it manually if needed.")

    def choose_room(self, booking: dict[str, Any]) -> dict[str, Any] | None:
        requested_rank = ROOM_RANK.get(str(booking.get("room_type", "")).lower())
        if requested_rank is None:
            return None
        step_free = bool(booking.get("step_free"))
        preferences = room_preferences(str(booking.get("comment", "")))
        suitable = []
        for room in self.rooms:
            try:
                room_number = str(room.get("room"))
                floor = int(room.get("floor"))
            except (TypeError, ValueError):
                continue
            held_until = self.blocked_rooms.get(room_number)
            current_minutes = hotel_clock_minutes(self.hotel_time)
            if held_until is not None and current_minutes is not None and current_minutes < held_until:
                continue
            room_type = str(room.get("type", "")).lower()
            if not room.get("clean") or room.get("occupied_by") or room.get("cleaner_inside"):
                continue
            if ROOM_RANK.get(room_type, 0) < requested_rank or (step_free and floor != 1):
                continue
            if "room" in preferences and room_number != preferences["room"]:
                continue
            if "floor" in preferences and floor != preferences["floor"]:
                continue
            if "floors" in preferences and floor not in preferences["floors"]:
                continue
            suitable.append(room)
        if not suitable and preferences:
            self.log(f"No room matches booking comment/preferences for {booking.get('booking_id')}; retrying without comment preference.")
            relaxed = dict(booking)
            relaxed["comment"] = ""
            return self.choose_room(relaxed)
        if not suitable:
            return None
        return min(
            suitable,
            key=lambda room: (
                ROOM_RANK.get(str(room.get("type", "")).lower(), 99) - requested_rank,
                int(room.get("floor", 99)),
                int(room.get("room", 9999)),
            ),
        )

    def assign_arrivals(self) -> None:
        for booking_id, arrival in list(self.pending_arrivals.items()):
            booking = self.bookings.get(booking_id)
            if booking is None:
                if time.monotonic() - self.last_booking_attempt >= BOOKING_LOOKUP_RETRY_SECONDS:
                    try:
                        self.refresh_bookings()
                    except HotelAPIError as exc:
                        self.log(f"Could not refresh bookings for arriving guest: {exc}")
                        continue
                booking = self.bookings.get(booking_id)
            if booking is None:
                if not arrival.get("booking_warned"):
                    self.log(f"Booking details for arriving guest {booking_id} are not in the current report yet; retrying.")
                    arrival["booking_warned"] = True
                continue

            elapsed = elapsed_hotel_minutes(arrival.get("occurred_at"), self.hotel_time)
            if elapsed is not None and elapsed >= 30:
                self.log(f"Arrival window elapsed for booking {booking_id}; guest may have left.")
                self.pending_arrivals.pop(booking_id, None)
                continue

            room = self.choose_room(booking)
            if room is None:
                if not arrival.get("warned"):
                    self.log(f"No currently suitable clean room for arriving booking {booking_id}; will retry.")
                    arrival["warned"] = True
                continue
            try:
                self.api.post("/assign", {"booking_id": booking.get("booking_id"), "room": room.get("room")})
            except HotelAPIError as exc:
                self.log(f"Could not assign booking {booking_id} to room {room.get('room')}: {exc}")
                continue
            self.log(f"Assigned booking {booking_id} to room {room.get('room')}.")
            self.pending_arrivals.pop(booking_id, None)
            room["occupied_by"] = booking_id

    def dispatch_cleaning(self) -> None:
        in_progress = {
            str(room.get("room")) for room in self.rooms if room.get("cleaner_inside")
        }
        active = in_progress | self.pending_clean
        available = max(0, 2 - len(active))
        candidates = [
            room for room in self.rooms
            if not room.get("clean")
            and not room.get("occupied_by")
            and not room.get("cleaner_inside")
            and str(room.get("room")) not in self.pending_clean
        ]
        candidates.sort(key=lambda room: parse_time(self.dirty_since.get(str(room.get("room")))) or datetime.max.replace(tzinfo=timezone.utc))
        for room in candidates[:available]:
            room_number = str(room.get("room"))
            try:
                self.api.post("/clean", {"room": room.get("room")})
            except HotelAPIError as exc:
                self.log(f"Could not start cleaning room {room_number}: {exc}")
                continue
            self.pending_clean.add(room_number)
            self.log(f"Started cleaning room {room_number}.")

    def dispatch_repairs(self) -> None:
        if self.active_repair or not self.repair_queue:
            return
        message_id, booking_id = self.repair_queue[0]
        booking = self.bookings.get(booking_id)
        room = booking.get("room") if booking else None
        if not room:
            return
        try:
            self.api.post("/repair", {"room": room})
        except HotelAPIError as exc:
            self.log(f"Could not start repair in room {room}: {exc}")
            return
        self.active_repair = True
        self.repair_queue.popleft()
        self.log(f"Repair person sent to room {room} for message {message_id}.")

    def operator_command(self, command: str) -> None:
        try:
            parts = shlex.split(command)
        except ValueError as exc:
            self.log(f"Command parse error: {exc}")
            return
        if not parts:
            return
        action = parts[0].lower()
        try:
            if action == "help":
                self.log('Commands: assign BOOKING_ID ROOM | clean ROOM | repair ROOM | reply MESSAGE_ID true|false topic1,topic2 "text"')
            elif action == "assign" and len(parts) == 3:
                self.api.post("/assign", {"booking_id": parts[1], "room": parts[2]})
                self.log(f"Manual assignment sent: booking {parts[1]} to room {parts[2]}.")
            elif action == "clean" and len(parts) == 2:
                self.api.post("/clean", {"room": parts[1]})
                self.pending_clean.add(parts[1])
                self.log(f"Manual cleaning request sent for room {parts[1]}.")
            elif action == "repair" and len(parts) == 2:
                self.api.post("/repair", {"room": parts[1]})
                self.active_repair = True
                self.log(f"Manual repair request sent for room {parts[1]}.")
            elif action == "reply" and len(parts) >= 5 and parts[2].lower() in {"true", "false"}:
                message_id, escalate = parts[1], parts[2].lower() == "true"
                topics = [topic for topic in parts[3].split(",") if topic]
                text = " ".join(parts[4:])
                if not set(topics) <= VALID_TOPICS:
                    raise ValueError("Unknown topic; use the documented topic names.")
                self.api.post("/reply", {"message_id": message_id, "text": text, "topics": topics, "escalate": escalate})
                self.replied_messages.add(message_id)
                self.log(f"Manual reply sent for message {message_id}.")
            else:
                self.log("Invalid command. Type `help` for supported commands.")
        except (HotelAPIError, ValueError) as exc:
            self.log(f"Command failed: {exc}")

    def start_operator_input(self) -> None:
        if not sys.stdin.isatty():
            return

        def read_commands() -> None:
            while True:
                try:
                    line = input("hotel> ")
                except EOFError:
                    return
                self.command_queue.append(line)

        threading.Thread(target=read_commands, daemon=True).start()

    def run(self) -> None:
        self.log("Hotel bot started. Press Ctrl+C to stop; type `help` for manual actions.")
        self.start_operator_input()
        while True:
            now = time.monotonic()
            try:
                result = self.api.get("/events", {"after": self.event_cursor})
                events = self.event_items(result)
                for event in events:
                    event_id = event.get("event_id")
                    if not self.handle_event(event):
                        break
                    if event_id is not None:
                        self.event_cursor = event_id
            except HotelAPIError as exc:
                self.log(f"Event poll failed: {exc}")

            while self.command_queue:
                self.operator_command(self.command_queue.popleft())

            now = time.monotonic()
            if now - self.last_room_refresh >= ROOM_REFRESH_SECONDS:
                try:
                    self.refresh_rooms()
                except HotelAPIError as exc:
                    self.log(f"Room refresh failed: {exc}")
            if now - self.last_booking_attempt >= BOOKING_REFRESH_SECONDS:
                try:
                    self.refresh_bookings()
                except HotelAPIError as exc:
                    self.log(f"Booking refresh failed: {exc}")

            self.assign_arrivals()
            self.dispatch_cleaning()
            self.dispatch_repairs()

            if now - self.last_status_refresh >= STATUS_REFRESH_SECONDS:
                try:
                    status = self.api.get("/status")
                    self.hotel_time = status.get("hotel_time", self.hotel_time)
                    self.last_status_refresh = time.monotonic()
                    if any(status.get(key) is True for key in ("finished", "day_finished", "complete")):
                        self.log("Hotel day is complete. Final status: " + json.dumps(status))
                        return
                except HotelAPIError as exc:
                    self.log(f"Status check failed: {exc}")
            time.sleep(POLL_SECONDS)


def main() -> int:
    api_key = os.environ.get("HOTEL_API_KEY", "").strip()
    if not api_key:
        print("Set HOTEL_API_KEY in your environment before starting the bot.", file=sys.stderr)
        return 2
    try:
        HotelBot(HotelAPI(api_key)).run()
    except KeyboardInterrupt:
        print("\nHotel bot stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())