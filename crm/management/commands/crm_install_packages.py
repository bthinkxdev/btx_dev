"""Add the Digital Growth Partner packages (Starter, Growth, Business) and their monthly checklists.

    python manage.py crm_install_packages

Safe to run again: it only adds what is missing.
"""
from django.core.management.base import BaseCommand

from crm.modules.deliverables import packages


class Command(BaseCommand):
    help = 'Add the three monthly subscription packages and their standard monthly checklists if they are missing.'

    def handle(self, *args, **options):
        made = packages.install()
        self.stdout.write(self.style.SUCCESS(
            f'Added {made["services"]} package(s) and {made["items"]} checklist line(s) across {made["checklists"]} package(s).'))
