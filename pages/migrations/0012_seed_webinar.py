from datetime import datetime

from django.db import migrations
from django.utils import timezone


def seed(apps, schema_editor):
    Webinar = apps.get_model('pages', 'Webinar')
    if Webinar.objects.exists():
        return
    # Sunday 15 November 2026, 7:00 PM IST. Change the time, joining link and details in Django admin or the CRM.
    starts = timezone.make_aware(datetime(2026, 11, 15, 19, 0), timezone.get_default_timezone())
    Webinar.objects.create(starts_at=starts)


class Migration(migrations.Migration):
    dependencies = [('pages', '0011_webinars')]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
