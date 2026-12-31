"""Registry reports: enrolled PCT households and their members, counted per region, PAA, ward or village."""
import csv
import datetime
import hashlib
import io
import time

from django.core.cache import cache
from django.db import connection, transaction

from individual.apps import IndividualConfig
from individual.models import Group

LEVELS = ('region', 'district', 'ward', 'village')
AREA = {
    'village': 'group__location_id',
    'ward': 'group__location__parent_id',
    'district': 'group__location__parent__parent_id',
    'region': 'group__location__parent__parent__parent_id',
}
STATUSES = ('ACTIVE', 'SUSPENDED', 'GRADUATED', 'POTENTIAL')
ENROLLED = ('ACTIVE', 'SUSPENDED')
TRUE = "('1', 'true', 't', 'yes', 'y')"
# The answers the payment rule reads (calcrule_pct_payment.member_has_disability).
DISABILITIES = {
    'visual': ('disability_visual', 'wg_visual'),
    'hearing': ('disability_hearing', 'wg_hearing'),
    'mobility': ('disability_mobility', 'wg_mobility'),
    'memory': ('disability_memory', 'wg_memory'),
    'selfcare': ('disability_selfcare', 'wg_selfcare'),
    'mute': ('disability_mute', 'wg_communication'),
    'albinism': ('disability_albinism',),
}
HOUSEHOLD_DISABILITY = 'household_has_disability'


class RegistryReportError(ValueError):
    pass


# Survey answers sit at the top, under raw, or one json_ext deeper. "||" unpacks the value once.
SOURCES = """
    CROSS JOIN LATERAL (SELECT i."Json_ext" || '{}'::jsonb AS e OFFSET 0) t
    CROSS JOIN LATERAL (SELECT CASE WHEN jsonb_typeof(t.e->'raw') = 'object' THEN t.e->'raw' END AS r,
                               CASE WHEN jsonb_typeof(t.e->'json_ext') = 'object' THEN t.e->'json_ext' END AS n
                        OFFSET 0) u
    CROSS JOIN LATERAL (SELECT CASE WHEN jsonb_typeof(u.n->'raw') = 'object' THEN u.n->'raw' END AS nr OFFSET 0) w
"""


def _answer(*keys):
    """First non-empty answer. Keys are constants of this file, never user input."""
    return 'COALESCE(%s)' % ', '.join(
        f"NULLIF(BTRIM({source}->>'{key}'), '')" for source in ('t.e', 'u.r', 'u.n', 'w.nr') for key in keys)


def _rule_answer(key):
    """The answer as the payment rule reads it (member_value): from the first place that has the key, even if blank."""
    places = ' '.join(f"WHEN {source} ? '{key}' THEN {source}->>'{key}'" for source in ('t.e', 'u.r', 'u.n', 'w.nr'))
    return f'CASE {places} END'


def _filled(*values):
    return 'COALESCE(%s)' % ', '.join(f"NULLIF(BTRIM({value}), '')" for value in values)


def _yes(value):
    return f'COALESCE(LOWER(BTRIM({value})) IN {TRUE}, FALSE)'


SEX = f"""CASE WHEN UPPER({_answer('gender', 'sex')}) IN ('F', 'FEMALE', '2') THEN 'F'
               WHEN UPPER({_answer('gender', 'sex')}) IN ('M', 'MALE', '1') THEN 'M' END"""
AGE = "DATE_PART('year', AGE(CURRENT_DATE, i.dob))::int"
MEMBERS = f"""
    FROM hh
    JOIN individual_groupindividual gi ON gi.group_id = hh.group_id AND NOT gi."isDeleted" AND gi.is_active
    JOIN individual_individual i ON i."UUID" = gi.individual_id AND NOT i."isDeleted"
    {SOURCES}
"""  # Queries over this end in OFFSET 0, so each answer is worked out once.


def age_groups():
    """[(first age, last age or None)] from the setting's first ages, e.g. [0, 5, 15] -> 0-4, 5-14, 15+."""
    starts = sorted({int(age) for age in IndividualConfig.registry_report_age_groups})
    return [(start, following - 1 if following else None) for start, following in zip(starts, [*starts[1:], None])]


def _age_key(group):
    return f'age_{group[0]}_{group[1]}' if group[1] is not None else f'age_{group[0]}_plus'


def _age_test(group, age='age'):
    return f'{age} >= {group[0]}' + (f' AND {age} <= {group[1]}' if group[1] is not None else '')


def _count(test):
    return f'COUNT(*) FILTER (WHERE {test})'


def _households():
    columns = {
        'households': 'COUNT(*)',
        'active': _count("hh.status = 'ACTIVE'"),
        'suspended': _count("hh.status = 'SUSPENDED'"),
        'members': 'COALESCE(SUM(m.members), 0)',
        'size_1_2': _count('m.members BETWEEN 1 AND 2'),
        'size_3_5': _count('m.members BETWEEN 3 AND 5'),
        'size_6_plus': _count('m.members >= 6'),
        'female_head': _count("m.head_sex = 'F'"),
        'male_head': _count("m.head_sex = 'M'"),
        'head_unknown': _count('m.head_sex IS NULL'),
    }
    source = f"""
        FROM hh LEFT JOIN (
            SELECT hh.group_id, COUNT(*) AS members, MAX({SEX}) FILTER (WHERE gi.role = 'HEAD') AS head_sex
            {MEMBERS} GROUP BY hh.group_id
        ) m ON m.group_id = hh.group_id"""
    return columns, source


def _members():
    groups = age_groups()
    known = f'age >= {groups[0][0]}'
    columns = {
        'members': 'COUNT(*)',
        'female': _count("sex = 'F'"),
        'male': _count("sex = 'M'"),
        'sex_unknown': _count('sex IS NULL'),
        **{_age_key(g): _count(_age_test(g)) for g in groups},
        'age_unknown': _count(f'NOT ({known})'),
    }
    for prefix, sex in (('female', 'F'), ('male', 'M')):
        columns.update({f'{prefix}_{_age_key(g)}': _count(f"sex = '{sex}' AND {_age_test(g)}") for g in groups})
    return columns, f'FROM (SELECT hh.area_id, {SEX} AS sex, {AGE} AS age {MEMBERS} OFFSET 0) hh'


def _education():
    first, last = (int(age) for age in IndividualConfig.registry_report_school_ages)
    school_age = f'age BETWEEN {first} AND {last}'

    def pupils(own, shared):
        # As the payment rule (_pupils): older imports only repeat the household's count on every member.
        return f"""CASE WHEN BOOL_OR({own} IS NOT NULL) AND BOOL_AND({own} IS NOT NULL OR COALESCE({shared}, '') = '')
                        THEN COUNT(*) FILTER (WHERE {_yes(own)})
                        ELSE COALESCE(MAX(CASE WHEN BTRIM({shared}) ~ '^[0-9]{{1,3}}$'
                                               THEN BTRIM({shared})::int END), 0) END"""

    columns = {
        'households': 'COUNT(*)',
        'school_answered': _count('m.answered'),
        'school_unknown': _count('m.answered IS NOT TRUE'),
        'primary': 'COALESCE(SUM(m.pupils_primary), 0)',
        'secondary': 'COALESCE(SUM(m.pupils_secondary), 0)',
        'school_age': 'COALESCE(SUM(m.school_age), 0)',
        'school_age_out': 'COALESCE(SUM(m.school_age_out), 0)',
        'school_age_unknown': 'COALESCE(SUM(m.school_age_unknown), 0)',
    }
    source = f"""
        FROM hh LEFT JOIN (
            SELECT group_id,
                   BOOL_OR({_filled('p', 's', 'cp', 'cs')} IS NOT NULL) AS answered,
                   {pupils('p', 'cp')} AS pupils_primary,
                   {pupils('s', 'cs')} AS pupils_secondary,
                   {_count(school_age)} AS school_age,
                   {_count(f"{school_age} AND {_filled('p', 's')} IS NOT NULL AND NOT {_yes('p')} AND NOT {_yes('s')}")}
                       AS school_age_out,
                   {_count(f"{school_age} AND {_filled('p', 's')} IS NULL")} AS school_age_unknown
            FROM (SELECT hh.group_id, {AGE} AS age, {_rule_answer('in_primary')} AS p, {_rule_answer('in_secondary')} AS s,
                         {_rule_answer('primary')} AS cp, {_rule_answer('secondary')} AS cs {MEMBERS} OFFSET 0) a
            GROUP BY group_id
        ) m ON m.group_id = hh.group_id"""
    return columns, source


def _disability():
    answers = {f'{name}_{n}': key for name, keys in DISABILITIES.items() for n, key in enumerate(keys)}
    answers['household_0'] = HOUSEHOLD_DISABILITY
    any_yes = ' OR '.join(_yes(alias) for alias in answers)
    columns = {
        'households': 'COUNT(*)',
        'with_disability': _count('m.disabled'),
        'without_disability': _count('m.answered AND NOT m.disabled'),
        'disability_unknown': _count('m.answered IS NOT TRUE'),
        **{name: _count(f'm.{name}') for name in DISABILITIES},
    }
    kinds = ', '.join(
        f"BOOL_OR({' OR '.join(_yes(f'{name}_{n}') for n in range(len(keys)))}) AS {name}"
        for name, keys in DISABILITIES.items())
    source = f"""
        FROM hh LEFT JOIN (
            SELECT group_id, BOOL_OR({any_yes}) AS disabled,
                   BOOL_OR({_filled(*answers)} IS NOT NULL) AS answered, {kinds}
            FROM (SELECT hh.group_id, {', '.join(f'{_rule_answer(key)} AS {alias}' for alias, key in answers.items())}
                  {MEMBERS} OFFSET 0) a
            GROUP BY group_id
        ) m ON m.group_id = hh.group_id"""
    return columns, source


def _nida():
    # A NIDA number has 20 digits, however it is punctuated.
    valid = f"COALESCE(LENGTH(REGEXP_REPLACE({_answer('nin', 'NIN', 'Id_NIN')}, '[^0-9]', '', 'g')) = 20, FALSE)"
    adult = int(IndividualConfig.registry_report_adult_age)
    columns = {
        'households': 'COUNT(*)',
        'nin_any': _count('m.nin_any'),
        'nin_none': _count('m.nin_any IS NOT TRUE'),
        'nin_head': _count('m.nin_head'),
        'nin_representative': _count('m.nin_representative'),
        'adults': 'COALESCE(SUM(m.adults), 0)',
        'adults_nin': 'COALESCE(SUM(m.adults_nin), 0)',
    }
    source = f"""
        FROM hh LEFT JOIN (
            SELECT group_id, BOOL_OR(nin) AS nin_any, BOOL_OR(nin AND role = 'HEAD') AS nin_head,
                   BOOL_OR(nin AND recipient_type = 'PRIMARY') AS nin_representative,
                   {_count(f'age >= {adult}')} AS adults, {_count(f'age >= {adult} AND nin')} AS adults_nin
            FROM (SELECT hh.group_id, gi.role, gi.recipient_type, {AGE} AS age, {valid} AS nin {MEMBERS} OFFSET 0) a
            GROUP BY group_id
        ) m ON m.group_id = hh.group_id"""
    return columns, source


REPORTS = {'households': _households, 'members': _members, 'education': _education, 'disability': _disability,
           'nida': _nida}


def _location(location_uuid):
    from location.models import Location
    return Location.objects.filter(uuid__iexact=str(location_uuid), validity_to__isnull=True).first()


def _enrolled(user, level, location_uuid, status):
    from django.db.models import Q
    from social_protection.models import GroupBeneficiary
    qs = GroupBeneficiary.objects.filter(
        is_deleted=False, benefit_plan__is_deleted=False, benefit_plan__code=IndividualConfig.pct_benefit_plan_code,
        status__in=[status] if status else ENROLLED,
        group__in=Group.get_queryset(Group.objects.filter(is_deleted=False), user))
    if location_uuid:
        location = _location(location_uuid)
        if location is None:
            return None
        inside = Q()
        for path in AREA.values():
            inside |= Q(**{path: location.id})
        qs = qs.filter(inside)
    return qs.order_by().values_list('group_id', 'status', AREA[level])


def _count_areas(sql, params, columns):
    """({area: figures}, when they were counted, whether they are kept figures)."""
    # The user's own districts are part of the query, so users only share figures they may both see.
    key = 'registry_report:' + hashlib.sha256(repr((sql, params, datetime.date.today())).encode()).hexdigest()
    kept = cache.get(key)
    if kept:
        return (*kept, True)
    started = time.monotonic()
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL jit = off")
        cursor.execute("SET LOCAL work_mem = '64MB'")
        cursor.execute(sql, params)
        counted = {area: dict(zip(columns, map(int, values))) for area, *values in cursor.fetchall()}
    result = counted, datetime.datetime.now(datetime.timezone.utc).isoformat()
    if time.monotonic() - started >= IndividualConfig.registry_report_slow_seconds:
        cache.set(key, result, IndividualConfig.registry_report_keep_seconds)
    return (*result, False)


def _finish(kind, row):
    if kind == 'households':
        row['average_size'] = round(row['members'] / row['households'], 1) if row['households'] else 0
    return row


def _columns(kind, columns):
    keys = list(columns)
    if kind == 'households':
        keys.insert(keys.index('members') + 1, 'average_size')
    return keys


def area_report(user, kind, level='region', location_uuid=None, status=None):
    if kind not in REPORTS or level not in LEVELS or (status and status not in STATUSES):
        raise RegistryReportError('Unknown report, level or status')
    columns, source = REPORTS[kind]()
    keys = _columns(kind, columns)
    enrolled = _enrolled(user, level, location_uuid, status)
    counted, counted_at, kept = {}, None, False
    if enrolled is not None:
        households, params = enrolled.query.sql_with_params()
        # Constants above hold no "%": only the ORM subquery carries parameters.
        sql = (f'WITH hh (group_id, status, area_id) AS MATERIALIZED ({households}) '
               f'SELECT hh.area_id, {", ".join(columns.values())} {source} GROUP BY hh.area_id')
        counted, counted_at, kept = _count_areas(sql, params, columns)
    rows = _named(kind, level, counted)
    totals = _finish(kind, {key: sum(row[key] for row in counted.values()) for key in columns})
    return {'kind': kind, 'level': level, 'columns': keys, 'rows': rows, 'totals': totals,
            'counted_at': counted_at, 'kept': kept}


def _named(kind, level, counted):
    from location.models import Location
    places = {place.id: place for place in
              Location.objects.filter(id__in=[area for area in counted if area]).select_related('parent')}
    rows = []
    for area, values in counted.items():
        place = places.get(area)
        rows.append({'uuid': str(place.uuid) if place else None, 'area': place.name if place else '',
                     'parent': place.parent.name if place and place.parent and level != 'region' else '',
                     **_finish(kind, values)})
    return sorted(rows, key=lambda row: (row['uuid'] is None, row['area'], row['parent']))


def _csv_cell(value):
    return f"'{value}" if isinstance(value, str) and value[:1] in ('=', '+', '-', '@', '\t', '\r') else value


def area_report_csv(user, kind, level='region', location_uuid=None, status=None):
    report = area_report(user, kind, level, location_uuid, status)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([level, 'parent', *report['columns']])
    for row in report['rows']:
        writer.writerow([_csv_cell(row['area']), _csv_cell(row['parent']), *(row[c] for c in report['columns'])])
    writer.writerow(['TOTAL', '', *(report['totals'][c] for c in report['columns'])])
    return out.getvalue()
