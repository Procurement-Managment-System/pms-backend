"""Create Greenhill's three campuses and their nine departments."""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from departments.models import Campus, Department


CAMPUSES = (
    ("Kibuli", "KIB"),
    ("GIS Kansanga", "GIS-KAN"),
    ("Buwaate", "BUW"),
)

DEPARTMENTS = (
    ("SCI", "Science Department"),
    ("MAT", "Mathematics Department"),
    ("LANG", "English / Languages Department"),
    ("HUM", "Social Studies / Humanities Department"),
    ("BIZ", "Business / Commerce Department"),
    ("ARTS", "Arts Department"),
    ("TECH", "Technical / Vocational Department"),
    ("SPORT", "Sports / Physical Education Department"),
    ("GUIDE", "Guidance & Counselling Department"),
)


class Command(BaseCommand):
    help = "Create the Kibuli, GIS Kansanga, and Buwaate campuses with nine departments each."

    @transaction.atomic
    def handle(self, *args, **options):
        campuses_created = 0
        departments_created = 0

        for campus_name, campus_code in CAMPUSES:
            campus, campus_created = self._get_or_create_campus(campus_name, campus_code)
            campuses_created += int(campus_created)

            for department_key, department_name in DEPARTMENTS:
                department_code = f"{campus_code}-{department_key}"
                scoped_name = f"{department_name} ({campus_name})"
                department, department_created = self._get_or_create_department(
                    scoped_name, department_code, campus_name
                )
                department.campuses.add(campus)
                departments_created += int(department_created)

        self.stdout.write(
            self.style.SUCCESS(
                "Greenhill department directory is ready: "
                f"{len(CAMPUSES)} campuses, {len(CAMPUSES) * len(DEPARTMENTS)} departments "
                f"({campuses_created} campuses and {departments_created} departments created)."
            )
        )
        self.stdout.write("Department heads are unassigned; assign them when names are available.")

    @staticmethod
    def _get_or_create_campus(name, code):
        # Campus codes may predate this command; reuse the exact named campus
        # without changing its existing identifier.
        campus = Campus.objects.filter(name=name).first()
        if campus:
            return campus, False

        campus = Campus.objects.filter(code=code).first()
        if campus:
            raise CommandError(
                f"Campus code {code} already belongs to {campus.name!r}; expected {name!r}."
            )

        return Campus.objects.create(name=name, code=code), True

    @staticmethod
    def _get_or_create_department(name, code, campus_name):
        department = Department.objects.filter(code=code).first()
        if department:
            if department.name != name or department.campus != campus_name:
                raise CommandError(
                    f"Department code {code} is already assigned to a different record."
                )
            return department, False

        department = Department.objects.filter(name=name).first()
        if department:
            if department.code != code or department.campus != campus_name:
                raise CommandError(
                    f"Department {name!r} already exists with a different code or campus."
                )
            return department, False

        return Department.objects.create(
            name=name,
            code=code,
            campus=campus_name,
            description="",
            head=None,
        ), True
