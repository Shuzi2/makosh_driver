import base64
import json
from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from fleet.models import User, Vehicle, Trip


@override_settings(SECURE_SSL_REDIRECT=False,SESSION_COOKIE_SECURE=False,CSRF_COOKIE_SECURE=False,
                   WEBPUSH_PUBLIC_KEY='test-public',WEBPUSH_PRIVATE_KEY='test-private',WEBPUSH_SUBJECT='mailto:test@example.com',
                   STORAGES={'default':{'BACKEND':'django.core.files.storage.FileSystemStorage'},'staticfiles':{'BACKEND':'django.contrib.staticfiles.storage.StaticFilesStorage'}})
class DriverPushTests(TestCase):
    def test_ttn_description_identifies_loading_and_unloading_points(self):
        from fleet.document_notices import describe
        from fleet.models import Document, TripStop
        load=TripStop.objects.create(trip=self.trip,position=2,kind='load',address='с. Білокриниця, Тернопільська область',cargo='Зерно',planned_tons=10)
        unload=TripStop.objects.create(trip=self.trip,position=4,kind='unload',address='м. Гнівань, Вінницька область',cargo='Зерно',planned_tons=10)
        for stop,kind,expected in [(load,'ttn','Завантаження · точка 2'),(unload,'signed_ttn','Розвантаження · точка 4')]:
            doc=Document(trip=self.trip,uploaded_by=self.driver,stop=stop,kind=kind,ttn_number='159')
            info=describe(doc)
            self.assertIn(expected,info['message'])
            self.assertIn(self.driver.full_name,info['message'])
            self.assertIn('ТТН №159',info['message'])
            self.assertIn(stop.address,info['location'])
        self.assertIn('Підписана ТТН розвантаження',describe(Document(trip=self.trip,uploaded_by=self.driver,stop=unload,kind='signed_ttn'))['label'])
    def setUp(self):
        self.driver=User.objects.create_user('+380501010101',role='driver',full_name='Водій',must_change_password=False)
        self.other=User.objects.create_user('+380501010102',role='driver',full_name='Інший',must_change_password=False)
        self.staff=User.objects.create_user('+380501010103',role='admin',full_name='Логіст',must_change_password=False)
        self.vehicle=Vehicle.objects.create(plate='PUSH123',kind='tent')
        self.trip=Trip.objects.create(vehicle=self.vehicle,driver=self.driver,created_by=self.staff,origin='А',destination='Б',cargo='Вантаж',planned_tons=1,planned_date=timezone.localdate())
        self.client.force_login(self.driver)
        self.subscription={'endpoint':'https://fcm.googleapis.com/fcm/send/test','keys':{'p256dh':base64.urlsafe_b64encode(b'\x04'+b'\x01'*64).decode().rstrip('='),'auth':base64.urlsafe_b64encode(b'\x02'*16).decode().rstrip('=')}}

    def subscribe(self,payload=None):
        return self.client.post(reverse('driver_push_subscribe'),data=json.dumps(payload or self.subscription),content_type='application/json')

    def test_handover_plan_reaches_both_drivers_and_acceptance_notifies_staff(self):
        from fleet.models import PushDelivery, StaffTripNotification
        from fleet.push import process_deliveries

        for user, device in ((self.driver,'outgoing'),(self.other,'incoming'),(self.staff,'staff')):
            self.client.force_login(user)
            self.assertEqual(self.subscribe({**self.subscription,
                             'endpoint':f'https://fcm.googleapis.com/fcm/send/{device}'}).status_code,200)
        url=reverse('driver_substitution',args=[self.trip.pk])
        plan={'driver':self.other.pk,'location':'Попередня стоянка','revision':self.trip.updated_at.isoformat()}
        self.assertEqual(self.client.post(url,plan).status_code,302)
        self.trip.refresh_from_db()
        planned_time=timezone.localtime(timezone.now()+timedelta(days=1)).replace(second=0,microsecond=0)
        plan.update(location='Вінниця',effective_at=planned_time.isoformat(),revision=self.trip.updated_at.isoformat())
        self.assertEqual(self.client.post(url,plan).status_code,302)
        with patch('fleet.push.webpush') as sender:
            process_deliveries()
        payloads={call.kwargs['subscription_info']['endpoint'].rsplit('/',1)[-1]:json.loads(call.kwargs['data'])
                  for call in sender.call_args_list}
        self.assertEqual(set(payloads),{'incoming','outgoing'})
        self.assertEqual(PushDelivery.objects.filter(kind='handover_plan',status='discarded').count(),2)
        self.assertIn(self.driver.full_name,payloads['incoming']['body'])
        self.assertIn(self.other.full_name,payloads['outgoing']['body'])
        for payload in payloads.values():
            self.assertIn('Вінниця',payload['body'])
            self.assertIn(planned_time.strftime('%d.%m.%Y о %H:%M'),payload['body'])
            self.assertTrue(payload['url'].endswith(f'#handover-{self.trip.pk}'))

        self.trip.refresh_from_db()
        self.trip.status='road'
        self.trip.accepted_at=timezone.now()
        self.trip.accepted_by=self.driver
        self.trip.acceptance_odometer_km=150000
        self.trip.save()
        self.client.force_login(self.driver)
        self.client.post(reverse('driver_handover_odometer',args=[self.trip.pk]),
                         {'odometer_km':150240,'revision':self.trip.updated_at.isoformat()})
        self.trip.refresh_from_db()
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(url,{'driver':self.other.pk,'location':'Вінниця',
                                               'revision':self.trip.updated_at.isoformat()}).status_code,302)
        self.assertFalse(PushDelivery.objects.filter(kind='staff_handover').exists())
        self.client.force_login(self.other)
        for _ in range(2):
            self.assertEqual(self.client.post(reverse('trip_accept',args=[self.trip.pk])).status_code,302)
        delivery=PushDelivery.objects.get(kind='staff_handover',recipient=self.staff)
        self.assertIn(self.other.full_name,delivery.message)
        self.assertIn(self.driver.full_name,delivery.message)
        self.assertIn('Вінниця',delivery.message)
        self.assertEqual(StaffTripNotification.objects.filter(kind='handover_accepted',recipient=self.staff).count(),1)

    def test_subscribe_allows_fleet_staff_and_rejects_untrusted_endpoints(self):
        self.assertEqual(self.subscribe().status_code,200)
        from fleet.models import PushSubscription
        self.assertEqual(PushSubscription.objects.filter(user=self.driver).count(),1)
        bad={**self.subscription,'endpoint':'https://127.0.0.1/private'}
        self.assertEqual(self.subscribe(bad).status_code,400)
        self.client.force_login(self.staff)
        self.assertEqual(self.subscribe().status_code,200)
        page=self.client.get(reverse('dashboard'))
        self.assertContains(page,'data-staff-menu')
        self.assertContains(page,'Налаштування сповіщень')
        self.assertContains(page,'data-staff-push')

    def test_manager_push_events_go_only_to_authorized_staff(self):
        from fleet.models import PushDelivery, PushSubscription
        from fleet.push import enqueue_staff,process_deliveries
        self.client.force_login(self.staff);self.subscribe()
        mod=User.objects.create_user('+380501010104',role='moderator',full_name='Модератор',must_change_password=False)
        PushSubscription.objects.create(user=mod,endpoint='https://fcm.googleapis.com/fcm/send/mod',p256dh=self.subscription['keys']['p256dh'],auth=self.subscription['keys']['auth'])
        from fleet.permissions_models import ModeratorPermissionSettings
        settings,_=ModeratorPermissionSettings.objects.get_or_create(pk=1)
        settings.view_documents=False;settings.save()
        enqueue_staff('staff_ttn',self.trip)
        enqueue_staff('staff_delay',self.trip)
        enqueue_staff('staff_service')
        self.assertEqual(PushDelivery.objects.filter(recipient=self.staff).count(),3)
        self.assertEqual(list(PushDelivery.objects.filter(recipient=mod).values_list('kind',flat=True)),['staff_service'])
        settings.view_fleet=False;settings.save()
        with patch('fleet.push.webpush') as sender: process_deliveries()
        self.assertEqual(sender.call_count,3)
        self.assertEqual(PushDelivery.objects.get(recipient=mod).status,'discarded')
        self.assertTrue(all(json.loads(call.kwargs['data'])['url'].startswith('/') for call in sender.call_args_list))

    def test_moderator_can_manage_own_phone_subscription(self):
        moderator=User.objects.create_user('+380501010105',role='moderator',full_name='Модератор',must_change_password=False)
        self.client.force_login(moderator)
        self.assertEqual(self.client.get(reverse('driver_push_config')).status_code,200)
        self.assertEqual(self.subscribe().status_code,200)
        self.assertEqual(self.client.post(reverse('driver_push_unsubscribe'),data=json.dumps({'endpoint':self.subscription['endpoint']}),content_type='application/json').status_code,200)

    def test_driver_events_queue_manager_notifications_once(self):
        from io import BytesIO
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        from fleet.models import PushDelivery
        import tempfile
        self.client.force_login(self.staff);self.subscribe()
        self.client.force_login(self.driver)
        self.trip.accepted_at=timezone.now();self.trip.accepted_by=self.driver;self.trip.save()
        self.assertEqual(self.client.post(reverse('driver_delay',args=[self.trip.pk]),{'reason':'traffic','minutes':30,'comment':'Дорогу перекрито'}).status_code,302)
        self.assertEqual(PushDelivery.objects.filter(kind='staff_delay').count(),1)
        delay=PushDelivery.objects.get(kind='staff_delay')
        self.assertIn(self.driver.full_name,delay.message)
        self.assertIn('30 хв',delay.message)
        self.assertIn('Дорогу перекрито',delay.message)
        image=BytesIO();Image.new('RGB',(10,10)).save(image,format='PNG')
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            upload=SimpleUploadedFile('ttn.png',image.getvalue(),content_type='image/png')
            self.assertEqual(self.client.post(reverse('document_upload',args=[self.trip.pk]),{'kind':'ttn','file':upload}).status_code,302)
        self.assertEqual(PushDelivery.objects.filter(kind='staff_ttn').count(),1)
        notice=PushDelivery.objects.get(kind='staff_ttn')
        self.assertIn('ТТН із завантаження',notice.message)
        self.assertIn(self.driver.full_name,notice.message)
        self.assertIn('Завантаження',notice.message)
        from fleet.push import process_deliveries
        with patch('fleet.push.webpush') as sender:
            process_deliveries()
        payloads=[json.loads(call.kwargs['data']) for call in sender.call_args_list]
        ttn=next(item for item in payloads if 'Нова ТТН' in item['title'])
        self.assertIn(f'рейс №{self.trip.pk}',ttn['title'])
        self.assertIn(self.driver.full_name,ttn['body'])
        self.assertIn('ТТН із завантаження',ttn['body'])
        page=self.client.get(reverse('driver_service_create'))
        data={'request_key':page.context['form'].initial['request_key'],'category':'problem','title':'Пічка'}
        self.assertEqual(self.client.post(reverse('driver_service_create'),data).status_code,302)
        self.assertEqual(self.client.post(reverse('driver_service_create'),data).status_code,302)
        self.assertEqual(PushDelivery.objects.filter(kind='staff_service').count(),1)
        service=PushDelivery.objects.get(kind='staff_service')
        self.assertIn(self.driver.full_name,service.message)
        self.assertIn('Пічка',service.message)
        self.assertIsNotNone(service.service_request_id)
        with patch('fleet.push.webpush') as sender: process_deliveries()
        payload=json.loads(sender.call_args.kwargs['data'])
        self.assertIn(f'#service-{service.service_request_id}',payload['url'])
        self.assertIn('status=all',payload['url'])

    def test_route_change_push_includes_change_and_opens_trip(self):
        self.subscribe()
        from fleet.routes import notify_route
        from fleet.push import process_deliveries
        notify_route(self.trip,'Адреса завантаження: Вінниця → Гнівань')
        notice=self.client.get(reverse('driver_notifications')).json()['items'][0]
        self.assertIn('Гнівань',notice['message'])
        with patch('fleet.push.webpush') as sender: process_deliveries()
        payload=json.loads(sender.call_args.kwargs['data'])
        self.assertIn('Гнівань',payload['body'])
        self.assertIn('підтвердьте',payload['body'])
        self.assertEqual(payload['url'],reverse('trip_detail',args=[self.trip.pk]))

    def test_assignment_queues_only_recipient_and_delivers_generic_payload(self):
        self.subscribe()
        from fleet.driver_notifications import notify_assignment
        from fleet.models import PushDelivery
        notify_assignment(self.trip)
        notice=self.client.get(reverse('driver_notifications')).json()['items'][0]
        self.assertEqual(notice['url'],reverse('driver_trips')+f'#trip-{self.trip.pk}')
        delivery=PushDelivery.objects.get()
        self.assertEqual(delivery.subscription.user,self.driver)
        from fleet.push import process_deliveries
        with patch('fleet.push.webpush') as sender:
            process_deliveries()
        sender.assert_called_once()
        self.assertEqual(PushDelivery.objects.get().status,'sent')
        payload=json.loads(sender.call_args.kwargs['data'])
        self.assertIn(f'№{self.trip.pk}',payload['title'])
        self.assertIn('прийміть',payload['body'].lower())
        self.assertEqual(payload['url'],reverse('driver_trips')+f'#trip-{self.trip.pk}')
        self.assertNotIn(self.driver.full_name,sender.call_args.kwargs['data'])
        self.assertNotIn(self.vehicle.plate,sender.call_args.kwargs['data'])

    def test_changes_and_service_reply_queue_for_the_driver(self):
        self.subscribe()
        from fleet.push import queue_trip_change,queue_service_reply
        from fleet.models import PushDelivery
        queue_trip_change(self.trip)
        queue_service_reply(self.driver.pk)
        self.assertEqual(PushDelivery.objects.count(),2)

    def test_staff_trip_event_push_contains_driver_trip_and_location(self):
        from fleet.models import PushDelivery
        from fleet.push import process_deliveries
        from fleet.staff_trip_notifications import notify_staff
        self.client.force_login(self.staff);self.subscribe()
        notify_staff(self.trip,self.driver,'arrived_unload','м. Вінниця')
        delivery=PushDelivery.objects.get(kind='staff_trip_event')
        self.assertEqual(delivery.recipient,self.staff)
        with patch('fleet.push.webpush') as sender: process_deliveries()
        payload=json.loads(sender.call_args.kwargs['data'])
        self.assertIn(self.driver.full_name,payload['body'])
        self.assertIn(str(self.trip.pk),payload['body'])
        self.assertIn('м. Вінниця',payload['body'])
        self.assertIn(reverse('trip_detail',args=[self.trip.pk]),payload['url'])

    def test_subscription_cannot_be_removed_by_another_driver(self):
        self.subscribe()
        self.client.force_login(self.other)
        self.client.post(reverse('driver_push_unsubscribe'),data=json.dumps({'endpoint':self.subscription['endpoint']}),content_type='application/json')
        from fleet.models import PushSubscription
        self.assertTrue(PushSubscription.objects.filter(user=self.driver).exists())

    def test_service_status_and_response_create_push_without_duplicates(self):
        from fleet.models import DriverServiceRequest, PushDelivery
        self.subscribe()
        item=DriverServiceRequest.objects.create(driver=self.driver,vehicle=self.vehicle,tractor_plate=self.vehicle.plate,title='Пічка')
        self.client.force_login(self.staff)
        def update(status,note):
            item.refresh_from_db()
            return self.client.post(reverse('manager_service_update',args=[item.pk]),{'revision':item.updated_at.isoformat(),'status':status,'manager_note':note})
        self.assertEqual(update('in_progress','').status_code,302)
        self.assertEqual(update('in_progress','Замовлено').status_code,302)
        self.assertEqual(update('in_progress','Замовлено').status_code,302)
        self.assertEqual(PushDelivery.objects.filter(kind='service').count(),2)

    def test_reassigned_subscription_does_not_receive_old_queued_message(self):
        self.subscribe()
        from fleet.driver_notifications import notify_assignment
        from fleet.push import process_deliveries
        from fleet.models import PushDelivery
        notify_assignment(self.trip)
        self.client.force_login(self.other)
        self.subscribe()
        with patch('fleet.push.webpush') as sender:
            process_deliveries()
        sender.assert_not_called()
        self.assertEqual(PushDelivery.objects.get().status,'discarded')

    def test_trip_reassignment_discards_old_notice(self):
        self.subscribe()
        from fleet.driver_notifications import notify_assignment
        from fleet.push import process_deliveries
        from fleet.models import PushDelivery
        notify_assignment(self.trip)
        self.trip.driver=self.other
        self.trip.save(update_fields=['driver'])
        with patch('fleet.push.webpush') as sender:
            process_deliveries()
        sender.assert_not_called()
        self.assertEqual(PushDelivery.objects.get().status,'discarded')

    def test_real_vapid_key_signs_and_encrypts_payload(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from django.test import override_settings
        from fleet.driver_notifications import notify_assignment
        from fleet.push import process_deliveries
        from fleet.models import PushDelivery
        import requests
        encode=lambda value: base64.urlsafe_b64encode(value).decode().rstrip('=')
        vapid=ec.generate_private_key(ec.SECP256R1())
        browser=ec.generate_private_key(ec.SECP256R1())
        subscription={**self.subscription,'keys':{'p256dh':encode(browser.public_key().public_bytes(Encoding.X962,PublicFormat.UncompressedPoint)), 'auth':encode(b'0123456789abcdef')}}
        self.subscribe(subscription)
        private=encode(vapid.private_numbers().private_value.to_bytes(32,'big'))
        response=requests.Response();response.status_code=201
        with override_settings(WEBPUSH_PRIVATE_KEY=private), patch('fleet.push.PushSession.post',return_value=response) as send:
            notify_assignment(self.trip)
            process_deliveries()
        send.assert_called_once()
        self.assertEqual(PushDelivery.objects.get().status,'sent')
