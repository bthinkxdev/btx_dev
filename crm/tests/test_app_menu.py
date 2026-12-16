"""The employee's menu: the same pages as before, arranged by how often they are needed."""
from __future__ import annotations

from django.urls import reverse

from crm.core import nav, permissions
from crm.models import Role

from .base import CrmTestCase


class AppMenuTests(CrmTestCase):
    def menu(self, key):
        user = self.u[key]
        permissions.clear_cache(user)
        tabs = nav.app_tabs(user, '')
        return tabs, nav.app_menu(user, '', nav.build_nav(user, ''), tabs)

    def labels(self, menu, section):
        return [i['label'] for s in menu['sections'] if s['label'] == section for i in s['items']]

    def test_it_is_for_the_people_who_do_the_daily_work(self):
        for key in ('sales', 'manager', 'dev'):
            self.assertTrue(nav.uses_app_menu(self.u[key]), key)
        for key in ('owner', 'hr', 'finance', 'accountant', 'auditor', 'pm'):
            self.assertFalse(nav.uses_app_menu(self.u[key]), key)

    def test_an_employee_who_is_also_hr_keeps_the_full_menu(self):
        user = self.u['sales']
        user.crm_profile.roles.add(Role.objects.get(code='hr_manager'))
        permissions.clear_cache(user)
        self.assertFalse(nav.uses_app_menu(user))

    def test_a_supervisor_keeps_the_full_menu(self):
        user = self.u['sales']
        user.crm_profile.roles.add(Role.objects.get(code='studio_supervisor'))
        permissions.clear_cache(user)
        self.assertFalse(nav.uses_app_menu(user))

    def test_sales_tabs_are_the_four_things_they_do_all_day(self):
        tabs, _ = self.menu('sales')
        self.assertEqual([t['label'] for t in tabs], ['My Day', 'Leads', 'Follow-ups', 'Tasks'])

    def test_a_developer_gets_tasks_hours_and_alerts(self):
        tabs, _ = self.menu('dev')
        self.assertEqual([t['label'] for t in tabs], ['My Day', 'Tasks', 'My hours', 'Alerts'])

    def test_more_starts_with_work_and_has_leave_and_payslips(self):
        _, menu = self.menu('sales')
        self.assertEqual(menu['sections'][0]['label'], 'Work')
        self.assertEqual(self.labels(menu, 'Work')[:3], ['Dashboard', 'Clients', 'Quotations'])
        self.assertEqual(self.labels(menu, 'Me'), ['My hours', 'Leave', 'Expenses', 'Payslips'])

    def test_a_sales_manager_has_their_team_up_front(self):
        _, menu = self.menu('manager')
        self.assertIn('Team hours', self.labels(menu, 'My team'))
        _, executive = self.menu('sales')
        self.assertEqual(self.labels(executive, 'My team'), [])

    def test_nothing_a_person_could_open_before_has_gone(self):
        for key in ('sales', 'manager', 'dev'):
            tabs, menu = self.menu(key)
            before = {k['href'] for g in nav.build_nav(self.u[key], '') for i in g['items'] for k in i['children']}
            after = ({t['href'] for t in tabs} | {reverse('crm:my_day')}
                     | {i['href'] for s in menu['sections'] for i in s['items']}
                     | {i['href'] for d in menu['drawers'] for i in d['items']}
                     | ({menu['approvals']['href']} if menu['approvals'] else set()))
            self.assertEqual(before - after, set(), key)

    def test_nothing_is_listed_twice(self):
        for key in ('sales', 'manager', 'dev'):
            _, menu = self.menu(key)
            listed = [i['href'] for s in menu['sections'] for i in s['items']] + [i['href'] for d in menu['drawers'] for i in d['items']]
            self.assertEqual(len(listed), len(set(listed)), key)

    def test_the_big_buttons_all_open(self):
        for key in ('sales', 'manager', 'dev'):
            tabs, menu = self.menu(key)
            self.login(key)
            for link in tabs + [i for s in menu['sections'] for i in s['items']]:
                r = self.client.get(link['href'], follow=True)
                self.assertEqual(r.status_code, 200, (key, link['label'], link['href']))

    def test_the_sheet_is_on_an_employees_page_and_not_on_the_owners(self):
        self.login('sales')
        self.assertContains(self.client.get(reverse('crm:my_day')), 'id="app-menu"')
        self.login('owner')
        self.assertNotContains(self.client.get(reverse('crm:my_day')), 'id="app-menu"')

    def test_the_sidebar_on_a_computer_is_arranged_the_same_way(self):
        tabs, menu = self.menu('sales')
        groups = nav.app_sidebar(self.u['sales'], '', menu, tabs)
        self.assertEqual([g['label'] for g in groups], ['MENU', 'ME', 'MORE'])
        self.assertEqual([i['label'] for i in groups[0]['items']][:4], ['My Day', 'Leads', 'Follow-ups', 'Tasks'])
