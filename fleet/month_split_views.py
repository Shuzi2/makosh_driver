from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from .month_split import accounting_rows, boundary_date, valid_odometer
from .views import event, trips_for


class BoundaryForm(forms.Form):
    odometer = forms.IntegerField(label='Одометр на початок нового місяця, км',
                                  min_value=0, max_value=9999999)
    location = forms.CharField(label='Де було авто на межі місяців', max_length=250,
                               required=False)


class PartAmountsForm(forms.Form):
    price = forms.DecimalField(label='Вартість цієї частини рейсу, грн',
                               min_value=0, max_digits=12, decimal_places=2, required=False)
    wage = forms.DecimalField(label='Оплата водія за цю частину, грн',
                              min_value=0, max_digits=12, decimal_places=2, required=False)
    expenses = forms.DecimalField(label='Усі витрати цієї частини, грн',
                                  min_value=0, max_digits=12, decimal_places=2, required=False,
                                  help_text='Включіть оплату водія, якщо вона входить до собівартості.')


@login_required
@transaction.atomic
def edit_split(request, pk, part=0):
    driver = request.user.role == 'driver'
    if (driver and part) or (not driver and not request.user.manages_fleet):
        raise PermissionDenied
    trip = get_object_or_404(trips_for(request.user).select_for_update(), pk=pk)
    boundary = boundary_date(trip)
    if not boundary:
        raise Http404
    split = dict(trip.month_split)
    if part:
        rows = accounting_rows(trip)
        if len(rows) != 2 or part not in (1, 2):
            raise Http404
        row = rows[part - 1]
        from .driver_reports import month_economics, month_manual
        manual = month_manual(row)
        form = PartAmountsForm(request.POST or None, initial={
            'price': month_economics(row).price,
            'wage': manual.get('wage'),
            'expenses': manual.get('total'),
        })
        title = f'Суми за {row.part_date:%m.%Y} · рейс №{row.part_label}'
    else:
        row = None
        form = BoundaryForm(request.POST or None, initial=split)
        title = f'Межа місяців · рейс №{trip.pk}'
    if request.method == 'POST' and form.is_valid():
        values = form.cleaned_data
        if part:
            amounts = dict(split.get('amounts', {}))
            amounts[str(part)] = {key: str(value) if value is not None else None
                                  for key, value in values.items()}
            split['amounts'] = amounts
            for section, fields in (('report_inputs', ('price',)), ('report_cells', ('wage', 'total'))):
                if str(part) in split.get(section, {}):
                    by_part = dict(split[section])
                    by_part[str(part)] = {key: value for key, value in by_part[str(part)].items() if key not in fields}
                    split[section] = by_part
        elif not valid_odometer(trip, values['odometer'], trip.distance_km if trip.status == 'completed' else None):
            form.add_error('odometer', 'Показник має бути між початковим і кінцевим одометром рейсу.')
        else:
            split.update(values)
        if not form.errors:
            if split != trip.month_split:
                trip.month_split = split
                trip.save(update_fields=['month_split'])
                event(request.user, 'Внесено суми за місяць' if part else 'Внесено одометр на межі місяців',
                      trip, f'Частина {part}' if part else f'{boundary:%d.%m.%Y}: {values["odometer"]} км')
            messages.success(request, 'Дані збережено.')
            if driver:
                return redirect('trip_detail', pk=trip.pk)
            return redirect('driver_report_detail', pk=trip.driver_id)
    return render(request, 'fleet/month_split_edit.html',
                  {'form': form, 'title': title, 'boundary': boundary, 'part': row, 'trip': trip})
