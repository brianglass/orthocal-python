import logging
import zoneinfo

from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import icalendar

from dateutil.rrule import rrule, DAILY
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import cache_control

from . import liturgics
from .datetools import Calendar, DietaryAllowance, Tradition, FAST_EXCEPTION_TO_DIETARY_ALLOWANCE
from .liturgics.year import SlavicYear, GreekYear
from orthocal.decorators import cache_content, in_thread_pool

logger = logging.getLogger(__name__)

_YEAR_CLASSES = {
    Tradition.Slavic: SlavicYear,
    Tradition.Greek: GreekYear,
}

# The four Great Fasts, in calendar-year order (Great Lent falls in
# spring, Nativity Fast in Nov/Dec) -- attribute name on the
# liturgics.year.ByzantineYear subclasses, paired with its display name.
_GREAT_FASTS = [
    ('great_lent', 'Great Lent'),
    ('apostles_fast', "Apostles' Fast"),
    ('dormition_fast', 'Dormition Fast'),
    ('nativity_fast', 'Nativity Fast'),
]

@cache_control(max_age=settings.ORTHOCAL_ICAL_TTL*60*60)
@in_thread_pool
@cache_content('ical-feed-{tradition}-{cal}', 'text/calendar', timeout=settings.ORTHOCAL_ICAL_TTL*60*60)
def ical(request, cal=Calendar.Gregorian, tradition=Tradition.Slavic):
    timestamp = timezone.localtime()
    return generate_ical(timestamp, cal, tradition, request.build_absolute_uri).to_ical()

def generate_ical(timestamp, cal, tradition, build_absolute_uri):
    # Slavic keeps its original title/uid format unchanged, since existing
    # subscribers' calendar apps use the uid to track/dedupe events -- only
    # the newer, non-default traditions get a distinguishing prefix.
    title = cal.title() if tradition == Tradition.Slavic else f'{tradition.title()} {cal.title()}'
    ttl = settings.ORTHOCAL_ICAL_TTL

    calendar = icalendar.Calendar()
    calendar.add('prodid', '-//brianglass//Orthocal//en')
    calendar.add('version', '2.0')
    calendar.add('name', f'Orthodox Feasts and Fasts ({title})')
    calendar.add('x-wr-calname', f'Orthodox Feasts and Fasts ({title})')
    calendar.add('refresh-interval;value=duration', f'PT{ttl}H')
    calendar.add('x-published-ttl', f'PT{ttl}H')
    calendar.add('timezone-id', settings.ORTHOCAL_ICAL_TZ)
    calendar.add('x-wr-timezone', settings.ORTHOCAL_ICAL_TZ)

    start_dt = timestamp.date() - timedelta(days=30)
    end_dt = start_dt + timedelta(days=30 * 7)

    for dt in rrule(DAILY, dtstart=start_dt, until=end_dt):
        dt = dt.date()
        day = liturgics.Day(dt.year, dt.month, dt.day, calendar=cal, tradition=tradition)

        day_path = reverse('readings', kwargs={
            'cal': cal,
            'tradition': tradition,
            'year': dt.year,
            'month': dt.month,
            'day': dt.day
        })
        url = build_absolute_uri(day_path)
        uid = f'{dt.strftime("%Y-%m-%d")}.{title}@orthocal.info'

        event = icalendar.Event()
        event.add('uid', uid)
        event.add('dtstamp', timestamp)
        event.add('dtstart', dt)
        event.add('dtend', dt + timedelta(days=1))
        event.add('summary', day.summary_title)
        event.add('description', ical_description(day, url))
        event.add('url', url)
        event.add('class', 'public')
        calendar.add_component(event)

    year_class = _YEAR_CLASSES[tradition]
    for year in range(start_dt.year, end_dt.year + 1):
        pyear = year_class(year, cal)

        for attr, name in _GREAT_FASTS:
            fast_start, fast_end = getattr(pyear, attr)

            # In years with a sufficiently late Pascha, the Apostles' Fast
            # shrinks to nothing -- Peter and Paul falls before there would
            # even be a first day of the fast, giving an inverted range
            # (e.g. 2024: fast_start 7/1, fast_end 6/28). This is a
            # Gregorian-only phenomenon -- the Julian calendar's Peter and
            # Paul falls ~13 days later, always leaving enough room (no
            # empty years found scanning 1583-4099). Nothing to add either
            # way once it's empty.
            if fast_start > fast_end:
                continue

            if fast_end < start_dt or fast_start > end_dt:
                continue

            event = icalendar.Event()
            event.add('uid', f'{attr}-{fast_start.strftime("%Y-%m-%d")}.{title}@orthocal.info')
            event.add('dtstamp', timestamp)
            event.add('dtstart', fast_start)
            event.add('dtend', fast_end + timedelta(days=1))
            event.add('summary', name)
            event.add('description', name)
            event.add('class', 'public')
            calendar.add_component(event)

    return calendar

@cache_control(max_age=settings.ORTHOCAL_ICAL_TTL*60*60)
@in_thread_pool
@cache_content('ical-fasts-feed-{tradition}-{cal}', 'text/calendar', timeout=settings.ORTHOCAL_ICAL_TTL*60*60)
def ical_fasts(request, cal=Calendar.Gregorian, tradition=Tradition.Slavic):
    timestamp = timezone.localtime()
    # Link to the public site even when served from elsewhere (a dev server),
    # so an imported preview's links work anywhere.
    def build_public_uri(path):
        return urljoin(settings.ORTHOCAL_PUBLIC_URL, path)

    return generate_fasts_ical(timestamp, cal, tradition, build_public_uri).to_ical()

def generate_fasts_ical(timestamp, cal, tradition, build_absolute_uri):
    """A companion to generate_ical: one event per fasting day, titled with
    the fast alone, for subscribing as a second calendar. Days without a
    fast get no event."""
    title = f'{tradition.title()} {cal.title()}'
    ttl = settings.ORTHOCAL_ICAL_TTL

    calendar = icalendar.Calendar()
    calendar.add('prodid', '-//brianglass//Orthocal//en')
    calendar.add('version', '2.0')
    calendar.add('name', f'Orthodox Fasts ({title})')
    calendar.add('x-wr-calname', f'Orthodox Fasts ({title})')
    calendar.add('refresh-interval;value=duration', f'PT{ttl}H')
    calendar.add('x-published-ttl', f'PT{ttl}H')
    calendar.add('timezone-id', settings.ORTHOCAL_ICAL_TZ)
    calendar.add('x-wr-timezone', settings.ORTHOCAL_ICAL_TZ)

    start_dt = timestamp.date() - timedelta(days=30)
    end_dt = start_dt + timedelta(days=30 * 7)

    for entry in fast_entries(start_dt, end_dt, cal, tradition, build_absolute_uri):
        event = icalendar.Event()
        event.add('uid', f'fast-{entry["date"].strftime("%Y-%m-%d")}.{title}@orthocal.info')
        event.add('dtstamp', timestamp)
        event.add('dtstart', entry['date'])
        event.add('dtend', entry['date'] + timedelta(days=1))
        event.add('summary', entry['title'])
        event.add('description', f'{entry["rule"]}\n\nFollow this link for the full day:\n{entry["url"]}')
        event.add('url', entry['url'])
        event.add('class', 'public')
        calendar.add_component(event)

    return calendar

def fast_entries(start_dt, end_dt, cal, tradition, build_absolute_uri):
    """The fasting days from start_dt through end_dt as the fasts-only feed
    shows them: date, title, rule (the notes' first line) and day page url.
    The feeds page previews the feed from these too."""
    for dt in rrule(DAILY, dtstart=start_dt, until=end_dt):
        dt = dt.date()
        day = liturgics.Day(dt.year, dt.month, dt.day, calendar=cal, tradition=tradition)
        if not day.fast_level:
            continue

        day_path = reverse('readings', kwargs={
            'cal': cal,
            'tradition': tradition,
            'year': dt.year,
            'month': dt.month,
            'day': dt.day
        })

        yield {
            'date': dt,
            'title': f'{fast_emojis(day)} \u2014 {day.fast_level_desc}',
            'rule': fast_rule(day),
            'url': build_absolute_uri(day_path),
        }

@in_thread_pool
def fasts_preview(build_absolute_uri, days=14):
    """The next two weeks of the Slavic new-calendar fasts feed, for the
    feeds page. Links stay on whichever site is showing the preview.

    Returns the entries as a list, and as Sunday-to-Saturday weeks for a
    month-view table: each cell is {'date', 'entry', 'in_range'}, with
    entry None on days without a fast and in_range False on the days the
    first and last weeks pad out."""
    start_dt = timezone.localdate()
    end_dt = start_dt + timedelta(days=days - 1)
    entries = list(fast_entries(start_dt, end_dt, Calendar.Gregorian, Tradition.Slavic, build_absolute_uri))

    by_date = {entry['date']: entry for entry in entries}
    first_sunday = start_dt - timedelta(days=(start_dt.weekday() + 1) % 7)
    weeks = []
    dt = first_sunday
    while dt <= end_dt:
        weeks.append([
            {'date': d, 'entry': by_date.get(d), 'in_range': start_dt <= d <= end_dt}
            for d in (dt + timedelta(days=i) for i in range(7))
        ])
        dt += timedelta(days=7)

    return {'entries': entries, 'weeks': weeks}

# The foods Day.fast_abstentions names, in the order the emojis are shown.
_FOOD_EMOJIS = {
    'meat': '\U0001f969',   # cut of meat
    'fish': '\U0001f41f',   # fish
    'dairy': '\U0001f9c0',  # cheese
    'eggs': '\U0001f95a',   # egg
    'wine': '\U0001f377',   # wine glass
    'oil': '\U0001fad2',    # olive
}

def fast_emojis(day):
    """What a fasting day allows and forbids at a glance, e.g. wine and oil
    allowed, meat, fish, dairy and eggs not: ✅🍷🫒 | 🚫🥩🐟🧀🥚. A strict day
    has only the 🚫 group. Caviar has no emoji and isn't fish, so it is a
    plain C."""
    abstentions = day.fast_abstentions
    allowed = ''.join(emoji for food, emoji in _FOOD_EMOJIS.items() if food not in abstentions)
    forbidden = ''.join(emoji for food, emoji in _FOOD_EMOJIS.items() if food in abstentions)

    if FAST_EXCEPTION_TO_DIETARY_ALLOWANCE[day.fast_exception] == DietaryAllowance.WineOilCaviar:
        allowed += 'C'

    if not allowed:
        return f'\U0001f6ab{forbidden}'
    return f'\u2705{allowed} | \U0001f6ab{forbidden}'

def fast_rule(day):
    """The day's rule in words, e.g. "Wine and Oil are Allowed. Abstain from
    meat, fish, dairy, and eggs." Every strict day says "Strict Fast", whether
    the data's text for it is blank, "Strict Fast" or "No overrides"."""
    if FAST_EXCEPTION_TO_DIETARY_ALLOWANCE[day.fast_exception] == DietaryAllowance.Strict:
        rule = 'Strict Fast'
    else:
        rule = day.fast_exception_desc
    return f'{rule}. {day.fast_abstentions_desc}.'

def fast_title(day):
    if day.fast_exception_desc and day.fast_level:
        return f'{day.fast_level_desc} \u2013 {day.fast_exception_desc}'
    return day.fast_level_desc

def ical_description(day, url):
    description = f'{fast_title(day)}\n\n'

    if day.feasts:
        description += ' \u2022 '.join(day.feasts) + '\n\n'

    if day.saints:
        description += ' \u2022 '.join(day.saints) + '\n\n'

    for reading in day.get_readings():
        if reading.desc:
            description += f'{reading.pericope.display} ({reading.source}, {reading.desc})\n'
        else:
            description += f'{reading.pericope.display} ({reading.source})\n'

    # HTML links seem to actually work in Google Calendar, but not ical, so we
    # just leave the link raw.
    description += f'\nFollow this link for full readings:\n{url}'

    return description
