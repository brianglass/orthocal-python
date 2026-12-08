import datetime
import re

from unittest import mock
from urllib.parse import urljoin, urlparse

import icalendar

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from ..datetools import Calendar, Tradition
from ..ical import generate_fasts_ical, generate_ical

# The four Great Fasts' multi-day events don't carry a url or a fixed
# one-day length the way the daily commemoration events do -- tests that
# check those fields on every event need to skip them.
_FAST_UID_PREFIXES = ('great_lent-', 'apostles_fast-', 'dormition_fast-', 'nativity_fast-')


class CalendarTest(TestCase):
    def test_ical(self):
        """ical endpoint should return 200."""
        url = reverse('ical', kwargs={'cal': Calendar.Gregorian})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_ical_julian(self):
        """ical Julian endpoint should return 200."""
        url = reverse('ical', kwargs={'cal': Calendar.Julian})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_ical_greek(self):
        """Greek tradition ical endpoint should return 200."""
        url = reverse('ical', kwargs={'tradition': Tradition.Greek, 'cal': Calendar.Gregorian})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_ical_greek_urls(self):
        """urls should point to Greek tradition readings."""
        url = reverse('ical', kwargs={'tradition': Tradition.Greek, 'cal': Calendar.Gregorian})
        response = self.client.get(url)
        cal = icalendar.Calendar.from_ical(response.content)
        for event in cal.walk('vevent'):
            if str(event.get('uid')).startswith(_FAST_UID_PREFIXES):
                continue
            parts = urlparse(event['url'])
            match = resolve(parts.path)
            self.assertEqual(match.kwargs['tradition'], Tradition.Greek)

    def test_ical_slavic_name_unchanged(self):
        """Slavic calendar name/uid must keep their original format, since
        existing subscribers' calendar apps use the uid to track events."""
        url = reverse('ical', kwargs={'cal': Calendar.Gregorian})
        response = self.client.get(url)
        cal = icalendar.Calendar.from_ical(response.content)
        self.assertEqual(str(cal.get('name')), 'Orthodox Feasts and Fasts (Gregorian)')
        for event in cal.walk('vevent'):
            self.assertNotIn('Slavic', str(event.get('uid')))

    def test_ical_greek_name_distinguishes_tradition(self):
        url = reverse('ical', kwargs={'tradition': Tradition.Greek, 'cal': Calendar.Gregorian})
        response = self.client.get(url)
        cal = icalendar.Calendar.from_ical(response.content)
        self.assertIn('Greek', str(cal.get('name')))

    def test_ical_urls(self):
        """urls should point to Gregorian readings."""

        url = reverse('ical', kwargs={'cal': Calendar.Gregorian})
        response = self.client.get(url)
        cal = icalendar.Calendar.from_ical(response.content)
        for event in cal.walk('vevent'):
            if str(event.get('uid')).startswith(_FAST_UID_PREFIXES):
                continue
            parts = urlparse(event['url'])
            match = resolve(parts.path)
            self.assertEqual(match.kwargs['cal'], Calendar.Gregorian)

    def test_ical_julian_urls(self):
        """urls should point to Julian readings."""

        url = reverse('ical', kwargs={'cal': Calendar.Julian})
        response = self.client.get(url)
        cal = icalendar.Calendar.from_ical(response.content)
        for event in cal.walk('vevent'):
            if str(event.get('uid')).startswith(_FAST_UID_PREFIXES):
                continue
            parts = urlparse(event['url'])
            match = resolve(parts.path)
            self.assertEqual(match.kwargs['cal'], Calendar.Julian)

    def test_ical_content(self):
        """ical with timestamp of Jan 7, 2022 should have Synaxis of St. John.

        Synaxis of St John the Baptist is Jan 7's sole significant
        commemoration, so its original Day.feast_name text (restored after
        the feast_name/DayCommemoration de-duplication audit briefly
        blanked it, 2026-08) drives summary_title directly rather than
        falling back to a join of that day's other commemorations."""

        def build_absolute_uri(url):
            return urljoin('http://testserver', url)

        timestamp = datetime.datetime(2022, 1, 7, tzinfo=datetime.timezone.utc)
        cal = generate_ical(timestamp, Calendar.Gregorian, Tradition.Slavic, build_absolute_uri)
        for event in cal.walk('vevent'):
            if event['dtstart'].dt == timestamp.date():
                summary = event.decoded('summary')
                self.assertIn('Synaxis', summary)
                self.assertIn('John the Baptist', summary)
                break
        else:
            self.fail('No event for timestamp found')

    def test_ical_content_julian(self):
        """ical with timestamp of Jan 7, 2022 should have Nativity of Christ."""

        def build_absolute_uri(url):
            return urljoin('http://testserver', url)

        timestamp = datetime.datetime(2022, 1, 7, tzinfo=datetime.timezone.utc)
        cal = generate_ical(timestamp, Calendar.Julian, Tradition.Slavic, build_absolute_uri)
        for event in cal.walk('vevent'):
            if event['dtstart'].dt == timestamp.date():
                summary = event.decoded('summary')
                self.assertEqual(summary, 'Nativity of Christ')
                break
        else:
            self.fail('No event for timestamp found')

    def test_event_all_day(self):
        """Events should be all-day events. The four Great Fasts are
        legitimately multi-day; every other event (the daily commemoration
        entries) is exactly one day long."""

        url = reverse('ical', kwargs={'cal': Calendar.Gregorian})
        response = self.client.get(url)
        cal = icalendar.Calendar.from_ical(response.content)
        for event in cal.walk('vevent'):
            self.assertFalse(isinstance(event['dtstart'].dt, datetime.datetime))
            length = event['dtend'].dt - event['dtstart'].dt
            if str(event.get('uid')).startswith(_FAST_UID_PREFIXES):
                self.assertGreater(length, datetime.timedelta(days=1))
            else:
                self.assertEqual(length, datetime.timedelta(days=1))

    def test_ical_includes_great_fasts(self):
        """The ical feed includes one multi-day event per Great Fast."""

        def build_absolute_uri(url):
            return urljoin('http://testserver', url)

        timestamp = datetime.datetime(2026, 1, 15, tzinfo=datetime.timezone.utc)
        cal = generate_ical(timestamp, Calendar.Gregorian, Tradition.Slavic, build_absolute_uri)
        uids = {str(event.get('uid')) for event in cal.walk('vevent')}
        self.assertIn('great_lent-2026-02-23.Gregorian@orthocal.info', uids)
        self.assertIn('apostles_fast-2026-06-08.Gregorian@orthocal.info', uids)
        self.assertIn('nativity_fast-2025-11-15.Gregorian@orthocal.info', uids)

    def test_ical_skips_empty_apostles_fast(self):
        """2024 has no Apostles' Fast (Pascha fell too late) -- it should
        be skipped rather than emitted as a malformed, inverted event."""

        def build_absolute_uri(url):
            return urljoin('http://testserver', url)

        timestamp = datetime.datetime(2024, 6, 20, tzinfo=datetime.timezone.utc)
        cal = generate_ical(timestamp, Calendar.Gregorian, Tradition.Slavic, build_absolute_uri)
        for event in cal.walk('vevent'):
            self.assertNotIn('apostles_fast', str(event.get('uid')))


class FastsCalendarTest(TestCase):
    def test_ical_fasts(self):
        """Every fasts-only feed should return 200."""
        for tradition in Tradition:
            for cal in Calendar:
                url = reverse('ical-fasts', kwargs={'tradition': tradition, 'cal': cal})
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200, url)

                # Links go to the public site, not the host that served the feed.
                for event in icalendar.Calendar.from_ical(response.content).walk('vevent'):
                    self.assertTrue(str(event['url']).startswith(settings.ORTHOCAL_PUBLIC_URL + '/readings/'))

    def test_ical_fasts_events(self):
        """Fasting days are titled with the fast alone and link to their day
        page; days without a fast have no event."""

        def build_absolute_uri(url):
            return urljoin('http://testserver', url)

        timestamp = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
        cal = generate_fasts_ical(timestamp, Calendar.Gregorian, Tradition.Slavic, build_absolute_uri)
        events = {event['dtstart'].dt: event for event in cal.walk('vevent')}

        nov_17 = events[datetime.date(2026, 11, 17)]
        self.assertEqual(nov_17.decoded('summary'), '\u2705🍷🫒 | 🚫🥩🐟🧀🥚 \u2014 Nativity Fast')
        self.assertTrue(nov_17.decoded('description').startswith(
            'Wine and Oil are Allowed. Abstain from meat, fish, dairy, and eggs.\n\n'))
        self.assertIn(str(nov_17['url']), nov_17.decoded('description'))
        match = resolve(urlparse(str(nov_17['url'])).path)
        self.assertEqual((match.kwargs['year'], match.kwargs['month'], match.kwargs['day']), (2026, 11, 17))

        nov_18 = events[datetime.date(2026, 11, 18)]
        self.assertEqual(nov_18.decoded('summary'), '🚫🥩🐟🧀🥚🍷🫒 \u2014 Nativity Fast')
        self.assertTrue(nov_18.decoded('description').startswith(
            'Strict Fast. Abstain from meat, fish, dairy, eggs, wine, and oil.\n\n'))
        self.assertNotIn(datetime.date(2026, 11, 14), events)  # Saturday before the fast begins
        self.assertNotIn(datetime.date(2026, 12, 30), events)  # Wednesday in fast-free Christmastide

    def test_ical_fasts_rules(self):
        """Each dietary rule gets its own emojis and wording -- one sample
        day per rule, Slavic new calendar."""

        def build_absolute_uri(url):
            return urljoin('http://testserver', url)

        cases = {
            # Holy Saturday
            datetime.date(2026, 4, 11): ('\u2705🍷 | 🚫🥩🐟🧀🥚🫒 \u2014 Lenten Fast',
                                         'Wine is Allowed. Abstain from meat, fish, dairy, eggs, and oil.'),
            # Lazarus Saturday
            datetime.date(2026, 4, 4): ('\u2705🍷🫒C | 🚫🥩🐟🧀🥚 \u2014 Lenten Fast',
                                        'Wine, Oil and Caviar are Allowed. Abstain from meat, fish, dairy, and eggs.'),
            # Annunciation
            datetime.date(2026, 3, 25): ('\u2705🐟🍷🫒 | 🚫🥩🧀🥚 \u2014 Lenten Fast',
                                         'Fish, Wine and Oil are Allowed. Abstain from meat, dairy, and eggs.'),
            # Clean Monday: the data says "No overrides"
            datetime.date(2026, 2, 23): ('🚫🥩🐟🧀🥚🍷🫒 \u2014 Lenten Fast',
                                         'Strict Fast. Abstain from meat, fish, dairy, eggs, wine, and oil.'),
            # Cheesefare week
            datetime.date(2026, 2, 16): ('\u2705🐟🧀🥚🍷🫒 | 🚫🥩 \u2014 Fast',
                                         'Meat Fast. Abstain from meat.'),
        }

        timestamp = datetime.datetime(2026, 3, 15, tzinfo=datetime.timezone.utc)
        cal = generate_fasts_ical(timestamp, Calendar.Gregorian, Tradition.Slavic, build_absolute_uri)
        events = {event['dtstart'].dt: event for event in cal.walk('vevent')}

        for dt, (summary, rule) in cases.items():
            with self.subTest(dt=dt):
                self.assertEqual(events[dt].decoded('summary'), summary)
                self.assertTrue(events[dt].decoded('description').startswith(rule + '\n\n'))


class FastsPreviewTest(TestCase):
    def test_feeds_page_previews_fasts_feed(self):
        """The feeds page shows the next two weeks of fasting days the way
        the fasts feed titles them: in a month-view table whose events open
        their notes in a dialog, and in a list for phones."""
        today = datetime.date(2026, 11, 17)  # a Tuesday
        with mock.patch('django.utils.timezone.localdate', return_value=today):
            response = self.client.get(reverse('feeds'))

        title = '\u2705🍷🫒 | 🚫🥩🐟🧀🥚 \u2014 Nativity Fast'
        rule = 'Wine and Oil are Allowed. Abstain from meat, fish, dairy, and eggs.'

        # The table's event opens the day's dialog, which holds the notes.
        self.assertContains(response, f'command="show-modal" commandfor="fast-2026-11-17">{title}</button>', html=False)
        content = response.content.decode()
        dialog = re.search(r'<dialog id="fast-2026-11-17".*?</dialog>', content, re.DOTALL).group()
        self.assertIn(rule, dialog)
        self.assertIn('http://testserver/readings/slavic/gregorian/2026/11/17/', dialog)

        # The list for phones.
        self.assertContains(response, '<time datetime="2026-11-17">Tue, Nov 17</time>')

        # Sunday-to-Saturday weeks: Sunday the 15th pads the first week, and
        # only the two weeks from today have events.
        self.assertRegex(content, r'<td class="outside">\s*<time datetime="2026-11-15">')
        self.assertRegex(content, r'<td>\s*<time datetime="2026-11-17">')
        self.assertIn('<dialog id="fast-2026-11-30"', content)
        self.assertNotIn('<dialog id="fast-2026-12-01"', content)
        self.assertNotIn('<dialog id="fast-2026-11-16"', content)

    @override_settings(ORTHOCAL_FASTS_PREVIEW_EMBED_URL='https://calendar.google.com/calendar/embed?src=abc%40import.calendar.google.com&ctz=America%2FDenver')
    def test_embed_url_replaces_preview(self):
        """FASTS_PREVIEW_EMBED_URL puts the owner's embedded calendar where
        the built-in preview would be."""
        response = self.client.get(reverse('feeds'))

        self.assertContains(response, '<iframe src="https://calendar.google.com/calendar/embed?src=abc%40import.calendar.google.com&amp;ctz=America%2FDenver" title="Preview of the fasts-only calendar"')
        self.assertNotContains(response, 'fasts-preview-calendar')
        self.assertNotContains(response, '<dialog')

    def test_fasts_feeds_have_subscribe_links(self):
        """Each fasts feed offers subscribing in a calendar app (webcal://)
        and in Google Calendar, not only the download URL."""
        response = self.client.get(reverse('feeds'))

        self.assertContains(response, '<a href="webcal://testserver/api/slavic/gregorian/ical/fasts/">Subscribe</a>')
        self.assertContains(response, '<a href="https://calendar.google.com/calendar/r?cid=webcal%3A%2F%2Ftestserver%2Fapi%2Fgreek%2Fjulian%2Fical%2Ffasts%2F" target="_blank" rel="noopener" class="external-link">Subscribe<svg role="img" aria-label="(opens in new tab)"')
        self.assertContains(response, '<a href="http://testserver/api/greek/gregorian/ical/fasts/">Feed address</a>')
