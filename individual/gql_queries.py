import graphene
from deduplication.gql_queries import DeduplicationSummaryRowGQLType
import django_filters
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform
from django.contrib.auth.models import AnonymousUser
from graphene_django import DjangoObjectType
import graphene_django_optimizer as gql_optimizer

from core import prefix_filterset, ExtendedConnection
from core.gql_queries import UserGQLType
from individual.apps import IndividualConfig
from individual.models import Individual, IndividualDataSource, Group, GroupIndividual, \
    IndividualDataSourceUpload, IndividualDataUploadRecords, GroupDataSource, PmtConfig, PmtEnrollment, PmtRunProgress, \
    PmtGlobalFormula, TargetingForm
from individual.targeting_forms import can_delete, uploader_name


def _have_permissions(user, permission):
    if isinstance(user, AnonymousUser):
        return False
    if not user.id:
        return False
    return user.has_perms(permission)


def _json_ext_payload(ext):
    """
    API ETL imports can store the Survey Solutions payload either directly in
    json_ext or under json_ext["json_ext"]. Keep GraphQL resolvers compatible
    with both shapes.
    """
    ext = ext or {}
    nested = ext.get("json_ext") or ext.get("jsonExt")

    if isinstance(nested, dict):
        top = {k: v for k, v in ext.items() if k not in ("json_ext", "jsonExt")}
        return {**nested, **top}

    return ext


def _json_ext_raw(ext):
    payload = _json_ext_payload(ext)
    raw = payload.get("raw") or {}
    return raw if isinstance(raw, dict) else {}


def non_consented_marker_q(individual_json_path="json_ext"):
    """
    Match non-interviewed / non-consented households by consent result only.

    Keep this deliberately narrow: this filter is used by the Uninterviewed
    listing and runs on large tables. Do not add raw questionnaire fields here.
    """
    return (
        Q(**{f"{individual_json_path}__consent_res": "2"})
        | Q(**{f"{individual_json_path}__consent_res": "02"})
    )


def non_consented_household_q(group_ref="pk"):
    from django.db.models import Exists, OuterRef
    from individual.models import GroupIndividual

    return Q(Exists(GroupIndividual.objects.filter(
        group_id=OuterRef(group_ref), is_deleted=False, role=GroupIndividual.Role.HEAD,
    ).filter(non_consented_marker_q("individual__json_ext"))))


def pct_enrolled_q(group_ref="pk"):
    from django.db.models import Exists, OuterRef
    from social_protection.models import GroupBeneficiary
    from individual.apps import IndividualConfig

    return Q(Exists(GroupBeneficiary.objects.filter(
        group_id=OuterRef(group_ref),
        is_deleted=False,
        status=IndividualConfig.pct_group_beneficiary_status or "ACTIVE",
        benefit_plan__code=IndividualConfig.pct_benefit_plan_code,
        benefit_plan__is_deleted=False,
    )))


PMT_CLASS_ANNOTATION = "pmt_class_household_text"
HEAD_PREFETCH_ATTR = "head_links"
MEMBERS_PREFETCH_ATTR = "member_links"


def prefetch_group_heads(queryset):
    """
    One query for every rendered group's HEAD instead of one per row.
    resolve_head reads the prefetched list when present.
    """
    from django.db.models import Prefetch

    return queryset.prefetch_related(
        Prefetch(
            "groupindividuals",
            queryset=GroupIndividual.objects.filter(
                role=GroupIndividual.Role.HEAD, is_deleted=False
            ).select_related("individual"),
            to_attr=HEAD_PREFETCH_ATTR,
        ),
        Prefetch(
            "groupindividuals",
            queryset=GroupIndividual.objects.filter(is_deleted=False).only("id", "group_id"),
            to_attr=MEMBERS_PREFETCH_ATTR,
        ),
    )


def annotate_pmt_class(queryset):
    """
    Expose pmt_class_household as text so filters compile to ->> and can use
    idx_individual_group_pmt_class. Filtering the json field directly compiles
    to -> and sequential-scans the table.
    """
    return queryset.annotate(
        **{PMT_CLASS_ANNOTATION: KeyTextTransform("pmt_class_household", "json_ext")}
    )


def filter_by_pmt_class(queryset, pmt_class):
    return annotate_pmt_class(queryset).filter(
        **{PMT_CLASS_ANNOTATION: pmt_class}
    )


def apply_non_consented_filter(queryset, value=True):
    queryset = queryset.annotate(
        consent_res_text=KeyTextTransform("consent_res", "json_ext")
    )
    if value is True:
        return queryset.filter(consent_res_text__in=["2", "02"])
    return queryset.exclude(consent_res_text__in=["2", "02"])


class JsonExtMixin:
    def resolve_json_ext(self, info):
        if _have_permissions(info.context.user, IndividualConfig.gql_individual_search_perms):
            return self.json_ext
        return None


class IndividualFilterSet(django_filters.FilterSet):
    """
    Adds GraphQL filter: isNonConsented (camelCase)

    IMPORTANT:
    - This is ETL-safe: no DB migration required.
    - It relies on json_ext markers. We support several common keys so older/newer payloads still work.
    - Best practice going forward: ETL should set json_ext["is_non_consented"] = true
      (or json_ext["raw"]["is_non_consented"] = true) so this filter always works.
    """

    is_non_consented = django_filters.BooleanFilter(method="filter_is_non_consented")

    def filter_is_non_consented(self, queryset, name, value):
        if value is None:
            return queryset

        if value is True:
            return apply_non_consented_filter(queryset, True)

        # value is False => exclude those marked as non-consented
        return apply_non_consented_filter(queryset, False)

    class Meta:
        model = Individual
        fields = []


class IndividualGQLType(DjangoObjectType):
    uuid = graphene.String(source="uuid")

    # GraphQL camelCase fields for UI
    tf4_no = graphene.String(name="tf4No")
    interview_key = graphene.String(name="interviewKey")
    interview_results_no = graphene.String(name="interviewResultsNo")
    gender = graphene.String()
    phone_number = graphene.String()
    nin = graphene.String()
    prem_number = graphene.String()
    is_head = graphene.Boolean()
    is_hhrep = graphene.Boolean()
    status = graphene.String(description="PCT enrolment status of the member's household")

    class Meta:
        model = Individual
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact", "isnull"],
            "first_name": ["iexact", "istartswith", "icontains"],
            "last_name": ["iexact", "istartswith", "icontains"],
            "dob": ["exact", "lt", "lte", "gt", "gte"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            "location": ["isnull"],
            "location__code": ["exact", "iexact", "istartswith", "icontains"],
            "location__name": ["exact", "iexact", "istartswith", "icontains"],
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        return Individual.get_queryset(queryset, info.context.user)

    def resolve_tf4_no(self, info):
        # NOTE: here "self" is the Django model instance (Individual)
        if not _have_permissions(info.context.user, IndividualConfig.gql_individual_search_perms):
            return None

        ext = getattr(self, "json_ext", None) or {}
        raw = _json_ext_raw(ext)

        v = raw.get("TF4_NO") or raw.get("tf4_no")
        return str(v) if v is not None else None

    def resolve_interview_key(self, info):
        """
        Prefer the explicit interview key fields first.
        Some datasets also carry external_id, but that can be a different
        identifier (for example P3-based codes) and should be a fallback only.
        """
        if not _have_permissions(info.context.user, IndividualConfig.gql_individual_search_perms):
            return None

        ext = getattr(self, "json_ext", None) or {}
        payload = _json_ext_payload(ext)
        raw = _json_ext_raw(ext)

        v = (
            ext.get("interview_key")
            or ext.get("interviewKey")
            or ext.get("INTERVIEW_KEY")
            or payload.get("interview_key")
            or payload.get("interviewKey")
            or payload.get("INTERVIEW_KEY")
            or raw.get("interview_key")
            or raw.get("interviewKey")
            or raw.get("INTERVIEW_KEY")
            or ext.get("external_id")
            or ext.get("externalId")
            or payload.get("external_id")
            or payload.get("externalId")
            or raw.get("external_id")
            or raw.get("externalId")
        )

        return str(v) if v is not None else None

    def resolve_interview_results_no(self, info):
        if not _have_permissions(info.context.user, IndividualConfig.gql_individual_search_perms):
            return None

        ext = getattr(self, "json_ext", None) or {}
        payload = _json_ext_payload(ext)
        raw = _json_ext_raw(ext)

        v = (
            raw.get("interview_resultsNo")
            or raw.get("interview_results_no")
            or raw.get("interview_results")
            or raw.get("INTERVIEW_RESULTSNO")
            or raw.get("INTERVIEW_RESULTS_NO")
            or raw.get("INTERVIEW_RESULTS")
            or payload.get("interview_resultsNo")
            or payload.get("interview_results_no")
            or payload.get("interview_results")
            or ext.get("interview_resultsNo")
            or ext.get("interview_results_no")
            or ext.get("interview_results")
        )

        return str(v).strip().zfill(2) if v not in (None, "") else None

    def _member_value(self, info, *keys):
        if not _have_permissions(info.context.user, IndividualConfig.gql_individual_search_perms):
            return None
        ext = getattr(self, "json_ext", None) or {}
        for source in (ext, _json_ext_payload(ext), _json_ext_raw(ext)):
            for key in keys:
                v = source.get(key)
                if v not in (None, ""):
                    return str(v).strip()
        return None

    def _household_link(self):
        if not hasattr(self, "_household_link_cache"):
            self._household_link_cache = (
                GroupIndividual.objects.filter(individual_id=self.id, is_deleted=False, group__is_deleted=False)
                .select_related("group").first()
            )
        return self._household_link_cache

    def resolve_gender(self, info):
        v = IndividualGQLType._member_value(self, info, "gender", "sex")
        return {"1": "Male", "2": "Female", "M": "Male", "F": "Female"}.get((v or "").upper(), v)

    def resolve_phone_number(self, info):
        return IndividualGQLType._member_value(self, info, "phone", "phone_number", "hh_mb_phone_No", "phone_no_oz", "phone_no2")

    def resolve_nin(self, info):
        return IndividualGQLType._member_value(self, info, "nin", "NIN", "Id_NIN")

    def resolve_prem_number(self, info):
        return IndividualGQLType._member_value(self, info, "premno", "prem_number", "prem_no", "PREMNO")

    def resolve_is_head(self, info):
        link = IndividualGQLType._household_link(self)
        return bool(link and link.role == GroupIndividual.Role.HEAD)

    def resolve_is_hhrep(self, info):
        link = IndividualGQLType._household_link(self)
        return bool(link and link.recipient_type == GroupIndividual.RecipientType.PRIMARY)

    def resolve_status(self, info):
        link = IndividualGQLType._household_link(self)
        if not link:
            return None
        from social_protection.models import GroupBeneficiary

        beneficiary = GroupBeneficiary.objects.filter(
            group_id=link.group_id, is_deleted=False,
            benefit_plan__code=IndividualConfig.pct_benefit_plan_code, benefit_plan__is_deleted=False,
        ).only("status").first()
        return beneficiary.status if beneficiary else "NOT_ENROLLED"

    @classmethod
    def get_queryset(cls, queryset, info):
        return Individual.get_queryset(queryset, info.context.user)


class IndividualHistoryGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    user_updated = graphene.Field(UserGQLType)

    def resolve_user_updated(self, info):
        return self.user_updated

    class Meta:
        model = Individual.history.model
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "first_name": ["iexact", "istartswith", "icontains"],
            "last_name": ["iexact", "istartswith", "icontains"],
            "dob": ["exact", "lt", "lte", "gt", "gte"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            **prefix_filterset("user_updated__", UserGQLType._meta.filter_fields),
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        accessible_individual_query = Individual.get_queryset(None, info.context.user)
        accessible_individuals = gql_optimizer.query(accessible_individual_query, info)
        accessible_uuids = set(accessible_individuals.values_list('uuid', flat=True))
        return queryset.filter(id__in=accessible_uuids)


class IndividualDataSourceUploadGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')

    class Meta:
        model = IndividualDataSourceUpload
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "status": ["iexact", "istartswith", "icontains"],
            "source_type": ["iexact", "istartswith", "icontains"],
            "source_name": ["iexact", "istartswith", "icontains"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
        }
        connection_class = ExtendedConnection


class IndividualDataSourceGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')

    class Meta:
        model = IndividualDataSource
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact", "isnull"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            **prefix_filterset("individual__", IndividualGQLType._meta.filter_fields),
            **prefix_filterset("upload__", IndividualDataSourceUploadGQLType._meta.filter_fields),
        }
        connection_class = ExtendedConnection


class GroupGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    head = graphene.Field(IndividualGQLType)
    pmt_score_household = graphene.Float(name="pmtScoreHousehold")
    pmt_class_household = graphene.String(name="pmtClassHousehold")
    member_count = graphene.Int(description="Active (not deleted) members of the household")

    def resolve_member_count(self, info):
        prefetched = getattr(self, MEMBERS_PREFETCH_ATTR, None)
        if prefetched is not None:
            return len(prefetched)
        return GroupIndividual.objects.filter(group_id=self.id, is_deleted=False).count()

    def resolve_head(self, info):
        """
        IMPORTANT:
        Do not enforce consent business rules here.
        - resolve_group(...) decides which groups appear on the normal Group page
        - the Non-Consented page uses its own dedicated fetch/query path
        - this resolver should only return the HEAD for groups already returned
        """
        prefetched = getattr(self, HEAD_PREFETCH_ATTR, None)
        if prefetched is not None:
            return prefetched[0].individual if prefetched else None
        return Individual.objects.filter(
            groupindividuals__group__id=self.id,
            groupindividuals__role=GroupIndividual.Role.HEAD,
            groupindividuals__is_deleted=False,
        ).first()

    def resolve_pmt_score_household(self, info):
        ext = getattr(self, "json_ext", None) or {}
        value = ext.get("pmt_score_household")
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def resolve_pmt_class_household(self, info):
        ext = getattr(self, "json_ext", None) or {}
        value = ext.get("pmt_class_household")
        return str(value) if value is not None else None

    class Meta:
        model = Group
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact", "isnull"],
            "code": ["iexact", "istartswith", "icontains"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            "location": ["isnull"],
            "location__code": ["exact", "iexact", "istartswith", "icontains"],
            "location__name": ["exact", "iexact", "istartswith", "icontains"],
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        return Group.get_queryset(queryset, info.context.user)


class GroupHistoryGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    user_updated = graphene.Field(UserGQLType)
    head = graphene.Field(IndividualGQLType)

    def resolve_head(self, info):
        """
        Keep history head resolution simple for the same reason as GroupGQLType:
        do not apply page-level business filters here.
        """
        return Individual.objects.filter(
            groupindividuals__group__id=self.id,
            groupindividuals__role=GroupIndividual.Role.HEAD,
            groupindividuals__is_deleted=False,
        ).first()

    def resolve_user_updated(self, info):
        return self.user_updated

    class Meta:
        model = Group.history.model
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            **prefix_filterset("user_updated__", UserGQLType._meta.filter_fields),
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        accessible_group_query = Group.get_queryset(None, info.context.user)
        accessible_groups = gql_optimizer.query(accessible_group_query, info)
        accessible_uuids = set(accessible_groups.values_list('uuid', flat=True))
        return queryset.filter(id__in=accessible_uuids)


class GroupIndividualGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')

    class Meta:
        model = GroupIndividual
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "role": ["exact", "iexact", "istartswith", "icontains"],
            "recipient_type": ["exact", "iexact", "istartswith", "icontains"],
            "is_active": ["exact"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            **prefix_filterset("individual__", IndividualGQLType._meta.filter_fields),
            **prefix_filterset("group__", GroupGQLType._meta.filter_fields),
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        return GroupIndividual.get_queryset(queryset, info.context.user)


class GroupIndividualHistoryGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    user_updated = graphene.Field(UserGQLType)

    def resolve_user_updated(self, info):
        return self.user_updated

    class Meta:
        model = GroupIndividual.history.model
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "role": ["exact", "iexact", "istartswith", "icontains"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            **prefix_filterset("individual__", IndividualGQLType._meta.filter_fields),
            **prefix_filterset("group__", GroupGQLType._meta.filter_fields),
            **prefix_filterset("user_updated__", UserGQLType._meta.filter_fields),
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        accessible_group_query = Group.get_queryset(None, info.context.user)
        accessible_groups = gql_optimizer.query(accessible_group_query, info)
        accessible_uuids = set(accessible_groups.values_list('uuid', flat=True))
        return queryset.filter(group__id__in=accessible_uuids)


class IndividualDataUploadQGLType(DjangoObjectType, JsonExtMixin):
    uuid = graphene.String(source='uuid')

    class Meta:
        model = IndividualDataUploadRecords
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            "workflow": ["exact", "iexact", "startswith", "istartswith", "contains", "icontains"],
            **prefix_filterset("data_upload__", IndividualDataSourceUploadGQLType._meta.filter_fields),
        }
        connection_class = ExtendedConnection


class GroupDataSourceGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')

    class Meta:
        model = GroupDataSource
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact", "isnull"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            **prefix_filterset("group__", GroupGQLType._meta.filter_fields),
            **prefix_filterset("upload__", IndividualDataSourceUploadGQLType._meta.filter_fields),
        }
        connection_class = ExtendedConnection


class IndividualSummaryEnrollmentGQLType(graphene.ObjectType):
    number_of_selected_individuals = graphene.String()
    total_number_of_individuals = graphene.String()
    number_of_individuals_not_assigned_to_programme = graphene.String()
    number_of_individuals_assigned_to_programme = graphene.String()
    number_of_individuals_assigned_to_selected_programme = graphene.String()
    number_of_individuals_to_upload = graphene.String()


class GroupSummaryEnrollmentGQLType(graphene.ObjectType):
    number_of_selected_groups = graphene.String()
    total_number_of_groups = graphene.String()
    number_of_groups_not_assigned_to_programme = graphene.String()
    number_of_groups_assigned_to_programme = graphene.String()
    number_of_groups_assigned_to_selected_programme = graphene.String()
    number_of_groups_to_upload = graphene.String()


class GlobalSchemaType(graphene.ObjectType):
    schema = graphene.JSONString()


class HouseholdPmtResultType(graphene.ObjectType):
    """Result type for household PMT data."""
    group_uuid = graphene.String()
    group_code = graphene.String()
    head_uuid = graphene.String()
    head_name = graphene.String()
    pmt_score = graphene.Float()
    pmt_class = graphene.String()
    number_of_members = graphene.Int()
    location_code = graphene.String()
    location_name = graphene.String()


class HouseholdPmtResultConnection(graphene.relay.Connection):
    """Connection type for paginated household PMT results."""
    total_count = graphene.Int()

    class Meta:
        node = HouseholdPmtResultType


class HouseholdPmtResultsType(graphene.ObjectType):
    """Result type for household PMT query with pagination info."""
    households = graphene.List(HouseholdPmtResultType)
    total_count = graphene.Int()
    has_next = graphene.Boolean()
    has_previous = graphene.Boolean()
    offset = graphene.Int()
    limit = graphene.Int()


class PmtConfigGQLType(DjangoObjectType):
    """GraphQL type for PMT Configuration."""
    uuid = graphene.String(source='uuid')
    location_uuid = graphene.String(source='location.uuid')
    location_name = graphene.String(source='location.name')

    class Meta:
        model = PmtConfig
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "location__id": ["exact"],
            "location__name": ["icontains"],
            "pmt_cutoff": ["exact", "lt", "lte", "gt", "gte"],
            "is_active": ["exact"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        return PmtConfig.get_queryset(queryset, info.context.user)


class PmtConfigConnection(graphene.relay.Connection):
    """Connection type for paginated PMT configuration results with relay cursor pagination."""
    total_count = graphene.Int(description="Total number of PMT configurations")

    class Meta:
        node = PmtConfigGQLType


class PmtRunHistoryGQLType(DjangoObjectType):
    user_updated = graphene.Field(UserGQLType)
    district_name = graphene.String()

    def resolve_user_updated(self, info):
        return self.user

    def resolve_district_name(self, info):
        return getattr(self, "district_name", None)

    class Meta:
        model = PmtRunProgress
        interfaces = (graphene.relay.Node,)
        exclude = ("user",)
        filter_fields = {
            "district_code": ["exact", "icontains"],
            "operation": ["exact"],
            "status": ["exact"],
            "started_at": ["exact", "lt", "lte", "gt", "gte"],
            **prefix_filterset("user__", UserGQLType._meta.filter_fields),
        }
        connection_class = ExtendedConnection


class PmtGlobalFormulaHistoryGQLType(DjangoObjectType):
    user_updated = graphene.Field(UserGQLType)

    def resolve_user_updated(self, info):
        return self.user_updated

    class Meta:
        model = PmtGlobalFormula.history.model
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
            "is_deleted": ["exact"],
            "version": ["exact"],
            **prefix_filterset("user_updated__", UserGQLType._meta.filter_fields),
        }
        connection_class = ExtendedConnection


class PmtGlobalFormulaGQLType(graphene.ObjectType):
    """
    The single, system-wide PMT formula (coefficients + cutoff). Edited through
    the maker-checker flow, so ``has_pending_task`` tells the UI when an approval
    is in flight and the form should be locked.
    """
    id = graphene.String()
    is_active = graphene.Boolean()
    formula = graphene.types.json.JSONString()
    version = graphene.Int()
    date_updated = graphene.DateTime()
    updated_by = graphene.String()
    has_pending_task = graphene.Boolean()


class PmtEnrollmentGQLType(DjangoObjectType):
    """GraphQL type for PMT Enrollment."""
    uuid = graphene.String(source='uuid')
    group_uuid = graphene.String(source='group.uuid')
    group_code = graphene.String(source='group.code')
    head_name = graphene.String()

    def resolve_head_name(self, info):
        """Get the head individual's name for this group."""
        try:
            head = self.group.groupindividuals_set.filter(
                role='HEAD',
                is_deleted=False
            ).first()
            if head and head.individual:
                return f"{head.individual.first_name} {head.individual.last_name}"
        except Exception:
            pass
        return None

    class Meta:
        model = PmtEnrollment
        interfaces = (graphene.relay.Node,)
        filter_fields = {
            "id": ["exact"],
            "group__id": ["exact"],
            "group__code": ["icontains"],
            "pmt_class": ["exact"],
            "pmt_score": ["exact", "lt", "lte", "gt", "gte"],
            "status": ["exact"],
            "enrollment_date": ["exact", "lt", "lte", "gt", "gte"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        return PmtEnrollment.get_queryset(queryset, info.context.user)


class PmtEnrollmentConnection(graphene.relay.Connection):
    """Connection type for paginated PMT enrollment results with relay cursor pagination."""
    total_count = graphene.Int(description="Total number of PMT enrollments")

    class Meta:
        node = PmtEnrollmentGQLType


# Custom types for PMT Audit Summary (PMT Configuration Page)
class PmtDistrictSummaryType(graphene.ObjectType):
    """District summary data for PMT audit/configuration view."""
    district_code = graphene.String()
    district_name = graphene.String()
    pmt_cutoff = graphene.Float()
    cutoff_source = graphene.String(description="RUN (rerun/adjustment) or FORMULA (global formula at import)")
    pmt_date = graphene.DateTime()
    poor_count = graphene.Int()
    non_poor_count = graphene.Int()
    previous_cutoff = graphene.Float(description="Cutoff before the PAA's last change")
    old_eligible_count = graphene.Int(description="Households eligible at previous_cutoff")


class PmtCutoffForTargetType(graphene.ObjectType):
    target = graphene.Int()
    cutoff = graphene.Float()
    eligible_at_cutoff = graphene.Int()
    lower_cutoff = graphene.Float()
    eligible_at_lower_cutoff = graphene.Int()
    current_eligible = graphene.Int()
    scored_households = graphene.Int()
    unscored_households = graphene.Int()
    target_reachable = graphene.Boolean()
    error = graphene.String()


class PmtCutoffPaaPreviewRowType(graphene.ObjectType):
    district_code = graphene.String()
    district_name = graphene.String()
    previous_cutoff = graphene.Float()
    previous_eligible = graphene.Int()
    new_cutoff = graphene.Float()
    new_eligible = graphene.Int()


class PmtCutoffPaaPreviewType(graphene.ObjectType):
    items = graphene.List(PmtCutoffPaaPreviewRowType)
    total_count = graphene.Int()


class PmtAuditSummaryResultType(graphene.ObjectType):
    """PMT Audit Summary result with pagination."""
    districts = graphene.List(PmtDistrictSummaryType)
    total_count = graphene.Int()
    has_next = graphene.Boolean()
    has_previous = graphene.Boolean()
    offset = graphene.Int()
    limit = graphene.Int()


# Custom types for PMT Enrollment List (PMT Enrollment Page)
class PmtHouseholdEnrollmentType(graphene.ObjectType):
    """Household enrollment data for PMT enrollment list view."""
    group_uuid = graphene.String()
    group_code = graphene.String()
    hh_rep = graphene.String()
    head_uuid = graphene.String()
    head_name = graphene.String()
    pmt_score = graphene.Float()
    pmt_class = graphene.String()
    number_of_members = graphene.Int()
    location_code = graphene.String()
    location_name = graphene.String()
    village_name = graphene.String()
    ward_name = graphene.String()
    district_name = graphene.String()


class PmtEnrollmentResultType(graphene.ObjectType):
    """PMT Enrollment list result with pagination."""
    households = graphene.List(PmtHouseholdEnrollmentType)
    total_count = graphene.Int()
    has_next = graphene.Boolean()
    has_previous = graphene.Boolean()
    offset = graphene.Int()
    limit = graphene.Int()


# Progress tracking type for PMT Rerun
class PmtRunProgressType(graphene.ObjectType):
    """Progress tracking for PMT rerun operations."""
    mutation_id = graphene.UUID()
    status = graphene.String()
    district_code = graphene.String()
    total_groups = graphene.Int()
    processed_groups = graphene.Int()
    total_individuals = graphene.Int()
    processed_individuals = graphene.Int()
    poor_groups_found = graphene.Int()
    enrollments_created = graphene.Int()
    percentage_complete = graphene.Int()
    status_message = graphene.String()
    errors = graphene.List(graphene.String)
    started_at = graphene.DateTime()
    completed_at = graphene.DateTime()


class IndividualDeduplicationSummaryGQLType(graphene.ObjectType):
    rows = graphene.List(DeduplicationSummaryRowGQLType)
    total = graphene.Int()
    limit = graphene.Int()


class TargetingFormGQLType(DjangoObjectType):
    uuid = graphene.String(source='uuid')
    uploaded_by = graphene.String()
    can_delete = graphene.Boolean()

    def resolve_uploaded_by(self, info):
        return uploader_name(self)

    def resolve_can_delete(self, info):
        return can_delete(info.context.user, self)

    class Meta:
        model = TargetingForm
        interfaces = (graphene.relay.Node,)
        fields = ('id', 'location', 'form_type', 'file_name', 'size', 'note', 'date_created')
        filter_fields = {
            "form_type": ["exact"],
            "date_created": ["gte", "lte"],
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        user = info.context.user
        if not _have_permissions(user, IndividualConfig.gql_targeting_form_search_perms):
            return queryset.none()
        return TargetingForm.get_queryset(queryset, user).filter(is_deleted=False)
