from datetime import datetime, time, timedelta

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.utils import timezone

from clinic import services
from clinic.models import Appointment, Department, Doctor, Notification, Patient

Status = Appointment.Status

# (name, type, slot or arrival time, consultation minutes; None = no-show)
PLAN = [
    ("Mary Wambui", "booked", (8, 0), 12), ("John Kiprop", "booked", (8, 15), 15),
    ("Faith Akinyi", "booked", (8, 30), 11), ("Peter Mwangi", "booked", (8, 45), 14),
    ("Walk-in A", "walk", (8, 50), 13), ("Grace Naliaka", "booked", (9, 0), None),
    ("Samuel Oduor", "booked", (9, 15), 25), ("Walk-in B", "walk", (9, 20), 10),
    ("Lucy Chebet", "booked", (9, 30), 16), ("Hassan Ali", "booked", (9, 45), 12),
]


class Command(BaseCommand):
    help = "Create one finished clinic morning for today, so the Daily report has a full sample. Use a fresh database."

    def handle(self, *args, **options):
        dept, _ = Department.objects.get_or_create(name="General Outpatient")
        staff, made = User.objects.get_or_create(username="dr.achieng", defaults={"is_staff": True})
        if made:
            staff.set_password("demo1234")
            staff.save()
        doctor, _ = Doctor.objects.get_or_create(
            name="Achieng Otieno", department=dept, defaults={"user": staff, "default_consult_minutes": 15}
        )
        day = timezone.localdate()
        if Appointment.objects.filter(doctor=doctor, date=day).exists():
            self.stdout.write("Dr Achieng already has appointments today. Use a fresh database for the sample day.")
            return

        def at(h, m):
            return timezone.make_aware(datetime.combine(day, time(h, m)))

        free_at, number = at(8, 0), 0
        for i, (name, kind, (h, m), minutes) in enumerate(PLAN):
            number += 1
            patient, _ = Patient.objects.get_or_create(phone=f"+2547110000{i:02d}", defaults={"full_name": name})
            when = at(h, m)
            appt = Appointment(
                patient=patient, doctor=doctor, date=day, sort_time=when, queue_number=number,
                slot_time=None if kind == "walk" else time(h, m), is_walk_in=(kind == "walk"),
                checked_in_at=when - timedelta(minutes=0 if kind == "walk" else 5),
            )
            if minutes is None:
                appt.status = Status.NO_SHOW
            else:
                start = max(free_at, when)
                appt.consult_start, appt.consult_end, appt.status = start, start + timedelta(minutes=minutes), Status.COMPLETED
                free_at = appt.consult_end
            appt.save()
            if kind == "booked":
                services.notify(
                    appt, Notification.Kind.CONFIRMATION,
                    f"Booked: Dr {doctor.name}, {dept}, {day:%a %d %b} at {h:02d}:{m:02d}. "
                    f"Your queue number is {appt.ticket}. We will text you when your turn is near.",
                )
        self.stdout.write(self.style.SUCCESS(
            "Sample day created. Log in as dr.achieng / demo1234 and open Daily report (/staff/report/)."
        ))
