"""Deterministic answers for unambiguous, single-day PMS questions."""
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

METRICS = {
    "arrivals": ("get_arrivals", "Scheduled arrivals", "count"),
    "departures": ("get_departures", "Scheduled departures", "count"),
    "new bookings": ("get_booking_activity", "New bookings", "count"),
    "bookings": ("get_booking_activity", "New bookings", "count"),
    "booked rooms": ("get_occupancy", "Booked rooms", "booked_room_nights"),
    "unbooked rooms": ("get_occupancy", "Unbooked rooms", "unbooked_room_nights"),
    "booked occupancy": ("get_occupancy", "Booked occupancy", "booked_occupancy_percent"),
    "occupancy rate": ("get_occupancy", "Booked occupancy", "booked_occupancy_percent"),
    "revenue": ("calculate_revenue", "Posted revenue", "totals"),
    "posted revenue": ("calculate_revenue", "Posted revenue", "totals"),
    "payments": ("get_payment_summary", "Posted payments", "totals"),
    "posted payments": ("get_payment_summary", "Posted payments", "totals"),
}
ALIASES = {
    "scheduled arrivals": "arrivals", "scheduled check-ins": "arrivals", "scheduled check ins": "arrivals",
    "scheduled checkins": "arrivals", "scheduled departures": "departures",
    "scheduled check-outs": "departures", "scheduled check outs": "departures", "scheduled checkouts": "departures",
    "rooms are booked": "booked rooms", "rooms booked": "booked rooms",
    "rooms are unbooked": "unbooked rooms", "rooms unbooked": "unbooked rooms",
}
QUESTION = re.compile(
    r"(?:how many |how much |(?:what is|what['’]s) (?:the )?|show (?:me )?)?"
    rf"({'|'.join(map(re.escape, sorted(METRICS.keys() | ALIASES.keys(), key=len, reverse=True)))})"
    r"(?:\s+(?:on\s+|for\s+)?(today|tomorrow|yesterday|\d{4}-\d{2}-\d{2}))?[?.!]*",
    re.IGNORECASE,
)


def daily_metric_call(request, zone):
    match = QUESTION.fullmatch(request.question)
    if not match:
        return None
    metric, period = match.groups()
    if period is None and request.history:
        return None
    metric = metric.lower()
    try:
        offset = {"today": 0, "tomorrow": 1, "yesterday": -1}
        if period is None:
            day = request.snapshot_date
        elif period.lower() in offset:
            day = datetime.now(zone).date() + timedelta(days=offset[period.lower()])
        else:
            day = date.fromisoformat(period)
        end = day + timedelta(days=1)
    except (ValueError, OverflowError):
        return None
    name, label, field = METRICS[ALIASES.get(metric, metric)]
    return name, label, field, {"start": day.isoformat(), "end": end.isoformat()}


def daily_metric_answer(label, field, day, result):
    value = result.get(field)
    status = result.get("data") or {}
    if value is None:
        return f"{label} is unavailable for {day}."
    if field == "totals":
        text = ", ".join(f"{currency} {Decimal(amount):,f}" for currency, amount in sorted(value.items()))
    else:
        suffix = "%" if field == "booked_occupancy_percent" else ""
        text = f"{value:,}{suffix}"
    answer = f"{label} for {day}: **{text}**." if text else f"No {label.lower()} was recorded for {day}."
    if label == "New bookings":
        answer += " This counts reservations created that day within cached stay coverage."
    if status.get("source") == "daily_history":
        answer += " This figure comes from the archived daily report."
    elif not status.get("fresh") or (not status.get("complete") and label != "New bookings"):
        answer += " This figure comes from the last available snapshot and may be incomplete."
    return answer
