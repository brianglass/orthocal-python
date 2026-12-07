import collections
import copy
import logging
import re

from datetime import date, timedelta

from django.db.models import Q
from django.utils.functional import cached_property

from .. import datetools, models
from .. import fasting
from ..datetools import Calendar, Tradition, Weekday, FastLevels, FastLevelDesc, FastExceptions, FeastLevels, FloatIndex

# FloatIndex values start at 1001, well above any Pascha-distance, so a reading
# carrying one is a floating commemoration rather than part of the daily cycle.
FLOAT_PDIST = 1000
from commemorations.models import DayCommemoration

from .year import SlavicYear, GreekYear

logger = logging.getLogger(__name__)

# Which jurisdiction's published ordo a tradition follows. `greek` means the
# Greek Orthodox Archdiocese of America -- see docs/greek-lectionary.md for
# that decision. Slavic has no overlay: its ordo days have not been surveyed.
_ORDO_JURISDICTIONS = {
    Tradition.Greek: 'greek',
}

# Shown in parentheses beside a reading when the two jurisdictions' ordos
# disagree, so it is clear whose practice each one is. Two forms: the short one
# keeps the reference index at the top of the page compact, the full one is
# used in the passage heading further down (and in the API) where there is
# room to be explicit.
_JURISDICTION_LABELS = {
    'greek': ('GOA', 'Greek Archdiocese'),
    'antiochian': ('Antiochian', 'Antiochian Archdiocese'),
}

_YEAR_CLASSES = {
    Tradition.Slavic: SlavicYear,
    Tradition.Greek: GreekYear,
}

def church_date(gregorian_date, calendar):
    """Return the church-calendar date for a civil date, with its distance
    from Pascha, the year of that Pascha, and its Julian day number."""

    if calendar == Calendar.Gregorian:
        dt = gregorian_date
        pdist, pyear = datetools.compute_pascha_distance(dt)
        return dt, pdist, pyear, datetools.gregorian_to_jdn(dt)

    dt = datetools.gregorian_to_julian(gregorian_date.year, gregorian_date.month, gregorian_date.day)
    pdist, pyear = datetools.compute_julian_pascha_distance(dt)
    return dt, pdist, pyear, datetools.julian_to_jdn(dt)

# How many commemorations Day.minimal_saints keeps -- a display-space
# constraint (the monthly calendar grid cell, summary_title's fallback).
# Which ones it keeps is _display_priority's job. Adjust freely if the
# grid's cell size changes.
MINIMAL_SAINTS_LIMIT = 3


def _join_and(items):
    """'meat' / 'meat and fish' / 'meat, fish, and dairy'."""
    if len(items) <= 1:
        return items[0] if items else ''
    if len(items) == 2:
        return f'{items[0]} and {items[1]}'
    return f'{", ".join(items[:-1])}, and {items[-1]}'


def _prefer_tradition(rows, tradition):
    """Resolve a mixed common/tradition-specific row list down to one row per slot.

    Rows tagged for the requested tradition take precedence over the shared
    'common' row for the same (pdist, month, day, source, ordering, desc)
    slot; this is symmetric for both traditions -- neither is privileged.
    """

    kept = []
    slot_index = {}

    for row in rows:
        if row.tradition not in (tradition, 'common'):
            continue

        slot = (row.pdist, row.month, row.day, row.source, row.ordering, row.desc)

        if slot in slot_index:
            if row.tradition != 'common':
                kept[slot_index[slot]] = row
        else:
            slot_index[slot] = len(kept)
            kept.append(row)

    return kept


def _merge_duplicate_readings(readings):
    """Show a passage once when two of a service's readings are the same.

    The day's cycle reading and a saint's proper sometimes coincide -- St
    Sabbas's Epistle is Galatians 5:22-6:2, and so is the Saturday's in some
    years -- and two saints kept together can share a Vespers reading. The
    passage is read once (the Typikon names one Epistle and one Gospel per
    Liturgy), so it is listed once, where it first appears, carrying the
    labels of every reading it stands for.

    Labels contained in another are dropped ("Theotokos" beside "Sunday
    after Nativity and Theotokos"), and a label that already has an "and" is
    set off with a semicolon. The label is changed on the in-memory Reading
    only; nothing is written.
    """

    kept = []
    labels = {}  # id of each kept reading -> its labels, in order

    for reading in readings:
        twin = next((r for r in kept
                     if r.source == reading.source and r.pericope.display == reading.pericope.display), None)
        if twin is None:
            kept.append(reading)
            labels[id(reading)] = [reading.desc]
        else:
            labels[id(twin)].append(reading.desc)

    for reading in kept:
        descs = [d for d in dict.fromkeys(labels[id(reading)]) if d]
        descs = [d for d in descs if not any(d != other and d in other for other in descs)]
        if len(labels[id(reading)]) > 1:
            separator = '; ' if any(' and ' in d for d in descs) else ' and '
            reading.desc = separator.join(descs)

    return kept


def _has_story(dc):
    """Whether dc.story has any text. Every story in the data has visible text
    once its markup is stripped -- nine that were only '<p></p>' were cleared
    in #172, and TestHasStory keeps it that way -- so this doesn't strip the
    markup itself, which cost a fifth of building a month calendar."""

    return bool(dc.story and dc.story.strip())


def _speech_worthy(dc):
    """Should the Alexa skill (alexa/speech.py) say this commemoration's name?

    Excludes only the story-less tradition='greek' overlay -- the bulk
    antiochian.org-harvested commemorations added without a story (see
    docs/saint-model-refactor.md). Everything else speaks regardless of
    whether it has a story, matching this project's behavior before that
    overlay existed."""

    return _has_story(dc) or dc.tradition != 'greek'


def _display_priority(dc):
    """Sort key for which commemorations win Day.minimal_saints' few slots.

    Ranked first -- a typikon service rank (rank > 0) or abbamoses's dagger
    (high_rank), treated as one tier because the two don't agree with each
    other and rank's 2/3/4 isn't an importance scale (see the Fast-follow
    section of docs/saint-model-refactor.md). Then anything with a story,
    then the rest. Day.saints order is the tie-break (sorted() is stable).

    Without this, day_native rows always come before additive ones, so a
    bare harvested name ("Martyr Mertios") took the slot of a storied saint
    kept as an additive row (Benedict Biscop, St Patrick)."""

    if dc.rank > 0 or dc.high_rank:
        return 0
    return 1 if _has_story(dc) else 2


def _merge_tradition_days(rows, tradition):
    """Reduce the rows for a day to one per `(pdist, month, day)` slot.

    Two shapes exist in the data and they mean different things.

    A slot carrying a `slavic` row and a `greek` row is a genuine disagreement
    about *what is commemorated* -- Oct 1 is the Protection for Slavs and not
    for Greeks -- so the tradition's own row is taken whole.

    A slot carrying a `common` row plus a tradition row is an **override**: the
    same commemoration, kept differently. There the common row is the base and
    the tradition row contributes only the fields it actually sets, which is why
    `Day.OVERRIDABLE` is nullable. NULL means "inherit"; 0 means "explicitly
    zero", and the difference is load-bearing -- the Exaltation's Greek override
    is `fast_exception=0`, an explicit "make no claim" that must not be mistaken
    for an absence.

    Fields outside `OVERRIDABLE` are taken from the common row and the override
    row's copies are ignored, so an override should leave them blank rather than
    duplicate them. That is what keeps a shadow row from silently serving stale
    feast names when the common row is later edited; enforced by
    `test_day_overrides_are_sparse`.
    """

    groups = {}
    order = []
    for row in rows:
        if row.tradition not in (tradition, 'common'):
            continue
        slot = (row.pdist, row.month, row.day)
        if slot not in groups:
            groups[slot] = {}
            order.append(slot)
        groups[slot][row.tradition] = row

    kept = []
    for slot in order:
        group = groups[slot]
        base, override = group.get('common'), group.get(tradition)

        if override is None:
            row = base
        elif base is None:
            row = override
        else:
            row = copy.copy(base)
            for field in models.Day.OVERRIDABLE:
                value = getattr(override, field)
                if value is not None:
                    setattr(row, field, value)
            # full_title is a cached_property; the copy must not inherit a value
            # computed on the base before the overlay.
            row.__dict__.pop('full_title', None)

        # A row with no common counterpart may still be sparse; nothing further
        # is going to fill it in, so treat NULL as the field's zero.
        for field in models.Day.OVERRIDABLE:
            if getattr(row, field) is None:
                setattr(row, field, 0)
        kept.append(row)

    return kept


class Day:
    """Representation of a liturgical day.

    This class is a composite of feasts, fasts, scripture readings, and lives
    of the saints from both the Paschal cycle and the festal cycle.

    Constructing `Day(..., tradition=...)` actually returns a `SlavicDay` or
    `GreekDay` instance (see `__new__` below) -- the two traditions' fasting
    rules diverge enough (see docs/greek-fasting.md) that each owns its own
    concrete `_apply_fasting_adjustments`, mirroring the `SlavicYear`/
    `GreekYear` split in `year.py`. Everything else about a liturgical day is
    shared and lives here in the base class.
    """

    def __new__(cls, year, month, day, calendar=Calendar.Gregorian, tradition=Tradition.Slavic, language='en', translation=None):
        if cls is Day:
            cls = _DAY_CLASSES[tradition]
        return super().__new__(cls)

    def __init__(self, year, month, day, calendar=Calendar.Gregorian, tradition=Tradition.Slavic, language='en', translation=None):
        self.gregorian_date = date(year, month, day)
        dt, pdist, pyear, self.jdn = church_date(self.gregorian_date, calendar)

        self.date = dt
        self.year = dt.year
        self.month = dt.month
        self.day = dt.day
        self.pdist = pdist
        self.weekday = datetools.weekday_from_pdist(pdist)
        self.tradition = tradition
        self.calendar = calendar
        self.pyear = _YEAR_CLASSES[tradition](pyear, calendar)
        self.language = language
        self.translation = translation

        # _collect_ordo_readings leaves these empty for a tradition without
        # an annual ordo; gospel_pdist reads them unconditionally.
        self.ordo_readings = {}
        self.ordo_alternatives = []

        self._collect_commemorations()
        self._add_supplemental_commemorations()
        self._collect_ordo_readings()
        self._apply_title_conventions()
        self._apply_fasting_adjustments()

    def _collect_ordo_readings(self):
        """Load this date's annual-ordo assignments.

        See models.OrdoReading. The lookup lives here rather than in
        gospel_pdist so that, like _collect_commemorations, all of the day's
        DB access happens up front, in the constructor.

        Both jurisdictions are loaded, not just this tradition's. Where they
        disagree the other one is shown alongside, labelled -- see
        _add_ordo_alternatives.
        """

        jurisdiction = _ORDO_JURISDICTIONS.get(self.tradition)
        if jurisdiction is None:
            return

        by_jurisdiction = collections.defaultdict(dict)
        queryset = models.OrdoReading.objects.filter(
                year=self.year, month=self.month, day=self.day)
        for ordo in queryset:
            by_jurisdiction[ordo.jurisdiction][ordo.source] = ordo.pdist

        self.ordo_readings = by_jurisdiction.get(jurisdiction, {})

        # Only worth mentioning a jurisdiction by name when there is another
        # one to contrast it with. A date only one of them has published --
        # anything outside antiochian.org's 2018-onward window, for instance --
        # is shown plainly.
        self.ordo_alternatives = [
            (other, source, pdist)
            for other, readings in by_jurisdiction.items() if other != jurisdiction
            for source, pdist in readings.items()
            if self.ordo_readings.get(source) not in (None, pdist)
        ]

    def __str__(self):
        return str(self.date)

    @cached_property
    def translation_label(self):
        """Human-readable label for the Bible translation actually in effect
        -- resolves the per-language default the same way VerseManager does,
        since self.translation is often None (meaning "use the default")
        rather than always holding a concrete value."""

        from bible.models import DEFAULT_TRANSLATIONS

        return datetools.TRANSLATION_LABELS[self.translation or DEFAULT_TRANSLATIONS[self.language]]

    @cached_property
    def summary_title(self):
        """A simplified title that summarizes the day's commemorations."""

        if self.weekday == 0 or -9 < self.pdist < 7:
            if self.titles:
                return '; '.join(self.titles)

        if self.feasts:
            return '; '.join(self.feasts)

        if self.saints:
            return '; '.join(self.minimal_saints)

        if self.titles:
            return '; '.join(self.titles)

        return ''

    def _collect_commemorations(self):
        """Fetch the feasts, fasts, and saints and bake them into a composite day.

        Fetches every Day row matching this slot regardless of tradition
        tag, not just the ones tagged for self.tradition/common -- feast-
        level facts (feast_level/fast/fast_exception/feast_name/titles/
        service_notes) still come only from whichever single row wins via
        _merge_tradition_days (a tradition-specific row is a genuine
        whole-day replacement for those facts, e.g. Greek observing a
        lower/zero feast_level on a day Slavic elevates). But the full,
        untradition-filtered id list is also kept (self._commemoration_day_ids)
        for _add_supplemental_commemorations, since a saint can be shared
        across traditions via its own DayCommemoration.tradition tag even
        when it happens to be attached to a Day row tagged for a different
        tradition than the one requesting it -- see
        docs/saint-model-refactor.md, Stage 9, for why conflating these two
        concerns (retagging the whole Day row to share saints) caused a
        real fasting-rule regression."""

        # Select items from the Paschal cycle
        q = Q(pdist=self.pdist)

        # Select floating feasts; These are usually based on the Festal calendar
        if float_index := self.pyear.floats.get(self.pdist):
            q |= Q(pdist=float_index)

        # Select items from the Festal cycle
        q |= Q(month=self.month, day=self.day)

        # Fetch every candidate Day row for this slot, regardless of tradition.
        all_days = list(models.Day.objects.filter(q))
        self._commemoration_day_ids = [d.id for d in all_days]

        # Bake the multiple "days" down into a single composite day for
        # feast-level facts only -- this part keeps the original
        # tradition-filtered, single-winner selection.
        self.days = _merge_tradition_days(
            [d for d in all_days if d.tradition in (self.tradition, 'common')],
            self.tradition,
        )

        self.titles = [title for d in self.days if (title := d.full_title)]
        self.feasts = [d.feast_name for d in self.days if d.feast_name]
        self.service_notes = [d.service_note for d in self.days if d.service_note]

        self.feast_level = max(d.feast_level for d in self.days)
        self.fast_level = max(d.fast for d in self.days)
        self.fast_exception = max(d.fast_exception for d in self.days)

    def _add_supplemental_commemorations(self):
        """Fetch saints and their stories from the Saint/DayCommemoration
        relational model (day_native entries mirror the position they'd
        have had in the old Day.saints list; additive entries are
        commemorations that only ever existed as an abbamoses story with no
        terse Day-side counterpart).

        new_style commemorations (see docs/saint-model-refactor.md, issue
        #146) are modern events recorded against the civil/Gregorian date --
        both Old- and New-Calendar jurisdictions observe them on the same
        real day, unlike the traditional Menaion whose OS dates are
        genuinely offset in Julian mode. In Julian mode self.month/self.day
        are the Julian-shifted label, not the civil date, so these
        commemorations are excluded from whichever shifted day they happen
        to be attached to and re-fetched keyed on self.gregorian_date
        instead. In Gregorian mode self.month/self.day already equal the
        civil date, so no special-casing is needed.

        DayCommemoration.tradition (Stage 6) is a sparse, additive overlay
        at the individual-commemoration level, mirroring Reading's
        common/tradition-specific pattern -- a tradition-specific
        commemoration supplements the day's common ones rather than
        replacing them, which is why the query below filters by tradition
        directly rather than scoping to self.days (the
        _merge_tradition_days-selected winner). self._commemoration_day_ids
        (Stage 9) deliberately includes every Day row matching this slot
        regardless of tradition tag, so a saint can be shared via its own
        DayCommemoration.tradition even when attached to a Day row tagged
        for a different tradition than the one requesting it -- this is
        what lets Herman's Glorification (attached to a slavic-tagged Aug 9
        row) show for Greek too, without Greek also inheriting Slavic's
        elevated feast_level/fast for that day."""

        query = DayCommemoration.objects.filter(
            day_id__in=self._commemoration_day_ids, tradition__in=(self.tradition, 'common'),
        )
        if self.calendar == Calendar.Julian:
            query = query.exclude(new_style=True)
        commemorations = list(query.order_by('day_id', 'ordering'))

        if self.calendar == Calendar.Julian:
            civil_days = models.Day.objects.filter(
                month=self.gregorian_date.month, day=self.gregorian_date.day,
            )
            civil_day_ids = [d.id for d in civil_days]
            new_style_commemorations = list(
                DayCommemoration.objects.filter(
                    day_id__in=civil_day_ids, new_style=True, tradition__in=(self.tradition, 'common'),
                )
                .order_by('ordering')
            ) if civil_day_ids else []
            commemorations = commemorations + new_style_commemorations
        else:
            new_style_commemorations = []

        winning_day_ids = {d.id for d in self.days}
        day_native_by_day = {}
        additive = []
        for dc in commemorations:
            if self.calendar == Calendar.Julian and dc.new_style:
                # Re-fetched above keyed on the civil date -- always additive
                # here regardless of its original day_native/ordering, since
                # those describe its position on its *native* shifted day,
                # not this civil-anchored view.
                additive.append(dc)
            elif dc.day_native and dc.ordering >= 0:
                day_native_by_day.setdefault(dc.day_id, []).append(dc)
            elif not dc.day_native and dc.ordering >= 0:
                additive.append(dc)
            elif dc.day_id not in winning_day_ids:
                # ordering < 0 (feast_name-matched, day_native or not), but
                # its own Day row lost _merge_tradition_days's preference
                # for this request -- e.g. a saint shared via
                # DayCommemoration.tradition='common' whose entry lives on a
                # different tradition's Day row than the one whose
                # feast_name is actually being shown. Its feast_name isn't
                # surfacing via self.feasts at all in that case, so fall
                # back to showing it plainly rather than silently dropping it.
                additive.append(dc)
            # else: ordering < 0 (day_native or not), and its own Day row is
            # the one whose feast_name is being shown -- already
            # represented via self.feasts; excluded here.

        self.saints = []
        # Parallel to self.saints, but pairs each title with the story's id
        # (or None) so the readings template can link a commemoration to its
        # full story further down the page, without changing self.saints
        # itself -- it's consumed as plain strings elsewhere (ical.py, RSS).
        self.saint_links = []
        self.spoken_saints = []
        shown = []  # the rows behind self.saints, in the same order
        for dcs in day_native_by_day.values():
            # Grouped by whichever Day row the entries originally came from
            # (dc.day_id may not be in self.days -- see the class docstring
            # on _add_supplemental_commemorations), not by self.days, since a
            # shared saint can be attached to a Day row that lost the
            # feast-level-facts preference for this tradition.
            titles = [dc.title for dc in dcs]
            shown.extend(dcs)
            self.saints.extend(titles)
            self.saint_links.extend((dc.title, dc.id if _has_story(dc) else None) for dc in dcs)
            self.spoken_saints.extend(dc.title for dc in dcs if _speech_worthy(dc))

        shown.extend(additive)
        self.saints.extend(dc.title for dc in additive)
        self.saint_links.extend((dc.title, dc.id if _has_story(dc) else None) for dc in additive)
        self.spoken_saints.extend(dc.title for dc in additive if _speech_worthy(dc))

        # A length-capped view of self.saints for space-constrained displays
        # (the monthly calendar grid, and summary_title's fallback below),
        # keeping the most significant commemorations -- see _display_priority.
        # It ranks rows rather than filtering them: the old design showed only
        # day_native rows here, and broke down as soon as a "story-only"
        # commemoration needed to be the thing shown, e.g. after a
        # feast_name/DayCommemoration de-duplication.
        self.minimal_saints = [dc.title for dc in sorted(shown, key=_display_priority)[:MINIMAL_SAINTS_LIMIT]]

        # spoken_saints excludes only the story-less tradition='greek' overlay
        # (the bulk antiochian.org-harvested commemorations, see
        # docs/saint-model-refactor.md) -- those would otherwise bloat the
        # Alexa skill's spoken commemorations sentence (see alexa/speech.py).
        # Everything that predates that overlay speaks exactly as it always
        # has, story or not -- a plain "has story" filter would also have
        # silently dropped pre-existing, story-less but clearly important
        # commemorations (e.g. St Sava of Serbia, Peter and Fevronia of
        # Murom) whenever some other minor commemoration on the same day
        # happened to have a story. Fall back to the full list when nothing
        # on a given day is speech-worthy, so an ordinary day never goes
        # silent.
        if not self.spoken_saints:
            self.spoken_saints = list(self.saints)

        self.stories = [dc for dc in commemorations if _has_story(dc)]

    def _apply_fasting_adjustments(self):
        """Tradition-specific -- see SlavicDay/GreekDay."""
        raise NotImplementedError

    def _apply_title_conventions(self):
        """Rename the day's titles to the tradition's usage; see GreekDay."""

    @cached_property
    def fast_level_desc(self):
        return FastLevelDesc[self.fast_level]

    @cached_property
    def fast_exception_desc(self):
        return FastExceptions[self.fast_exception]

    @cached_property
    def fast_abstentions(self):
        return datetools.fast_abstentions_for(self.fast_level, self.fast_exception)

    @cached_property
    def fast_abstentions_desc(self):
        if not self.fast_abstentions:
            return ''
        return f'Abstain from {_join_and(self.fast_abstentions)}'

    @cached_property
    def feast_level_desc(self):
        return FeastLevels[self.feast_level]

    @cached_property
    def has_no_memorial(self):
        """True if Memorial Saturday is cancelled."""
        return self.pdist in (-36, -29, -22) and self.month == 3 and self.day in (9, 24, 25, 26)

    @cached_property
    def has_matins_gospel(self):
        """True if there could be a non-Eothinon Gospel reading for Matins, otherwise False."""

        if self.weekday != Weekday.Sunday:
            return True

        if -8 < self.pdist < 50:
            return False

        if self.feast_level < 7:
            return False

        return True

    @cached_property
    def preceding_pdist(self):
        """The number of days from the Pascha preceding this day to this day."""
        return self.pdist if self.pdist >= 0 else self.jdn - self.pyear.previous_pascha

    @cached_property
    def tone(self):
        """The proper tone for this day."""

        # See https://mci.archpitt.org/liturgy/EightTones.html

        # The last day of Lent is on the Friday before Lazarus Saturday. From
        # Lazarus Saturday until Holy Saturday, the octoechoes are not employed.
        if -9 < self.pdist < 0:
            return 0

        # Bright week is different. We cycle through the tones one per day, skipping tone 7.
        # Tone 7 is said to be too somber for bright week.
        if 0 <= self.pdist < 7:
            bright_tones = 1, 2, 3, 4, 5, 6, 8
            return bright_tones[self.pdist]

        # TODO: check for great feasts and set tone to 0 for them
        pass

        # We start the cycle with Thomas Sunday, which has pdist == 7 and so is
        # the 1st Sunday (7 // 7 == 1).  The mod cycle is 0 origin, so 0-7 for
        # mod 8. We add 1 to shift it to 1-8.
        nth_sunday = self.preceding_pdist // 7
        return (nth_sunday-1) % 8 + 1

    @cached_property
    def eothinon_gospel(self):
        """The number of the Sunday Eothinon Gospel if relevant, otherwise None."""

        if self.weekday != Weekday.Sunday:
            return None

        # There are no matins gospels from Holy Week until Pentecost
        if -8 < self.pdist < 50:
            return None

        # high ranking feasts preempt the Eothinon
        if self.feast_level >= 7:
            return None

        # Compute the number of the correct Eothinon Gospel.  We cycle through
        # the 11 gospels starting on the 1st Sunday after Pentecost.
        nth_sunday = (self.preceding_pdist - 49) // 7
        return (nth_sunday - 1) % 11 + 1

    @cached_property
    def has_no_paremias(self):
        """True if the paremias for this day have been moved."""
        return self.pyear.has_no_paremias(self.pdist)

    @cached_property
    def has_moved_paremias(self):
        """True if this day has moved paremias for the succeeding day."""
        return self.pyear.has_moved_paremias(self.pdist)

    def get_readings(self, fetch_content=False):
        """Return a list of lectionary readings."""

        # Return cached readings if we already have them

        if hasattr(self, 'readings'):
            if fetch_content:
                for reading in self.readings:
                    reading.pericope.fetch_passage(language=self.language, translation=self.translation)

            return self.readings

        # Select readings based on the Paschal cycle. These include the moveable
        # feasts.

        query = Q(pdist=self.pdist) & ~Q(source='Gospel') & ~Q(source='Epistle')

        if self.gospel_pdist is not None:
            if self.has_no_memorial:
                query |= Q(pdist=self.gospel_pdist, source='Gospel') & ~Q(desc='Departed')
            else:
                query |= Q(pdist=self.gospel_pdist, source='Gospel')

        if self.epistle_pdist is not None:
            if self.has_no_memorial:
                query |= Q(pdist=self.epistle_pdist, source='Epistle') & ~Q(desc='Departed')
            else:
                query |= Q(pdist=self.epistle_pdist, source='Epistle')

        # Select readings for floating feasts. Most of these are based on the
        # Festal cycle. That is, their occurrence is not related to the date of Pascha.

        if float_index := self.pyear.floats.get(self.pdist):
            query |= Q(pdist=float_index)

        # Add Matins Eothinon gospel. This is a cycle of 11 readings sync'd
        # with the Paschal cycle.

        if self.eothinon_gospel:
            query |= Q(pdist=self.eothinon_gospel + 700)

        # Select readings based on the Festal cycle. These are the fixed feasts.

        if self.has_moved_paremias:
            # If paremias have been moved, fetch from the following day
            dt = self.date + timedelta(days=1)
            query |= Q(month=dt.month, day=dt.day, source='Vespers')

        subquery = Q(month=self.month, day=self.day)
        if not self.has_matins_gospel:
            subquery &= ~Q(source='Matins Gospel')

        if self.has_no_paremias:
            subquery &= ~Q(source='Vespers')

        if self.month == 3 and self.day == 26 and self.weekday in [Weekday.Monday, Weekday.Tuesday, Weekday.Thursday]:
            # There are no readings for leavetaking of Annunciation on a non-liturgy day
            subquery &= ~Q(desc='Theotokos')

        query |= subquery
        query &= Q(tradition__in=(self.tradition, 'common'))

        # Generate the list of readings

        # Do select_related to avoid later synchronous foreign key lookup
        queryset = models.Reading.objects.filter(query).select_related('pericope')

        rows = list(queryset.order_by('ordering'))
        rows = _prefer_tradition(rows, self.tradition)

        self.readings = []
        for reading in rows:
            if fetch_content:
                reading.pericope.fetch_passage(language=self.language, translation=self.translation)

            if -42 < self.pdist < -7 and self.feast_level < 7 and reading.source == 'Matins Gospel':
                # Place Lenten Matins Gospel at the top
                self.readings.insert(0, reading)
            else:
                self.readings.append(reading)

        self.readings = _merge_duplicate_readings(self.readings)
        self._add_ordo_alternatives(fetch_content)

        return self.readings

    def _add_ordo_alternatives(self, fetch_content=False):
        """Show the other jurisdiction's annual-ordo reading alongside ours.

        On a handful of dates a year the Greek and Antiochian ordos assign
        different readings (see models.OrdoReading). Rather than silently
        serving one jurisdiction's answer to everyone, show both and say which
        is which -- the same "list every applicable reading, with a qualifier"
        treatment this project already gives a saint's reading standing beside
        the cycle's.

        Nothing is written: the label is set on the in-memory Reading only.
        """

        if not self.ordo_alternatives:
            return

        ours = _ORDO_JURISDICTIONS.get(self.tradition)

        for jurisdiction, source, pdist in self.ordo_alternatives:
            queryset = models.Reading.objects.filter(
                    pdist=pdist, source=source,
                    tradition__in=(self.tradition, 'common'),
            ).select_related('pericope').order_by('ordering')
            alternative = queryset.first()
            if alternative is None:
                continue

            alternative.short_desc, alternative.desc = _JURISDICTION_LABELS.get(
                    jurisdiction, (jurisdiction, jurisdiction))
            if fetch_content:
                alternative.pericope.fetch_passage(
                        language=self.language, translation=self.translation)

            # Name ours too, so the pair reads as a contrast rather than as one
            # plain reading and one oddly-labelled extra.
            for reading in self.readings:
                if reading.source == source and reading.pdist == self.ordo_readings.get(source):
                    reading.short_desc, reading.desc = _JURISDICTION_LABELS.get(
                            ours, (ours, ours))

            self.readings.append(alternative)

    @staticmethod
    def _first_epistle_and_gospel(readings):
        """The first Epistle and the first Gospel at or after it, or None."""
        sources = [r.source for r in readings]
        if 'Epistle' not in sources or 'Gospel' not in sources:
            return None
        epistle = readings[start := sources.index('Epistle')]
        try:
            gospel = readings[sources.index('Gospel', start)]
        except ValueError:
            # Some epistles are out of order in the data; be forgiving rather
            # than drop the gospel entirely.
            gospel = readings[sources.index('Gospel')]
        return [epistle, gospel]

    def get_abbreviated_readings(self, fetch_content=False):
        """Return an abbreviated list of lectionary readings."""

        # Return cached readings if we already have them
        if hasattr(self, 'abbreviated_readings'):
            if fetch_content:
                for reading in self.abbreviated_readings:
                    reading.pericope.fetch_passage(language=self.language, translation=self.translation)

            return self.abbreviated_readings

        # Pull in the usual items from the Paschal cycle

        # This pulls in the OT readings we do on weekdays in Lent
        query = Q(pdist=self.pdist) & ~Q(source='Gospel') & ~Q(source='Epistle')

        if self.gospel_pdist is not None:
            if self.has_no_memorial:
                query |= Q(pdist=self.gospel_pdist, source='Gospel') & ~Q(desc='Departed')
            else:
                query |= Q(pdist=self.gospel_pdist, source='Gospel')

        if self.epistle_pdist is not None:
            if self.has_no_memorial:
                query |= Q(pdist=self.epistle_pdist, source='Epistle') & ~Q(desc='Departed')
            else:
                query |= Q(pdist=self.epistle_pdist, source='Epistle')

        # Pull in just Epistles and Gospels from the Festal cycle, but not
        # during clean week or Holy week.
        if self.feast_level >= 2 and self.fast_exception != 10:
            subquery = Q(month=self.month, day=self.day, source__in=['Epistle', 'Gospel'])

            if self.month == 3 and self.day == 26 and self.weekday in [Weekday.Monday, Weekday.Tuesday, Weekday.Thursday]:
                # There are no readings for leavetaking of Annunciation on a non-liturgy day
                subquery &= ~Q(desc='Theotokos')

            query |= subquery
        elif self._sunday_precedence:
            # A proper that displaces the Sunday's reading counts whatever the
            # day's rank -- St Kyriake is feast level 0. See GreekDay.
            query |= Q(month=self.month, day=self.day, source__in=['Epistle', 'Gospel'], displaces_sunday=True)

        # Add Epistles and Gospels from the floating feasts as well
        if float_index := self.pyear.floats.get(self.pdist):
            query |= Q(pdist=float_index, source__in=['Epistle', 'Gospel'])

        query &= Q(tradition__in=(self.tradition, 'common'))

        # Generate the list of readings.
        # Do select_related to avoid later synchronous foreign key lookup.
        queryset = models.Reading.objects.filter(query).select_related('pericope')
        readings = list(queryset.order_by('ordering'))
        readings = _prefer_tradition(readings, self.tradition)
        readings = self._abbreviate(readings)

        if fetch_content:
            for reading in readings:
                reading.pericope.fetch_passage(language=self.language, translation=self.translation)

        self.abbreviated_readings = readings
        return readings

    # Tradition-specific -- see GreekDay.
    _sunday_precedence = False

    def _abbreviate(self, readings):
        """Reduce the day's readings to the single Epistle and Gospel that characterise it."""

        # Reduce to a single Epistle and Gospel -- this is what the Alexa skill
        # speaks, so it has to be the pair that characterises the day.
        #
        # Which pair that is depends on rank, and the thresholds below are
        # measured rather than assumed. Against antiochian.org and goarch.org,
        # which each publish exactly one pair a day, on days that have a
        # proper: at feast level 6 and above the proper always wins, at level 3
        # to 5 it wins on 88% of weekdays, and at levels 0-2 the ordinary daily
        # reading wins more often than not.
        #
        # Sunday is the exception that decides where this logic lives. On a
        # Sunday the resurrectional reading takes precedence over almost any
        # saint -- 7 of 8 observed -- and that cannot be expressed in the
        # static `ordering` column, because whether a fixed date falls on a
        # Sunday changes from year to year. See docs/oca-audit.md.
        # Floating commemorations rank first, ahead of even the Sunday rule.
        # They are not a saint landing on a day, they *are* the day: the
        # memorial Saturdays, the Sundays of the Forefathers and of the
        # Fathers, the Saturdays and Sundays before and after a great feast.
        # oca.org prints their readings ahead of the ordinary ones -- Demetrius
        # Saturday leads with the Departed pair, the Saturday before Nativity
        # with its own -- and the Sunday statistic that governs fixed-date
        # propers below was measured on saints displacing a Sunday, which is a
        # different question.
        floats = [r for r in readings if r.pdist and r.pdist >= FLOAT_PDIST]
        propers = [r for r in readings if r.month and r not in floats]
        ordinary = [r for r in readings if r not in floats and not r.month]

        prefer_propers = self.feast_level >= 3 and self.weekday != Weekday.Sunday
        groups = [floats] + ([propers, ordinary] if prefer_propers else [ordinary, propers])
        for group in groups:
            pair = self._first_epistle_and_gospel(group)
            if pair:
                readings = pair
                break
        else:
            pair = self._first_epistle_and_gospel(readings)
            if pair:
                readings = pair

        return readings

    @cached_property
    def abbreviated_reading_indices(self):
        if not hasattr(self, 'readings') or not hasattr(self, 'abbreviated_readings'):
            raise RuntimeError('get_readings and get_abbreviated_readings must be called before abbreviated_reading_indices')

        texts = [r.pericope.display for r in self.readings]
        return [texts.index(r.pericope.display) for r in self.abbreviated_readings]

    @cached_property
    def has_daily_readings(self):
        """True if daily readings are not suppressed for this day."""
        return self.pyear.has_daily_readings(self.pdist)

    @cached_property
    def _sunday_gospel_override(self):
        """Cache of pyear.sunday_gospel_override(pdist) for this day.

        Returns None (no override -- use the default computation), False (no
        daily-cycle Epistle/Gospel at all today -- see GreekYear's class
        docstring), or a raw pdist to use in place of the default one.
        """
        if self.weekday != Weekday.Sunday:
            return None
        return self.pyear.sunday_gospel_override(self.pdist)

    @cached_property
    def _sunday_epistle_override(self):
        """Like _sunday_gospel_override, but for the Epistle -- these do NOT
        always coincide for GreekYear. Confirmed against real antiochian.org
        data: on the ordinary numbered Sundays of Luke the Epistle keeps
        following its own ordinary continuous-cycle position (matching
        SlavicYear's behavior exactly), while the Canaanite Woman and
        post-Theophany-interpolation Sundays DO pair the Epistle with the
        same numbered target as the Gospel. See GreekYear.sunday_epistle_override.
        """
        if self.weekday != Weekday.Sunday:
            return None
        return self.pyear.sunday_epistle_override(self.pdist)

    @cached_property
    def epistle_pdist(self):
        """Adjusted pdist for the epistle.

        This needs to jump into the following year's Paschal cycle. The Paschal
        cycle is shorter than the full 365 days in a year and we run out of
        readings at the end of the range.

        models.Reading has records as far back as pdist == -133
        """

        if not self.has_daily_readings:
            return None

        if self._sunday_epistle_override is False:
            return None

        if self._sunday_epistle_override is not None:
            # The numbered-Sunday target pdists (e.g. "12th Sunday of Luke")
            # already have the correct Epistle paired with the Gospel in the
            # shared common/slavic table -- without this, the Epistle fell
            # through to the branches below, which are keyed off calendar
            # pdist rather than the target the Gospel actually resolved to,
            # producing an unrelated (if plausible-looking) citation. This
            # only applies to the Canaanite Woman/interpolation cases now --
            # see _sunday_epistle_override.
            return self._sunday_epistle_override

        if self.pdist == 49 + 29*7:  # Pentecost + 29 weeks
            # 29th Sunday after Pentecost
            return self.pyear.forefathers

        if self.pdist >= 49 + 32*7:  # Pentecost + 32 weeks
            # Starting on the 32nd Sunday after Pentecost, we wrap around to
            # the beginning of the next year.
            return self.jdn - self.pyear.next_pascha

        return self.pdist

    @cached_property
    def gospel_pdist(self):
        """Adjusted pdist for the Gospel.

        This needs to be adjusted for the Lukan jump.

        It will also need to jump into the following year's Paschal cycle. The
        Paschal cycle is shorter than the full 365 days in a year and we run
        out of readings at the end of the range.

        models.Reading has records as far back as pdist == -133
        """

        if not self.has_daily_readings:
            return None

        # The annual ordo wins outright where it speaks: these dates' readings
        # are not computable, and the ordo replaces the cycle reading rather
        # than being listed alongside it. See models.OrdoReading.
        if (override := self.ordo_readings.get('Gospel')) is not None:
            return override

        if self._sunday_gospel_override is False:
            return None

        if self._sunday_gospel_override is not None:
            return self._sunday_gospel_override

        if self.pdist == self.pyear.first_sun_luke + 10*7:
            # On the 11th Sunday of Luke we commemorate the forefathers of the
            # Lord. We read the Gospel that is assigned to Forefathers Sunday
            # from the Paschal cycle. On Forefathers Sunday, we read the Gospel
            # pulled from the Festal cycle for that day (from self.pyear.floats).
            return self.pyear.forefathers + self.pyear.lukan_jump

        if self.weekday == Weekday.Sunday and self.pdist > self.pyear.sun_after_theophany and self.pyear.extra_sundays > 1:
            # On Sundays after Theophany, use the Gospels left unread after the Lukan jump.
            # This is a Slavic-specific mechanism (self.pyear.reserves is always empty for
            # GreekYear, and greek_extra_sundays/theophany_interpolation is its own separate
            # counterpart -- see sunday_gospel_override above). It's also not guaranteed to
            # cover every Sunday extra_sundays implies even for Slavic. Degrade to the
            # fallback below rather than raise IndexError when the index isn't covered.
            i = (self.pdist - self.pyear.sun_after_theophany) // 7
            if 0 <= i - 1 < len(self.pyear.reserves):
                return self.pyear.reserves[i-1]

        if self.pdist > self.pyear.sat_before_theophany:
            # We jump into the paschal cycle for the upcoming Pascha.
            # Some sources say this jump should happen after the 13th week of Luke
            return self.jdn - self.pyear.next_pascha

        if self.pdist > self.pyear.lukan_jump_threshold:
            return self.pdist + self.pyear.lukan_jump

        return self.pdist


class SlavicDay(Day):
    def _apply_fasting_adjustments(self):
        """Slavic dietary rules. The seasons, and the rule combining them with
        the festal cycle, live in calendarium/fasting.py -- this used to be a
        run of weekday and season special cases patching a `max()` over an
        overloaded integer. See docs/fasting-refactor-scope.md."""
        fasting.apply(self, fasting.slavic_season)


class GreekDay(Day):
    def _apply_fasting_adjustments(self):
        """Greek dietary rules, which differ from Slavic only in the Nativity
        fast -- see calendarium/fasting.py and docs/greek-fasting.md."""
        fasting.apply(self, fasting.greek_season)

    @cached_property
    def _sunday_precedence(self):
        """True if a saint's propers can displace today's Sunday readings.

        Palm Sunday, Pascha and Pentecost keep their own whatever falls on
        them -- Palm Sunday 2021 was St Mark's day, and goarch.org read Palm
        Sunday's pair.
        """
        return self.weekday == Weekday.Sunday and self.pdist not in (-7, 0, 49)

    def _abbreviate(self, readings):
        """On a Sunday, let the propers marked displaces_sunday replace the Sunday's pair.

        The Slavic rule keeps the Sunday's readings over almost any saint,
        which is what oca.org prints first. The Greek typikon gives each great
        saint's feast its own Sunday order instead -- usually the saint's
        Epistle with the Sunday's Gospel -- and the fixture marks the readings
        each order names (see models.Reading.displaces_sunday). Against
        goarch.org 2018-2027 the Slavic rule picked the wrong pair on 35% of
        Sundays with a proper.

        The Meeting and the Three Hierarchs take their Gospel too only before
        the Triodion begins: from the Publican's Sunday on, the Triodion's
        Sunday keeps its Gospel.
        """

        pair = super()._abbreviate(readings)
        if not self._sunday_precedence or len(pair) != 2:
            return pair

        epistle, gospel = pair
        in_triodion = -70 <= self.pdist < 0
        marked = [r for r in readings if r.month and r.displaces_sunday]

        if found := [r for r in marked if r.source == 'Epistle']:
            epistle = found[0]
        if not in_triodion and (found := [r for r in marked if r.source == 'Gospel']):
            gospel = found[0]

        return [epistle, gospel]

    def _apply_title_conventions(self):
        """Name ordinary Sundays and Luke-season weekdays the Greek way, after the Gospel read.

        Slavic usage counts Sundays after Pentecost. Greek usage names them for
        the Evangelist being read -- the 12th Sunday of Luke is the Sunday that
        reads Luke's 12th Sunday Gospel, wherever the Lukan jump and the
        Theophany interpolation have put it -- so the number comes from
        gospel_pdist (which GreekYear.lukan_sunday_numbers drives) rather than
        from the calendar. Checked against the antiochian.org harvest,
        2018-2026: 123 of its 125 Sundays named this way agree. The other two
        are January 2024, where antiochian.org reads a different Gospel from
        goarch.org and this app, and the name follows our Gospel.

        Weekdays in the Luke season are numbered the same way, by the week of
        Luke being read: "Thursday of the 5th week of Luke". A week's weekdays
        come before its Sunday, so the 1st week of Luke runs up to the 1st
        Sunday of Luke. Checked against the antiochian.org harvest, 2018-2026:
        301 of its 303 such weekdays agree; the other two are the late-December
        lag of 2026 (see docs/greek-lectionary.md). Weekdays in the Matthew
        season keep their Pentecost count, which is the same number.
        """
        if self.weekday != Weekday.Sunday:
            self._apply_weekday_title_convention()
            return

        for i, title in enumerate(self.titles):
            if _SLAVIC_SUNDAY_TITLE.match(title) or title == 'Sunday of Zacchaeus':
                break
        else:
            return

        if name := self._greek_sunday_name():
            self.titles[i] = name
            return

        # The Sundays before and after Nativity and Theophany carry no number
        # in Greek usage; they are known by the feast they lean on.
        if sunday_feast := next((f for f in self.feasts if f.startswith('Sunday ')), None):
            self.titles[i] = sunday_feast
            self.feasts.remove(sunday_feast)
        else:
            del self.titles[i]

    def _apply_weekday_title_convention(self):
        if self.gospel_pdist is None:
            return

        luke_week = (self.gospel_pdist - 49) // 7 - 16
        if not 1 <= luke_week <= 16:
            return

        for i, title in enumerate(self.titles):
            if match := _SLAVIC_WEEKDAY_TITLE.fullmatch(title):
                self.titles[i] = f'{match[1]} of the {_ordinal(luke_week)} week of Luke'
                return

    def _greek_sunday_name(self):
        if self.pdist == self.pyear.forefathers:
            # The Forefathers read their own Gospel, from the festal cycle, in
            # the place of Luke's 11th.
            return '11th Sunday of Luke'

        gospel = self.gospel_pdist
        if gospel is None:
            return None
        if gospel == -77:
            # Zacchaeus, Luke's 15th Sunday Gospel, read from the coming
            # year's Paschal cycle on the Sunday before the Triodion.
            return '15th Sunday of Luke'
        if gospel == 49 + 7:
            return 'Sunday of All Saints'
        if gospel == 49 + 17*7 and self.month in (1, 2):
            # The 17th Sunday of Matthew, interpolated after Theophany.
            return 'Sunday of the Canaanite Woman'

        weeks, rest = divmod(gospel - 49, 7)
        if rest or weeks < 2:
            return None
        if weeks <= 17:
            return f'{_ordinal(weeks)} Sunday of Matthew'
        if weeks <= 32:
            return f'{_ordinal(weeks - 17)} Sunday of Luke'
        return None


_SLAVIC_SUNDAY_TITLE = re.compile(r'\d+(st|nd|rd|th) Sunday after Pentecost')
_SLAVIC_WEEKDAY_TITLE = re.compile(r'(\w+day) of the \d+(?:st|nd|rd|th) week after Pentecost')


def _ordinal(n):
    suffix = 'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')
    return f'{n}{suffix}'


_DAY_CLASSES = {
    Tradition.Slavic: SlavicDay,
    Tradition.Greek: GreekDay,
}
