"""Team Chat data.

A Conversation is a channel (public or private), a direct message between two people, a small group chat, or the
discussion attached to one CRM record (a task, client, invoice...). People belong to conversations through Membership,
which also remembers what they last read and how they want to be told about new messages. Messages are never removed
from the database: an edit keeps the old text in MessageEdit and a delete only hides the text, so the history stays
whole for the business.
"""
from __future__ import annotations

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Q
from django.utils import timezone

USER = settings.AUTH_USER_MODEL

KIND_CHANNEL, KIND_PRIVATE, KIND_DIRECT, KIND_GROUP, KIND_RECORD = 'channel', 'private', 'direct', 'group', 'record'
KINDS = [(KIND_CHANNEL, 'Public channel'), (KIND_PRIVATE, 'Private channel'), (KIND_DIRECT, 'Direct message'),
         (KIND_GROUP, 'Group chat'), (KIND_RECORD, 'Record discussion')]

NOTIFY_ALL, NOTIFY_MENTIONS, NOTIFY_NONE = 'all', 'mentions', 'none'
NOTIFY_CHOICES = [(NOTIFY_ALL, 'Every message'), (NOTIFY_MENTIONS, 'Only when I am mentioned'), (NOTIFY_NONE, 'Muted')]

# Automatic posts a channel can switch on (Phase 2). Off everywhere until someone turns them on.
AUTO_POSTS = [
    ('lead_new', 'New leads'),
    ('payment_received', 'Payments received'),
    ('invoice_issued', 'Invoices issued'),
    ('task_update', 'Task Centre updates'),
]


class ChatSettings(models.Model):
    """One row: company-wide chat rules, changed by the owner."""
    quiet_start = models.TimeField(default='20:00', help_text='No phone alerts from this time (India time)…')
    quiet_end = models.TimeField(default='09:00', help_text='…until this time. Urgent messages still alert.')
    retention_days = models.PositiveIntegerField(default=0, help_text='Hide message text older than this many days. 0 keeps everything.')
    bee_enabled = models.BooleanField(default=True, help_text='People with BEE access can ask BEE in any conversation.')
    call_base_url = models.URLField(default='https://meet.jit.si', help_text='Where calls are held (Jitsi Meet or your own Jitsi server).')
    digest_enabled = models.BooleanField(default=True, help_text='A daily email of mentions and direct messages that were not read.')
    max_file_mb = models.PositiveIntegerField(default=25)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        verbose_name = 'chat settings'
        verbose_name_plural = 'chat settings'

    @classmethod
    def get(cls) -> 'ChatSettings':
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Conversation(models.Model):
    kind = models.CharField(max_length=10, choices=KINDS, db_index=True)
    name = models.CharField(max_length=80, blank=True)
    topic = models.CharField(max_length=250, blank=True)
    description = models.TextField(blank=True, max_length=1000)
    # Channels that everyone is always in (#general, #announcements); team channels mirror a CRM team's members.
    is_default = models.BooleanField(default=False)
    team = models.OneToOneField('crm.Team', null=True, blank=True, on_delete=models.SET_NULL, related_name='chat_channel')
    admins_only_posting = models.BooleanField(default=False, help_text='Only channel owners and the business owner can post.')
    auto_posts = models.JSONField(default=list, blank=True)
    # The record a discussion belongs to.
    content_type = models.ForeignKey(ContentType, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    object_id = models.CharField(max_length=64, blank=True)
    record_kind = models.CharField(max_length=20, blank=True)
    # Two people's direct message: "<low id>-<high id>", so there is only ever one.
    direct_key = models.CharField(max_length=40, null=True, blank=True, unique=True)
    created_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)
    last_message_id = models.BigIntegerField(default=0)
    last_message_at = models.DateTimeField(null=True, blank=True, db_index=True)
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-last_message_at', '-id']
        constraints = [
            models.UniqueConstraint(fields=['record_kind', 'object_id'], condition=Q(kind='record'), name='teamchat_one_thread_per_record'),
            models.UniqueConstraint(fields=['name'], condition=Q(kind__in=['channel', 'private'], archived_at__isnull=True),
                                    name='teamchat_unique_channel_name'),
        ]

    def __str__(self):
        return self.name or f'{self.get_kind_display()} {self.pk}'

    @property
    def is_channel(self) -> bool:
        return self.kind in (KIND_CHANNEL, KIND_PRIVATE)


class Membership(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name='memberships')
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='chat_memberships')
    is_owner = models.BooleanField(default=False)
    joined_at = models.DateTimeField(default=timezone.now)
    left_at = models.DateTimeField(null=True, blank=True)
    last_read_id = models.BigIntegerField(default=0)
    notify = models.CharField(max_length=10, choices=NOTIFY_CHOICES, default=NOTIFY_MENTIONS)
    starred = models.BooleanField(default=False)
    hidden = models.BooleanField(default=False, help_text='A direct message closed from the list; it comes back with the next message.')
    alerted_upto = models.BigIntegerField(default=0, help_text='The newest message the Inbox already has an alert for.')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['conversation', 'user'], name='teamchat_one_membership')]
        indexes = [models.Index(fields=['user', 'left_at'])]

    def __str__(self):
        return f'{self.user} in {self.conversation}'


MSG_USER, MSG_SYSTEM, MSG_BEE, MSG_AUTO, MSG_CALL, MSG_POLL = 'user', 'system', 'bee', 'auto', 'call', 'poll'
MESSAGE_KINDS = [(MSG_USER, 'Message'), (MSG_SYSTEM, 'System note'), (MSG_BEE, 'BEE'), (MSG_AUTO, 'Automatic post'),
                 (MSG_CALL, 'Call'), (MSG_POLL, 'Poll')]


class Message(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name='messages')
    author = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name='chat_messages')
    kind = models.CharField(max_length=8, choices=MESSAGE_KINDS, default=MSG_USER)
    body = models.TextField(blank=True)
    meta = models.JSONField(default=dict, blank=True)
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.CASCADE, related_name='replies')
    reply_count = models.PositiveIntegerField(default=0)
    last_reply_at = models.DateTimeField(null=True, blank=True)
    urgent = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    deleted_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    pinned_at = models.DateTimeField(null=True, blank=True)
    pinned_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    purged_at = models.DateTimeField(null=True, blank=True, help_text='Text hidden by the retention rule.')
    client_id = models.CharField(max_length=40, blank=True, help_text='Sent by the browser so a retried send is not posted twice.')

    class Meta:
        ordering = ['id']
        indexes = [models.Index(fields=['conversation', 'parent', 'id'])]
        constraints = [models.UniqueConstraint(fields=['author', 'client_id'], condition=~Q(client_id=''), name='teamchat_send_once')]

    def __str__(self):
        return f'{self.author or self.get_kind_display()}: {self.body[:40]}'


class MessageEdit(models.Model):
    """The text a message had before an edit (or before it was deleted). Kept for the audit trail."""
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='edits')
    body = models.TextField()
    changed_at = models.DateTimeField(default=timezone.now)
    changed_by = models.ForeignKey(USER, null=True, on_delete=models.SET_NULL, related_name='+')
    action = models.CharField(max_length=8, default='edit', choices=[('edit', 'Edited'), ('delete', 'Deleted'), ('purge', 'Retention')])

    class Meta:
        ordering = ['id']


FILE_IMAGE, FILE_VIDEO, FILE_VOICE, FILE_DOC = 'image', 'video', 'voice', 'file'


class MessageFile(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='files')
    kind = models.CharField(max_length=6, choices=[(FILE_IMAGE, 'Image'), (FILE_VIDEO, 'Video'), (FILE_VOICE, 'Voice note'), (FILE_DOC, 'File')])
    storage_key = models.CharField(max_length=300)
    thumb_key = models.CharField(max_length=300, blank=True)
    preview_key = models.CharField(max_length=300, blank=True)
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=100)
    size = models.PositiveIntegerField()
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    seconds = models.PositiveIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['id']


class Reaction(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='reactions')
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='+')
    emoji = models.CharField(max_length=16)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['message', 'user', 'emoji'], name='teamchat_one_reaction')]


class Mention(models.Model):
    """Who a message calls out. user is empty for @channel (everyone in the conversation)."""
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='mentions')
    user = models.ForeignKey(USER, null=True, blank=True, on_delete=models.CASCADE, related_name='chat_mentions')
    kind = models.CharField(max_length=8, default='user', choices=[('user', 'Person'), ('channel', 'Everyone here'), ('team', 'Team'), ('bee', 'BEE')])

    class Meta:
        indexes = [models.Index(fields=['user', 'message'])]


class RecordLink(models.Model):
    """A CRM record a message points to. Shown as a live card, and only to people allowed to open that record."""
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='links')
    record_kind = models.CharField(max_length=20)
    object_id = models.CharField(max_length=64)
    label = models.CharField(max_length=200, blank=True, help_text='What it was called when it was shared.')

    class Meta:
        ordering = ['id']
        constraints = [models.UniqueConstraint(fields=['message', 'record_kind', 'object_id'], name='teamchat_link_once')]
        indexes = [models.Index(fields=['record_kind', 'object_id'])]


class SavedItem(models.Model):
    """A message someone saved for later, optionally with a reminder."""
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='chat_saved')
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='saved_by')
    created_at = models.DateTimeField(default=timezone.now)
    remind_at = models.DateTimeField(null=True, blank=True, db_index=True)
    reminded_at = models.DateTimeField(null=True, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-id']
        constraints = [models.UniqueConstraint(fields=['user', 'message'], name='teamchat_save_once')]


class Poll(models.Model):
    message = models.OneToOneField(Message, on_delete=models.CASCADE, related_name='poll')
    question = models.CharField(max_length=200)
    options = models.JSONField(default=list)
    multiple = models.BooleanField(default=False)
    anonymous = models.BooleanField(default=False)
    closed_at = models.DateTimeField(null=True, blank=True)


class PollVote(models.Model):
    poll = models.ForeignKey(Poll, on_delete=models.CASCADE, related_name='votes')
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='+')
    option = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['poll', 'user', 'option'], name='teamchat_vote_once')]


class ScheduledMessage(models.Model):
    """A message written now and sent later (checked every few minutes)."""
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name='scheduled')
    author = models.ForeignKey(USER, on_delete=models.CASCADE, related_name='+')
    body = models.TextField()
    parent = models.ForeignKey(Message, null=True, blank=True, on_delete=models.CASCADE, related_name='+')
    send_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    sent_message = models.ForeignKey(Message, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    cancelled_at = models.DateTimeField(null=True, blank=True)
    error = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ['send_at']
