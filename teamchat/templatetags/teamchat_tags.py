"""The "Discuss" button every record page gets: opens the record's Team Chat discussion, with how many messages it has."""
from django import template
from django.urls import reverse
from django.utils.html import format_html

register = template.Library()


@register.simple_tag(takes_context=True)
def discuss_button(context):
    request = context.get('request')
    match = getattr(request, 'resolver_match', None)
    if request is None or match is None or match.namespace != 'crm':
        return ''
    from crm.templatetags.crm_tags import asset
    from teamchat import registry, services
    kind = registry.BY_URL.get(match.url_name)
    pk = match.kwargs.get('pk')
    if kind is None or pk is None or not services.is_chat_user(request.user):
        return ''
    try:
        n = services.thread_count(kind.key, pk)
    except Exception:
        return ''
    url = reverse('teamchat:chat_record', args=[kind.key, pk])
    label = 'Discuss' if not n else 'Discussion'
    count = format_html('<span class="tc-discuss-n">{}</span>', n) if n else ''
    return format_html(
        '<link rel="stylesheet" href="{}">'
        '<a href="{}" class="tc-discuss" title="Talk about this {} with the team in Team Chat">'
        '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true"><path d="M20 12a8 8 0 01-11.6 7.1L4 20l1-4A8 8 0 1120 12z"/></svg>{}{}</a>',
        asset('teamchat/chat.css'), url, kind.noun.lower(), label, count)
