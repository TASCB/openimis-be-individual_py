from django.utils.translation import gettext as _
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.contrib.contenttypes.models import ContentType

from individual.models import Individual, IndividualDataSource, GroupIndividual, Group, PmtGlobalFormula
from core.validation import BaseModelValidation, ObjectExistsValidationMixin
from tasks_management.models import Task


class PmtGlobalFormulaValidation(BaseModelValidation):
    OBJECT_TYPE = PmtGlobalFormula

    @classmethod
    def _validate_formula(cls, **data):
        errors = []
        formula = data.get("formula")
        if formula is None:
            return errors
        if not isinstance(formula, dict):
            return [_("individual.validation.pmt_formula.not_an_object")]

        cutoff = formula.get("cutoff")
        if cutoff is None:
            errors += [_("individual.validation.pmt_formula.cutoff_required")]
        else:
            try:
                c = float(cutoff)
                if c <= 0 or c > 50:
                    errors += [_("individual.validation.pmt_formula.cutoff_out_of_range")]
            except (TypeError, ValueError):
                errors += [_("individual.validation.pmt_formula.cutoff_not_numeric")]

        return errors + cls._validate_model(formula)

    @staticmethod
    def _number(value):
        try:
            float(value)
            return True
        except (TypeError, ValueError):
            return False

    @classmethod
    def _validate_model(cls, formula):
        errors = []
        size = formula.get("size") or {}
        crowding = formula.get("crowding") or {}
        anchors = formula.get("score_1_100") or {}
        numbers = {
            "intercept": formula.get("intercept"),
            "size.coef": size.get("coef"),
            "crowding.coef": crowding.get("coef"),
            "score_1_100.low": anchors.get("low"),
            "score_1_100.high": anchors.get("high"),
        }
        for key, value in numbers.items():
            if not cls._number(value):
                errors += [_("individual.validation.pmt_formula.coef_not_numeric") % {"key": key}]
        if not errors and float(anchors["low"]) >= float(anchors["high"]):
            errors += [_("individual.validation.pmt_formula.score_anchors_order")]
        if not crowding.get("rooms_field"):
            errors += [_("individual.validation.pmt_formula.rooms_field_required")]
        bands = size.get("scale") or []
        if not bands or any(
            not isinstance(b, (list, tuple)) or len(b) != 4 or not all(cls._number(x) for x in b) for b in bands
        ):
            errors += [_("individual.validation.pmt_formula.scale_invalid")]
        keys = []
        for spec in formula.get("indicators") or []:
            key = (spec or {}).get("key")
            keys.append(key)
            if not key or not spec.get("field") or not spec.get("codes"):
                errors += [_("individual.validation.pmt_formula.indicator_incomplete") % {"key": key or "-"}]
            elif not cls._number(spec.get("coef")):
                errors += [_("individual.validation.pmt_formula.coef_not_numeric") % {"key": key}]
        if not keys:
            errors += [_("individual.validation.pmt_formula.indicators_required")]
        if len(set(keys)) != len(keys):
            errors += [_("individual.validation.pmt_formula.indicator_duplicate")]
        return errors

    @classmethod
    def validate_update(cls, user, **data):
        errors = cls._validate_formula(**data)
        if errors:
            raise ValidationError(errors)


class IndividualValidation(BaseModelValidation, ObjectExistsValidationMixin):
    OBJECT_TYPE = Individual

    @classmethod
    def validate_undo_delete(cls, data):
        errors = []
        individual_id = data.get('id')
        cls.validate_object_exists(individual_id)
        is_deleted = Individual.objects.filter(id=individual_id, is_deleted=True).exists()
        if not is_deleted:
            errors += [_("individual.validation.validate_undo_delete.individual_not_deleted") % {
                'id': individual_id
            }]

        return errors


class IndividualDataSourceValidation(BaseModelValidation):
    OBJECT_TYPE = IndividualDataSource


class GroupValidation(BaseModelValidation):
    OBJECT_TYPE = Group
    # TODO: validate group code unique


class CrateGroupAndMoveIndividualValidation:
    @classmethod
    def validate_create_group_and_move_individual(cls, user, **data):
        GroupValidation().validate_create(user, **data)
        errors = []
        group_individual_id = data.get('group_individual_id')
        group_individual = GroupIndividual.objects.filter(id=group_individual_id).first()

        if not group_individual:
            errors += [_("individual.validation.validate_create_group_and_individual.group_individual_does_not_exist")]

        return errors


class GroupIndividualValidation(BaseModelValidation):
    OBJECT_TYPE = GroupIndividual

    @classmethod
    def validate_create(cls, user, **data):
        errors = [
            *check_if_group_id(data)
        ]
        if errors:
            raise ValidationError(errors)

    @classmethod
    def validate_update(cls, user, **data):
        errors = [
            *check_if_group_id(data),
            *validate_group_task_pending(data)
        ]
        if errors:
            raise ValidationError(errors)


def check_if_group_id(data):
    group_id = data.get('group_id')

    if group_id:
        return []

    return [{"message": _("individual.validation.check_if_group_id")}]


def validate_group_task_pending(data):
    group_id = data.get('group_id')
    content_type_groupindividual = ContentType.objects.get_for_model(GroupIndividual)
    content_type_group = ContentType.objects.get_for_model(Group)
    groupindividual_ids = list(GroupIndividual.objects.filter(group_id=group_id).values_list('id', flat=True))

    # Name the change that blocks, so the officer knows what to chase rather than a group id.
    blocking = Task.objects.filter(
        Q(status=Task.Status.RECEIVED) | Q(status=Task.Status.ACCEPTED),
        Q(entity_type=content_type_groupindividual, entity_id__in=[str(i) for i in groupindividual_ids])
        | Q(entity_type=content_type_group, entity_id=str(group_id)),
    ).select_related('user_created').order_by('date_created').first()

    if blocking:
        submitter = getattr(blocking.user_created, 'username', None) or '?'
        submitted = blocking.date_created.strftime('%Y-%m-%d') if blocking.date_created else '?'
        return [{"message": _("individual.validation.validate_group_task_pending") % {
            'group_id': group_id, 'date': submitted, 'user': submitter,
        }}]
    return []
