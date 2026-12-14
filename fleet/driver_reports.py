"""Driver economics: imported historical snapshots and live trip calculations."""
from datetime import date
from decimal import Decimal
from django import forms
from django.http import JsonResponse, HttpResponse
from django.views.decorators.http import require_POST
from django.template.defaultfilters import floatformat
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Sum,Count,Q
from django.shortcuts import get_object_or_404,render,redirect
from django.http import Http404
from django.urls import reverse
from django.contrib import messages
from django.utils import timezone
from .models import DriverReportHistory,Trip,TripEconomics,DriverEconomicsDefaults,User
from .month_split import DriverPart, MonthPart, accounting_rows, with_accounting_transfers

def report_kilometers(trip,inputs):
    manual=((inputs.report_overrides or {}).get('manual_v2',{}) if inputs else {})
    return Decimal(str(manual['kilometers'])) if 'kilometers' in manual else (Decimal(trip.distance_km) if trip.distance_km is not None else None)

def loading_arrival_date(trip):
    if not trip.route_enabled:
        return None
    first = next((stop for stop in trip.stops.all() if stop.kind == 'load' and stop.state != 'cancelled'), None)
    return timezone.localtime(first.arrived_at).date() if first and first.arrived_at else None

def report_date(row,kind):
    if isinstance(row, MonthPart):
        value = month_manual(row).get('date')
        return date.fromisoformat(value) if value else row.part_date
    if kind=='archive':
        value=(row.report_corrections or {}).get('date')
        fallback=row.trip_date
    else:
        try: value=(row.economics.report_overrides or {}).get('manual_v2',{}).get('date')
        except TripEconomics.DoesNotExist: value=None
        fallback=loading_arrival_date(row)
    if value:
        try: return date.fromisoformat(value)
        except ValueError: return fallback
    return fallback

def in_report_period(row,kind,period):
    if period and period.is_bound and not period.is_valid(): return False
    if not period or not period.is_valid(): return True
    value=report_date(row,kind)
    start,end=period.cleaned_data.get('start'),period.cleaned_data.get('end')
    return (not start and not end) or (value is not None and (not start or value>=start) and (not end or value<=end))

def finances(trip,inputs,include_expenses=True):
    monthly = isinstance(trip, MonthPart)
    if monthly or not include_expenses:
        if monthly:
            inputs = inputs or month_economics(trip)
        other_uah, foreign = Decimal('0'), 0
    else:
        from .expense_totals import summarize
        expenses=summarize(trip.expenses.all())
        other_uah=expenses['nonfuel_uah']
        foreign=expenses['missing_conversion']
    if inputs is None:
        km=Decimal(trip.distance_km) if trip.distance_km is not None else None
        return {'other_uah':other_uah,'foreign':foreign,'fuel_rate':trip.fuel_used_l/km*100 if trip.fuel_used_l is not None and km else None}
    km=report_kilometers(trip,inputs)
    def product(*values):
        if any(value is None for value in values): return None
        total=Decimal('1')
        for value in values: total*=value
        return total
    manual=(inputs.report_overrides or {}).get('manual_v2',{})
    def corrected(key,value):
        return Decimal(str(manual[key])) if key in manual else value
    rate_override=manual.get('fuel_rate')
    rate_override=Decimal(str(rate_override)) if rate_override is not None else None
    recorded_fuel = trip.part_fuel_litres if monthly else trip.fuel_used_l
    if monthly and km != trip.distance_km:
        parent = trip.trip
        recorded_fuel = ((parent.fuel_used_l * km / parent.distance_km).quantize(Decimal('0.01'))
                         if parent.fuel_used_l is not None and parent.distance_km and km is not None else None)
    report_fuel=product(km,rate_override,Decimal('.01')) if rate_override is not None else corrected('fuel_litres',recorded_fuel)
    fuel=corrected('fuel',product(report_fuel,inputs.fuel_price))
    adblue=corrected('adblue',product(km,inputs.adblue_rate,inputs.adblue_price,Decimal('.01')))
    depreciation=corrected('depreciation',product(km,inputs.depreciation_per_km+inputs.credit_per_km) if inputs.depreciation_per_km is not None and inputs.credit_per_km is not None else None)
    wage=corrected('wage',(product(inputs.daily_rate,inputs.days)+product(km,inputs.bonus_per_km)) if all(x is not None for x in (inputs.daily_rate,inputs.days,km,inputs.bonus_per_km)) else None)
    parts=[fuel,adblue,depreciation,wage,inputs.extra_cost,other_uah]
    total=corrected('total',sum(parts,Decimal('0')) if not foreign and all(x is not None for x in parts) else None)
    profit=corrected('profit',inputs.price-total if inputs.price is not None and total is not None else None)
    return {'price':inputs.price,'fuel':fuel,'report_fuel_litres':report_fuel,'adblue':adblue,'depreciation':depreciation,'wage':wage,'other_uah':other_uah,'foreign':foreign,'total':total,'profit':profit,'cost_per_km':corrected('cost_per_km',total/km if total is not None and km else None),'profit_per_km':corrected('profit_per_km',profit/km if profit is not None and km else None),'margin':corrected('margin',profit/inputs.price*100 if profit is not None and inputs.price else None),'fuel_rate':rate_override if rate_override is not None else (report_fuel/km*100 if report_fuel is not None and km else None)}


# The archive keys are intentionally kept separate from the live calculation keys.
RESULT_FIELDS = {
    'fuel': ('fuel_cost', 'Витрати на пальне'), 'adblue': ('adblue_cost', 'Витрати на AdBlue'),
    'depreciation': ('depreciation_cost', 'Амортизація і кредит'), 'wage': ('driver_cost', 'Оплата водія'),
    'total': ('expenses', 'Загальні витрати'), 'profit': ('profit', 'Прибуток'),
    'cost_per_km': ('cost_per_km', 'Собівартість'), 'profit_per_km': ('profit_per_km', 'Прибуток на кілометр'),
    'margin': ('margin', 'Маржа'),
}
REPORT_LABELS={key:label for key,(_archive,label) in RESULT_FIELDS.items()} | {
    'fuel_rate':'Витрата пального, л/100 км','kilometers':'Пробіг, км','fuel_litres':'Пальне, л',
    'report_number':'Номер у звіті','source_number':'Номер у звіті','date':'Дата','empty_route':'Переїзд',
    'loading':'Точка завантаження','unloading':'Точка розвантаження','route':'Маршрут',
}

def make_result_cells(values, kind):
    return [{'key':key,'value':values.get(archive_key if kind == 'archive' else key),'kind':kind}
            for key,(archive_key,label) in RESULT_FIELDS.items()]

def archive_revision(row):
    import hashlib, json
    return hashlib.sha256(json.dumps(row.report_corrections,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

class ArchivePricesForm(forms.Form):
    revision=forms.CharField(widget=forms.HiddenInput)
    revenue=forms.DecimalField(label='Ціна рейсу, грн',required=False,min_value=0,max_digits=12,decimal_places=2)
    fuel_price=forms.DecimalField(label='Ціна пального, грн/л',required=False,min_value=0,max_digits=8,decimal_places=2)
    adblue_price=forms.DecimalField(label='Ціна AdBlue, грн/л',required=False,min_value=0,max_digits=8,decimal_places=2)

ARCHIVE_EDIT_FIELDS = ('daily_rate','days','bonus_per_km','adblue_price','fuel_price','fuel_rate','adblue_rate','depreciation_per_km','credit_per_km','revenue','extra_cost')

class ArchiveEditForm(forms.Form):
    revision=forms.CharField(widget=forms.HiddenInput)

for _key in ARCHIVE_EDIT_FIELDS:
    _field=(forms.DecimalField(label='Витрата пального, л/100 км',required=False,min_value=0,max_digits=7,decimal_places=2)
            if _key == 'fuel_rate' else TripEconomics._meta.get_field('price' if _key == 'revenue' else _key).formfield(required=False))
    ArchiveEditForm.base_fields[_key]=_field

def guard(request):
    if not request.user.manages_fleet: raise PermissionDenied


def economics_revision(record):
    return record.updated_at.isoformat() if record else ''


def economics_prefix(pk, part=None):
    return f'trip-{pk}-{part}' if part is not None else f'trip-{pk}'


def month_manual(row):
    amounts = row.part_amounts
    legacy = {field: str(amounts[key]) for field, key in (('wage', 'wage'), ('total', 'expenses'))
              if amounts.get(key) is not None}
    return {**legacy, **row.trip.month_split.get('report_cells', {}).get(str(row.part_number), {})}


def month_economics(row, defaults=None):
    try:
        original = row.trip.economics
    except TripEconomics.DoesNotExist:
        original = TripEconomics(**{
            name: value for name, value in economics_initial(row.trip, None, defaults).items()
            if name in EconomicsForm.Meta.fields
        })
    rates = {name: getattr(original, name) for name in EconomicsForm.Meta.fields
             if name not in ('price', 'days', 'extra_cost')}
    stored = row.trip.month_split.get('report_inputs', {}).get(str(row.part_number), {})
    values = {**rates, 'price': row.part_amounts.get('price'),
              **{name: Decimal(value) if value is not None else None for name, value in stored.items()}}
    return TripEconomics(**values, report_overrides={'manual_v2': month_manual(row)})


def month_revision(row, record=None):
    import hashlib
    import json
    record = record or month_economics(row)
    values = [str(getattr(record, name)) for name in EconomicsForm.Meta.fields]
    payload = [values, record.report_overrides, str(row.part_date), row.distance_km,
               str(row.part_fuel_litres)]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def report_part(trip, part):
    for row in accounting_rows(trip):
        if isinstance(row, MonthPart) and row.part_number == part:
            return row
    raise Http404

def archive_effective(row):
    """Preserve the imported snapshot and recalculate only affected or missing values."""
    from .management.commands.import_driver_reports import number
    values=dict(row.source_values or {}) | dict(row.report_corrections or {})
    if 'fuel_litres' not in values:
        values['fuel_litres']=next((item.get('value') for item in (row.display_values or {}).get('extra_columns',[]) if item.get('column')=='AB'),None)
    changed=set(row.report_corrections or {})
    def n(key): return number(values.get(key))
    def product(*items):
        if any(item is None for item in items): return None
        result=Decimal('1')
        for item in items: result*=item
        return result
    def derived(key,deps,compute):
        if key in changed: return
        if n(key) is None or changed.intersection(deps):
            values[key]=compute()
            if changed.intersection(deps): changed.add(key)
    def ratio(a,b,factor=1):
        x,y=n(a),n(b)
        return x/y*factor if x is not None and y else None
    derived('fuel_litres',('kilometers','fuel_rate'),lambda:product(n('kilometers'),n('fuel_rate'),Decimal('.01')))
    derived('fuel_cost',('kilometers','fuel_rate','fuel_price','fuel_litres'),lambda:product(n('fuel_litres'),n('fuel_price')))
    derived('adblue_cost',('kilometers','adblue_rate','adblue_price'),lambda:product(n('kilometers'),n('adblue_rate'),n('adblue_price'),Decimal('.01')))
    derived('depreciation_cost',('kilometers','depreciation_per_km','credit_per_km'),lambda:product(n('kilometers'),n('depreciation_per_km')+n('credit_per_km')) if n('depreciation_per_km') is not None and n('credit_per_km') is not None else None)
    derived('driver_cost',('daily_rate','days','kilometers','bonus_per_km'),lambda:n('daily_rate')*n('days')+n('kilometers')*n('bonus_per_km') if all(n(k) is not None for k in ('daily_rate','days','kilometers','bonus_per_km')) else None)
    def total():
        parts=[n(k) for k in ('fuel_cost','adblue_cost','depreciation_cost','driver_cost','extra_cost')]
        return sum(parts,Decimal('0')) if all(p is not None for p in parts) else None
    derived('expenses',('fuel_cost','adblue_cost','depreciation_cost','driver_cost','extra_cost'),total)
    derived('profit',('revenue','expenses'),lambda:n('revenue')-n('expenses') if n('revenue') is not None and n('expenses') is not None else None)
    derived('cost_per_km',('expenses','kilometers'),lambda:ratio('expenses','kilometers'))
    derived('profit_per_km',('profit','kilometers'),lambda:ratio('profit','kilometers'))
    derived('margin',('profit','revenue'),lambda:ratio('profit','revenue',100))
    return values

@login_required
@require_POST
def edit_archive_cell(request,pk):
    guard(request)
    from .management.commands.import_driver_reports import KEYS
    field=request.POST.get('field','')
    text_fields={'date','empty_route','loading','unloading','route','source_number'}
    if field not in set(KEYS)|{'fuel_litres','source_number'}: return JsonResponse({'error':'Невідоме поле.'},status=400)
    form=forms.Form(request.POST)
    form.fields['revision']=forms.CharField()
    form.fields['value']=(forms.DateField(required=False,input_formats=['%d.%m.%Y','%Y-%m-%d']) if field=='date' else forms.CharField(required=False,max_length=500,strip=True) if field in text_fields else forms.DecimalField(required=False,max_digits=14,decimal_places=2,min_value=None if field in ('profit','profit_per_km','margin') else 0))
    if not form.is_valid(): return JsonResponse({'error':'Перевірте введене значення.'},status=400)
    with transaction.atomic():
        row=get_object_or_404(DriverReportHistory.objects.select_for_update(),pk=pk)
        if form.cleaned_data['revision']!=archive_revision(row): return JsonResponse({'error':'Запис змінився. Оновіть сторінку.'},status=409)
        corrections=dict(row.report_corrections or {})
        before=corrections.get(field)
        value=form.cleaned_data['value']
        if value is None or value=='': corrections.pop(field,None)
        else: corrections[field]=str(value)
        row.report_corrections=corrections;row.save(update_fields=['report_corrections'])
        from .views import event
        event(request.user,'Виправлено клітинку архівного звіту',detail=f'{row.source_sheet}, рядок {row.source_row}: {field}: {before or "оригінал"} → {value if value not in (None, "") else "оригінал"}')
        return JsonResponse({'revision':archive_revision(row)})

def history_totals(rows):
    from .management.commands.import_driver_reports import number
    result={}
    for key in ('kilometers','revenue','expenses','profit'):
        values=[number(archive_effective(row).get(key)) for row in rows]
        valid=[value for value in values if value is not None]
        result[key]=sum(valid,Decimal('0')) if valid else None
        result[key+'_missing']=len(values)-len(valid)
    return result

def live_financial_totals(trips):
    totals={'revenue':None,'expenses':None,'profit':None,'complete':0,'count':len(trips)}
    for trip in trips:
        if isinstance(trip, MonthPart):
            economics = None
            price = month_economics(trip).price
        else:
            try: economics=trip.economics
            except TripEconomics.DoesNotExist: continue
            price = economics.price
        result=finances(trip,economics)
        for key,value in [('revenue',price),('expenses',result.get('total')),('profit',result.get('profit'))]:
            if value is not None: totals[key]=(totals[key] or Decimal('0'))+value
        if result.get('profit') is not None: totals['complete']+=1
    return totals

PERIOD_TOTAL_FIELDS = [
    ('kilometers', 'Пробіг', 'км'), ('days', 'Днів за рейсами', 'дн.'), ('fuel_litres', 'Витрачено пального', 'л'),
    ('revenue', 'Ціна рейсів', 'грн'), ('wage', 'Оплата водія / бонус', 'грн'),
    ('fuel_cost', 'Витрати на пальне', 'грн'), ('adblue_cost', 'Витрати на AdBlue', 'грн'),
    ('depreciation_cost', 'Амортизація і кредит', 'грн'), ('extra_cost', 'Додаткові витрати', 'грн'),
    ('expenses', 'Загальні витрати', 'грн'), ('profit', 'Прибуток', 'грн'),
]

def period_totals(history, trips):
    """Sum recorded additive values, preserving missing values and separate sources."""
    from .management.commands.import_driver_reports import number
    def summarize(rows):
        result = {}
        for key, label, unit in PERIOD_TOTAL_FIELDS:
            values = [row.get(key) for row in rows]
            known = [value for value in values if value is not None]
            result[key] = {'key': key, 'value': sum(known, Decimal('0')) if known else None,
                           'known': len(known), 'missing': len(values) - len(known), 'label': label, 'unit': unit}
        return result
    archived = []
    for row in history:
        values = archive_effective(row)
        raw_ab = values.get('fuel_litres')
        archived.append({
            'kilometers': number(values.get('kilometers')), 'days': number(values.get('days')), 'fuel_litres': number(raw_ab),
            'revenue': number(values.get('revenue')), 'wage': number(values.get('driver_cost')),
            'fuel_cost': number(values.get('fuel_cost')),
            'adblue_cost': number(values.get('adblue_cost')),
            'depreciation_cost': number(values.get('depreciation_cost')), 'extra_cost': number(values.get('extra_cost')),
            'expenses': number(values.get('expenses')), 'profit': number(values.get('profit')),
        })
    live = []
    for trip in trips:
        if isinstance(trip, MonthPart):
            inputs = month_economics(trip)
            results = finances(trip, inputs)
            live.append({'kilometers': report_kilometers(trip, inputs), 'revenue': results['price'],
                         'days': inputs.days, 'extra_cost': inputs.extra_cost,
                         'fuel_cost': results['fuel'], 'adblue_cost': results['adblue'],
                         'depreciation_cost': results['depreciation'],
                         'wage': results['wage'], 'expenses': results['total'], 'profit': results['profit'],
                         'fuel_litres': results['report_fuel_litres']})
            continue
        try: economics = trip.economics
        except TripEconomics.DoesNotExist: economics = None
        result = finances(trip, economics)
        live.append({
            'kilometers': report_kilometers(trip,economics), 'days': economics.days if economics else None, 'fuel_litres': result.get('report_fuel_litres',number(trip.fuel_used_l)),
            'revenue': economics.price if economics else None, 'wage': result.get('wage'),
            'fuel_cost': result.get('fuel'), 'adblue_cost': result.get('adblue'),
            'depreciation_cost': result.get('depreciation'), 'extra_cost': (economics.extra_cost + result['other_uah']) if economics and economics.extra_cost is not None and not result['foreign'] else None,
            'expenses': result.get('total'), 'profit': result.get('profit'),
        })
    return {'archive': summarize(archived), 'live': summarize(live)}

def report_insights(history, trips):
    """Compute comparable ratios only from rows with both inputs present."""
    from .management.commands.import_driver_reports import number
    def calculate(items):
        result={'count':len(items),'loss_count':0,'profit_count':0,'missing_profit':0,'revenue_km_count':0,'margin_count':0,'fuel_count':0}
        revenue_sum=revenue_km=margin_profit=margin_revenue=fuel_l=fuel_km=Decimal('0')
        for item in items:
            km,revenue,profit,litres=(item.get(key) for key in ('km','revenue','profit','litres'))
            if profit is None: result['missing_profit']+=1
            else:
                result['profit_count']+=1
                if profit < 0: result['loss_count']+=1
            if km is not None and km>0 and revenue is not None:
                revenue_sum+=revenue;revenue_km+=km;result['revenue_km_count']+=1
            margin=item.get('margin')
            if revenue is not None and revenue>0 and margin is not None:
                margin_revenue+=revenue; margin_profit+=revenue*margin/100;result['margin_count']+=1
            if km is not None and km>0 and litres is not None:
                fuel_l+=litres;fuel_km+=km;result['fuel_count']+=1
        result.update(revenue_per_km=revenue_sum/revenue_km if revenue_km else None,
                      margin=margin_profit/margin_revenue*100 if margin_revenue else None,
                      fuel_rate=fuel_l/fuel_km*100 if fuel_km else None)
        return result
    historic=[]
    for row in history:
        values=archive_effective(row)
        historic.append({'km':number(values.get('kilometers')),'revenue':number(values.get('revenue')),'profit':number(values.get('profit')),'margin':number(values.get('margin')),'litres':number(values.get('fuel_litres'))})
    live=[]
    for trip in trips:
        if isinstance(trip, MonthPart):
            inputs = month_economics(trip)
            results = finances(trip, inputs)
            live.append({'km': report_kilometers(trip, inputs), 'revenue': results['price'], 'profit': results['profit'],
                         'margin': results['margin'], 'litres': results['report_fuel_litres']})
            continue
        try: economics=trip.economics
        except TripEconomics.DoesNotExist: economics=None
        result=finances(trip,economics)
        live.append({'km':report_kilometers(trip,economics),'revenue':economics.price if economics else None,'profit':result.get('profit'),'margin':result.get('margin'),'litres':result.get('report_fuel_litres',number(trip.fuel_used_l))})
    return {'historical':calculate(historic),'live':calculate(live)}

@login_required
def overview(request):
    guard(request)
    users=User.objects.filter(role='driver').order_by('full_name')
    period=PeriodForm(request.GET or None)
    trip_query=Trip.objects.filter(Q(status='completed') | Q(transfers__odometer_km__isnull=False, status__in=Trip.ACTIVE)).distinct()
    trip_query=with_accounting_transfers(trip_query.select_related('economics','driver','vehicle').prefetch_related('expenses','stops'))
    completed=[row for trip in trip_query for row in accounting_rows(trip)
               if (not isinstance(row, DriverPart) or row.closed_at) and in_report_period(row,'live',period)]
    live_driver={}
    for item in completed: live_driver.setdefault(item.driver_id,[]).append(item)
    rows=[{'driver':user,'live':len({row.pk for row in live_driver.get(user.pk,[])}), 'totals':period_totals([],live_driver.get(user.pk,[]))['live'], 'metrics':report_insights([],live_driver.get(user.pk,[]))['live']} for user in users]
    comparable=[row for row in rows if row['totals']['kilometers']['value'] is not None]
    comparable.sort(key=lambda row:row['totals']['kilometers']['value'],reverse=True)
    max_km=max((row['totals']['kilometers']['value'] for row in comparable),default=Decimal('0'))
    distance_chart=[{'driver':row['driver'],'value':row['totals']['kilometers']['value'],
                     'missing':row['totals']['kilometers']['missing'],
                     'width':round(row['totals']['kilometers']['value']*100/max_km, 2) if max_km>0 else 0} for row in comparable[:8]]
    active_drivers=sorted((row for row in rows if row['live']),key=lambda row:row['live'],reverse=True)[:8]
    max_trips=max((row['live'] for row in active_drivers),default=0)
    trip_chart=[{'driver':row['driver'],'count':row['live'],'width':round(row['live']*100/max_trips, 2)} for row in active_drivers]
    fuel_drivers=sorted((row for row in rows if row['metrics']['fuel_rate'] is not None),key=lambda row:row['live'],reverse=True)[:8]
    max_rate=max((row['metrics']['fuel_rate'] for row in fuel_drivers),default=Decimal('0'))
    fuel_chart=[{'driver':row['driver'],'value':row['metrics']['fuel_rate'],'known':row['metrics']['fuel_count'],'total':row['live'],
                 'width':round(row['metrics']['fuel_rate']*100/max_rate, 2) if max_rate>0 else 0} for row in fuel_drivers]
    totals=period_totals([],completed)['live']
    monthly={}
    missing_date=0
    for trip in completed:
        day=report_date(trip,'live')
        if day is None: missing_date+=1;continue
        month=day.strftime('%Y-%m')
        monthly[month]=monthly.get(month,0)+1
    months=sorted(monthly.items())[-8:]
    max_month=max((count for _,count in months),default=0)
    timeline = []
    for key, count in months:
        height = round(count * 100 / max_month, 3)
        timeline.append({
            'label': f'{key[5:]}.{key[:4]}',
            'count': count,
            'height': height,
            'top': round(100 - height, 3),
        })
    return render(request,'fleet/driver_reports.html',{'drivers':rows,'live_total':len(completed),'unique_trip_count':len({row.pk for row in completed}),'totals':totals,'insight':report_insights([],completed)['live'],'distance_chart':distance_chart,'trip_chart':trip_chart,'fuel_chart':fuel_chart,'max_rate':max_rate,'timeline':timeline,'max_month':max_month,'missing_date':missing_date,'period':period})

class PeriodForm(forms.Form):
    start=forms.DateField(label='З',required=False,widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    end=forms.DateField(label='По',required=False,widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'}))
    def clean(self):
        data=super().clean()
        if data.get('start') and data.get('end') and data['start']>data['end']:
            raise forms.ValidationError('Початок періоду має бути не пізніше завершення.')
        return data

def report_context(driver=None,label=None,period=None,query=''):
    historical=DriverReportHistory.objects.filter(driver=driver) if driver else DriverReportHistory.objects.filter(driver__isnull=True,driver_label=label)
    trips=Trip.objects.none()
    if driver:
        trips=Trip.objects.filter(
            Q(status='completed', driver=driver) |
            (Q(status__in=[*Trip.ACTIVE, 'completed'], transfers__odometer_km__isnull=False) &
             (Q(driver=driver) | Q(transfers__previous_driver=driver) | Q(transfers__next_driver=driver)))
        ).distinct()
        trips=with_accounting_transfers(trips.select_related('vehicle','driver','economics').prefetch_related('expenses','stops'))
    historical=[row for row in historical if in_report_period(row,'archive',period)]
    trips=[row for trip in trips for row in accounting_rows(trip)
           if row.driver_id == driver.pk and in_report_period(row,'live',period)]
    defaults=DriverEconomicsDefaults.objects.filter(pk=1).first() or DriverEconomicsDefaults()
    for row in historical:
        row.display=(row.display_values or row.source_values) | row.report_corrections
        if 'date' in row.report_corrections and report_date(row,'archive'): row.display['date']=report_date(row,'archive').strftime('%d.%m.%Y')
        row.report_revision=archive_revision(row)
        effective=archive_effective(row)
        for archive_key,_label in RESULT_FIELDS.values():
            if row.report_corrections or row.display.get(archive_key) in (None,''):
                row.display[archive_key]=floatformat(effective.get(archive_key),2) if effective.get(archive_key) is not None else None
        row.result_cells=make_result_cells(row.display,"archive")
        for cell in row.result_cells:
            key=RESULT_FIELDS[cell['key']][0]
            cell['field']=key;cell['manual']=row.report_corrections.get(key,'');cell['row_pk']=row.pk;cell['revision']=archive_revision(row)
        row.source_number = row.report_corrections.get('source_number',row.source_raw[0] if row.source_sheet != 'Базюнь підмінний Зерновоз' and row.source_raw else None)
        row.extra_ab = effective.get('fuel_litres')
        from .management.commands.import_driver_reports import number
        raw=row.source_values | row.report_corrections
        row.prices_form=ArchivePricesForm(initial={'revision':archive_revision(row),**{key:number(raw.get(key)) for key in ('revenue','fuel_price','adblue_price')}})
        row.prices_corrected=bool(row.report_corrections)
        row.edit_form=ArchiveEditForm(prefix=f'archive-{row.pk}', initial={'revision':archive_revision(row),**{key:number(raw.get(key)) for key in ARCHIVE_EDIT_FIELDS}})
        from .management.commands.import_driver_reports import KEYS
        offset=0 if row.source_sheet=='Базюнь підмінний Зерновоз' else 1
        row.report_formula={key:bool(len(row.source_formulas)>offset+i and str(row.source_formulas[offset+i]).lstrip().startswith('=')) for i,key in enumerate(KEYS)}
        row.report_formula['source_number']=bool(offset and row.source_formulas and str(row.source_formulas[0]).lstrip().startswith('='))
        for key in ARCHIVE_EDIT_FIELDS:
            if row.report_formula.get(key): row.edit_form.fields[key].widget.attrs['data_formula']='1'
            if key in row.report_corrections: row.edit_form.fields[key].widget.attrs['data_corrected']='1'
        labels=REPORT_LABELS | {archive_key:label for archive_key,label in RESULT_FIELDS.values()}
        row.correction_list=[{'label':row.edit_form.fields[key].label if key in row.edit_form.fields else labels.get(key,key),
                              'original':(next((item.get('value') for item in (row.display_values or {}).get('extra_columns',[]) if item.get('column')=='AB'),None) if key=='fuel_litres' else row.source_raw[0] if key=='source_number' and row.source_raw else row.source_values.get(key)),
                              'current':value} for key,value in row.report_corrections.items()]
    for trip in trips:
        monthly = isinstance(trip, MonthPart)
        if monthly:
            trip.report_economics = month_economics(trip, defaults)
            trip.report_finances = finances(trip, trip.report_economics)
        else:
            try: trip.report_economics=trip.economics;trip.report_finances=finances(trip,trip.economics)
            except TripEconomics.DoesNotExist:
                trip.report_economics=None
                preview=economics_initial(trip,None,defaults); preview.pop("revision",None)
                trip.report_finances=finances(trip,TripEconomics(trip=trip,**preview))
        args = [trip.pk, trip.part_number] if monthly else [trip.pk]
        trip.sheet_cell_url = reverse('driver_report_fuel_rate', args=args)
        trip.sheet_preview_url = reverse('driver_economics_preview', args=args)
        trip.sheet_edit_url = reverse('driver_economics_edit', args=args)
        trip.result_cells=make_result_cells(trip.report_finances,"live")
        trip.report_fuel_manual=(trip.report_economics.report_overrides or {}).get('manual_v2',{}).get('fuel_rate','') if trip.report_economics else ''
        trip.report_revision=month_revision(trip, trip.report_economics) if monthly else economics_revision(trip.report_economics)
        trip.report_kilometers=report_kilometers(trip,trip.report_economics)
        trip.report_km_manual=(trip.report_economics.report_overrides or {}).get('manual_v2',{}).get('kilometers','') if trip.report_economics else ''
        trip.report_manual=(trip.report_economics.report_overrides or {}).get('manual_v2',{}) if trip.report_economics else {}
        points=[point for point in trip.stops.all() if point.state!='cancelled'] if trip.route_enabled else []
        loading='; '.join(point.full_address for point in points if point.kind=='load') or trip.origin
        unloading='; '.join(point.full_address for point in points if point.kind=='unload') or trip.destination
        route_points=[point.full_address for point in points] if points else [trip.origin,trip.destination]
        start=(trip.acceptance_location or '').strip()
        if start and (not route_points or start.casefold()!=route_points[0].strip().casefold()):
            route_points.insert(0,start)
        route=' → '.join(route_points)
        trip.report_fields={
            'report_number':trip.report_manual.get('report_number', f'№{trip.part_label}' if monthly else f'№{trip.pk}'),
            'date':report_date(trip,'live').strftime('%d.%m.%Y') if report_date(trip,'live') else '',
            'empty_route':trip.report_manual.get('empty_route',f'{trip.acceptance_location} → {trip.origin}' if trip.acceptance_location and (not monthly or trip.part_number == 1) else ''),
            'loading':trip.report_manual.get('loading',loading),
            'unloading':trip.report_manual.get('unloading',unloading),
            'route':trip.report_manual.get('route',route),
        }
        if isinstance(trip, DriverPart):
            trip.report_fields['route'] = trip.report_manual.get('route', f'{trip.start_location} → {trip.end_location}')
        import copy
        base_economics=copy.copy(trip.report_economics) if trip.report_economics else None
        if base_economics:
            base_economics.report_overrides={key:value for key,value in (base_economics.report_overrides or {}).items() if key!='manual_v2'}
        base_finances=finances(trip,base_economics)
        original_date = trip.part_date if monthly else loading_arrival_date(trip)
        original_values=base_finances | {'kilometers':trip.distance_km,
            'fuel_litres':trip.part_fuel_litres if monthly else trip.fuel_used_l,
            'report_number':f'№{trip.part_label}' if monthly else f'№{trip.pk}',
            'date':original_date.strftime('%d.%m.%Y') if original_date else '',
            'empty_route':f'{trip.acceptance_location} → {trip.origin}' if trip.acceptance_location and (not monthly or trip.part_number == 1) else '',
            'loading':loading,'unloading':unloading,'route':route}
        trip.correction_list=[{'label':REPORT_LABELS.get(key,key),'original':original_values.get(key),'current':value} for key,value in trip.report_manual.items()]
        for cell in trip.result_cells:
            cell['manual']=(trip.report_economics.report_overrides or {}).get('manual_v2',{}).get(cell['key'],'') if trip.report_economics else ''
            cell['trip_pk']=trip.pk
            cell['edit_url']=trip.sheet_cell_url
            cell['revision']=trip.report_revision
        initial = {'revision': trip.report_revision} if monthly else economics_initial(trip,trip.report_economics,defaults)
        trip.economics_form=EconomicsForm(instance=trip.report_economics,initial=initial,
                                          prefix=economics_prefix(trip.pk, trip.part_number if monthly else None))
    import re
    def terms(value):
        return re.sub(r'[№#]',' ',str(value).casefold()).split()
    search_terms=terms(query)
    number_query=re.fullmatch(r'\s*[№#]\s*(\d+)\s*',query)
    def matches(*values):
        text=' '.join(str(v or '') for v in values).casefold()
        return all(term in text for term in search_terms)
    if search_terms:
        historical=[row for row in historical if (str(row.source_number).lstrip('№# ')==number_query.group(1) if number_query else matches(row.source_number,row.display.get('date'),row.display.get('empty_route'),row.display.get('loading'),row.display.get('unloading'),row.display.get('route')))]
        trips=[trip for trip in trips if (str(trip.report_fields['report_number']).lstrip('№# ')==number_query.group(1) or str(trip.pk)==number_query.group(1) if number_query else matches(trip.report_fields['report_number'],trip.pk,trip.report_fields['date'],trip.report_fields['empty_route'],trip.report_fields['loading'],trip.report_fields['unloading'],trip.report_fields['route'],trip.report_tractor_plate))]
    trips.sort(key=lambda trip: (report_date(trip, 'live') or date.min, trip.pk), reverse=True)
    closed_trips = [row for row in trips if not isinstance(row, DriverPart) or row.closed_at]
    insights=report_insights(historical,closed_trips)
    return {'driver':driver,'name':driver.full_name if driver else label,'historical':historical,'trips':trips,
            'closed_trips':closed_trips,'history_count':len(historical),'trip_count':len(closed_trips),
            'history_sums':history_totals(historical),'live_finance':live_financial_totals(closed_trips),
            'period_totals':period_totals(historical,closed_trips),
            'insight_groups':[('Архів таблиці',insights['historical']),('Рейси сайту',insights['live'])],
            'period':period,'query':query}

@login_required
def detail(request,pk):
    guard(request);driver=get_object_or_404(User,pk=pk,role='driver')
    context=report_context(driver=driver,period=PeriodForm(request.GET or None),query=request.GET.get('q','').strip()[:150])
    if request.user.role=='moderator':
        from .permissions_models import ModeratorPermissionSettings
        permissions,_=ModeratorPermissionSettings.objects.get_or_create(pk=1)
        context['can_view_driver_documents']=permissions.view_documents
    else: context['can_view_driver_documents']=True
    return render(request,'fleet/driver_report_detail.html',context)

@login_required
def driver_ttns(request,pk):
    from django.core.paginator import Paginator
    from django.db.models import Prefetch
    from .models import Document
    from .views import trips_for
    guard(request);driver=get_object_or_404(User,pk=pk,role='driver')
    docs=Document.objects.filter(kind__in=[Document.Kind.TTN,Document.Kind.SIGNED_TTN]).select_related('stop').order_by('stop__position','uploaded_at','pk')
    trips=trips_for(request.user).filter(driver=driver,documents__kind__in=[Document.Kind.TTN,Document.Kind.SIGNED_TTN],documents__deleted_at__isnull=True).order_by('-planned_date','-pk').distinct().prefetch_related(Prefetch('documents',queryset=docs,to_attr='ttn_documents'))
    page=Paginator(trips,20).get_page(request.GET.get('page'))
    template='fleet/driver_ttn_content.html' if request.GET.get('view')=='dialog' else 'fleet/driver_report_documents.html'
    return render(request,template,{'driver':driver,'page':page,'dialog_mode':request.GET.get('view')=='dialog'})

@login_required
def unmatched_detail(request,label):
    guard(request)
    if not DriverReportHistory.objects.filter(driver__isnull=True,driver_label=label).exists():
        from django.http import Http404
        raise Http404
    return render(request,'fleet/driver_report_detail.html',report_context(label=label,period=PeriodForm(request.GET or None),query=request.GET.get('q','').strip()[:150]))

@login_required
@require_POST
def edit_archive_prices(request,pk):
    guard(request)
    with transaction.atomic():
        row=get_object_or_404(DriverReportHistory.objects.select_for_update(),pk=pk)
        inline=request.POST.get('inline') == '1'
        prefix=f'archive-{row.pk}'
        form=ArchiveEditForm(request.POST,prefix=prefix) if inline else ArchivePricesForm(request.POST)
        if not form.is_valid():
            if inline: return HttpResponse('<ul class="errorlist"><li>Перевірте значення: введіть невід’ємні числа з не більш ніж двома знаками після коми.</li></ul>',status=400)
            messages.error(request,'Перевірте ціни: введіть невід’ємні числа з не більш ніж двома знаками після коми.')
        elif form.cleaned_data['revision']!=archive_revision(row):
            if inline: return HttpResponse('<ul class="errorlist"><li>Цей запис уже змінено. Оновіть сторінку.</li></ul>',status=409)
            messages.error(request,'Цей запис уже змінено. Оновіть сторінку та повторіть редагування.')
        else:
            corrections=dict(row.report_corrections)
            from .management.commands.import_driver_reports import number
            changes=[]
            for key in (ARCHIVE_EDIT_FIELDS if inline else ('revenue','fuel_price','adblue_price')):
                if inline and f'{prefix}-{key}' not in request.POST: continue
                value=form.cleaned_data[key]
                previous=number((row.source_values | corrections).get(key))
                if value != previous:
                    if value == number(row.source_values.get(key)):
                        corrections.pop(key,None)
                    else:
                        corrections[key]=str(value) if value is not None else None
                    changes.append(f'{form.fields[key].label}: {previous if previous is not None else "—"} → {value if value is not None else "—"}')
            if changes:
                row.report_corrections=corrections;row.save(update_fields=['report_corrections'])
                from .views import event
                event(request.user,'Виправлено дані архівного звіту',detail=f'{row.source_sheet}, рядок {row.source_row}: '+ '; '.join(changes))
                messages.success(request,'Ціни виправлено. Початкові дані збережено; архівні підсумки потрібно перевірити.')
            else: messages.info(request,'Ціни не змінилися.')
    if row.driver_id: return redirect('driver_report_detail',pk=row.driver_id)
    return redirect('driver_report_unmatched',label=row.driver_label)

class EconomicsForm(forms.ModelForm):
    revision=forms.CharField(required=False,widget=forms.HiddenInput)
    class Meta:
        model=TripEconomics
        fields=['price','daily_rate','days','bonus_per_km','fuel_price','adblue_price','adblue_rate','depreciation_per_km','credit_per_km','extra_cost']
        help_texts={'extra_cost':'Додаткові витрати поза витратами, які вже записав водій. Якщо таких витрат немає, введіть 0.'}

@login_required
@require_POST
def edit_fuel_rate(request,pk,part=None):
    guard(request)
    field=request.POST.get('field','fuel_rate')
    text_fields=('report_number','date','empty_route','loading','unloading','route')
    if field not in ('fuel_rate','kilometers','fuel_litres',*text_fields,*RESULT_FIELDS): return JsonResponse({'error':'Невідоме поле.'},status=400)
    form=forms.Form(request.POST)
    form.fields['value']=(forms.DateField(required=False,input_formats=['%d.%m.%Y','%Y-%m-%d']) if field=='date' else forms.CharField(required=False,max_length=500) if field in text_fields else forms.DecimalField(required=False,min_value=None if field in ('profit','profit_per_km','margin') else 0,max_digits=14,decimal_places=2))
    form.fields['revision']=forms.CharField(required=False)
    if not form.is_valid(): return JsonResponse({'error':'Перевірте введене значення.'},status=400)
    with transaction.atomic():
        statuses = [*Trip.ACTIVE, 'completed'] if part is not None else ['completed']
        trip=get_object_or_404(Trip.objects.select_for_update(),pk=pk,status__in=statuses)
        if part is not None:
            row = report_part(trip, part)
            if form.cleaned_data['revision'] != month_revision(row):
                return JsonResponse({'error': 'Рядок уже змінено. Оновіть сторінку.'}, status=409)
            part_key = str(part)
            by_part = dict(trip.month_split.get('report_cells', {}))
            manual = dict(by_part.get(part_key, {}))
            value = form.cleaned_data['value']
            if value is None:
                manual.pop(field, None)
                legacy_key = {'wage': 'wage', 'total': 'expenses'}.get(field)
                if legacy_key:
                    trip.month_split.get('amounts', {}).get(part_key, {}).pop(legacy_key, None)
            else:
                manual[field] = str(value)
            by_part[part_key] = manual
            trip.month_split['report_cells'] = by_part
            trip.save(update_fields=['month_split'])
            from .views import event
            event(request.user, 'Виправлено клітинку частини рейсу', trip, f'{row.part_label} · {field}')
            return JsonResponse({'revision': month_revision(row)})
        record=TripEconomics.objects.select_for_update().filter(trip=trip).first()
        if form.cleaned_data['revision'] != (record.updated_at.isoformat() if record else ''):
            return JsonResponse({'error':'Рейс уже змінено. Оновіть сторінку.'},status=409)
        if record is None: record=snapshot_completion_rates(trip)
        overrides=dict(record.report_overrides or {})
        manual=dict(overrides.get('manual_v2') or {})
        before=manual.get(field)
        value=form.cleaned_data['value']
        if value is None: manual.pop(field,None)
        else: manual[field]=str(value)
        if manual: overrides['manual_v2']=manual
        else: overrides.pop('manual_v2',None)
        record.report_overrides=overrides
        record.save(update_fields=['report_overrides','updated_at'])
        from .views import event
        event(request.user,'Виправлено формулу у звіті',trip,f'{field}: {before or "автоматично"} → {value if value is not None else "автоматично"}')
        return JsonResponse({'revision':record.updated_at.isoformat()})

def economics_initial(trip, existing, defaults=None):
    initial={'revision':existing.updated_at.isoformat() if existing else ''}
    if existing is None:
        if defaults is None: defaults=DriverEconomicsDefaults.objects.filter(pk=1).first() or DriverEconomicsDefaults()
        for name in ('daily_rate','days','bonus_per_km','adblue_price','fuel_price','adblue_rate','credit_per_km','price','extra_cost'):
            value=getattr(defaults,name)
            if value is not None: initial[name]=value
        kind=trip.completed_vehicle_kind if trip.completed_vehicle_kind is not None else trip.vehicle.kind
        depreciation=defaults.depreciation_tent if kind == 'tent' else defaults.depreciation_grain if kind == 'grain' else None
        if depreciation is not None: initial['depreciation_per_km']=depreciation
    return initial

def snapshot_completion_rates(trip):
    """Keep the current rates for a newly completed trip without replacing edits."""
    defaults=DriverEconomicsDefaults.objects.filter(pk=1).first() or DriverEconomicsDefaults()
    values=economics_initial(trip,None,defaults);values.pop('revision',None)
    return TripEconomics.objects.get_or_create(trip=trip,defaults=values)[0]

@login_required
@require_POST
def preview_economics(request,pk,part=None):
    guard(request)
    statuses = [*Trip.ACTIVE, 'completed'] if part is not None else ['completed']
    trip=get_object_or_404(Trip.objects.select_related('vehicle').prefetch_related('expenses'),pk=pk,status__in=statuses)
    form=EconomicsForm(request.POST, prefix=economics_prefix(trip.pk, part))
    if not form.is_valid():
        return JsonResponse({'error':'Перевірте введені числа; попередній розрахунок недоступний.'},status=400)
    inputs=TripEconomics(**{name:form.cleaned_data[name] for name in EconomicsForm.Meta.fields})
    row = report_part(trip, part) if part is not None else trip
    saved=month_economics(row) if part is not None else TripEconomics.objects.filter(trip=trip).first()
    if saved: inputs.report_overrides=saved.report_overrides
    values=finances(row,inputs)
    return JsonResponse({'values':{key:str(floatformat(values[key],2)) if values.get(key) is not None else '—' for key in RESULT_FIELDS}})

class DriverDefaultsForm(forms.ModelForm):
    class Meta:
        model=DriverEconomicsDefaults
        fields=['daily_rate','days','bonus_per_km','adblue_price','fuel_price','adblue_rate','depreciation_tent','depreciation_grain','credit_per_km','price','extra_cost']

@login_required
def edit_defaults(request):
    guard(request)
    with transaction.atomic():
        current=DriverEconomicsDefaults.objects.select_for_update().filter(pk=1).first()
        original=current or DriverEconomicsDefaults()
        before={name:getattr(original,name) for name in DriverDefaultsForm.Meta.fields}
        previous_defaults=DriverEconomicsDefaults(**before)
        form=DriverDefaultsForm(request.POST or None,instance=current or DriverEconomicsDefaults())
        if request.method=='POST' and form.is_valid():
            # Preserve the values currently displayed for older trips before changing defaults.
            # The actual historical rates cannot be reconstructed if they were never saved.
            unsaved=Trip.objects.select_for_update(of=('self',)).filter(status='completed',economics__isnull=True).select_related('vehicle')
            for trip in unsaved.iterator(chunk_size=250):
                initial=economics_initial(trip,None,previous_defaults);initial.pop('revision',None)
                TripEconomics.objects.get_or_create(trip=trip,defaults=initial)
            saved=form.save(commit=False);saved.pk=1;saved.save()
            from .views import event
            changes=[f'{form.fields[name].label}: {before[name] if before[name] is not None else "—"} → {getattr(saved,name) if getattr(saved,name) is not None else "—"}' for name in DriverDefaultsForm.Meta.fields if before[name]!=getattr(saved,name)]
            if changes: event(request.user,'Змінено значення звіту водіїв',detail='; '.join(changes)[:1500])
            return redirect('driver_reports')
    return render(request,'fleet/driver_defaults_form.html',{'form':form})

@login_required
def edit_economics(request,pk,part=None):
    guard(request)
    with transaction.atomic():
        statuses = [*Trip.ACTIVE, 'completed'] if part is not None else ['completed']
        trip=get_object_or_404(Trip.objects.select_for_update(),pk=pk,status__in=statuses)
        if part is not None:
            row = report_part(trip, part)
            record = month_economics(row)
            revision = month_revision(row, record)
            prefix = economics_prefix(trip.pk, part) if request.POST.get('inline') == '1' else None
            form = EconomicsForm(request.POST or None, instance=record,
                                 initial={'revision': revision}, prefix=prefix)
            if request.method == 'POST' and form.is_valid():
                if form.cleaned_data['revision'] != revision:
                    form.add_error(None, 'Рядок уже змінено. Оновіть сторінку перед збереженням.')
                else:
                    by_part = dict(trip.month_split.get('report_inputs', {}))
                    values = dict(by_part.get(str(part), {}))
                    for name in EconomicsForm.Meta.fields:
                        if form.add_prefix(name) in request.POST:
                            value = form.cleaned_data[name]
                            values[name] = str(value) if value is not None else None
                    by_part[str(part)] = values
                    trip.month_split['report_inputs'] = by_part
                    trip.save(update_fields=['month_split'])
                    from .views import event
                    event(request.user, 'Оновлено економіку частини рейсу', trip, row.part_label)
                    return redirect('driver_report_detail', pk=row.driver_id)
            return render(request, 'fleet/driver_economics_form.html', {'trip':trip,'form':form})
        existing=TripEconomics.objects.filter(trip=trip).first()
        prior={name:getattr(existing,name,None) for name in EconomicsForm.Meta.fields}
        prefix=f'trip-{trip.pk}' if request.POST.get('inline') == '1' else None
        form=EconomicsForm(request.POST or None,instance=existing,initial=economics_initial(trip,existing),prefix=prefix)
        if request.method=='POST' and form.is_valid():
            if form.cleaned_data['revision']!=(existing.updated_at.isoformat() if existing else ''):
                form.add_error(None,'Ставки вже змінилися. Оновіть сторінку перед збереженням.')
                return render(request,'fleet/driver_economics_form.html',{'trip':trip,'form':form})
            record=form.save(commit=False);record.trip=trip;record.save()
            from .views import event
            changes=[f'{form.fields[name].label}: {prior[name] if prior[name] is not None else "—"} → {form.cleaned_data[name] if form.cleaned_data[name] is not None else "—"}' for name in EconomicsForm.Meta.fields if prior[name]!=form.cleaned_data[name]]
            if changes: event(request.user,'Оновлено економіку рейсу',trip,'; '.join(changes)[:1500])
            return redirect('driver_report_detail',pk=trip.driver_id)
    return render(request,'fleet/driver_economics_form.html',{'trip':trip,'form':form})
