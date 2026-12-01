"""Accounting parts of a trip that crosses into the following month."""
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.utils import timezone


def boundary_date(trip, end=None):
    if not trip.route_enabled:
        return None
    stops = [stop for stop in trip.stops.all() if stop.state != 'cancelled']
    load = next((stop for stop in stops if stop.kind == 'load'), None)
    unload = next((stop for stop in reversed(stops) if stop.kind == 'unload'), None)
    if not load or not load.completed_at or not unload:
        return None
    if end is None:
        end = unload.completed_at or (timezone.now() if trip.is_active else None)
    if end is None:
        return None
    start = timezone.localtime(load.completed_at).date()
    boundary = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return boundary if timezone.localtime(end).date().replace(day=1) == boundary else None


def valid_odometer(trip, reading, distance):
    start = trip.acceptance_odometer_km
    return start is not None and reading >= start and (
        distance is None or reading <= start + distance
    )


@dataclass
class MonthPart:
    trip: object
    part_number: int
    part_date: object
    distance_km: int | None
    odometer_start: int | None
    odometer_end: int | None

    def __getattr__(self, name):
        return getattr(self.trip, name)

    @property
    def part_label(self):
        return f'{self.trip.pk}/{self.part_number}'

    @property
    def part_amounts(self):
        saved = self.trip.month_split.get('amounts', {}).get(str(self.part_number), {})
        return {key: Decimal(value) if value is not None else None for key, value in saved.items()}

    @property
    def part_profit(self):
        values = self.part_amounts
        price, expenses = values.get('price'), values.get('expenses')
        return price - expenses if price is not None and expenses is not None else None

    @property
    def part_fuel_litres(self):
        """Allocate recorded trip fuel by distance, preserving the exact total."""
        total_fuel = self.trip.fuel_used_l
        total_km = self.trip.distance_km
        if total_fuel is None or not total_km or self.distance_km is None:
            return None
        first_km = self.distance_km if self.part_number == 1 else total_km - self.distance_km
        first = (total_fuel * first_km / total_km).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return first if self.part_number == 1 else total_fuel - first


def accounting_rows(trip):
    boundary = boundary_date(trip) if trip.status == 'completed' else None
    if boundary is None:
        return [trip]
    start = trip.acceptance_odometer_km
    distance = trip.distance_km
    end = start + distance if start is not None and distance is not None else None
    reading = trip.month_split.get('odometer')
    if reading is not None and valid_odometer(trip, reading, distance) and end is not None:
        first_km, second_km = reading - start, end - reading
    else:
        reading = first_km = second_km = None
    return [
        MonthPart(trip, 1, boundary - timedelta(days=1), first_km, start, reading),
        MonthPart(trip, 2, boundary, second_km, reading, end),
    ]
