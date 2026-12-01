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


@dataclass
class DriverPart(MonthPart):
    driver: object
    start_location: str
    end_location: str
    closed_at: object
    sequence: int

    @property
    def driver_id(self):
        return self.driver.pk

    @property
    def report_driver_name(self):
        return self.driver.full_name

    @property
    def part_label(self):
        return f'{self.trip.pk}/В{self.sequence}'

    @property
    def part_fuel_litres(self):
        if self.trip.fuel_used_l is None or not self.trip.distance_km or self.distance_km is None:
            return None
        fuel = self.trip.fuel_used_l
        total = self.trip.distance_km
        start = self.trip.acceptance_odometer_km
        before = (fuel * (self.odometer_start - start) / total).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        after = (fuel * (self.odometer_end - start) / total).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        return after - before


def driver_parts(trip, transfers):
    stops = [stop for stop in trip.stops.all() if stop.state != 'cancelled']
    loading = next((stop.arrived_at for stop in stops if stop.kind == 'load'), None)
    start_day = min(timezone.localdate(loading) if loading else trip.planned_date,
                    timezone.localdate(transfers[0].effective_time))
    start = trip.acceptance_odometer_km
    location = trip.acceptance_location or trip.origin
    rows = []
    part = 1000
    boundary = boundary_date(trip) if trip.status == 'completed' else None
    events = [(item.effective_time, item) for item in transfers]
    if boundary:
        from datetime import datetime, time
        events.append((timezone.make_aware(datetime.combine(boundary, time.min)), None))
    driver = transfers[0].previous_driver
    for instant, handover in sorted(events, key=lambda item: item[0]):
        end = handover.odometer_km if handover else trip.month_split.get('odometer')
        destination = handover.location if handover else (trip.month_split.get('location') or 'Межа місяців')
        km = end - start if start is not None and end is not None and end >= start else None
        rows.append(DriverPart(trip, part, start_day, km, start, end, driver, location, destination,
                               instant, len(rows) + 1))
        if handover:
            driver = handover.next_driver
            part = 1001 + handover.pk
        else:
            part = 2
        start_day, start, location = timezone.localdate(instant), end, destination
    end = (trip.acceptance_odometer_km + trip.distance_km
           if trip.completed_at and trip.acceptance_odometer_km is not None and trip.distance_km is not None else None)
    km = end - start if start is not None and end is not None and end >= start else None
    destination = stops[-1].full_address if stops else trip.destination
    rows.append(DriverPart(trip, part, start_day, km, start, end, trip.driver, location, destination,
                           trip.completed_at, len(rows) + 1))
    return rows


def accounting_rows(trip, include_transfers=True):
    if include_transfers and trip.status in [*trip.ACTIVE, 'completed']:
        transfers = getattr(trip, 'accounting_transfers', None)
        if transfers is None:
            transfers = list(trip.transfers.filter(kind='substitution', odometer_km__isnull=False)
                             .select_related('previous_driver', 'next_driver').order_by('effective_at', 'pk'))
        if transfers:
            return driver_parts(trip, transfers)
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


def accounting_transfer_prefetch():
    from django.db.models import Prefetch
    from .models import TripTransfer

    transfers = TripTransfer.objects.filter(kind='substitution', odometer_km__isnull=False).select_related(
        'previous_driver', 'next_driver',
    ).order_by('effective_at', 'pk')
    return Prefetch('transfers', queryset=transfers, to_attr='accounting_transfers')


def with_accounting_transfers(queryset):
    return queryset.prefetch_related(accounting_transfer_prefetch())
