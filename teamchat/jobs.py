"""Team Chat's scheduled work, run by the CRM's job runner (every 5 minutes / once a day)."""
from . import services


def sync_channels():
    """#general, #announcements and team channels hold the right people; people who left are taken out."""
    return services.ensure_defaults(force=True)


def send_scheduled():
    return services.send_due()


def reminders():
    return services.remind_due()


def digest():
    return services.daily_digest()


def retention():
    return services.apply_retention()
