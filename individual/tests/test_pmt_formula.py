import copy
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.test import TestCase

from api_etl.workflows.pmt import PSSN3_FORMULA, get_active_coeffs
from core.test_helpers import LogInHelper
from individual.models import Group, GroupIndividual, Individual, PmtConfig, PmtGlobalFormula
from individual.pmt_service import PmtGlobalFormulaService, PmtService
from individual.validation import PmtGlobalFormulaValidation

HOUSEHOLD = {
    "interview_date": "2026-03-01T10:00:00",
    "floor_material": "7", "cooking_energy": "11", "house_owneship": "1", "hh_bedroom": "2",
    **{f"hh_asset__{c}": 0 for c in range(1, 24)},
    **{f"hh_livestock__{c}": 0 for c in range(1, 6)},
    "hh_asset__6": 1, "hh_livestock__5": 1,
}
PEOPLE = [
    ("1991-01-15", "1", "1", "7"), ("1993-06-01", "2", "2", "9"), ("2025-01-01", "1", "3", None),
    ("2021-12-01", "2", "3", None), ("2016-05-05", "1", "3", "3"),
]


class PmtFormulaValidationTest(TestCase):
    def test_pssn3_template_is_valid(self):
        self.assertEqual(PmtGlobalFormulaValidation._validate_formula(formula=copy.deepcopy(PSSN3_FORMULA)), [])

    def test_incomplete_or_duplicate_indicators_are_refused(self):
        formula = copy.deepcopy(PSSN3_FORMULA)
        formula["indicators"][1]["key"] = formula["indicators"][0]["key"]
        formula["indicators"][2]["codes"] = []
        errors = PmtGlobalFormulaValidation._validate_formula(formula=formula)
        self.assertEqual(len(errors), 2)

    def test_formula_without_the_pssn3_parts_is_refused(self):
        old = {"cutoff": 11.01, "intercept": 11.688, "household_size_coef": -0.1, "assets": {"9": 0.25}}
        self.assertTrue(PmtGlobalFormulaValidation._validate_formula(formula=old))

    def test_pssn3_is_the_default_formula(self):
        PmtGlobalFormula.objects.filter(is_active=True).update(is_active=False)
        self.assertEqual(get_active_coeffs(), PSSN3_FORMULA)
        user = LogInHelper().get_or_create_user_api(username="pmtdefault")
        self.assertEqual(PmtGlobalFormulaService(user).get_or_create_active().formula, PSSN3_FORMULA)

    def test_district_cutoff_keeps_three_decimals(self):
        self.assertEqual(PmtConfig._meta.get_field("pmt_cutoff").clean("10.926", None), Decimal("10.926"))


@patch("individual.pmt_service.PmtService._raise_pct_enrolment_tasks", return_value=0)
class PmtRerunTest(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = LogInHelper().get_or_create_user_api(username="pmtrerun")

    def _household(self, code, answers, location=None):
        group = Group(code=code, location=location,
                      json_ext={"pmt_class_household": "POOR", "pmt_score_household": 9.0})
        group.save(user=self.user)
        for dob, sex, rel, edu in PEOPLE:
            raw = {**answers, "sex": sex, "rel_to_hhh": rel}
            if edu is not None:
                raw["hhh_Edu_level"] = edu
            person = Individual(first_name="P", last_name=code, dob=dob, json_ext={"raw": raw})
            person.save(user=self.user)
            role = GroupIndividual.Role.HEAD if rel == "1" else GroupIndividual.Role.SPOUSE if rel == "2" else None
            link = GroupIndividual(group=group, individual=person, role=role)
            link.save(user=self.user)
        return group

    def _rerun(self, group):
        with patch("api_etl.workflows.pmt.get_active_coeffs", return_value=copy.deepcopy(PSSN3_FORMULA)), \
                patch.object(PmtService, "_apply_location_filter",
                             side_effect=lambda qs, **kw: qs.filter(id=group.id)):
            result = PmtService(self.user).rerun_pmt("999", pmt_cutoff=PSSN3_FORMULA["cutoff"])
        group.refresh_from_db()
        return result

    def test_household_scored_with_breakdown(self, _):
        group = self._household("PMTF-A", HOUSEHOLD)
        result = self._rerun(group)
        self.assertTrue(result["success"], result)
        self.assertEqual(group.json_ext["pmt_score_household"], 11.06)
        self.assertEqual(group.json_ext["pmt_score_100"], 25)
        self.assertEqual(group.json_ext["pmt_class_household"], "NON_POOR")
        self.assertEqual(group.json_ext["pmt_inputs"]["mobile_phone"], 1)
        self.assertEqual(group.json_ext["pmt_status"], "SCORED")

    def test_incomplete_household_loses_its_old_class(self, _):
        answers = {k: -999999999 if k.startswith("hh_livestock") else v for k, v in HOUSEHOLD.items()}
        group = self._household("PMTF-B", answers)
        self._rerun(group)
        self.assertIsNone(group.json_ext["pmt_score_household"])
        self.assertIsNone(group.json_ext["pmt_class_household"])
        self.assertEqual(group.json_ext["pmt_status"], "INCOMPLETE")
        self.assertIn("poultry", group.json_ext["pmt_missing"])

    def test_household_never_asked_the_pssn3_questions_is_skipped(self, _):
        answers = {k: v for k, v in HOUSEHOLD.items() if not k.startswith("hh_livestock")}
        group = self._household("PMTF-D", answers)
        Group.objects.filter(id=group.id).update(json_ext={"pmt_class_household": "POOR", "pmt_score_household": 9.0})
        result = self._rerun(group)
        self.assertEqual((result["updated_groups"], result["skipped_groups"]), (0, 1))
        self.assertEqual(group.json_ext["pmt_class_household"], "POOR")
        self.assertNotIn("pmt_status", group.json_ext)

    def test_recompute_command(self, _):
        from django.core.management import call_command
        from location.test_helpers import create_test_location
        district = create_test_location("D", custom_props={"code": "PMTFD"})
        group = self._household("PMTF-C", HOUSEHOLD, location=district)
        with patch("api_etl.workflows.pmt.get_active_coeffs", return_value=copy.deepcopy(PSSN3_FORMULA)):
            call_command("recompute_pmt", district=["PMTFD"], username=self.user.username, stdout=StringIO())
        group.refresh_from_db()
        self.assertEqual(group.json_ext["pmt_score_household"], 11.06)
        self.assertEqual(group.json_ext["pmt_score_100"], 25)
        self.assertEqual(group.json_ext["pmt_class_household"], "NON_POOR")
