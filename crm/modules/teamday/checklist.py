"""The operations manager's daily checklist. Each item can name a live figure (crm.modules.teamday.figures) shown beside it, so the
manager sees the state of the thing they are checking without opening another page.

A figure key is a name, or `name:Department` for the figures counted per department. Item keys are stored with each tick: never
reuse a key for a different item."""
from __future__ import annotations

DEV, SALES, MARKETING, DESIGN = 'Development and QA', 'Sales and Coordination', 'Marketing and Social Media', 'Designing'

SECTIONS = [
    ('A', 'Morning preparation', '9:00–9:30 AM', [
        ('a1', "Review the previous day's consolidated report", 'last_report'),
        ('a2', 'Check unresolved operational issues', 'last_issues'),
        ('a3', "Review today's assigned tasks and deadlines", 'tasks_due_today'),
        ('a4', 'Identify urgent client requirements', 'urgent_tasks'),
        ('a5', 'Prepare department-wise priorities', None),
    ]),
    ('B', 'Development and QA', '9:30–11:00 AM', [
        ('b1', 'Verify Development and QA attendance', f'present:{DEV}'),
        ('b2', 'Confirm assigned development and QA tasks', 'engineering_open'),
        ('b3', 'Conduct the morning team review', None),
        ('b4', 'Check project progress and pending bugs', 'bugs_open'),
        ('b5', 'Identify technical blockers', 'engineering_blocked'),
        ('b6', 'Confirm priority and delivery deadlines', 'engineering_due_soon'),
    ]),
    ('C', 'Sales and Coordination', '11:00 AM–12:30 PM', [
        ('c1', 'Verify Sales and Coordination attendance', f'present:{SALES}'),
        ('c2', 'Review lead allocation and daily targets', 'leads_given_today'),
        ('c3', 'Check overdue follow-ups', 'followups_overdue'),
        ('c4', 'Review CRM updates', 'calls_today'),
        ('c5', 'Check new client enquiries and conversions', 'enquiries_today'),
        ('c6', 'Review existing monthly client coordination', 'monthly_clients'),
    ]),
    ('D', 'Marketing and Designing', '1:30–3:30 PM', [
        ('d1', "Review the Marketing Executive's task progress", f'department_tasks:{MARKETING}'),
        ('d2', 'Check client content calendars', 'plan_due_week'),
        ('d3', 'Review advertising activities', 'ads_live'),
        ('d4', 'Verify assigned design tasks', f'department_tasks:{DESIGN}'),
        ('d5', 'Check pending creatives and revisions', 'revisions'),
        ('d6', 'Monitor client approvals and delivery schedules', 'with_client'),
    ]),
    ('E', 'Afternoon operational monitoring', '4:30–5:30 PM', [
        ('e1', 'Review department-wise task completion', 'finished_today'),
        ('e2', 'Check project deadlines', 'tasks_overdue'),
        ('e3', 'Review client complaints and requests', 'tickets_open'),
        ('e4', 'Check pending collections', 'collections_overdue'),
        ('e5', 'Identify delayed assignments', 'unassigned'),
        ('e6', 'Coordinate resources to resolve bottlenecks', None),
    ]),
    ('F', 'Preparation for employee reviews', '5:30–6:00 PM', [
        ('f1', 'Collect employee task updates', 'signoffs_waiting'),
        ('f2', 'Verify development and QA completion evidence', f'signoffs:{DEV}'),
        ('f3', 'Prepare the individual review order', None),
        ('f4', 'List pending work and blockers', None),
    ]),
    ('G', 'Development and QA logout reviews', '6:00–6:30 PM', [
        ('g1', 'Review each Development and QA sign-off', f'signoffs:{DEV}'),
        ('g2', 'Verify completed work against assigned tasks', None),
        ('g3', 'Record pending tasks and reasons', None),
        ('g4', 'Review quality and testing status', 'tests_failing'),
        ('g5', 'Approve or return each report', 'signoffs_waiting'),
        ('g6', 'Ensure logout and handover by 6:30 PM', f'signoffs:{DEV}'),
    ]),
    ('H', 'Evening department monitoring', '6:30–8:30 PM', [
        ('h1', 'Review marketing and design pending deliverables', 'plan_due_week'),
        ('h2', 'Check client coordination updates', None),
        ('h3', 'Review sales follow-up performance', 'followups_done_today'),
        ('h4', 'Check quotations, meetings and conversions', 'quotes_today'),
        ('h5', 'Monitor important collection commitments', 'promises_due'),
        ('h6', 'Prepare the sales review order', None),
    ]),
    ('I', 'Sales logout reviews', '8:30–9:00 PM', [
        ('i1', 'Review each Sales and Coordination sign-off', f'signoffs:{SALES}'),
        ('i2', 'Verify CRM and lead follow-up updates', 'followups_overdue'),
        ('i3', 'Review conversions and client commitments', 'won_today'),
        ('i4', 'Check completed and pending tasks', None),
        ('i5', 'Approve or return each report', 'signoffs_waiting'),
        ('i6', 'Ensure both executives log out by 9:00 PM', f'signoffs:{SALES}'),
    ]),
    ('J', 'Final management closure', 'Before 9:00 PM', [
        ('j1', 'Verify daily reports from all departments', 'signoffs_all'),
        ('j2', 'Check the approval status of employee reports', 'signoffs_waiting'),
        ('j3', 'Prepare the consolidated daily report', 'report_today'),
        ('j4', 'Record unresolved operational issues', 'report_today'),
        ('j5', 'Escalate important decisions to the CEO', 'report_today'),
        ('j6', "Prepare tomorrow's priorities", 'report_today'),
    ]),
]

ITEM_KEYS = {key for _, _, _, items in SECTIONS for key, _, _ in items}


def figure_keys() -> set:
    return {fig for _, _, _, items in SECTIONS for _, _, fig in items if fig}
