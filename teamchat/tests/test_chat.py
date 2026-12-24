"""Team Chat: who may read what, alerts, record links, message actions, polls, scheduling, BEE, automatic posts and the page."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from crm.models import AuditLog, Notification
from crm.tests.base import CrmTestCase
from teamchat import registry, render
from teamchat import services as svc
from teamchat.models import (ChatSettings, Conversation, Membership, Message, MessageEdit, Poll, Reaction, SavedItem)


class ChatBase(CrmTestCase):
    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()
        svc.ensure_defaults(force=True)
        self.general = Conversation.objects.get(kind='channel', name='general')
        self.news = Conversation.objects.get(kind='channel', name='announcements')

    def say(self, user, conv, body, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return svc.send(user, conv, body, **kw)

    def alerts(self, user):
        return Notification.objects.filter(user=user, event_type='chat')


class DefaultChannelTests(ChatBase):
    def test_everyone_is_in_general_and_announcements(self):
        for user in self.u.values():
            self.assertTrue(Membership.objects.filter(conversation=self.general, user=user, left_at__isnull=True).exists())
            self.assertTrue(Membership.objects.filter(conversation=self.news, user=user, left_at__isnull=True).exists())
        self.assertTrue(self.news.admins_only_posting)

    def test_each_team_gets_a_private_channel_with_its_people(self):
        team_chan = Conversation.objects.get(team__name='Sales Test')
        self.assertEqual(team_chan.kind, 'private')
        people = set(team_chan.memberships.filter(left_at__isnull=True).values_list('user__username', flat=True))
        self.assertEqual(people, {'manager', 'sales', 'sales_b'})

    def test_someone_who_leaves_the_company_is_taken_out_but_their_messages_stay(self):
        msg = self.say(self.u['dev'], self.general, 'Bye all')
        self.u['dev'].is_active = False
        self.u['dev'].save()
        svc.ensure_defaults(force=True)
        self.assertFalse(Membership.objects.filter(user=self.u['dev'], left_at__isnull=True).exists())
        self.assertTrue(Message.objects.filter(pk=msg.pk).exists())

    def test_client_logins_never_get_chat(self):
        from django.contrib.auth import get_user_model
        from crm.models import ClientAccess
        portal = get_user_model().objects.create_user('portal', 'p@example.test', 'Portal-Pass-2026!')
        ClientAccess.objects.create(user=portal, client=self.client_obj)
        self.assertFalse(svc.is_chat_user(portal))
        svc.ensure_defaults(force=True)
        self.assertFalse(Membership.objects.filter(user=portal).exists())
        self.client.force_login(portal)
        self.assertIn(self.client.get(reverse('teamchat:chat_home')).status_code, (302, 403, 404))


class PrivacyTests(ChatBase):
    def test_direct_messages_are_only_for_the_two_people(self):
        dm = svc.open_direct(self.u['sales'], self.u['dev'])
        self.say(self.u['sales'], dm, 'Private note')
        self.assertTrue(svc.can_open(self.u['dev'], dm))
        self.assertFalse(svc.can_open(self.u['owner'], dm))      # not even the owner reads it in the app
        self.client.force_login(self.u['owner'])
        r = self.client.get(reverse('teamchat:api_conversation', args=[dm.pk]))
        self.assertIn(r.status_code, (403, 404))
        r = self.client.get(reverse('teamchat:api_messages', args=[dm.pk]))
        self.assertIn(r.status_code, (403, 404))

    def test_the_same_pair_reuses_one_conversation(self):
        a = svc.open_direct(self.u['sales'], self.u['dev'])
        b = svc.open_direct(self.u['dev'], self.u['sales'])
        self.assertEqual(a.pk, b.pk)

    def test_private_channels_hide_from_people_outside(self):
        chan = svc.create_channel(self.u['sales'], 'deal-room', private=True, members=[self.u['manager']])
        self.assertTrue(svc.can_open(self.u['manager'], chan))
        self.assertFalse(svc.can_open(self.u['dev'], chan))
        self.assertNotIn(chan.pk, [c.pk for c in svc.visible_conversations(self.u['dev'])])
        self.say(self.u['sales'], chan, 'secret pricing words')
        self.assertEqual(svc.search(self.u['dev'], 'secret pricing'), [])
        self.assertEqual(len(svc.search(self.u['manager'], 'secret pricing')), 1)

    def test_public_channels_can_be_read_before_joining(self):
        chan = svc.create_channel(self.u['sales'], 'website-launch')
        self.assertTrue(svc.can_open(self.u['dev'], chan))
        self.assertIsNone(svc.membership(self.u['dev'], chan))
        self.say(self.u['dev'], chan, 'Joining in')               # posting joins you
        self.assertIsNotNone(svc.membership(self.u['dev'], chan))

    def test_only_administrators_post_in_announcements_but_anyone_replies_in_a_thread(self):
        with self.assertRaises(svc.ChatError):
            svc.send(self.u['dev'], self.news, 'Can I post?')
        root = self.say(self.u['owner'], self.news, 'Office closed on Friday')
        reply = self.say(self.u['dev'], self.news, 'Thanks!', parent_id=root.pk)
        self.assertEqual(reply.parent_id, root.pk)
        root.refresh_from_db()
        self.assertEqual(root.reply_count, 1)

    def test_export_is_owner_only_needs_a_reason_and_is_audited(self):
        dm = svc.open_direct(self.u['sales'], self.u['dev'])
        msg = self.say(self.u['sales'], dm, 'Something said')
        svc.delete(self.u['sales'], msg)
        with self.assertRaises(svc.ChatError):
            svc.export(self.u['manager'], dm, 'A long enough reason')
        with self.assertRaises(svc.ChatError):
            svc.export(self.u['owner'], dm, 'short')
        csv_text = svc.export(self.u['owner'], dm, 'HR complaint review 2026')
        self.assertIn('Something said', csv_text)                  # deleted text is kept for the record
        self.assertTrue(AuditLog.objects.filter(action='chat.exported', object_id=str(dm.pk)).exists())


class AlertTests(ChatBase):
    def test_a_mention_alerts_only_that_person(self):
        self.say(self.u['sales'], self.general, f'@[Dev](user:{self.u["dev"].pk}) please check')
        self.assertEqual(self.alerts(self.u['dev']).count(), 1)
        self.assertEqual(self.alerts(self.u['manager']).count(), 0)
        self.assertIn('mentioned you', self.alerts(self.u['dev']).first().title)

    def test_a_direct_message_alerts_and_counts_on_the_tab(self):
        dm = svc.open_direct(self.u['sales'], self.u['dev'])
        self.say(self.u['sales'], dm, 'Hi')
        self.assertEqual(self.alerts(self.u['dev']).count(), 1)
        self.assertEqual(svc.badge_count(self.u['dev']), 1)
        svc.mark_read(self.u['dev'], dm)
        self.assertEqual(svc.badge_count(self.u['dev']), 0)
        self.assertFalse(self.alerts(self.u['dev']).filter(read_at__isnull=True).exists())

    def test_muted_conversations_stay_silent(self):
        dm = svc.open_direct(self.u['sales'], self.u['dev'])
        svc.set_prefs(self.u['dev'], dm, notify='none')
        self.say(self.u['sales'], dm, 'Hi')
        self.assertEqual(self.alerts(self.u['dev']).count(), 0)

    def test_one_inbox_alert_per_unread_streak(self):
        dm = svc.open_direct(self.u['sales'], self.u['dev'])
        for text in ('one', 'two', 'three'):
            self.say(self.u['sales'], dm, text)
        self.assertEqual(self.alerts(self.u['dev']).count(), 1)

    def test_quiet_hours_hold_phone_alerts_unless_urgent(self):
        s = ChatSettings.get()
        from datetime import time
        s.quiet_start, s.quiet_end = time(0, 0), time(23, 59)
        s.save()
        dm = svc.open_direct(self.u['sales'], self.u['dev'])
        with mock.patch('crm.core.notify.send_push') as push:
            self.say(self.u['sales'], dm, 'Not urgent')
            self.assertFalse(push.called)
            self.say(self.u['sales'], dm, 'Server is down', urgent=True)
            self.assertTrue(push.called)

    def test_nobody_is_buzzed_for_the_conversation_they_have_open(self):
        dm = svc.open_direct(self.u['sales'], self.u['dev'])
        with mock.patch('teamchat.realtime.is_watching', return_value=True):
            self.say(self.u['sales'], dm, 'Hi')
        self.assertEqual(self.alerts(self.u['dev']).count(), 0)


class RecordLinkTests(ChatBase):
    def token(self):
        return f'#[Acme](client:{self.client_obj.pk})'

    def test_a_record_shows_only_to_people_who_may_open_it(self):
        msg = self.say(self.u['sales'], self.general, f'Look at {self.token()}')
        self.assertEqual(msg.links.count(), 1)
        self.assertTrue(registry.card('client', str(self.client_obj.pk), self.u['sales'])['allowed'])
        hidden = registry.card('client', str(self.client_obj.pk), self.u['dev'])
        self.assertFalse(hidden['allowed'])
        self.assertNotIn('Acme', hidden['title'] + str(hidden.get('facts', '')))

    def test_the_link_text_is_hidden_from_people_without_access(self):
        body = f'Look at {self.token()}'
        dev_html = render.to_html(body, lambda k, i: (False, ''))
        self.assertNotIn('Acme', dev_html)
        sales_html = render.to_html(body, lambda k, i: (True, '/crm/clients/1/'))
        self.assertIn('Acme', sales_html)

    def test_you_cannot_attach_a_record_you_cannot_open(self):
        msg = self.say(self.u['dev'], self.general, f'Look at {self.token()}')
        self.assertEqual(msg.links.count(), 0)

    def test_a_record_discussion_is_one_per_record_and_follows_record_access(self):
        a = svc.record_thread(self.u['sales'], 'client', self.client_obj.pk)
        b = svc.record_thread(self.u['owner'], 'client', self.client_obj.pk)
        self.assertEqual(a.pk, b.pk)
        self.assertTrue(svc.can_open(self.u['sales'], a))
        self.assertFalse(svc.can_open(self.u['dev'], a))

    def test_the_record_picker_finds_a_lead_by_its_number(self):
        from crm.models import Lead, LeadSource
        src = LeadSource.objects.first() or LeadSource.objects.create(name='Web', kind='website')
        lead = Lead.objects.create(name='Numbered Lead', phone='9000000099', source=src, owner=self.u['sales'],
                                   next_follow_up_at=timezone.now() + timedelta(days=1))
        for term in (f'L-{lead.pk}', f'l{lead.pk}', f'lead: L-{lead.pk}'):
            ids = [r['id'] for r in registry.search(self.u['owner'], term) if r['kind'] == 'lead']
            self.assertIn(str(lead.pk), ids, term)

    def test_html_is_escaped(self):
        html = render.to_html('<script>alert(1)</script> **bold**', lambda k, i: (False, ''))
        self.assertNotIn('<script>', html)
        self.assertIn('<strong>bold</strong>', html)


class MessageActionTests(ChatBase):
    def test_editing_keeps_the_earlier_version(self):
        msg = self.say(self.u['sales'], self.general, 'Meeting at 3')
        svc.edit(self.u['sales'], msg, 'Meeting at 4')
        msg.refresh_from_db()
        self.assertEqual(msg.body, 'Meeting at 4')
        self.assertTrue(MessageEdit.objects.filter(message=msg, body='Meeting at 3').exists())
        with self.assertRaises(svc.ChatError):
            svc.edit(self.u['dev'], msg, 'Hijack')

    def test_deleting_is_soft_and_an_admin_delete_is_audited(self):
        msg = self.say(self.u['dev'], self.general, 'Oops')
        with self.assertRaises(svc.ChatError):
            svc.delete(self.u['sales'], msg)
        svc.delete(self.u['owner'], msg)
        msg.refresh_from_db()
        self.assertIsNotNone(msg.deleted_at)
        self.assertTrue(AuditLog.objects.filter(action__startswith='chat.', object_id=str(msg.pk)).exists())

    def test_reactions_toggle(self):
        msg = self.say(self.u['sales'], self.general, 'Launched!')
        svc.react(self.u['dev'], msg, '🎉')
        self.assertEqual(Reaction.objects.filter(message=msg).count(), 1)
        svc.react(self.u['dev'], msg, '🎉')
        self.assertEqual(Reaction.objects.filter(message=msg).count(), 0)

    def test_save_and_remind(self):
        msg = self.say(self.u['sales'], self.general, 'Renew the domain')
        svc.save_item(self.u['dev'], msg, remind_at=timezone.now() + timedelta(minutes=5))
        with self.assertRaises(svc.ChatError):
            svc.save_item(self.u['dev'], msg, remind_at=timezone.now() - timedelta(minutes=5))
        SavedItem.objects.filter(user=self.u['dev'], message=msg).update(remind_at=timezone.now() - timedelta(minutes=1))
        with mock.patch('crm.core.notify.send_push'):
            self.assertEqual(svc.remind_due(), 1)
        self.assertTrue(Notification.objects.filter(user=self.u['dev'], title='Reminder from Team Chat').exists())
        self.assertIsNotNone(SavedItem.objects.get(user=self.u['dev'], message=msg).reminded_at)

    def test_forward_to_a_direct_message(self):
        msg = self.say(self.u['sales'], self.general, 'Client said yes')
        dm = svc.open_direct(self.u['sales'], self.u['manager'])
        fwd = svc.forward(self.u['sales'], msg, dm, 'FYI')
        self.assertEqual(fwd.conversation_id, dm.pk)
        self.assertTrue(fwd.meta.get('forwarded_from'))

    def test_a_poll_counts_one_vote_per_person_and_closes(self):
        msg = svc.create_poll(self.u['sales'], self.general, 'Lunch?', ['Biriyani', 'Meals'])
        poll = Poll.objects.get(message=msg)
        svc.vote(self.u['dev'], poll, [0])
        svc.vote(self.u['dev'], poll, [1])
        self.assertEqual(list(poll.votes.values_list('option', flat=True)), [1])
        svc.close_poll(self.u['sales'], poll)
        with self.assertRaises(svc.ChatError):
            svc.vote(self.u['manager'], poll, [0])

    def test_scheduled_messages_go_out_on_time(self):
        when = timezone.now() + timedelta(hours=2)
        item = svc.schedule(self.u['sales'], self.general, 'Standup in 10', when)
        self.assertEqual(svc.send_due(), 0)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(svc.send_due(now=when + timedelta(minutes=1)), 1)
        item.refresh_from_db()
        self.assertIsNotNone(item.sent_message_id if hasattr(item, 'sent_message_id') else item.sent_at)
        self.assertTrue(Message.objects.filter(conversation=self.general, body='Standup in 10').exists())

    def test_retention_removes_old_text_but_keeps_pins(self):
        s = ChatSettings.get()
        s.retention_days = 30
        s.save()
        old = self.say(self.u['sales'], self.general, 'Old news')
        pinned = self.say(self.u['sales'], self.general, 'Wifi password is in the office')
        svc.pin(self.u['sales'], pinned)
        Message.objects.filter(pk__in=[old.pk, pinned.pk]).update(created_at=timezone.now() - timedelta(days=40))
        svc.apply_retention()
        old.refresh_from_db()
        pinned.refresh_from_db()
        self.assertEqual(old.body, '')
        self.assertEqual(pinned.body, 'Wifi password is in the office')

    def test_a_resent_message_with_the_same_client_id_is_not_doubled(self):
        a = self.say(self.u['sales'], self.general, 'Hello', client_id='abc123')
        b = self.say(self.u['sales'], self.general, 'Hello', client_id='abc123')
        self.assertEqual(a.pk, b.pk)


@override_settings(TEAMCHAT_SYNC_TASKS=True)
class BeeTests(ChatBase):
    def test_bee_answers_in_the_thread(self):
        with mock.patch('crm.modules.desk.assistant.ask', return_value={'answer': 'You have 3 open leads.', 'engine': 'test'}):
            msg = self.say(self.u['owner'], self.general, '@[BEE](bee) how many open leads?')
        reply = Message.objects.filter(kind='bee', parent=msg).first()
        self.assertIsNotNone(reply)
        self.assertIn('3 open leads', reply.body)

    def test_bee_refuses_people_without_business_desk_access(self):
        with mock.patch('crm.modules.desk.assistant.ask') as ask:
            msg = self.say(self.u['dev'], self.general, '@[BEE](bee) show me the revenue')
        self.assertFalse(ask.called)
        reply = Message.objects.filter(kind='bee', parent=msg).first()
        self.assertIn('Only people with BEE access', reply.body)


class AutoPostTests(ChatBase):
    def test_off_until_a_channel_asks_for_it(self):
        from crm.models import Lead, LeadSource
        src = LeadSource.objects.first() or LeadSource.objects.create(name='Web', kind='website')
        before = Message.objects.filter(kind='auto').count()
        with self.captureOnCommitCallbacks(execute=True):
            Lead.objects.create(name='Quiet Lead', phone='9000000011', source=src, next_follow_up_at=timezone.now() + timedelta(days=1))
        self.assertEqual(Message.objects.filter(kind='auto').count(), before)

        chan = svc.create_channel(self.u['owner'], 'sales-feed')
        svc.update_channel(self.u['owner'], chan, auto_posts=['lead_new'])
        with self.captureOnCommitCallbacks(execute=True):
            Lead.objects.create(name='Loud Lead', phone='9000000012', source=src, next_follow_up_at=timezone.now() + timedelta(days=1))
        post = Message.objects.filter(kind='auto', conversation=chan).first()
        self.assertIsNotNone(post)
        self.assertIn('New lead', post.body)


class PageAndApiTests(ChatBase):
    def test_the_chat_page_and_settings_load(self):
        self.client.force_login(self.u['dev'])
        self.assertEqual(self.client.get(reverse('teamchat:chat_home')).status_code, 200)
        self.assertEqual(self.client.get(reverse('teamchat:chat_settings')).status_code, 403)
        self.client.force_login(self.u['owner'])
        self.assertEqual(self.client.get(reverse('teamchat:chat_settings')).status_code, 200)

    def test_bootstrap_send_and_read_over_the_api(self):
        self.client.force_login(self.u['sales'])
        boot = self.client.get(reverse('teamchat:api_bootstrap')).json()
        self.assertIn('general', [c['name'] for c in boot['conversations']])
        url = reverse('teamchat:api_messages', args=[self.general.pk])
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(url, {'body': 'Hello team', 'client_id': 'x1'})
        self.assertEqual(r.status_code, 200, r.content)
        page = self.client.get(url).json()
        self.assertEqual(page['messages'][-1]['html'].strip(), '<p>Hello team</p>' if '<p>' in page['messages'][-1]['html'] else 'Hello team')

    def test_errors_come_back_as_messages(self):
        self.client.force_login(self.u['dev'])
        r = self.client.post(reverse('teamchat:api_messages', args=[self.news.pk]), {'body': 'Can I?'})
        self.assertEqual(r.status_code, 400)
        self.assertIn('administrators', r.json()['error'])

    def test_the_chat_tab_and_the_discuss_button_appear(self):
        self.client.force_login(self.u['sales'])
        home = self.client.get(reverse('crm:my_day')).content.decode()
        self.assertIn(reverse('teamchat:chat_home'), home)
        detail = self.client.get(reverse('crm:client_detail', args=[self.client_obj.pk])).content.decode()
        self.assertIn('tc-discuss', detail)

    def test_the_task_button_prefills_the_task_form(self):
        self.client.force_login(self.u['owner'])
        msg = self.say(self.u['owner'], self.general, 'Make a festival poster for Acme')
        r = self.client.get(reverse('teamchat:api_message_task', args=[msg.pk]))
        self.assertEqual(r.status_code, 302)
        form = self.client.get(r['Location'])
        self.assertContains(form, 'Make a festival poster for Acme')


class LiveConnectionTests(ChatBase):
    def scope(self, origin, host='bthinkx.com'):
        headers = [(b'host', host.encode())]
        if origin:
            headers.append((b'origin', origin.encode()))
        return {'type': 'websocket', 'headers': headers}

    def test_only_pages_from_this_site_may_connect(self):
        from teamchat.security import SameSiteOnly
        self.assertTrue(SameSiteOnly.allowed(self.scope('https://bthinkx.com')))
        self.assertFalse(SameSiteOnly.allowed(self.scope('https://evil.example')))
        self.assertFalse(SameSiteOnly.allowed(self.scope('')))
        with self.settings(CSRF_TRUSTED_ORIGINS=['https://app.bthinkx.com']):
            self.assertTrue(SameSiteOnly.allowed(self.scope('https://app.bthinkx.com')))


class BusinessWiringTests(ChatBase):
    """Records talk to chat: milestones land in the record's discussion and its customer's, channels can follow business
    feeds, and a chat message can be kept on the lead's history."""

    def lead(self, owner=None, name='Wired Lead'):
        from crm.models import Lead, LeadSource
        src = LeadSource.objects.first() or LeadSource.objects.create(name='Web', kind='website')
        return Lead.objects.create(name=name, phone='9000000077', source=src, owner=owner or self.u['sales'],
                                   next_follow_up_at=timezone.now() + timedelta(days=1))

    def autos(self, conv):
        return list(Message.objects.filter(conversation=conv, kind='auto').values_list('body', flat=True))

    def test_an_issued_invoice_shows_in_its_own_and_its_customers_discussion(self):
        from crm.modules.billing import services as bs
        inv = self.make_invoice(issue=False)
        inv_thread = svc.record_thread(self.u['owner'], 'invoice', inv.pk)
        client_thread = svc.record_thread(self.u['owner'], 'client', self.client_obj.pk)
        with self.captureOnCommitCallbacks(execute=True):
            bs.issue(inv, self.u['finance'])
        self.assertTrue(any('issued the invoice' in b for b in self.autos(inv_thread)))
        self.assertTrue(any('issued the invoice' in b and f'(invoice:{inv.pk})' in b for b in self.autos(client_thread)))

    def test_nothing_is_posted_where_nobody_has_talked(self):
        from crm.modules.billing import services as bs
        inv = self.make_invoice(issue=False)
        with self.captureOnCommitCallbacks(execute=True):
            bs.issue(inv, self.u['finance'])
        self.assertFalse(Conversation.objects.filter(kind='record', record_kind='invoice', object_id=str(inv.pk)).exists())

    def test_a_stage_change_says_where_the_lead_went(self):
        from crm.modules.leads import services as leads
        lead = self.lead()
        thread = svc.record_thread(self.u['sales'], 'lead', lead.pk)
        with self.captureOnCommitCallbacks(execute=True):        # a connected call moves a new lead to Contacted by itself
            leads.log_activity(lead, kind='call', summary='Spoke about the plan.', actor=self.u['sales'], direction='out',
                               outcome='connected', next_due=timezone.now() + timedelta(days=1))
        self.assertTrue(any('moved the lead to Contacted' in b for b in self.autos(thread)), self.autos(thread))

    def test_a_channel_can_follow_deals_won(self):
        from crm.modules.leads import services as leads
        chan = svc.create_channel(self.u['owner'], 'wins')
        svc.update_channel(self.u['owner'], chan, auto_posts=['deal_won'])
        lead = self.lead()
        with self.captureOnCommitCallbacks(execute=True):
            leads.mark_won(lead, self.u['sales'], won_value=Decimal('25000'), note='Signed on the call today.')
        self.assertTrue(any('marked the lead won' in b for b in self.autos(chan)), self.autos(chan))

    def test_a_message_can_be_kept_on_the_leads_history(self):
        from crm.models import LeadActivity
        lead = self.lead()
        thread = svc.record_thread(self.u['sales'], 'lead', lead.pk)
        msg = self.say(self.u['sales'], thread, 'Client agreed to the Growth plan from January.')
        from teamchat import serialize as ser
        row = ser.messages_json([ser._messages_qs().get(pk=msg.pk)], self.u['sales'])[0]
        self.assertTrue(row['can_note'])
        svc.note_to_lead(self.u['sales'], msg)
        note = LeadActivity.objects.filter(lead=lead, kind='note').latest('pk')
        self.assertIn('Growth plan from January', note.summary)
        self.assertIn('From Team Chat', note.summary)

    def test_a_message_in_a_channel_linking_a_lead_can_be_kept_too_but_not_by_someone_without_lead_access(self):
        lead = self.lead()
        msg = self.say(self.u['sales'], self.general, f'Call back #[{lead.code}](lead:{lead.pk}) tomorrow')
        self.assertEqual(svc.lead_of(msg), lead)
        with self.assertRaises(svc.ChatError):
            svc.note_to_lead(self.u['dev'], msg)

    def test_calls_are_gone(self):
        from django.urls import NoReverseMatch
        with self.assertRaises(NoReverseMatch):
            reverse('teamchat:api_call', args=[self.general.pk])
        self.client.force_login(self.u['owner'])
        html = self.client.get(reverse('teamchat:chat_home')).content.decode()
        self.assertNotIn('coming soon', html)
