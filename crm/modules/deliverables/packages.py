"""The three Digital Growth Partner subscription packages and the monthly checklist each one promises.

A package is a Service in the catalogue (monthly billing, GST extra) plus its standard checklist, which is a set of
``ServiceDeliverable`` rows. When a contract that has the package is activated, the client's plan is copied from that checklist and
dated deliverables are created for every month, each one assigned to the client's executive. Everything here is only a starting point:
the checklist can be edited per client, for one month or for the whole contract, on the plan page.

``install`` is safe to run any number of times. It adds what is missing and never rewrites a package or checklist someone has edited.
"""
from __future__ import annotations

from datetime import time
from decimal import Decimal

from django.db import transaction

from crm.models import Service, ServiceDeliverable

TERMS = ('Terms: payment in advance, before the service month starts. GST at 18% is charged extra on the monthly fee, and ad spend '
         'is paid directly to Meta. 2 revision rounds per creative, with extra work billed separately. The client provides assets, '
         'offers and approvals on time. Excluded unless quoted: on-location shoots, influencer fees, major website development, '
         'new integrations, urgent work and unlimited videos. Written notice and cancellation terms are agreed at onboarding.')

LAST_DAY = 31       # "the 31st" means the last day of shorter months


def _row(title, category, *, day=None, weekday=None, qty=1, team='', studio=False, freq=None):
    """One checklist line. ``day`` is a day of the month (or a list of them), ``weekday`` is 0 for Monday."""
    days = ','.join(str(d) for d in (day if isinstance(day, (list, tuple)) else [day])) if day else ''
    return {'title': title, 'category': category, 'frequency': freq or ('weekly' if weekday is not None else 'monthly'),
            'month_days': days, 'weekdays': '' if weekday is None else str(weekday), 'quantity': qty, 'handled_by': team,
            'auto_studio': studio}


def _common(creatives, stories, publishing, festival):
    return [
        _row('Social media creatives', 'Poster', day=25, qty=creatives, team='Design team', studio=True),
        _row('Festival creative', 'Poster', day=20, qty=festival, team='Design team', studio=True),
        _row('Story adaptations', 'Story', day=26, qty=stories, team='Design team'),
        _row('Captions, hashtags and CTA for every post', 'Other', day=24, team='Content team'),
        _row('Publish posts', 'Other', day=LAST_DAY, qty=publishing, team='Marketing team'),
    ]


PACKAGES = [
    {
        'code': 'dgp-starter', 'name': 'Digital Growth Partner - Starter', 'price': Decimal('14999'),
        'description': 'Starter Plan | Digital Presence Management. Your essential digital marketing team.',
        'deliverables': '\n'.join([
            'Social media creatives: 8 professionally designed creatives', 'Festival content: 1 additional festival creative',
            'AI video production: not included', 'Content writing: captions, hashtags and CTA for every post',
            'Story content: up to 8 story adaptations', 'Publishing: Instagram and Facebook', 'Content calendar: monthly content planning',
            'Meta Ads: 1 active advertising campaign', 'Ad optimization: basic monitoring and optimization',
            'Website: basic maintenance and up to 3 minor update requests',
            'Brand management: consistent brand colours, fonts and design language',
            'Hashtag research: monthly relevant hashtag selection',
            'Performance reporting: monthly social media and ad performance report',
            'Communication: dedicated WhatsApp support group']),
        'checklist': _common(8, 8, 8, 1) + [
            _row('Monthly content calendar', 'Other', day=3, team='Content team'),
            _row('Hashtag research', 'Other', day=3, team='Content team'),
            _row('Meta Ads campaign (1 active)', 'Ad campaign', day=5, team='Ads team'),
            _row('Ad monitoring and optimization', 'Ad campaign', weekday=0, team='Ads team'),
            _row('Website maintenance (up to 3 minor updates)', 'Website update', day=28, team='Marketing team'),
            _row('Monthly performance report', 'Report', day=LAST_DAY, team='Marketing team'),
        ],
    },
    {
        'code': 'dgp-growth', 'name': 'Digital Growth Partner - Growth', 'price': Decimal('24999'),
        'description': 'Growth Plan (recommended). Your outsourced digital marketing department.',
        'deliverables': '\n'.join([
            'Social media creatives: 12 professionally designed creatives', 'Festival content: 1 additional festival creative',
            'AI video production: 1 AI short video', 'Content writing: captions, hashtags and CTA for every post',
            'Story content: up to 12 story adaptations', 'Publishing: Instagram, Facebook and one additional platform',
            'Content calendar: monthly content and campaign calendar', 'Meta Ads: up to 3 active advertising campaigns',
            'Retargeting: website and audience retargeting', 'Ad optimization: regular monitoring and optimization',
            'Creative testing: performance comparison of available creatives', 'Website: maintenance and conversion tracking',
            'Landing page: 1 minor landing-page optimization per month', 'Competitor analysis: monthly competitor activity review',
            'Brand management: consistent visual identity and communication',
            'Performance reporting: monthly detailed performance report',
            'Strategy: monthly strategy and performance meeting',
            'Communication: dedicated client partner and WhatsApp support']),
        'checklist': _common(12, 12, 12, 1) + [
            _row('AI short video', 'Reel or video', day=22, team='Video team', studio=True),
            _row('Monthly content and campaign calendar', 'Other', day=3, team='Content team'),
            _row('Meta Ads campaigns (up to 3 active)', 'Ad campaign', day=5, qty=3, team='Ads team'),
            _row('Website and audience retargeting', 'Ad campaign', day=10, team='Ads team'),
            _row('Ad monitoring and optimization', 'Ad campaign', weekday=0, team='Ads team'),
            _row('Creative testing report', 'Ad creative', day=20, team='Ads team'),
            _row('Website maintenance and conversion tracking', 'Website update', day=28, team='Marketing team'),
            _row('Landing-page optimization', 'Website update', day=15, team='Marketing team'),
            _row('Competitor activity review', 'Report', day=10, team='Marketing team'),
            _row('Monthly performance report', 'Report', day=LAST_DAY, team='Marketing team'),
            _row('Monthly strategy and performance meeting', 'Meeting or call', day=28, team='Marketing team'),
        ],
    },
    {
        'code': 'dgp-business', 'name': 'Digital Growth Partner - Business', 'price': Decimal('39999'),
        'description': 'Business Plan | Premium Partnership. Your complete digital growth and marketing team.',
        'deliverables': '\n'.join([
            'Social media creatives: 18 professionally designed creatives', 'Festival content: 2 additional festival creatives',
            'AI video production: 2 AI short videos', 'Content writing: captions, hashtags and CTA for every post',
            'Story content: up to 18 story adaptations', 'Publishing: Instagram, Facebook and one additional platform',
            'Content calendar: advanced monthly content planning', 'Meta Ads: up to 5 active advertising campaigns',
            'Retargeting: advanced audience and website retargeting', 'Ad optimization: continuous campaign monitoring and optimization',
            'Creative testing: multiple creative variations and performance testing',
            'Campaign planning: separate planning for different offers and products',
            'Website: expanded maintenance and conversion tracking',
            'Landing page: 1 landing-page optimization or minor revision per month',
            'Competitor analysis: monthly competitor and market activity analysis',
            'Brand management: brand consistency and campaign communication',
            'Performance reporting: detailed monthly performance and campaign report',
            'Growth review: fortnightly performance reviews', 'Strategy: quarterly growth strategy planning',
            'Priority support: priority client partner and WhatsApp support']),
        'checklist': _common(18, 18, 18, 2) + [
            _row('AI short videos', 'Reel or video', day=22, qty=2, team='Video team', studio=True),
            _row('Advanced monthly content calendar', 'Other', day=3, team='Content team'),
            _row('Meta Ads campaigns (up to 5 active)', 'Ad campaign', day=5, qty=5, team='Ads team'),
            _row('Campaign plan for each offer or product', 'Other', day=4, team='Ads team'),
            _row('Advanced audience and website retargeting', 'Ad campaign', day=10, team='Ads team'),
            _row('Campaign monitoring and optimization', 'Ad campaign', weekday=0, team='Ads team'),
            _row('Creative variations and performance testing', 'Ad creative', day=20, team='Ads team'),
            _row('Website maintenance and conversion tracking', 'Website update', day=28, team='Marketing team'),
            _row('Landing-page optimization or minor revision', 'Website update', day=15, team='Marketing team'),
            _row('Competitor and market activity analysis', 'Report', day=10, team='Marketing team'),
            _row('Detailed performance and campaign report', 'Report', day=LAST_DAY, team='Marketing team'),
            _row('Fortnightly growth review', 'Meeting or call', day=[14, 28], team='Marketing team'),
            _row('Quarterly growth strategy planning', 'Meeting or call', day=5, team='Marketing team', freq='quarterly'),
        ],
    },
]


@transaction.atomic
def install(actor=None) -> dict:
    """Make sure the three packages and their checklists exist. Returns what was added."""
    made = {'services': 0, 'checklists': 0, 'items': 0}
    for p in PACKAGES:
        service = Service.objects.filter(code=p['code']).first()
        if service is None:
            service = Service.objects.create(
                name=p['name'], code=p['code'], category='Marketing', description=p['description'] + '\n\n' + TERMS,
                deliverables=p['deliverables'], sac_code='998361', taxability='taxable', tax_rate=Decimal('18.00'),
                default_price=p['price'], price_mode='exclusive', unit='Monthly Service', billing_model='monthly',
                revenue_recognition='over_time', created_by=actor, updated_by=actor)
            made['services'] += 1
        if service.deliverable_items.exists():
            continue                        # someone already set this checklist up; leave it alone
        for n, r in enumerate(p['checklist']):
            ServiceDeliverable.objects.create(
                service=service, title=r['title'], category=r['category'], frequency=r['frequency'], weekdays=r['weekdays'],
                month_days=r['month_days'], due_time=time(18, 0), quantity=r['quantity'], handled_by=r['handled_by'],
                auto_studio=r['auto_studio'], sort=n)
            made['items'] += 1
        made['checklists'] += 1
    return made
