import logging

from urllib.parse import quote

from django.apps import apps
from django.conf import settings
from django.http import JsonResponse
from django.template.response import TemplateResponse
from django.urls import reverse
from django.views import generic

from calendarium.ical import fasts_preview

from .apps import OrthocalConfig
from .decorators import etag

logger = logging.getLogger(__name__)

async def startup_probe(request, *args, **kwargs):
    app_config = apps.get_app_config(OrthocalConfig.name)
    if app_config.orthocal_started:
        return JsonResponse({'started': True})
    else:
        return JsonResponse({'started': False}, status=500)

@etag
async def alexa(request):
    return TemplateResponse(request, 'alexa.html')

@etag
async def api(request):
    return TemplateResponse(request, 'api.html')

@etag
async def ai_assistant(request):
    return TemplateResponse(request, 'ai_assistant.html')

@etag
async def mcp_server_card(request):
    """MCP Server Card discovery metadata (SEP-2127, still a draft proposal as
    of 2026-08 -- field names/path may still change before the spec finalizes).
    Lets a client learn the server's name/tools/capabilities before opening a
    full MCP connection."""

    from mcp_svc.server import mcp

    return JsonResponse({
        'name': 'info.orthocal.mcp',
        'title': mcp.name,
        'description': mcp.instructions,
        'websiteUrl': settings.ORTHOCAL_PUBLIC_URL,
        'remotes': [
            {
                'url': f'{settings.ORTHOCAL_PUBLIC_URL}/mcp',
                'transport': 'streamable-http',
            },
        ],
    })

_FASTS_FEEDS = [
    ('Slavic, new calendar', 'slavic', 'gregorian'),
    ('Slavic, old calendar', 'slavic', 'julian'),
    ('Greek, new calendar', 'greek', 'gregorian'),
    ('Greek, old calendar', 'greek', 'julian'),
]

def fasts_feed_links(request):
    """Each fasts-only feed's URL, plus links that subscribe to it rather
    than download it: webcal:// hands the feed to the visitor's calendar app,
    and Google Calendar's cid link opens its "Add calendar" prompt."""
    links = []
    for name, tradition, cal in _FASTS_FEEDS:
        url = request.build_absolute_uri(reverse('ical-fasts', kwargs={'tradition': tradition, 'cal': cal}))
        webcal = 'webcal://' + url.split('://', 1)[1]
        links.append({
            'name': name,
            'url': url,
            'webcal': webcal,
            'google': 'https://calendar.google.com/calendar/r?cid=' + quote(webcal, safe=''),
        })
    return links

@etag
async def feeds(request):
    context = {'fasts_feeds': fasts_feed_links(request)}
    if embed_url := settings.ORTHOCAL_FASTS_PREVIEW_EMBED_URL:
        context['fasts_preview_embed_url'] = embed_url
    else:
        context['fasts_preview'] = await fasts_preview(request.build_absolute_uri)
    return TemplateResponse(request, 'feeds.html', context)

@etag
async def about(request):
    return TemplateResponse(request, 'about.html')
