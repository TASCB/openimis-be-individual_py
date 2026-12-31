import csv
import datetime
import importlib
import io
import json
from unittest import mock

from django.core.cache import cache

from core.models import Role, RoleRight
from core.models.openimis_graphql_test_case import BaseTestContext, openIMISGraphQLTestCase
from core.test_helpers import create_test_interactive_user
from core.utils import TimeUtils
from individual.apps import IndividualConfig
from individual.models import Group, GroupIndividual, Individual
from individual.registry_reports import (
    DISABILITIES, HOUSEHOLD_DISABILITY, LEVELS, REPORTS, TRUE, RegistryReportError, area_report, area_report_csv,
)
from location.test_helpers import assign_user_districts, create_test_village
from social_protection.models import BenefitPlan, GroupBeneficiary

RIGHT = 180011
NIN = '19790705-23412-00003-16'
menu = importlib.import_module('individual.migrations.0041_registry_reports')


def born(age):
    today = datetime.date.today()
    return datetime.date(today.year - age, 1, 1)


class RegistryReportsTest(openIMISGraphQLTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.village = create_test_village({'name': 'RR Village', 'code': 'RrA'})
        cls.other_village = create_test_village({'name': 'RR Other', 'code': 'RrB'})
        cls.reader = cls._user('rrReader', [RIGHT], cls.village)
        cls.no_right = cls._user('rrNoRight', [180001], cls.village)
        code = IndividualConfig.pct_benefit_plan_code
        cls.plan = BenefitPlan.objects.filter(code=code, is_deleted=False).first()
        if cls.plan is None:
            cls.plan = BenefitPlan(code=code, name='PCT', type=BenefitPlan.BenefitPlanType.GROUP_TYPE,
                                   max_beneficiaries=None)
            cls.plan.save(user=cls.reader)

        # Own answers per member, NIN under raw, representative without one.
        cls._household('RR1', cls.village, 'ACTIVE', [
            (40, 'HEAD', None, {'gender': 'F', 'raw': {'Id_NIN': NIN}, 'in_primary': 0, 'in_secondary': 0}),
            (20, 'SON', 'PRIMARY', {'gender': 'M', 'nin': '123', 'in_primary': 0, 'in_secondary': 0}),
            (10, 'DAUGHTER', None, {'gender': 'F', 'in_primary': 1, 'in_secondary': 0, 'disability_visual': 1}),
            (12, 'SON', None, {'gender': 'M', 'in_primary': 0, 'in_secondary': 0}),
        ])
        # Older import: the household's counts repeated on each member, sex as a survey code under raw.
        cls._household('RR2', cls.village, 'SUSPENDED', [
            (65, 'HEAD', 'PRIMARY', {'raw': {'sex': 1, 'disability_mute': 0}, 'primary': 2, 'secondary': '1'}),
            (8, 'SON', None, {'raw': {'sex': 2, 'disability_mute': 0}, 'primary': 2, 'secondary': '1'}),
        ])
        cls._household('RR3', cls.village, 'GRADUATED', [(30, 'HEAD', 'PRIMARY', {'gender': 'M'})])
        cls._household('RR4', cls.other_village, 'ACTIVE', [(30, 'HEAD', 'PRIMARY', {})])

    @classmethod
    def _user(cls, name, rights, village):
        role = Role.objects.create(name=name, is_blocked=False, is_system=0, audit_user_id=-1)
        for right in rights:
            RoleRight.objects.create(role=role, right_id=right, audit_user_id=-1, validity_from=TimeUtils.now())
        user = create_test_interactive_user(username=name, roles=[role.id])
        assign_user_districts(user, [village.parent.parent.code])
        return user

    @classmethod
    def _household(cls, code, village, status, members):
        group = Group(code=code, location=village)
        group.save(user=cls.reader)
        for age, role, recipient, ext in members:
            person = Individual(first_name=code, last_name=role, dob=born(age), json_ext=ext, location=village)
            person.save(user=cls.reader)
            GroupIndividual(group=group, individual=person, role=role, recipient_type=recipient).save(
                user=cls.reader)
        GroupBeneficiary(group=group, benefit_plan=cls.plan, status=status).save(user=cls.reader)

    def _totals(self, kind, **filters):
        return area_report(self.reader, kind, location_uuid=self.village.uuid, **filters)['totals']

    def _assert(self, totals, **expected):
        self.assertEqual({key: totals[key] for key in expected}, expected)

    def test_households(self):
        self._assert(self._totals('households'), households=2, active=1, suspended=1, members=6, average_size=3.0,
                     size_1_2=1, size_3_5=1, size_6_plus=0, female_head=1, male_head=1, head_unknown=0)

    def test_status_filter(self):
        self._assert(self._totals('households', status='SUSPENDED'), households=1, active=0, suspended=1)
        self._assert(self._totals('members', status='GRADUATED'), members=1, male=1)

    def test_members_by_sex_and_age(self):
        totals = self._totals('members')
        self._assert(totals, members=6, female=3, male=3, sex_unknown=0, age_0_4=0, age_5_14=3, age_15_35=1,
                     age_36_59=1, age_60_plus=1, age_unknown=0, female_age_5_14=2, male_age_5_14=1)

    def test_school_uses_own_answers_or_the_household_count_once(self):
        self._assert(self._totals('education'), households=2, school_answered=2, school_unknown=0, primary=3,
                     secondary=1, school_age=3, school_age_out=1, school_age_unknown=1)

    def test_disability(self):
        self._assert(self._totals('disability'), households=2, with_disability=1, without_disability=1,
                     disability_unknown=0, visual=1, mute=0)
        other = area_report(self.superuser(), 'disability', location_uuid=self.other_village.uuid)['totals']
        self._assert(other, households=1, disability_unknown=1, without_disability=0)

    def test_a_blank_answer_hides_a_deeper_one_as_in_the_payment_rule(self):
        self._household('RR5', self.village, 'ACTIVE', [
            (9, 'HEAD', 'PRIMARY', {'in_primary': '', 'disability_visual': None, 'wg_hearing': ' yes ',
                                    'raw': {'in_primary': 1, 'disability_visual': 1}})])
        self._assert(self._totals('education'), primary=3)
        self._assert(self._totals('disability'), visual=1, hearing=1)

    def test_the_same_answers_as_the_payment_rule(self):
        from calcrule_pct_payment.calculation_rule import PctPaymentCalculationRule as Rule
        read = []
        with mock.patch.object(Rule, 'member_value', side_effect=lambda person, field: read.append(field)):
            Rule.member_has_disability(None)
        self.assertEqual({*read}, {HOUSEHOLD_DISABILITY, *(key for keys in DISABILITIES.values() for key in keys)})
        for word in ('1', 'true', 't', 'yes', 'y', '0', 'false', 'no', 'n', 'ndiyo', '2', ''):
            self.assertEqual(Rule._is_truthy(word), f"'{word}'" in TRUE, word)

    def test_slow_reports_are_kept_for_the_same_user_scope_only(self):
        cache.clear()
        self.addCleanup(cache.clear)
        before = self._totals('households')['households']
        with mock.patch.object(IndividualConfig, 'registry_report_slow_seconds', 0):
            self._totals('households')
        self._household('RR6', self.village, 'ACTIVE', [(30, 'HEAD', 'PRIMARY', {})])
        kept = area_report(self.reader, 'households', location_uuid=self.village.uuid)
        self.assertEqual((kept['kept'], kept['totals']['households']), (True, before))
        elsewhere = self._user('rrElsewhere', [RIGHT], self.other_village)
        other = area_report(elsewhere, 'households', location_uuid=self.village.uuid)
        self.assertEqual((other['kept'], other['totals']['households']), (False, 0))
        cache.clear()
        self.assertEqual(self._totals('households')['households'], before + 1)

    def test_only_a_full_nida_number_counts(self):
        self._assert(self._totals('nida'), households=2, nin_any=1, nin_none=1, nin_head=1, nin_representative=0,
                     adults=3, adults_nin=1)

    def superuser(self):
        return create_test_interactive_user(username='rrAdmin', roles=[
            Role.objects.get(is_system=64, validity_to__isnull=True).id])

    def test_a_removed_or_inactive_member_is_not_counted(self):
        link = GroupIndividual.objects.get(group__code='RR1', individual__last_name='DAUGHTER')
        GroupIndividual.objects.filter(pk=link.pk).update(is_active=False)
        self._assert(self._totals('members'), members=5)

    def test_every_level_and_report_adds_up(self):
        for kind in REPORTS:
            totals = self._totals(kind)
            for level in LEVELS:
                report = area_report(self.reader, kind, level, location_uuid=self.village.uuid)
                self.assertEqual(report['totals'], totals, (kind, level))
                self.assertEqual(sum(r['households' if kind != 'members' else 'members'] for r in report['rows']),
                                 totals['households' if kind != 'members' else 'members'])
                self.assertTrue(all(set(report['columns']) <= set(r) for r in report['rows']))

    def test_other_districts_are_not_counted(self):
        self.assertEqual(area_report(self.reader, 'households', location_uuid=self.other_village.uuid)['rows'], [])
        names = {row['area'] for row in area_report(self.reader, 'households', 'village')['rows']}
        self.assertIn('RR Village', names)
        self.assertNotIn('RR Other', names)

    def test_csv_ends_with_the_total(self):
        rows = list(csv.reader(io.StringIO(area_report_csv(self.reader, 'members', 'village'))))
        self.assertEqual(rows[0][:3], ['village', 'parent', 'members'])
        self.assertEqual(rows[-1][0], 'TOTAL')

    def test_unknown_choices_are_refused(self):
        for bad in ({'kind': 'x'}, {'kind': 'members', 'level': 'country'}, {'kind': 'members', 'status': "A'"}):
            with self.assertRaises(RegistryReportError):
                area_report(self.reader, **bad)

    def test_the_right_is_required(self):
        query = '{ registryAreaReport(kind: "members", level: "village") }'
        for user, allowed in ((self.reader, True), (self.no_right, False)):
            token = BaseTestContext(user=user).get_jwt()
            content = json.loads(self.query(query, headers={'HTTP_AUTHORIZATION': f'Bearer {token}'}).content)
            self.assertEqual('errors' not in content, allowed, content)

    def test_menu_entry_is_added_once(self):
        config = {'menus': [{'id': 'ReportMainMenu', 'submenus': [{'position': 4, 'id': 'x'}]}]}
        updated = menu.with_registry_reports(config)
        self.assertEqual(updated['menus'][0]['submenus'][-1], {'position': 5, 'id': 'individual.registryReportsTab'})
        self.assertEqual(menu.with_registry_reports(updated), updated)
