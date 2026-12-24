from django.apps import AppConfig


class TeamchatConfig(AppConfig):
    """Team Chat: the staff's own messaging (channels, direct messages, record discussions), separate from the CRM app."""
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'teamchat'
    verbose_name = 'Team Chat'

    def ready(self):
        from . import autopost  # noqa: F401  (connects the CRM signals that post into channels)
        from . import timeline  # noqa: F401  (posts record milestones into the record's own discussion)
