"""Christmas theme: the master switch, the start and end dates and the snow switch in Site settings."""
import re
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from crm.modules.chatbot.knowledge import system_prompt

from .models import SiteSettings

THEME_MARKS = ('data-xmas', 'xmas-scene', 'xmas-santa', 'xmas-fx', 'xmas.js', 'btx_xmas_mode')


def asset(name):
    return (Path(settings.BASE_DIR) / 'new' / 'assets' / name).read_text(encoding='utf-8')


@override_settings(ALLOWED_HOSTS=['testserver'])
class ChristmasSettingsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.today = timezone.localdate()

    def home(self):
        return self.client.get(reverse('pages:index')).content.decode()

    def assertTheme(self, html, shown=True):
        for mark in THEME_MARKS:
            if shown:
                self.assertIn(mark, html, mark)
            else:
                self.assertNotIn(mark, html, mark)

    def test_the_theme_is_off_until_someone_switches_it_on(self):
        self.assertTheme(self.home(), shown=False)

    def test_switched_on_shows_everything(self):
        SiteSettings.objects.create(xmas_enabled=True)
        html = self.home()
        self.assertTheme(html)
        self.assertIn('<html lang="en" data-xmas="1">', html)
        self.assertIn("localStorage.getItem('btx_xmas_mode')", html)

    def test_every_public_page_carries_the_theme(self):
        SiteSettings.objects.create(xmas_enabled=True)
        for name in ('index', 'services', 'about', 'contact', 'portfolio', 'careers', 'blog'):
            self.assertTheme(self.client.get(reverse(f'pages:{name}')).content.decode())

    def test_it_waits_for_the_start_date(self):
        row = SiteSettings.objects.create(xmas_enabled=True, xmas_starts_on=self.today + timedelta(days=1))
        self.assertTheme(self.home(), shown=False)
        row.xmas_starts_on = self.today
        row.save()
        self.assertTheme(self.home())

    def test_it_runs_through_the_end_date_and_then_stops(self):
        row = SiteSettings.objects.create(xmas_enabled=True, xmas_ends_on=self.today)
        self.assertTheme(self.home())
        row.xmas_ends_on = self.today - timedelta(days=1)
        row.save()
        self.assertTheme(self.home(), shown=False)

    def test_dates_do_nothing_while_the_switch_is_off(self):
        SiteSettings.objects.create(xmas_enabled=False, xmas_starts_on=self.today - timedelta(days=1),
                                    xmas_ends_on=self.today + timedelta(days=1))
        self.assertTheme(self.home(), shown=False)

    def test_the_end_date_cannot_be_before_the_start_date(self):
        row = SiteSettings(xmas_enabled=True, xmas_starts_on=self.today, xmas_ends_on=self.today - timedelta(days=1))
        with self.assertRaises(ValidationError) as caught:
            row.full_clean()
        self.assertIn('xmas_ends_on', caught.exception.message_dict)
        row.xmas_ends_on = self.today
        row.full_clean()

    def test_snow_off_keeps_the_tree_santa_and_switch(self):
        SiteSettings.objects.create(xmas_enabled=True, xmas_snow_enabled=False)
        html = self.home()
        self.assertNotIn('id="xmas-fx"', html)
        self.assertIn('assets/xmas.js', html)
        self.assertIn('xmas-scene', html)

    def test_the_logo_bee_and_santa_wear_the_same_cap(self):
        SiteSettings.objects.create(xmas_enabled=True)
        picture = Path(settings.BASE_DIR) / 'new' / 'assets' / 'images' / 'santa-cap.png'
        self.assertEqual(picture.read_bytes()[1:4], b'PNG')           # the picture is there and really is a PNG
        self.assertIn('images/santa-cap.png', asset('bthinkx.css'))
        self.assertIn('images/santa-cap.png', asset('bee.js'))
        self.assertIn('assets/images/santa-cap.png', self.home())

    def test_there_are_no_string_lights_or_firecracker_effects(self):
        SiteSettings.objects.create(xmas_enabled=True)
        everything = self.home() + asset('xmas.js') + asset('bthinkx.css')
        for needle in ('xmas-lights', 'bulb0', 'data-bursts', 'shootingStar'):
            self.assertNotIn(needle, everything, needle)
        for needle in ('burst', 'finale', 'pointerdown'):          # nothing explodes when the visitor clicks or scrolls
            self.assertNotIn(needle, asset('xmas.js'), needle)

    def test_there_is_no_offer_and_nothing_left_of_diwali(self):
        SiteSettings.objects.create(xmas_enabled=True)
        html = self.home().lower()
        for needle in ('diwali', 'diya', 'nav-offer', '?offer=', 'christmas offer', 'christmas special'):
            self.assertNotIn(needle, html, needle)
        self.assertIn('start your project', html)

    def test_the_chat_assistant_is_not_told_about_any_festival_offer(self):
        prompt = system_prompt().lower()
        for needle in ('diwali', "season's offer", 'christmas'):
            self.assertNotIn(needle, prompt, needle)

    def test_the_bee_dresses_up_and_the_colours_follow_the_visitor_switch(self):
        bee = asset('bee.js')
        for needle in ("getAttribute('data-xmas') === '1'", 'btxb-cap', 'btxb-wand', 'btxb-star'):
            self.assertIn(needle, bee, needle)
        self.assertIn('html.btx-xmas-on:root{', asset('bthinkx.css'))
        for name in ('bee.js', 'xmas.js', 'bthinkx.css', 'chatbot.css'):
            self.assertNotIn('diwali', asset(name).lower(), name)


@override_settings(ALLOWED_HOSTS=['testserver'])
class SiteSettingsRowTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_home_page_has_no_emoji(self):
        SiteSettings.objects.create(xmas_enabled=True)
        html = self.client.get(reverse('pages:index')).content.decode()
        self.assertEqual(re.findall('[\U0001F000-\U0001FAFF☀-➿⭐✨]', html), [])

    def test_settings_row_is_cached_and_busted_on_save(self):
        self.assertFalse(SiteSettings.current().xmas_enabled)
        with self.assertNumQueries(0):
            SiteSettings.current()
        row = SiteSettings.objects.create(xmas_enabled=True)
        self.assertTrue(SiteSettings.current().xmas_enabled)
        row.xmas_enabled = False
        row.save()
        self.assertFalse(SiteSettings.current().xmas_enabled)


@override_settings(ALLOWED_HOSTS=['testserver'])
class FaviconTests(TestCase):
    """Google shows the site icon in search results from /favicon.ico or the <link rel=icon> tags."""

    def test_root_favicon_is_served(self):
        r = self.client.get('/favicon.ico')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'image/x-icon')
        self.assertEqual(b''.join(r.streaming_content)[:4], b'\x00\x00\x01\x00')     # ICO header

    def test_pages_link_square_png_and_ico_icons(self):
        cache.clear()
        html = self.client.get(reverse('pages:index')).content.decode()
        self.assertIn('<link rel="icon" href="/favicon.ico" sizes="any">', html)
        for size in ('48x48', '96x96', '192x192'):
            self.assertIn(f'sizes="{size}"', html)
        self.assertIn('apple-touch-icon', html)
        self.assertNotIn('logo.jpg" type="image/jpeg"', html)

    def test_icons_are_not_blocked_for_crawlers(self):
        robots = self.client.get('/robots.txt').content.decode()
        self.assertNotIn('Disallow: /static', robots)
        self.assertNotIn('Disallow: /favicon', robots)
