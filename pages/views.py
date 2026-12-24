import logging

from django.conf import settings
from django.core.mail import send_mail
from django.shortcuts import get_object_or_404, render
from django.http import Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods
from django.views.decorators.csrf import ensure_csrf_cookie

from .forms import ContactForm, JobApplicationForm, NewsletterSubscribeForm, QuoteRequestForm
from .models import (
    BlogPageSettings,
    BlogPost,
    JobApplication,
    JobPosting,
    NewsletterSubscriber,
    Project,
    TeamMember,
    TeamSection,
)
from .services.quotation_pdf import PACKAGES, render_quote_pdf
from .static_blog import get_static_post, get_static_posts

logger = logging.getLogger(__name__)


def _to_crm(fn_name, *args, **kwargs):
    """Hand a website submission to the CRM (lead + notifications). Never breaks the public form."""
    try:
        from crm.modules.leads import website
        getattr(website, fn_name)(*args, **kwargs)
    except Exception:
        logger.exception('CRM hand-off %s failed', fn_name)

def index(request):
    homepage_projects = (
        Project.objects.filter(show_on_homepage=True, is_published=True)
        .filter(image__isnull=False)
        .exclude(image='')
        .order_by('sort_order', '-year', '-created_at')[:4]
    )
    return render(request, 'pages/index.html', {'homepage_projects': homepage_projects})

def services(request):
    return render(request, 'pages/services.html')


def service_ecommerce(request):
    return render(request, 'pages/service_ecommerce.html')


def service_digital_marketing(request):
    return render(request, 'pages/service_digital_marketing.html')

def portfolio(request):
    with_image = Project.objects.filter(is_published=True, image__isnull=False).exclude(image='')
    featured_project = (
        with_image.filter(is_featured=True)
        .order_by('sort_order', '-year', '-created_at')
        .first()
    )
    other_projects = with_image.order_by('sort_order', '-year', '-created_at')
    if featured_project:
        other_projects = other_projects.exclude(pk=featured_project.pk)

    context = {
        'featured_project': featured_project,
        'projects': other_projects,
    }
    return render(request, 'pages/portfolio.html', context)


def about(request):
    team_section = TeamSection.objects.first()
    team_members = (
        TeamMember.objects.filter(is_active=True)
        .filter(photo__isnull=False)
        .exclude(photo='')
        .order_by('sort_order', 'id')
    )
    return render(
        request,
        'pages/about.html',
        {
            'team_section': team_section,
            'team_members': team_members,
        },
    )


def blog(request):
    blog_settings = BlogPageSettings.objects.first()
    static_posts = get_static_posts()
    static_slugs = {p.slug for p in static_posts}
    dynamic_posts = list(
        BlogPost.objects.filter(is_published=True)
        .filter(featured_image__isnull=False)
        .exclude(featured_image='')
        .exclude(slug__in=static_slugs)
    )
    posts = sorted(static_posts + dynamic_posts, key=lambda p: p.published_at, reverse=True)
    featured_post = None
    sidebar_posts = []
    grid_posts = []
    if posts:
        featured_post = next((p for p in posts if p.is_featured), None) or posts[0]
        rest = [p for p in posts if p.slug != featured_post.slug]
        sidebar_posts = rest[:3]
        grid_posts = rest[3:]

    listed = []
    if featured_post:
        listed.append(featured_post)
    listed.extend(sidebar_posts)
    listed.extend(grid_posts)
    seen_cat = set()
    blog_categories = []
    for p in sorted(listed, key=lambda x: (x.category.lower(), x.title)):
        if p.category_slug not in seen_cat:
            seen_cat.add(p.category_slug)
            blog_categories.append({'name': p.category, 'slug': p.category_slug})

    return render(
        request,
        'pages/blog.html',
        {
            'blog_settings': blog_settings,
            'featured_post': featured_post,
            'sidebar_posts': sidebar_posts,
            'grid_posts': grid_posts,
            'blog_categories': blog_categories,
        },
    )


@require_http_methods(['POST'])
def newsletter_subscribe(request):
    form = NewsletterSubscribeForm(request.POST)
    if form.is_valid():
        form.save()
        return JsonResponse(
            {
                'success': True,
                'message': "You're subscribed. We'll email you when we publish new articles.",
            }
        )
    err = form.errors.get('email', ['Enter a valid email address.'])[0]
    return JsonResponse({'success': False, 'message': str(err)}, status=400)


def newsletter_unsubscribe(request, token):
    sub = NewsletterSubscriber.objects.filter(unsubscribe_token=token).first()
    if not sub:
        return render(request, 'pages/newsletter_unsubscribed.html', {'ok': False}, status=404)
    if sub.is_active:
        sub.is_active = False
        sub.save(update_fields=['is_active'])
    return render(request, 'pages/newsletter_unsubscribed.html', {'ok': True})


def blog_post(request, slug):
    static_post = get_static_post(slug)
    if static_post:
        return render(request, 'pages/blog_post.html', {'post': static_post})
    post = get_object_or_404(
        BlogPost.objects.filter(is_published=True),
        slug=slug,
    )
    return render(request, 'pages/blog_post.html', {'post': post})


def privacy_policy(request):
    return render(request, 'pages/privacy_policy.html')


def terms(request):
    return render(request, 'pages/terms.html')


@ensure_csrf_cookie
def contact(request):
    from . import spam
    return render(request, 'pages/contact.html', {'form_ts': spam.stamp()})


@ensure_csrf_cookie
def careers(request):
    jobs = JobPosting.objects.filter(is_published=True).order_by('sort_order', '-created_at')
    return render(request, 'pages/careers.html', {'jobs': jobs})


@ensure_csrf_cookie
def career_detail(request, slug):
    """One open role with its full description and an apply form for exactly that role."""
    import json

    job = get_object_or_404(JobPosting, slug=slug, is_published=True)
    schema = {
        '@context': 'https://schema.org', '@type': 'JobPosting', 'title': job.title,
        'description': job.description.replace('\n', '<br>'),
        'datePosted': job.created_at.date().isoformat(),
        'employmentType': {'full_time': 'FULL_TIME', 'part_time': 'PART_TIME', 'contract': 'CONTRACTOR',
                           'internship': 'INTERN'}.get(job.employment_type, 'FULL_TIME'),
        'hiringOrganization': {'@type': 'Organization', 'name': 'BThinkX', 'sameAs': request.build_absolute_uri('/'),
                               'logo': request.build_absolute_uri('/static/assets/images/pwa/icon-512.png')},
        'jobLocation': {'@type': 'Place', 'address': {
            '@type': 'PostalAddress', 'streetAddress': '2nd Floor, Suffis Arcade, Pattom', 'addressLocality': 'Trivandrum',
            'addressRegion': 'Kerala', 'postalCode': '695004', 'addressCountry': 'IN'}},
        'directApply': True,
    }
    if 'remote' in job.location.lower():
        schema['jobLocationType'] = 'TELECOMMUTE'
        schema['applicantLocationRequirements'] = {'@type': 'Country', 'name': 'IN'}
    # </ would end the script tag early
    return render(request, 'pages/career_detail.html', {
        'job': job, 'job_schema': json.dumps(schema).replace('</', '<\\/')})


@require_http_methods(['POST'])
def career_apply(request):
    """Multipart application + resume; returns JSON for AJAX."""
    from crm.core import ratelimit
    from crm.core.middleware import client_ip

    if request.POST.get('company_website'):          # honeypot: real visitors never fill it
        return JsonResponse({'success': True})
    if not ratelimit.hit('career-apply', client_ip(request) or '', 8, 3600):
        return JsonResponse({'success': False, 'errors': {'__all__': 'Too many applications from this connection. '
                                                                    'Please try again in an hour.'}}, status=429)
    form = JobApplicationForm(request.POST, request.FILES)
    if form.is_valid():
        app = form.save()
        _send_career_notification(app, request)
        _to_crm('career_application', app)
        return JsonResponse(
            {
                'success': True,
                'message': 'Thanks! We received your application. A confirmation is on its way to your email.',
            }
        )
    errors = {}
    for key, msgs in form.errors.items():
        errors[key] = msgs[0] if msgs else 'Invalid'
    logger.warning('Career application validation failed: %s', errors)
    return JsonResponse({'success': False, 'errors': errors}, status=400)


def _send_career_notification(app: JobApplication, request):
    to_email = getattr(settings, 'CONTACT_EMAIL_TO', 'hr@bthinkx.com')
    role = app.job.title if app.job else 'General / speculative'
    try:
        resume_url = request.build_absolute_uri(app.resume.url) if app.resume else ''
    except Exception:
        resume_url = app.resume.name if app.resume else ''
    subject = f'[BThinkX Careers] Application: {app.full_name} | {role}'
    body = (
        f"New job application from the Careers page.\n\n"
        f"Role: {role}\n"
        f"Name: {app.full_name}\n"
        f"Email: {app.email}\n"
        f"Phone: {app.phone}\n"
        f"LinkedIn: {app.linkedin_url or '(not provided)'}\n"
        f"Submitted: {app.created_at.strftime('%Y-%m-%d %H:%M')} UTC\n\n"
        f"Cover note:\n{app.cover_message or '(none)'}\n\n"
        f"Resume (download): {resume_url}\n"
        f"Review it in the CRM: {settings.SITE_BASE_URL}/crm/careers/applications/{app.pk}/"
    )
    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[to_email],
            fail_silently=False,
        )
    except Exception as e:
        logger.exception('Career notification email failed: %s', e)


@require_http_methods(['POST'])
def contact_submit(request):
    """Accept contact form POST; screen for spam, validate, save, email notification, return JSON for AJAX."""
    from crm.core import ratelimit
    from crm.core.middleware import client_ip
    from . import spam

    sent = {'success': True, 'message': 'Thank you. We will get back to you within 24 hours.'}
    stamp = spam.check_stamp(request.POST.get(spam.STAMP_FIELD))
    if request.POST.get(spam.TRAP_FIELD) or stamp in (spam.MISSING, spam.TOO_FAST):
        logger.info('Contact form dropped as a bot (%s)', 'trap' if request.POST.get(spam.TRAP_FIELD) else stamp)
        return JsonResponse(sent)                    # a bot learns nothing
    if stamp == spam.EXPIRED:
        return JsonResponse({'success': False, 'errors': {'__all__': 'This page was open for a long time. '
                                                                    'Please reload it and send your message again.'}},
                            status=400)
    if not ratelimit.hit('contact-form', client_ip(request) or '', 5, 3600):
        return JsonResponse({'success': False, 'errors': {'__all__': 'Too many messages from this connection. '
                                                                    'Please try again in an hour.'}}, status=429)
    form = ContactForm(request.POST)
    if form.is_valid():
        submission = form.save(commit=False)
        submission.spam_reason = spam.screen(submission.message)
        submission.save()
        if submission.spam_reason:
            logger.info('Contact form %s kept as spam: %s', submission.pk, submission.spam_reason)
            return JsonResponse(sent)
        _to_crm('contact_form', submission)
        try:
            _send_contact_notification(submission)
        except Exception:
            logger.exception('Contact notification email failed')
        return JsonResponse(sent)
    errors = {k: v[0] for k, v in form.errors.items()}
    logger.warning('Contact form validation failed: %s', errors)
    return JsonResponse({'success': False, 'errors': errors}, status=400)


def _send_contact_notification(submission):
    """Email contact form data to CONTACT_EMAIL_TO."""
    to_email = getattr(settings, 'CONTACT_EMAIL_TO', 'hr@bthinkx.com')
    subject = f'[BThinkX] New contact: {submission.name} | {submission.project_type}'
    body = (
        f"New contact form submission from BThinkX Dev website.\n\n"
        f"Name: {submission.name}\n"
        f"Email: {submission.email}\n"
        f"Company: {submission.company or '(not provided)'}\n"
        f"Budget: {submission.budget or '(not provided)'}\n"
        f"Project type: {submission.project_type}\n"
        f"Timeline: {submission.timeline or '(not provided)'}\n"
        f"Submitted: {submission.created_at.strftime('%Y-%m-%d %H:%M')} UTC\n\n"
        f"Message:\n{submission.message}"
    )
    send_mail(
        subject=subject,
        message=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[to_email],
        fail_silently=False,
    )


@require_http_methods(['POST'])
def quote_request(request):
    """Save a pricing-package lead and hand back the PDF quotation URL."""
    form = QuoteRequestForm(request.POST)
    if form.is_valid():
        lead = form.save()
        _to_crm('quote_request', lead)
        _send_quote_notification(lead)
        return JsonResponse({
            'success': True,
            'pdf_url': reverse('pages:quote_pdf', args=[lead.package]),
        })
    errors = {k: v[0] for k, v in form.errors.items()}
    logger.warning('Quote request validation failed: %s', errors)
    return JsonResponse({'success': False, 'errors': errors}, status=400)


def _send_quote_notification(lead):
    to_email = getattr(settings, 'CONTACT_EMAIL_TO', 'hr@bthinkx.com')
    subject = f'[BThinkX] Quote download: {lead.name} | {lead.get_package_display()}'
    body = (
        f"A visitor downloaded a pricing package quotation from the website.\n\n"
        f"Name: {lead.name}\n"
        f"Phone: {lead.phone}\n"
        f"Business: {lead.business_name}\n"
        f"Business type: {lead.get_business_type_display()}\n"
        f"Package: {lead.get_package_display()}\n"
        f"Submitted: {lead.created_at.strftime('%Y-%m-%d %H:%M')} UTC"
    )
    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[to_email],
            fail_silently=False,
        )
    except Exception as e:
        logger.exception('Quote notification email failed: %s', e)


@require_GET
def quote_pdf(request, package):
    """Public download of a clean branded PDF quotation for one pricing package."""
    if package not in PACKAGES:
        raise Http404('Unknown package')
    pdf_bytes = render_quote_pdf(package)
    filename = f'BThinkX-{PACKAGES[package]["name"].replace(" ", "-")}-Quotation.pdf'
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def page_404(request, exception=None):
    return render(request, 'pages/404.html', status=404)


def favicon(request):
    """/favicon.ico at the site root: crawlers (Google search results) look for it there first."""
    from django.contrib.staticfiles import finders
    from django.http import FileResponse

    path = finders.find('assets/images/favicon/favicon.ico')
    if not path:
        raise Http404
    response = FileResponse(open(path, 'rb'), content_type='image/x-icon')
    response['Cache-Control'] = 'public, max-age=86400'
    return response


def robots_txt(request):
    lines = [
        'User-agent: *',
        'Disallow: /admin/',
        'Disallow: /contact/submit/',
        'Disallow: /careers/apply/',
        'Disallow: /newsletter/subscribe/',
        'Disallow: /chat/',
        'Disallow: /services/quote/',
        '',
        f"Sitemap: {request.build_absolute_uri('/sitemap.xml')}",
        f"# llms.txt (AI/LLM summary): {request.build_absolute_uri('/llms.txt')}",
        f"# llms-full.txt (AI/LLM full reference): {request.build_absolute_uri('/llms-full.txt')}",
    ]
    return HttpResponse('\n'.join(lines), content_type='text/plain')


def llms_txt(request):
    """
    llms.txt (llmstxt.org): a plain-language summary for AI assistants and
    generative-search crawlers (ChatGPT, Perplexity, Google AI Overviews,
    Claude, etc.) to read and cite accurately — the GEO equivalent of
    robots.txt/sitemap.xml being there for traditional search crawlers.
    Every fact here must stay true to what's actually on the site.
    """
    def abs_url(name):
        return request.build_absolute_uri(reverse(f'pages:{name}'))

    lines = [
        '# BThinkX',
        '',
        '> BThinkX is a development and marketing company based in Trivandrum, Kerala, '
        'India, founded in 2019, positioned as the digital partner of the business: you '
        'run the business physically, we grow it digitally. We build ecommerce websites, '
        'custom software and SaaS products, and run Meta (Facebook & Instagram) ad '
        'campaigns for businesses across Kerala and India, with 50+ projects delivered, '
        '10+ clients worldwide, and a 99% client satisfaction rate.',
        '',
        f"For the complete, detailed version of this document (full service package "
        f"breakdowns, every published blog post and portfolio project), see: "
        f"{request.build_absolute_uri('/llms-full.txt')}",
        '',
        '## Services',
        f'- [Ecommerce Website Development]({abs_url("service_ecommerce")}): online stores '
        'with UPI/card/netbanking payments, Cash on Delivery, stock management, and loyalty '
        '& marketing automation on higher tiers.',
        f'- [Digital Marketing (Meta Ads)]({abs_url("service_digital_marketing")}): Facebook '
        '& Instagram ad campaigns with ad spend, creatives, targeting and retargeting included.',
        '- Custom software and SaaS development for businesses that need more than a website.',
        '',
        '## Company',
        f'- [About BThinkX]({abs_url("about")}): who we are, our mission and values.',
        f'- [Portfolio]({abs_url("portfolio")}): ecommerce websites, SaaS systems and '
        'automation software we\'ve built.',
        f'- [Services overview]({abs_url("services")})',
        f'- [Contact / get a quote]({abs_url("contact")}): we respond within 24 hours.',
        '',
        '## Contact',
        '- Address: 2nd Floor, Suffis Arcade, Pattom, Trivandrum, Kerala 695004, India',
        '- Phone: +91 95441 96763',
        '- Email: hr@bthinkx.com',
        '',
        '## Service area',
        'Trivandrum, Kochi, Thrissur, Kozhikode, Kollam, and across Kerala and India.',
        '',
        '## Blog',
        f'- [Blog]({abs_url("blog")}): guides on ecommerce website costs, digital marketing '
        'budgets, payment gateway integration and online store growth.',
        '',
        f"Full sitemap: {request.build_absolute_uri('/sitemap.xml')}",
    ]
    return HttpResponse('\n'.join(lines), content_type='text/plain; charset=utf-8')


def llms_full_txt(request):
    """
    llms-full.txt: the extended companion to llms.txt — full service package
    breakdowns plus every published blog post and portfolio project, pulled
    live from the database so it can't drift out of sync with the real site.
    Lets an AI assistant answer detailed questions about BThinkX from a
    single fetch instead of having to crawl every page individually.
    """
    def abs_url(name, *args):
        return request.build_absolute_uri(reverse(f'pages:{name}', args=args or None))

    lines = [
        '# BThinkX — Full Reference',
        '',
        '> BThinkX is a development and marketing company based in Trivandrum, Kerala, '
        'India, founded in 2019, positioned as the digital partner of the business: you '
        'run the business physically, we grow it digitally. We build ecommerce websites, '
        'custom software and SaaS products, and run Meta (Facebook & Instagram) ad '
        'campaigns for businesses across Kerala and India, with 50+ projects delivered, '
        '10+ clients worldwide, and a 99% client satisfaction rate.',
        '',
        '## Contact',
        '- Address: 2nd Floor, Suffis Arcade, Pattom, Trivandrum, Kerala 695004, India',
        '- Phone: +91 95441 96763',
        '- Email: hr@bthinkx.com',
        f'- Get a quote: {abs_url("contact")} (responds within 24 hours)',
        '',
        '## Service area',
        'Trivandrum, Kochi, Thrissur, Kozhikode, Kollam, and across Kerala and India.',
        '',
        '## Ecommerce Website Development',
        f'Page: {abs_url("service_ecommerce")}',
        'Every package includes UPI/card/netbanking payments, Cash on Delivery, automatic '
        'GST invoicing, an order & stock management dashboard, a free SSL certificate, '
        'Google-ready SEO setup, and 1 year of free technical support. Pricing is quote-based '
        '— exact cost depends on catalog size and features; contact us for current pricing.',
        '',
    ]

    for pkg in PACKAGES.values():
        lines.append(f'### {pkg["name"]}')
        lines.append(pkg['tagline'])
        for section_title, features in pkg['sections']:
            lines.append(f'- {section_title}: ' + '; '.join(features))
        lines.append('')

    lines += [
        '## Digital Marketing (Meta Ads)',
        f'Page: {abs_url("service_digital_marketing")}',
        'Facebook & Instagram ad campaigns with ad spend, creatives (posters, plus video on '
        'higher tiers), targeting, retargeting, and Meta Pixel & conversion tracking included. '
        'Four tiers scale from a single city/district test (Basic) to full state coverage '
        '(Standard), South India + major cities (Growth), up to Pan-India reach (Premium). '
        'Each runs a structured 30-day campaign. Pricing is quote-based; contact us for '
        'current pricing.',
        '',
        '## Portfolio',
        f'Page: {abs_url("portfolio")}',
    ]

    projects = (
        Project.objects.filter(is_published=True, image__isnull=False)
        .exclude(image='')
        .order_by('sort_order', '-year', '-created_at')
    )
    for project in projects:
        year = f' ({project.year})' if project.year else ''
        category = project.get_category_display() if hasattr(project, 'get_category_display') else project.category
        lines.append(f'- {project.title}{year} — {category}: {project.short_description}')
    if not projects:
        lines.append('- See the portfolio page for current projects.')
    lines.append('')

    lines.append('## Blog')
    lines.append(f'Page: {abs_url("blog")}')
    all_posts = list(get_static_posts()) + list(BlogPost.objects.filter(is_published=True))
    all_posts.sort(key=lambda p: p.published_at, reverse=True)
    for post in all_posts:
        url = abs_url('blog_post', post.slug)
        excerpt = post.excerpt.strip().replace('\n', ' ')
        lines.append(f'- [{post.title}]({url}): {excerpt}')
    lines.append('')

    lines.append(f"Full sitemap: {request.build_absolute_uri('/sitemap.xml')}")
    lines.append(f"Short summary: {request.build_absolute_uri('/llms.txt')}")

    return HttpResponse('\n'.join(lines), content_type='text/plain; charset=utf-8')
