from django.conf import settings

from .models import SiteSettings


def seo(request):
    """Site-wide SEO context: clean self-referencing canonical (no query string)
    and a default Open Graph image for pages that don't override one."""
    # No row yet means the Christmas theme is off until someone switches it on in the admin.
    site_settings = SiteSettings.current()
    xmas_active = site_settings.xmas_active
    return {
        'xmas_active': xmas_active,
        'xmas_snow': xmas_active and site_settings.xmas_snow_enabled,
        'canonical_url': request.build_absolute_uri(request.path),
        'og_default_image_url': request.build_absolute_uri('/static/assets/images/logo.jpg'),
        'ga_measurement_id': settings.GA_MEASUREMENT_ID,
    }
