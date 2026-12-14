"""One definition of unresolved dispatcher issues for cards and filtered lists."""
from functools import reduce
from operator import or_
from django.db.models import Q, F, Exists, OuterRef, Case, When, Value, IntegerField, Subquery
from django.db.models.functions import TruncMonth
from .models import Trip, Document, TripTransfer, TripStop, DriverEconomicsDefaults, TripEconomics
from .month_split import accounting_rows

REPORT_FIELDS = [('price','Ціна рейсу'),('daily_rate','Ставка водія'),('days','Кількість днів'),('bonus_per_km','Бонус водія'),('fuel_price','Ціна пального'),('adblue_price','Ціна AdBlue'),('adblue_rate','Витрата AdBlue'),('depreciation_per_km','Амортизація'),('credit_per_km','Кредит'),('extra_cost','Додаткові витрати')]


def missing_split_fields(rows, defaults):
    from .driver_reports import finances, month_economics, report_kilometers

    missing = []
    for row in rows:
        inputs = month_economics(row, defaults)
        labels = [label for field, label in REPORT_FIELDS if getattr(inputs, field) is None]
        if report_kilometers(row, inputs) is None:
            labels.append('Пробіг')
        if finances(row, inputs)['report_fuel_litres'] is None:
            labels.append('Витрачене пальне')
        if labels:
            missing.append(f'Частина №{row.part_label} — {", ".join(labels)}')
    return missing


def missing_regular_fields(trip, defaults):
    from .driver_reports import economics_initial, finances, report_kilometers

    try:
        inputs = trip.economics
    except TripEconomics.DoesNotExist:
        values = economics_initial(trip, None, defaults)
        values.pop('revision', None)
        inputs = TripEconomics(**values)
    missing = [label for field, label in REPORT_FIELDS if getattr(inputs, field) is None]
    if report_kilometers(trip, inputs) is None:
        missing.append('Пробіг')
    if finances(trip, inputs, include_expenses=False)['report_fuel_litres'] is None:
        missing.append('Витрачене пальне')
    return missing


def with_route_months(queryset):
    stops = TripStop.objects.filter(trip_id=OuterRef('pk')).exclude(state='cancelled')
    first_load = stops.filter(kind='load').order_by('position', 'pk')
    last_unload = stops.filter(kind='unload').order_by('-position', '-pk')
    return queryset.annotate(
        has_accounting_transfer=Exists(TripTransfer.objects.filter(
            trip_id=OuterRef('pk'), kind='substitution', odometer_km__isnull=False,
        )),
    ).alias(
        load_month=TruncMonth(Subquery(first_load.values('completed_at')[:1])),
        unload_month=TruncMonth(Subquery(last_unload.values('completed_at')[:1])),
    )


def route_months_differ():
    return (Q(status='completed', route_enabled=True, load_month__isnull=False, unload_month__isnull=False)
            & ~Q(load_month=F('unload_month')))


def report_condition(queryset, regular):
    from .month_split import with_accounting_transfers

    candidates = with_route_months(annotated(queryset)).filter(
        regular | route_months_differ() | Q(status='completed', has_accounting_transfer=True),
    ).select_related(
        'vehicle', 'economics',
    ).prefetch_related('stops')
    defaults = DriverEconomicsDefaults.objects.filter(pk=1).first() or DriverEconomicsDefaults()
    checked_ids, missing_ids = [], []
    for trip in with_accounting_transfers(candidates):
        rows = accounting_rows(trip)
        checked_ids.append(trip.pk)
        missing = missing_split_fields(rows, defaults) if len(rows) > 1 else missing_regular_fields(trip, defaults)
        if missing:
            missing_ids.append(trip.pk)
    return (regular & ~Q(pk__in=checked_ids)) | Q(pk__in=missing_ids)


def issue_snapshot(queryset=None):
    """Return current issues; skips belong to an occurrence, not to a whole trip."""
    import hashlib
    from django.db.models import Prefetch, prefetch_related_objects
    from .routes import route_document_status
    from .models import AttentionSkip
    queryset = queryset if queryset is not None else Trip.objects.all()
    # The snapshot already checks every candidate against the actual report rows.
    rules = reduce(or_, conditions().values()) | route_months_differ() | Q(status='completed', has_accounting_transfer=True)
    base = with_route_months(annotated(queryset)).filter(rules).select_related('vehicle','driver','economics').prefetch_related('stops',Prefetch('documents',queryset=Document.objects.only('trip_id','stop_id','kind','ttn_number'),to_attr='attention_documents')).annotate(
        latest_transfer=Subquery(TripTransfer.objects.filter(trip_id=OuterRef('pk')).order_by('-pk').values('pk')[:1]),
    )
    skips = {(s.trip_id,s.category,s.episode):s for s in AttentionSkip.objects.select_related('skipped_by')}
    issues=[]
    defaults=DriverEconomicsDefaults.objects.filter(pk=1).first() or DriverEconomicsDefaults()
    trips = list(base)
    handovers = [trip for trip in trips if trip.status == 'completed' and trip.has_accounting_transfer]
    if handovers:
        from .month_split import accounting_transfer_prefetch
        prefetch_related_objects(handovers, accounting_transfer_prefetch())
    for trip in trips:
        points=route_document_status(trip,list(trip.stops.all()),documents=[(d.stop_id,d.kind,d.ttn_number) for d in trip.attention_documents]) if trip.route_enabled else []
        document_checks=[{'stop':p,'complete':p.ttn_complete,'missing_numbers':p.missing_ttn_numbers,'label':p.get_kind_display(),'document_label':'ТТН' if p.kind=='load' else 'Підписана ТТН'} for p in points if p.state!='cancelled']
        keys=[]
        if trip.status=='cancelled' and trip.cancellation_notice_required and not trip.cancellation_acknowledged_at: keys.append('cancellation')
        if trip.status=='planned' and not trip.is_accepted: keys.append('acceptance')
        missing_report=[]
        if trip.status=='completed':
            rows = accounting_rows(trip, include_transfers=trip.has_accounting_transfer)
            if len(rows) > 1:
                missing_report = missing_split_fields(rows, defaults)
            else:
                missing_report = missing_regular_fields(trip, defaults)
            if missing_report: keys.append('report')
        if trip.status=='completed' and not trip.route_enabled:
            if not trip.attention_signed: keys.append('documents')
        candidates=[(key,title,hint,action,None) for key,title,hint,action in CATEGORIES if key in keys]
        if trip.route_enabled and trip.status=='completed':
            for point in trip.stops.all():
                if point.kind!='unload' or point.state!='completed': continue
                for key,title,hint,action in CATEGORIES:
                    if key=='documents' and not point.signed_complete:
                        candidates.append((key,title,hint,action,point))
        for key,title,hint,action,point in candidates:
            if key=='acceptance': identity=(trip.driver_id,trip.latest_transfer)
            elif key=='cancellation': identity=(trip.driver_id,trip.cancelled_at)
            else: identity=(trip.completed_at,)
            if point: identity=(point.pk,point.completed_at,point.documents_revision)
            episode=hashlib.sha256(repr((trip.pk,key,identity)).encode()).hexdigest()
            since=(trip.cancelled_at if key=='cancellation' else trip.completed_at if key in ['weight','documents','report'] else trip.created_at) or trip.created_at
            if point: since=point.completed_at or trip.completed_at or trip.created_at
            record=skips.get((trip.pk,key,episode))
            version=f'{record.pk}:{record.skipped_at.isoformat()}:{record.restored_at.isoformat() if record.restored_at else ""}' if record else ''
            issues.append({'trip':trip,'key':key,'title':title,'hint':hint,'action':action,'episode':episode,'since':since,'skip':record if record and not record.restored_at else None,'skip_version':version,'stop':point,'simple_route':trip.is_simple_route if points else True,'document_checks':document_checks,'missing_report':missing_report, 'legacy_document_checks':[{'label':label,'complete':any(d.kind==kind for d in trip.attention_documents)} for kind,label in [('ttn','ТТН завантаження'),('signed_ttn','Підписана ТТН розвантаження')]] if not trip.route_enabled else []})
    return sorted(issues,key=lambda item:(item['since'],item['trip'].pk,item['key']))

CATEGORIES=[
    ('cancellation','Не підтверджено скасування','Водій ще не натиснув «Зрозуміло».','Переглянути'),
    ('acceptance','Рейси ще не прийняті','Поточні рейси без підтвердження водія.','Відкрити рейс'),
    ('documents','Немає підписаної ТТН','Завершені рейси, для яких очікуємо документ.','Додати ТТН'),
    ('report','Не заповнено звіт рейсу','Завершені рейси з неповними даними для розрахунку.','Заповнити звіт'),
]

def annotated(queryset):
    from .routes import signed_expression
    common=[field for field,_ in REPORT_FIELDS if field!='depreciation_per_km']
    missing_saved=reduce(or_,(Q(**{f'economics__{field}__isnull':True}) for field,_ in REPORT_FIELDS))
    missing_default=reduce(or_,(Q(**{f'{field}__isnull':True}) for field in common))
    defaults=DriverEconomicsDefaults.objects.filter(pk=1)
    return queryset.annotate(
        attention_signed=signed_expression(),
        attention_stop_documents=Exists(TripStop.objects.filter(trip_id=OuterRef('pk'),kind='unload',state='completed',signed_complete=False)),
        attention_transferred=Exists(TripTransfer.objects.filter(trip_id=OuterRef('pk'))),
        report_defaults_exist=Exists(defaults),
        report_defaults_missing=Exists(defaults.filter(missing_default)),
        report_tent_missing=Exists(defaults.filter(depreciation_tent__isnull=True)),
        report_grain_missing=Exists(defaults.filter(depreciation_grain__isnull=True)),
    )

def conditions():
    missing_saved=reduce(or_,(Q(**{f'economics__{field}__isnull':True}) for field,_ in REPORT_FIELDS))
    kind_tent=Q(completed_vehicle_kind='tent') | Q(completed_vehicle_kind__isnull=True,vehicle__kind='tent')
    kind_grain=Q(completed_vehicle_kind='grain') | Q(completed_vehicle_kind__isnull=True,vehicle__kind='grain')
    missing_default=Q(report_defaults_exist=False)|Q(report_defaults_missing=True)|(kind_tent & Q(report_tent_missing=True))|(kind_grain & Q(report_grain_missing=True))|(~kind_tent & ~kind_grain)
    return {
        'cancellation':Q(status='cancelled',cancellation_notice_required=True,cancellation_acknowledged_at__isnull=True),
        'acceptance':Q(status='planned') & (Q(accepted_at__isnull=True)|~Q(accepted_by_id=F('driver_id'))),
        'documents':Q(status='completed') & (Q(route_enabled=False,attention_signed=False)|Q(route_enabled=True,attention_stop_documents=True)),
        'report':Q(status='completed') & (Q(distance_km__isnull=True)|Q(fuel_used_l__isnull=True)|(Q(economics__isnull=False)&missing_saved)|(Q(economics__isnull=True)&missing_default)),
    }

def filter_attention(queryset,key):
    rules=conditions()
    if key not in [*rules,'all']: return queryset.none()
    if key in ('all', 'report'):
        rules['report'] = report_condition(queryset, rules['report'])
    return annotated(queryset).filter(reduce(or_,rules.values()) if key=='all' else rules[key])

def dashboard_attention(queryset):
    base=annotated(queryset)
    rules=conditions()
    rules['report'] = report_condition(queryset, rules['report'])
    groups=[]
    for key,title,hint,action in CATEGORIES:
        matches=base.filter(rules[key])
        count=matches.count()
        if not count: continue
        if key=='acceptance':
            matches=matches.alias(queue_order=Case(When(status='queued',then=Value(1)),default=Value(0),output_field=IntegerField())).order_by('queue_order','planned_date','created_at','pk')
        elif key=='cancellation': matches=matches.order_by('cancelled_at','pk')
        else: matches=matches.order_by('completed_at','pk')
        groups.append({'key':key,'title':title,'hint':hint,'action':action,'count':count,'trips':list(matches[:3])})
    return {'attention_groups':groups,'attention_total':base.filter(reduce(or_,rules.values())).count() if groups else 0,'attention_issues':sum(group['count'] for group in groups)}
