"""The questions each kind of request asks. These are only the starting set: they are copied into the database once, and from then
on an administrator edits them there (add a question, reword it, make it optional, switch it off) without a developer.

A client is never asked an irrelevant question: a video request shows the video questions, an advertising request shows the
advertising ones. The common questions (title, purpose, platform, deadline, priority, links) are the same for everything."""
from __future__ import annotations

KINDS = [('text', 'Short answer'), ('textarea', 'Long answer'), ('choice', 'One choice'), ('multichoice', 'Several choices'),
         ('date', 'Date'), ('url', 'Web address'), ('number', 'Number')]

PLATFORMS = ['Instagram', 'Facebook', 'LinkedIn', 'YouTube', 'Google', 'WhatsApp', 'Website', 'Print', 'Other']
LANGUAGES = ['English', 'Malayalam', 'Hindi', 'Tamil', 'Other']


def _f(key, label, kind='text', *, required=False, choices=(), help_text=''):
    return {'key': key, 'label': label, 'kind': kind, 'required': required, 'choices': '\n'.join(choices), 'help_text': help_text}


DEFAULT_BRIEFS = {
    'photo_edit': [],
    'creative': [
        _f('creative_type', 'What do you need designed?', 'choice', required=True,
           choices=['Poster', 'Social media post', 'Carousel', 'Story', 'Banner or hoarding', 'Brochure or flyer', 'Logo or branding', 'Other']),
        _f('dimensions', 'Size or dimensions', help_text='For example 1080 x 1080 for an Instagram post.'),
        _f('heading', 'Main heading'),
        _f('supporting_content', 'Supporting text', 'textarea'),
        _f('product_details', 'Product or service details', 'textarea'),
        _f('offer', 'Offer and price'),
        _f('cta', 'Call to action', help_text='For example Call now, Book today, Visit us.'),
        _f('brand_colours', 'Brand colours'),
        _f('design_preferences', 'Design preferences or things to avoid', 'textarea'),
        _f('logo', 'Do we have your logo?', 'choice', choices=['Yes, already shared', 'Yes, I will send it', 'No, it needs to be made']),
    ],
    'video': [
        _f('video_type', 'What kind of video?', 'choice', required=True,
           choices=['Reel or short video', 'Promotional video', 'Product video', 'Customer testimonial', 'Explainer', 'Event highlights', 'Other']),
        _f('video_objective', 'What should the video achieve?', 'textarea', required=True),
        _f('duration', 'How long?', 'choice', choices=['Up to 15 seconds', '15 to 30 seconds', '30 to 60 seconds', '1 to 3 minutes', 'Longer']),
        _f('script', 'Script or idea', 'textarea', help_text='Write what you have in mind, even roughly.'),
        _f('voice_over', 'Voice-over', 'choice', choices=['None', 'Male voice', 'Female voice', 'Our own voice', 'Text on screen only']),
        _f('text_language', 'Language of text and voice', 'choice', choices=LANGUAGES),
        _f('reference_videos', 'Videos you like', 'textarea', help_text='Paste web addresses, one on each line.'),
    ],
    'advertisement': [
        _f('ad_objective', 'What is the goal of the advertisement?', 'choice', required=True,
           choices=['Brand awareness', 'Website visits', 'Leads or enquiries', 'Sales', 'Messages or calls', 'App installs']),
        _f('ad_platforms', 'Where should it run?', 'multichoice', required=True,
           choices=['Facebook and Instagram', 'Google Search', 'Google Display', 'YouTube', 'LinkedIn']),
        _f('promoted', 'What are we promoting?', required=True),
        _f('target_audience', 'Who should see it?', 'textarea', required=True, help_text='Age, interests, who your customers are.'),
        _f('locations', 'Which places?', help_text='Cities, districts or states.'),
        _f('budget', 'Advertising budget, if you have one', help_text='This is what you pay the platform, separate from our fee.'),
        _f('campaign_duration', 'For how long?'),
        _f('landing_url', 'Where should people land?', 'url', help_text='Your website, page or WhatsApp link.'),
        _f('offer', 'Offer or message'),
        _f('expected_outcome', 'What result do you expect?'),
    ],
    'website': [
        _f('website_work', 'What do you need?', 'choice', required=True,
           choices=['A new page', 'Changes to a page', 'A new website', 'Fix a problem', 'Update content', 'Other']),
        _f('page_url', 'Which page?', 'url'),
        _f('website_details', 'Tell us what to do', 'textarea', required=True),
        _f('content_ready', 'Is the text and photos ready?', 'choice', choices=['Yes', 'Partly', 'No, we need help writing it']),
    ],
    'campaign': [
        _f('campaign_goal', 'What is the campaign for?', 'textarea', required=True),
        _f('channels', 'Which channels?', 'multichoice', choices=['Social media', 'Paid ads', 'Email', 'WhatsApp', 'Website', 'Print', 'Other']),
        _f('campaign_period', 'When does it run?', required=True),
        _f('budget', 'Budget, if you have one'),
        _f('campaign_needs', 'What do you need from us?', 'textarea'),
    ],
    'other': [],
}
