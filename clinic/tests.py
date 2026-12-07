from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import services
from .models import Appointment, Department, Doctor, Notification, Patient
from .utils import normalize_phone

Status = Appointment.Status


def make_patient(n):
    return Patient.objects.create(full_name=f"Patient {n}", phone=f"+25470000{n:04d}")


class PhoneTests(TestCase):
    def test_formats_are_normalised(self):
        for raw in ["0712345678", "712345678", "+254712345678", "254 712 345 678", "0712-345-678"]:
            self.assertEqual(normalize_phone(raw), "+254712345678")

    def test_invalid_numbers_rejected(self):
        for raw in ["", "12345", "+1555123456", "abc"]:
            with self.assertRaises(ValueError):
                normalize_phone(raw)


class BookingTests(TestCase):
    def setUp(self):
        self.doctor = Doctor.objects.create(name="Test", department=Department.objects.create(name="General"))
        self.day = timezone.localdate() + timedelta(days=1)
        self.slot = self.doctor.start_time.replace(hour=9, minute=0)

    def test_slot_cannot_be_double_booked(self):
        services.book_appointment(make_patient(1), self.doctor, self.day, self.slot)
        with self.assertRaises(services.BookingError):
            services.book_appointment(make_patient(2), self.doctor, self.day, self.slot)

    def test_cancelled_slot_can_be_rebooked(self):
        appt = services.book_appointment(make_patient(1), self.doctor, self.day, self.slot)
        services.cancel_appointment(appt)
        again = services.book_appointment(make_patient(2), self.doctor, self.day, self.slot)
        self.assertNotEqual(appt.queue_number, again.queue_number)  # numbers are never reused

    def test_booked_slot_disappears_from_available(self):
        self.assertIn(self.slot, services.available_slots(self.doctor, self.day))
        services.book_appointment(make_patient(1), self.doctor, self.day, self.slot)
        self.assertNotIn(self.slot, services.available_slots(self.doctor, self.day))

    def test_one_active_booking_per_doctor_per_day(self):
        patient = make_patient(1)
        services.book_appointment(patient, self.doctor, self.day, self.slot)
        with self.assertRaises(services.BookingError):
            services.book_appointment(patient, self.doctor, self.day, self.slot.replace(hour=10))

    def test_queue_numbers_are_sequential_and_confirmation_sent(self):
        a = services.book_appointment(make_patient(1), self.doctor, self.day, self.slot)
        b = services.book_appointment(make_patient(2), self.doctor, self.day, self.slot.replace(hour=10))
        self.assertEqual((a.queue_number, b.queue_number), (1, 2))
        self.assertEqual(Notification.objects.filter(kind="confirmation").count(), 2)

    def test_past_days_have_no_slots(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        self.assertEqual(services.available_slots(self.doctor, yesterday), [])


class QueueTests(TestCase):
    """Five patients, 15 minutes apart from 09:00 today, default average 15 min."""

    def setUp(self):
        self.doctor = Doctor.objects.create(
            name="Test", department=Department.objects.create(name="General"), default_consult_minutes=15
        )
        self.base = timezone.localtime().replace(hour=9, minute=0, second=0, microsecond=0)
        self.appts = []
        for i in range(5):
            sort_time = self.base + timedelta(minutes=15 * i)
            self.appts.append(Appointment.objects.create(
                patient=make_patient(i), doctor=self.doctor, date=self.base.date(),
                slot_time=sort_time.time(), sort_time=sort_time, queue_number=i + 1, status=Status.CHECKED_IN,
            ))

    def test_wait_is_patients_ahead_times_average(self):
        st = services.queue_status(self.appts[2], now=self.base)
        self.assertEqual((st.ahead, st.wait_minutes), (2, 30))

    def test_running_consultation_counts_only_its_remaining_time(self):
        first = self.appts[0]
        first.status, first.consult_start = Status.IN_CONSULTATION, self.base
        first.save()
        now = self.base + timedelta(minutes=5)
        self.assertEqual(services.queue_status(self.appts[1], now=now).wait_minutes, 10)
        self.assertEqual(services.queue_status(self.appts[2], now=now).wait_minutes, 25)

    def test_never_told_a_time_before_their_slot(self):
        early = self.base - timedelta(hours=2)
        self.assertEqual(services.queue_status(self.appts[0], now=early).wait_minutes, 120)

    def test_average_learns_from_real_consultations(self):
        self.assertEqual(services.avg_consult_minutes(self.doctor), 15.0)  # default until 3 samples
        for i, minutes in enumerate([6, 8, 10]):
            appt = self.appts[i]
            appt.status = Status.COMPLETED
            appt.consult_start = self.base + timedelta(minutes=20 * i)
            appt.consult_end = appt.consult_start + timedelta(minutes=minutes)
            appt.save()
        self.assertAlmostEqual(services.avg_consult_minutes(self.doctor), 8.0)
        self.assertEqual(services.queue_status(self.appts[4], now=self.base + timedelta(hours=1)).wait_minutes, 8)

    def test_walk_in_joins_at_the_back_of_the_current_time(self):
        walk = services.add_walk_in(make_patient(99), self.doctor)
        self.assertTrue(walk.is_walk_in)
        self.assertEqual(walk.status, Status.CHECKED_IN)

    def test_cannot_start_two_consultations_at_once(self):
        services.start_consultation(self.appts[0])
        with self.assertRaises(services.BookingError):
            services.start_consultation(self.appts[1])

    def test_finishing_records_duration(self):
        services.start_consultation(self.appts[0])
        services.finish_consultation(self.appts[0])
        self.appts[0].refresh_from_db()
        self.assertEqual(self.appts[0].status, Status.COMPLETED)
        self.assertIsNotNone(self.appts[0].consult_end)


class AlertTests(QueueTests):
    def test_near_alert_sent_once_to_patients_within_threshold(self):
        # Threshold is 30 min: patients 0, 1 and 2 qualify (0, 15 and 30 min), patients 3 and 4 do not.
        self.assertEqual(services.process_alerts(now=self.base), 3)
        self.assertEqual(Notification.objects.filter(kind="near").count(), 3)
        self.assertEqual(services.process_alerts(now=self.base), 0)  # no repeats

    def test_delay_update_when_doctor_runs_late(self):
        services.process_alerts(now=self.base)
        first = self.appts[0]
        first.status, first.consult_start = Status.IN_CONSULTATION, self.base
        first.save()
        # 40 minutes in, the first consultation is far longer than average.
        sent = services.process_alerts(now=self.base + timedelta(minutes=40))
        self.assertGreaterEqual(sent, 1)
        delay = Notification.objects.filter(kind="delay", appointment=self.appts[2])
        self.assertEqual(delay.count(), 1)
        self.assertIn("running late", delay.first().message)

    def test_delay_update_even_when_pushed_past_the_alert_window(self):
        services.process_alerts(now=self.base)               # patients 0, 1, 2 told "near"
        self.doctor.default_consult_minutes = 30             # the clinic is suddenly twice as slow
        self.doctor.save()
        services.process_alerts(now=self.base)
        delay = Notification.objects.filter(kind="delay", appointment=self.appts[2])
        self.assertEqual(delay.count(), 1)                   # wait is now 60 min, still told
        self.assertFalse(Notification.objects.filter(kind="near", appointment=self.appts[3]).exists())

    def test_walk_in_is_not_sent_a_second_text_straight_away(self):
        quiet = Doctor.objects.create(name="Quiet", department=self.doctor.department)
        walk = services.add_walk_in(make_patient(98), quiet)   # empty queue, so the wait is 0
        services.process_alerts()
        self.assertEqual(Notification.objects.filter(appointment=walk).count(), 1)  # confirmation only

    def test_small_changes_do_not_spam(self):
        services.process_alerts(now=self.base)
        self.assertEqual(services.process_alerts(now=self.base + timedelta(minutes=2)), 0)

    @override_settings(SMS_BACKEND="console")
    def test_finishing_a_consultation_triggers_alert_check(self):
        services.start_consultation(self.appts[0])
        services.finish_consultation(self.appts[0])
        self.assertTrue(Notification.objects.filter(kind="near").exists())

    def test_reminders_sent_once_for_tomorrow(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        services.book_appointment(make_patient(50), self.doctor, tomorrow, self.doctor.start_time)
        self.assertEqual(services.send_reminders(), 1)
        self.assertEqual(services.send_reminders(), 0)


class ViewTests(TestCase):
    def setUp(self):
        self.doctor = Doctor.objects.create(name="Test", department=Department.objects.create(name="General"))

    def register(self):
        return self.client.post(reverse("register"), {
            "full_name": "Amina Yusuf", "phone": "0712345678", "password1": "secret123", "password2": "secret123",
        })

    def test_register_login_and_book(self):
        self.assertRedirects(self.register(), reverse("book"))
        self.client.logout()
        self.assertTrue(self.client.login(username="+254712345678", password="secret123"))
        day = timezone.localdate() + timedelta(days=1)
        response = self.client.post(reverse("book"), {"doctor": self.doctor.pk, "date": day.isoformat(), "slot": "09:00"})
        self.assertRedirects(response, reverse("my_appointments"))
        self.assertContains(self.client.get(reverse("my_appointments")), "Q001")

    def test_login_form_accepts_local_phone_format(self):
        self.register()
        self.client.logout()
        response = self.client.post(reverse("login"), {"username": "0712 345 678", "password": "secret123"})
        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)

    def test_duplicate_phone_rejected(self):
        self.register()
        self.client.logout()
        response = self.register()
        self.assertContains(response, "already exists")

    def test_patients_cannot_open_staff_dashboard(self):
        self.register()
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 302)

    def test_staff_runs_a_consultation_from_the_dashboard(self):
        staff = User.objects.create_user("nurse", password="pw12345", is_staff=True)
        self.client.login(username="nurse", password="pw12345")
        self.assertContains(self.client.post(reverse("walk_in"), {
            "doctor": self.doctor.pk, "full_name": "Walk In", "phone": "0700111222"}, follow=True), "Q001")
        appt = Appointment.objects.get()
        self.client.post(reverse("appt_action", args=[appt.pk, "start"]))
        self.client.post(reverse("appt_action", args=[appt.pk, "finish"]))
        appt.refresh_from_db()
        self.assertEqual(appt.status, Status.COMPLETED)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_doctor_login_only_sees_own_queue(self):
        other = Doctor.objects.create(name="Other", department=self.doctor.department)
        staff = User.objects.create_user("dr", password="pw12345", is_staff=True)
        self.doctor.user = staff
        self.doctor.save()
        appt = services.add_walk_in(make_patient(1), other)
        self.client.login(username="dr", password="pw12345")
        self.assertEqual(self.client.post(reverse("appt_action", args=[appt.pk, "start"])).status_code, 403)


class MovingAverageTests(TestCase):
    """The estimate uses a simple moving average of the most recent consultations."""

    def setUp(self):
        self.doctor = Doctor.objects.create(
            name="Avg", department=Department.objects.create(name="General"), default_consult_minutes=15
        )
        self.start = timezone.localtime().replace(hour=8, minute=0, second=0, microsecond=0)
        self.count = 0

    def add(self, minutes):
        """Add one completed consultation of the given length, finishing later than the previous one."""
        start = self.start + timedelta(minutes=40 * self.count)
        self.count += 1
        return Appointment.objects.create(
            patient=make_patient(500 + self.count), doctor=self.doctor, date=start.date(),
            slot_time=start.time(), sort_time=start, queue_number=self.count, status=Status.COMPLETED,
            consult_start=start, consult_end=start + timedelta(minutes=minutes),
        )

    def test_default_until_three_consultations_are_timed(self):
        self.add(30)
        self.add(30)
        self.assertEqual(services.avg_consult_minutes(self.doctor), 15.0)

    def test_window_slides_so_old_consultations_drop_out(self):
        for minutes in [12, 15, 11, 14, 13]:
            self.add(minutes)
        self.assertAlmostEqual(services.avg_consult_minutes(self.doctor), 13.0)   # (12+15+11+14+13)/5
        self.add(25)                                                               # the 12 drops out
        self.assertAlmostEqual(services.avg_consult_minutes(self.doctor), 15.6)    # (15+11+14+13+25)/5
        self.assertEqual(services.recent_durations(self.doctor), [15, 11, 14, 13, 25])

    def test_window_size_is_configurable(self):
        for minutes in [10, 10, 10, 10, 10, 30]:
            self.add(minutes)
        self.assertAlmostEqual(services.avg_consult_minutes(self.doctor), 14.0)    # last 5: 10,10,10,10,30
        with override_settings(MOVING_AVERAGE_WINDOW=3):
            self.assertAlmostEqual(services.avg_consult_minutes(self.doctor), (10 + 10 + 30) / 3)

    def test_mis_clicks_under_one_minute_are_ignored(self):
        for minutes in [10, 10, 10]:
            self.add(minutes)
        blip = self.add(0.2)
        self.assertNotIn(blip.consult_minutes, services.recent_durations(self.doctor))
        self.assertAlmostEqual(services.avg_consult_minutes(self.doctor), 10.0)

    def test_estimate_follows_the_moving_average(self):
        for minutes in [10, 10, 10]:
            self.add(minutes)
        now = timezone.now()
        ahead = [Appointment.objects.create(
            patient=make_patient(700 + i), doctor=self.doctor, date=timezone.localdate(),
            sort_time=now - timedelta(minutes=10 - i), queue_number=50 + i, status=Status.CHECKED_IN,
            is_walk_in=True, checked_in_at=now) for i in range(3)]
        me = Appointment.objects.create(
            patient=make_patient(799), doctor=self.doctor, date=timezone.localdate(), sort_time=now,
            queue_number=60, status=Status.CHECKED_IN, is_walk_in=True, checked_in_at=now)
        self.assertEqual(services.queue_status(me, now=now).wait_minutes, 30)       # 3 ahead x 10 min
        self.add(40)                                                                # doctor slows down
        # window is now 10, 10, 10, 40 -> average 17.5, so 3 x 17.5 = 52.5, rounded up to 53
        self.assertEqual(services.queue_status(me, now=now).wait_minutes, 53)


class ReportTests(TestCase):
    def setUp(self):
        self.doctor = Doctor.objects.create(name="Rep", department=Department.objects.create(name="General"))
        self.day = timezone.localdate()
        base = timezone.localtime().replace(hour=8, minute=0, second=0, microsecond=0)
        for i, minutes in enumerate([10, 20]):
            start = base + timedelta(minutes=30 * i)
            Appointment.objects.create(
                patient=make_patient(900 + i), doctor=self.doctor, date=self.day, slot_time=start.time(),
                sort_time=start, queue_number=i + 1, status=Status.COMPLETED, checked_in_at=start,
                consult_start=start + timedelta(minutes=5), consult_end=start + timedelta(minutes=5 + minutes))
        Appointment.objects.create(
            patient=make_patient(950), doctor=self.doctor, date=self.day, slot_time=None, sort_time=base,
            queue_number=3, status=Status.NO_SHOW, is_walk_in=True)

    def test_report_numbers(self):
        r = services.daily_report(self.doctor, self.day)
        self.assertEqual((r["total"], r["completed"], r["no_show"], r["walk_ins"]), (3, 2, 1, 1))
        self.assertAlmostEqual(r["avg_duration"], 15.0)
        self.assertEqual((r["min_duration"], r["max_duration"]), (10, 20))
        self.assertAlmostEqual(r["avg_wait"], 5.0)

    def test_report_page_is_staff_only(self):
        self.assertEqual(self.client.get(reverse("report")).status_code, 302)
        User.objects.create_user("nurse", password="pw12345", is_staff=True)
        self.client.login(username="nurse", password="pw12345")
        response = self.client.get(reverse("report"))
        self.assertContains(response, "Daily report")
        self.assertContains(response, "Moving average now")

    def test_dashboard_shows_the_moving_average(self):
        User.objects.create_user("nurse", password="pw12345", is_staff=True)
        self.client.login(username="nurse", password="pw12345")
        self.assertContains(self.client.get(reverse("dashboard")), "moving average of the last 5")
