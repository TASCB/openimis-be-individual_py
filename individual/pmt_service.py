"""
PMT Service

Reuses PMT calculation from api_etl module and provides business logic
specific to the individual module (database operations, transactions, permissions).

This service handles:
- Querying households with PMT data
- Recalculating PMT scores with new cutoffs
- Persisting PMT results to Individual and Group models
- Managing PMT Configuration (CRUD operations)
- Managing PMT Enrollment with auto-enrollment workflow
"""

import json
import logging
import time
from datetime import datetime
from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError
from django.db.models import Case, CharField, Count, F, FloatField, IntegerField, Max, Prefetch, Q, Value, When
from django.db.models.functions import Cast
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone

from core.services import BaseService
from core.signals import register_service_signal
from individual.apps import IndividualConfig
from individual.models import Individual, Group, GroupIndividual, PmtConfig, PmtEnrollment, PmtGlobalFormula
from individual.gql_queries import filter_by_pmt_class, non_consented_household_q
from individual.validation import PmtGlobalFormulaValidation
from location.models import LocationManager
from tasks_management.services import UpdateCheckerLogicServiceMixin

logger = logging.getLogger(__name__)


def _location_names_by_type(location):
    names, keys = {}, {"V": "village_name", "W": "ward_name", "D": "district_name"}
    node = location
    for depth in range(3):
        if node is None:
            break
        if node.type in keys:
            names[keys[node.type]] = node.name
        node = node.parent if depth < 2 else None
    return names


def _as_number(value):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


class PmtService(BaseService):
    """
    Service for managing PMT (Poverty Management Tool) operations.
    Reuses PMT algorithm from api_etl module.
    Handles database operations and row-level security.
    """

    def __init__(self, user):
        super().__init__(user)
        self._init_pmt_functions()

    def _init_pmt_functions(self):
        """
        Initialize PMT functions from api_etl.
        Gracefully handles if api_etl is not available.

        Note: We import compute_household_pmt_score (reusable algorithm),
        but NOT classify_pmt, because api_etl's classify_pmt uses global config cutoff,
        while our rerun feature needs dynamic cutoff as parameter.
        So we implement _classify_pmt locally.
        """
        try:
            from api_etl.workflows.pmt import compute_household_pmt_score, get_active_coeffs
            self.compute_household_pmt_score = compute_household_pmt_score
            self.get_active_coeffs = get_active_coeffs
            self.pmt_available = True
        except ImportError as e:
            logger.warning(f"api_etl module not available for PMT calculation: {e}")
            self.pmt_available = False

    @staticmethod
    def _classify_pmt(score, cutoff):
        """
        Classify household as POOR or NON_POOR based on PMT score and cutoff.

        This is NOT imported from api_etl because api_etl's classify_pmt uses
        the configured global cutoff, while PMT rerun needs a dynamic cutoff.

        Args:
            score: float PMT score
            cutoff: float Cutoff threshold

        Returns:
            str: "POOR" if score <= cutoff, "NON_POOR" otherwise, or None if invalid
        """
        if score is None or cutoff is None:
            return None
        try:
            s = float(score)
            c = float(cutoff)
            return "POOR" if s <= c else "NON_POOR"
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _apply_location_filter(queryset, district_code=None, region_code=None):
        code = district_code or region_code
        if not code:
            return queryset
        return queryset.filter(location_id__in=PmtService._location_and_descendant_ids(code))

    @staticmethod
    def _location_and_descendant_ids(code):
        from location.models import Location

        return PmtService._descendant_location_ids(
            Location.objects.filter(code=code, validity_to__isnull=True).values_list("id", flat=True)
        )

    @staticmethod
    def _descendant_location_ids(root_ids):
        from location.models import Location

        level = set(root_ids)
        ids = set(level)
        while level:
            level = set(
                Location.objects.filter(parent_id__in=level, validity_to__isnull=True).values_list("id", flat=True)
            ) - ids
            ids |= level
        return list(ids)

    def get_households_with_pmt(self, district_code=None, region_code=None, offset=0, limit=10,
                                 search_text=None, pmt_class=None, pmt_cutoff=None):
        """
        Fetch households (groups) with PMT data for a district/region.

        Args:
            district_code: District code to filter by
            region_code: Region code to filter by
            offset: Pagination offset
            limit: Page size
            search_text: Search by group code or head name
            pmt_class: Filter by "POOR" or "NON_POOR"
            pmt_cutoff: PMT cutoff used for classification (informational, stored in group.json_ext)

        Returns:
            dict with households list and metadata (total_count, has_next, has_previous)
        """
        queryset = Group.get_queryset(Group.objects.filter(is_deleted=False), self.user)
        queryset = queryset.alias(
            pmt_class_key=KeyTextTransform("pmt_class_household", "json_ext"),
        ).filter(pmt_class_key__isnull=False)

        queryset = self._apply_location_filter(
            queryset,
            district_code=district_code,
            region_code=region_code,
        )

        # Filter by PMT class if provided
        if pmt_class in ["POOR", "NON_POOR"]:
            queryset = filter_by_pmt_class(queryset, pmt_class)

        # Search by group code or head name
        if search_text:
            queryset = queryset.filter(
                Q(code__icontains=search_text) |
                Q(json_ext__head__icontains=search_text)
            )

        # Get total count before pagination
        total_count = queryset.count()

        page_ids = list(
            queryset.order_by("-date_updated", "-id").values_list("id", flat=True)[offset:offset + limit]
        )
        members_prefetch = Prefetch(
            "groupindividuals",
            queryset=GroupIndividual.objects.filter(is_deleted=False, individual__is_deleted=False)
            .annotate(
                hhrep_code=KeyTextTransform("hhrep", "individual__json_ext"),
                role_code=KeyTextTransform("individual_role_code", "individual__json_ext"),
            )
            .select_related("individual")
            .only("id", "group_id", "role", "individual__id", "individual__first_name", "individual__last_name"),
        )
        rows = (
            Group.objects.filter(id__in=page_ids)
            .annotate(
                pmt_score_value=KeyTextTransform("pmt_score_household", "json_ext"),
                pmt_class_value=KeyTextTransform("pmt_class_household", "json_ext"),
            )
            .select_related("location__parent__parent")
            .only(
                "id", "code",
                "location__id", "location__code", "location__name", "location__type",
                "location__parent__id", "location__parent__name", "location__parent__type",
                "location__parent__parent__id", "location__parent__parent__name", "location__parent__parent__type",
            )
            .prefetch_related(members_prefetch)
        )
        by_id = {group.id: group for group in rows}
        groups = [by_id[group_id] for group_id in page_ids if group_id in by_id]

        households = []
        for group in groups:
            links = list(group.groupindividuals.all())
            head_link = next((link for link in links if link.role == GroupIndividual.Role.HEAD), None)
            hhrep_code = next((str(link.hhrep_code).strip() for link in links if link.hhrep_code), None)
            rep_link = next(
                (link for link in links if hhrep_code and str(link.role_code or "").strip() == hhrep_code), None
            )
            name = lambda link: f"{link.individual.first_name} {link.individual.last_name}" if link else None
            households.append({
                "group_uuid": str(group.id),
                "group_code": group.code,
                "hh_rep": name(rep_link),
                "head_uuid": str(head_link.individual.id) if head_link else None,
                "head_name": name(head_link),
                "pmt_score": _as_number(group.pmt_score_value),
                "pmt_class": group.pmt_class_value,
                "number_of_members": len(links),
                "location_code": group.location.code if group.location else None,
                "location_name": group.location.name if group.location else None,
                **_location_names_by_type(group.location),
            })

        return {
            "households": households,
            "total_count": total_count,
            "has_next": (offset + limit) < total_count,
            "has_previous": offset > 0,
            "offset": offset,
            "limit": limit,
        }

    def _base_groups_with_pmt(self, district_code=None, region_code=None):
        queryset = Group.get_queryset(
            Group.objects.filter(is_deleted=False)
            .annotate(pmt_class_text=KeyTextTransform("pmt_class_household", "json_ext"))
            .filter(pmt_class_text__isnull=False),
            self.user,
        )
        return self._apply_location_filter(
            queryset,
            district_code=district_code,
            region_code=region_code,
        )

    @staticmethod
    def _annotate_district_fields(queryset):
        return queryset.annotate(
            district_id=Case(
                When(location__type='D', then=F('location_id')),
                When(location__parent__type='D', then=F('location__parent_id')),
                When(location__parent__parent__type='D', then=F('location__parent__parent_id')),
                default=Value(None),
                output_field=IntegerField(),
            ),
            district_code=Case(
                When(location__type='D', then=F('location__code')),
                When(location__parent__type='D', then=F('location__parent__code')),
                When(location__parent__parent__type='D', then=F('location__parent__parent__code')),
                default=Value(None),
                output_field=CharField(),
            ),
            district_name=Case(
                When(location__type='D', then=F('location__name')),
                When(location__parent__type='D', then=F('location__parent__name')),
                When(location__parent__parent__type='D', then=F('location__parent__parent__name')),
                default=Value(None),
                output_field=CharField(),
            ),
        )

    # ================================
    # - Keep pagination + return shape unchanged
    # ================================

    def get_pmt_audit_summary(self, district_code=None, region_code=None, offset=0, limit=10):
        """
        Audit summary - returns ONLY districts that have been rerun with PMT data.
        Shows most recently rerun districts first.

        Key Filter: Only returns districts with at least one group containing PMT data
        (i.e., where json_ext__pmt_class_household is set to POOR or NON_POOR)

        Args:
            district_code: If provided, returns only that specific district (if it has PMT data)
            region_code: If provided, filters districts to that region
            offset: Pagination offset
            limit: Pagination limit

        Returns:
            dict with districts list (sorted by recency), pagination info, and total count
        """
        try:
            from django.core.cache import cache

            # (5) Short per-user TTL cache. The audit summary doesn't need to be
            # live - reruns dispatch async via Celery and the next refresh after
            # this TTL expires picks up new counts.
            from individual.models import PmtRunProgress
            user_id = getattr(self.user, "id", None) or "anon"
            last_run = (PmtRunProgress.objects.filter(status=PmtRunProgress.Status.COMPLETED)
                        .order_by("-completed_at").values_list("completed_at", flat=True).first())
            cache_key = (
                f"pmt_audit_summary:v4:{last_run.timestamp() if last_run else 0}:{user_id}:"
                f"{district_code or ''}:{region_code or ''}:{offset}:{limit}"
            )
            cached = cache.get(cache_key)
            if cached is not None:
                return cached

            base_queryset = self._annotate_district_fields(
                self._base_groups_with_pmt(district_code=district_code, region_code=region_code)
            ).exclude(district_id__isnull=True)

            summary_queryset = (
                base_queryset
                .values("district_id", "district_code", "district_name")
                .annotate(
                    latest_update=Max("date_updated"),
                    poor_count=Count("id", filter=Q(json_ext__pmt_class_household="POOR")),
                    non_poor_count=Count("id", filter=Q(json_ext__pmt_class_household="NON_POOR")),
                )
                .order_by("-latest_update", "district_name")
            )

            all_rows = list(summary_queryset)
            total_count = len(all_rows)
            rows = all_rows[offset:offset + limit]
            district_ids = [row["district_id"] for row in rows if row.get("district_id") is not None]
            page_queryset = base_queryset.filter(
                district_id__in=district_ids,
                location_id__in=self._descendant_location_ids(district_ids),
            )

            latest_cutoff_by_district = {}
            previous_cutoff_by_district = {}
            if district_ids:
                # (3) Postgres DISTINCT ON (district_id) returns one row per
                # district (the most recently updated one), instead of every
                # group in the page's districts.
                cutoff_rows = (
                    page_queryset
                    .exclude(json_ext__pmt_cutoff_used__isnull=True)
                    .annotate(
                        pmt_cutoff_text=KeyTextTransform("pmt_cutoff_used", "json_ext"),
                        pmt_previous_text=KeyTextTransform("pmt_cutoff_previous", "json_ext"),
                    )
                    .order_by("district_id", "-date_updated")
                    .distinct("district_id")
                    .values("district_id", "pmt_cutoff_text", "pmt_previous_text")
                )

                for cutoff_row in cutoff_rows:
                    latest_cutoff_by_district[cutoff_row["district_id"]] = (
                        cutoff_row["pmt_cutoff_text"]
                    )
                    previous_cutoff_by_district[cutoff_row["district_id"]] = (
                        _as_number(cutoff_row["pmt_previous_text"])
                    )

            last_run_by_district = {}
            district_codes = [row["district_code"] for row in rows if row.get("district_code")]
            if district_codes:
                from individual.models import PmtRunProgress
                last_run_by_district = dict(
                    PmtRunProgress.objects
                    .filter(district_code__in=district_codes, status=PmtRunProgress.Status.COMPLETED)
                    .values("district_code")
                    .annotate(last=Max("completed_at"))
                    .values_list("district_code", "last")
                )

            formula_history = self._formula_cutoff_history()
            current_by_district = {d: _as_number(c) for d, c in latest_cutoff_by_district.items()}
            run_previous = self._previous_cutoff_from_runs(district_ids, current_by_district)
            previous_by_district = {}
            for row in rows:
                previous = previous_cutoff_by_district.get(row.get("district_id"))
                if previous is None:
                    previous = run_previous.get(row.get("district_id"))
                if previous is None:
                    previous = self._formula_cutoff_at(row.get("latest_update"), formula_history)
                previous_by_district[row["district_id"]] = previous
            old_eligible_by_district = self._eligible_at_cutoffs(page_queryset, previous_by_district)

            districts_data = []
            for row in rows:
                pmt_cutoff_used = _as_number(latest_cutoff_by_district.get(row.get("district_id")))
                pmt_date = last_run_by_district.get(row.get("district_code")) or row.get("latest_update")
                cutoff_source = "RUN"
                if pmt_cutoff_used is None:
                    pmt_cutoff_used = self._formula_cutoff_at(row.get("latest_update"), formula_history)
                    cutoff_source = "FORMULA"

                districts_data.append({
                    "district_code": row.get("district_code"),
                    "district_name": row.get("district_name"),
                    "pmt_cutoff": pmt_cutoff_used,
                    "cutoff_source": cutoff_source,
                    "pmt_date": pmt_date,
                    "poor_count": row.get("poor_count", 0) or 0,
                    "non_poor_count": row.get("non_poor_count", 0) or 0,
                    "previous_cutoff": previous_by_district.get(row.get("district_id")),
                    "old_eligible_count": old_eligible_by_district.get(row.get("district_id"), 0),
                })

            result = {
                "districts": districts_data,
                "total_count": total_count,
                "has_next": (offset + limit) < total_count,
                "has_previous": offset > 0,
                "offset": offset,
                "limit": limit,
            }
            cache.set(cache_key, result, 60)
            return result

        except Exception as e:
            logger.error(f"Error in get_pmt_audit_summary: {str(e)}", exc_info=True)
            return {
                "districts": [],
                "total_count": 0,
                "has_next": False,
                "has_previous": False,
                "offset": offset,
                "limit": limit,
            }

    @staticmethod
    def _remember_previous_cutoff(json_ext, new_cutoff):
        current = _as_number(json_ext.get("pmt_cutoff_used"))
        if current is not None and current != float(new_cutoff):
            json_ext["pmt_cutoff_previous"] = current

    @staticmethod
    def _formula_cutoff_history():
        return [
            (history_date, _as_number((formula or {}).get("cutoff")))
            for history_date, formula in PmtGlobalFormula.history
            .filter(is_active=True, is_deleted=False)
            .order_by("history_date")
            .values_list("history_date", "formula")
        ]

    @staticmethod
    def _formula_cutoff_at(when, history):
        if not history:
            return None
        cutoff = history[0][1]
        for effective_from, version_cutoff in history:
            if when is not None and effective_from > when:
                break
            cutoff = version_cutoff
        return cutoff

    @classmethod
    def _with_numeric_score(cls, queryset):
        return (
            queryset
            .annotate(score_text=KeyTextTransform("pmt_score_household", "json_ext"))
            .annotate(score_num=Case(
                When(score_text__regex=cls._NUMERIC_SCORE, then=Cast("score_text", FloatField())),
                default=Value(None), output_field=FloatField(),
            ))
        )

    def cutoff_for_target(self, target, district_code=None, region_code=None):
        target = int(target or 0)
        if target <= 0:
            return {"error": "Enter a number of households greater than 0"}
        households = self._apply_location_filter(
            Group.get_queryset(Group.objects.filter(is_deleted=False), self.user),
            district_code=district_code, region_code=region_code,
        )
        scored = self._with_numeric_score(households)
        totals = scored.aggregate(
            households=Count("id"),
            scored=Count("id", filter=Q(score_num__isnull=False)),
            current=Count("id", filter=Q(json_ext__pmt_class_household="POOR")),
            max_score=Max("score_num"),
        )
        result = {
            "target": target,
            "scored_households": totals["scored"],
            "unscored_households": totals["households"] - totals["scored"],
            "current_eligible": totals["current"],
            "target_reachable": target <= totals["scored"],
        }
        if not totals["scored"]:
            return {**result, "error": "No household in this scope has a PMT score"}

        ranked = scored.filter(score_num__isnull=False).order_by("score_num")
        if target >= totals["scored"]:
            cutoff = totals["max_score"]
        else:
            cutoff = ranked.values_list("score_num", flat=True)[target - 1]
        around = ranked.aggregate(
            at_cutoff=Count("id", filter=Q(score_num__lte=cutoff)),
            below=Count("id", filter=Q(score_num__lt=cutoff)),
            lower_cutoff=Max("score_num", filter=Q(score_num__lt=cutoff)),
        )
        return {
            **result,
            "cutoff": cutoff,
            "eligible_at_cutoff": around["at_cutoff"],
            "lower_cutoff": around["lower_cutoff"],
            "eligible_at_lower_cutoff": around["below"] if around["lower_cutoff"] is not None else None,
        }

    def paa_preview_for_cutoff(self, cutoff, district_code=None, region_code=None):
        from django.core.cache import cache
        from individual.models import PmtRunProgress

        cutoff = float(cutoff)
        last_run = (PmtRunProgress.objects.filter(status=PmtRunProgress.Status.COMPLETED)
                    .order_by("-completed_at").values_list("completed_at", flat=True).first())
        cache_key = (f"pmt_paa_preview:v1:{last_run.timestamp() if last_run else 0}:"
                     f"{getattr(self.user, 'id', None)}:{cutoff}:{district_code or ''}:{region_code or ''}")
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

        base = self._annotate_district_fields(
            self._base_groups_with_pmt(district_code=district_code, region_code=region_code)
        ).exclude(district_id__isnull=True)
        rows = list(
            self._with_numeric_score(base)
            .order_by()
            .values("district_id", "district_code", "district_name")
            .annotate(
                latest_update=Max("date_updated"),
                previous_eligible=Count("id", filter=Q(pmt_class_text="POOR")),
                new_eligible=Count("id", filter=Q(score_num__lte=cutoff)),
            )
        )
        current = {
            r["district_id"]: _as_number(r["cutoff_text"])
            for r in base.exclude(json_ext__pmt_cutoff_used__isnull=True)
            .annotate(cutoff_text=KeyTextTransform("pmt_cutoff_used", "json_ext"))
            .order_by("district_id", "-date_updated").distinct("district_id")
            .values("district_id", "cutoff_text")
        }
        formula_history = self._formula_cutoff_history()
        result = sorted(
            (
                {
                    "district_code": r["district_code"],
                    "district_name": r["district_name"],
                    "previous_cutoff": (current.get(r["district_id"])
                                        if current.get(r["district_id"]) is not None
                                        else self._formula_cutoff_at(r["latest_update"], formula_history)),
                    "previous_eligible": r["previous_eligible"],
                    "new_cutoff": cutoff,
                    "new_eligible": r["new_eligible"],
                }
                for r in rows
            ),
            key=lambda r: (r["district_name"] or "", r["district_code"] or ""),
        )
        cache.set(cache_key, result, 60)
        return result

    @staticmethod
    def _previous_cutoff_from_runs(district_ids, current_by_district):
        from location.models import Location
        from individual.models import PmtRunProgress

        scopes = {
            d_id: (code, region_code)
            for d_id, code, region_code in Location.objects
            .filter(id__in=district_ids).values_list("id", "code", "parent__code")
        }
        codes = {c for pair in scopes.values() for c in pair if c} | {""}
        runs = list(
            PmtRunProgress.objects
            .filter(status=PmtRunProgress.Status.COMPLETED, district_code__in=codes,
                    previous_cutoff__isnull=False, pmt_cutoff__isnull=False)
            .order_by("-completed_at")
            .values_list("district_code", "pmt_cutoff", "previous_cutoff")
        )
        result = {}
        for d_id, (code, region_code) in scopes.items():
            covering = [r for r in runs if r[0] in (code, region_code, "")]
            if not covering or (current_by_district.get(d_id) is not None
                                and abs(covering[0][1] - current_by_district[d_id]) > 1e-9):
                continue
            for _code, cutoff, previous in covering:
                if abs(cutoff - previous) > 1e-9:
                    result[d_id] = previous
                    break
        return result

    def _eligible_at_cutoffs(self, queryset, cutoff_by_district):
        cutoffs = {d: c for d, c in cutoff_by_district.items() if d is not None and c is not None}
        if not cutoffs:
            return {}
        rows = (
            self._with_numeric_score(queryset)
            .annotate(
                threshold=Case(
                    *[When(district_id=d, then=Value(c)) for d, c in cutoffs.items()],
                    default=Value(None), output_field=FloatField(),
                ),
            )
            .order_by()
            .values("district_id")
            .annotate(eligible=Count("id", filter=Q(score_num__lte=F("threshold"))))
        )
        return {r["district_id"]: r["eligible"] for r in rows}

    def district_snapshot(self, district_code=None, region_code=None):
        queryset = self._base_groups_with_pmt(district_code=district_code, region_code=region_code)
        counts = queryset.aggregate(
            poor=Count("id", filter=Q(json_ext__pmt_class_household="POOR")),
            non_poor=Count("id", filter=Q(json_ext__pmt_class_household="NON_POOR")),
            latest=Max("date_updated"),
        )
        cutoff = _as_number(
            queryset
            .exclude(json_ext__pmt_cutoff_used__isnull=True)
            .annotate(cutoff_text=KeyTextTransform("pmt_cutoff_used", "json_ext"))
            .order_by("-date_updated")
            .values_list("cutoff_text", flat=True)
            .first()
        )
        if cutoff is None:
            cutoff = self._formula_cutoff_at(counts["latest"], self._formula_cutoff_history())
        return {"cutoff": cutoff, "poor": counts["poor"], "non_poor": counts["non_poor"]}

    @transaction.atomic()
    def rerun_pmt(self, district_code, region_code=None, pmt_cutoff=11.01, mutation_id=None):
        """
        Rerun PMT for all households in a district/region with a new cutoff.
        Updates both Individual and Group json_ext with new PMT scores and classifications.

        Uses PMT calculation from api_etl.workflows.pmt module (reuse principle).
        Applies row-level security and handles transactions atomically.

        Args:
            district_code: Required - District code
            region_code: Optional - Region code (for validation)
            pmt_cutoff: New PMT cutoff threshold (default 11.01)
            mutation_id: Optional - Mutation ID for progress tracking

        Returns:
            dict with success status, updated counts, and any errors
        """
        start_time = time.time()
        logger.info(
            f"PMT rerun started: district={district_code}, "
            f"region={region_code}, cutoff={pmt_cutoff}, mutation_id={mutation_id}"
        )

        # Initialize progress tracking if mutation_id provided
        progress = None
        if mutation_id:
            try:
                from individual.models import PmtRunProgress
                progress, created = PmtRunProgress.objects.update_or_create(
                    mutation_id=mutation_id,
                    defaults={
                        'status': PmtRunProgress.Status.STARTED,
                        'district_code': district_code,
                    }
                )
                logger.info(f"PMT progress tracking initialized for mutation {mutation_id}")
            except Exception as e:
                logger.warning(f"Failed to initialize progress tracking: {str(e)}")

        # Check if PMT functions are available
        if not self.pmt_available:
            return {
                "success": False,
                "errors": ["PMT module (api_etl) is not available"],
                "updated_individuals": 0,
                "updated_groups": 0,
            }

        try:
            # Validate input
            if not district_code:
                return {
                    "success": False,
                    "errors": ["district_code is required"],
                    "updated_individuals": 0,
                    "updated_groups": 0,
                }

            # Convert cutoff to float
            try:
                pmt_cutoff = float(pmt_cutoff)
            except (TypeError, ValueError):
                return {
                    "success": False,
                    "errors": ["Invalid pmt_cutoff value - must be a valid number"],
                    "updated_individuals": 0,
                    "updated_groups": 0,
                }

            # Validate cutoff is in reasonable range (0-50)
            if pmt_cutoff < 0 or pmt_cutoff > 50:
                return {
                    "success": False,
                    "errors": [f"PMT cutoff must be between 0 and 50, received {pmt_cutoff}"],
                    "updated_individuals": 0,
                    "updated_groups": 0,
                }

            # Fetch all groups (households) in district + child locations (wards, villages)
            # Searches 3 levels deep: district → ward → village
            member_prefetch = Prefetch(
                "groupindividuals",
                queryset=GroupIndividual.objects.filter(
                    is_deleted=False,
                    individual__is_deleted=False,
                ).select_related("individual"),
            )
            groups_query = self._apply_location_filter(
                Group.objects.filter(is_deleted=False),
                district_code=district_code,
                region_code=region_code,
            ).prefetch_related(member_prefetch)

            groups = Group.get_queryset(groups_query, self.user)

            # Convert to list to count and iterate
            groups_list = list(groups)
            total_groups = len(groups_list)
            total_individuals = sum(len(group.groupindividuals.all()) for group in groups_list)

            # Update progress: set total count and status to CALCULATING
            if progress:
                progress.total_groups = total_groups
                progress.total_individuals = total_individuals
                progress.status = PmtRunProgress.Status.CALCULATING
                progress.save()

            updated_individuals_count = 0
            updated_groups_count = 0
            errors = []

            # Resolve the active formula once for the whole rerun (avoids a query per household).
            active_coeffs = self.get_active_coeffs()

            for idx, group in enumerate(groups_list):
                try:
                    group_individuals = list(group.groupindividuals.all())
                    members = [group_individual.individual for group_individual in group_individuals]
                    head = next(
                        (
                            group_individual.individual for group_individual in group_individuals
                            if group_individual.role == GroupIndividual.Role.HEAD
                        ),
                        None,
                    )

                    if not head:
                        continue

                    head.json_ext = head.json_ext or {}
                    hh_data = {**head.json_ext, "household_size": len(members)}

                    # Prepare members list with dob
                    members_data = [{"dob": m.dob} for m in members]

                    # REUSE: Call PMT score calculation from api_etl module
                    new_pmt_score = self.compute_household_pmt_score(hh_data, members_data, active_coeffs)

                    # Sanity check: PMT scores should typically be between 5-15
                    # (Outside this range might indicate data quality issues)
                    if new_pmt_score < 5 or new_pmt_score > 15:
                        logger.warning(
                            f"Unusual PMT score for group {group.code}: {new_pmt_score} "
                            f"(typical range 5-15). Verify household data quality."
                        )

                    # LOCAL: Classify with new cutoff (not in api_etl since it uses global config)
                    new_pmt_class = self._classify_pmt(new_pmt_score, pmt_cutoff)

                    # Update HEAD individual with new PMT
                    head.json_ext["pmt_score"] = new_pmt_score
                    if new_pmt_class:
                        head.json_ext["pmt_class"] = new_pmt_class
                    self._annotate_pmt_audit_metadata(
                        head.json_ext,
                        operation="RERUN",
                        pmt_cutoff=pmt_cutoff,
                        mutation_id=mutation_id,
                        district_code=district_code,
                    )
                    try:
                        head.save(user=self.user)
                    except ValidationError as ve:
                        if 'no changes in fields' not in str(ve):
                            raise
                    updated_individuals_count += 1

                    # Update all other household members with same PMT
                    for member in members:
                        if member.id == head.id:
                            continue
                        member.json_ext = member.json_ext or {}
                        member.json_ext["pmt_score"] = new_pmt_score
                        if new_pmt_class:
                            member.json_ext["pmt_class"] = new_pmt_class
                        self._annotate_pmt_audit_metadata(
                            member.json_ext,
                            operation="RERUN",
                            pmt_cutoff=pmt_cutoff,
                            mutation_id=mutation_id,
                            district_code=district_code,
                        )
                        try:
                            member.save(user=self.user)
                        except ValidationError as ve:
                            if 'no changes in fields' not in str(ve):
                                raise
                        updated_individuals_count += 1

                    # Update group with household-level PMT (mirrors HEAD's PMT)
                    group.json_ext = group.json_ext or {}
                    group.json_ext["pmt_score_household"] = new_pmt_score
                    if new_pmt_class:
                        group.json_ext["pmt_class_household"] = new_pmt_class

                    # Store the cutoff actually used for this rerun (so audit summary can display it)
                    self._remember_previous_cutoff(group.json_ext, pmt_cutoff)
                    group.json_ext["pmt_cutoff_used"] = float(pmt_cutoff)
                    self._annotate_pmt_audit_metadata(
                        group.json_ext,
                        operation="RERUN",
                        pmt_cutoff=pmt_cutoff,
                        mutation_id=mutation_id,
                        district_code=district_code,
                    )

                    try:
                        group.save(user=self.user)
                    except ValidationError as ve:
                        if 'no changes in fields' not in str(ve):
                            raise
                    updated_groups_count += 1

                    # Update progress every 10 groups to avoid excessive database writes
                    if progress and (updated_groups_count % 10 == 0 or updated_groups_count == total_groups):
                        progress.processed_groups = updated_groups_count
                        progress.processed_individuals = updated_individuals_count
                        progress.save()

                except (IntegrityError, ValueError, TypeError) as e:
                    # Log full error internally, but don't expose technical details to frontend
                    logger.error(
                        f"Error updating PMT for group {group.code}: {str(e)}",
                        exc_info=True
                    )
                    errors.append(f"Failed to update household {group.code} - verify data quality")
                except Exception as e:
                    # Unexpected error - don't continue processing
                    logger.error(
                        f"Unexpected error in PMT rerun for group {group.code}: {str(e)}",
                        exc_info=True,
                        extra={"group_code": group.code}
                    )
                    errors.append("An unexpected error occurred - the operation may be incomplete")
                    # Break here to avoid cascading failures
                    break

            # Auto-enrollment workflow: Create PmtEnrollment records for POOR households
            if updated_groups_count > 0:
                logger.info(f"Triggering auto-enrollment for {updated_groups_count} groups")

                # Update progress status to ENROLLING
                if progress:
                    progress.status = PmtRunProgress.Status.ENROLLING
                    progress.save()

                try:
                    enrollments_count = self._auto_enroll_poor_households(
                        district_code=district_code,
                        pmt_cutoff=pmt_cutoff,
                        progress=progress
                    )

                    pct_sync_result = None
                    if IndividualConfig.pct_auto_enroll_on_rerun:
                        pct_sync_result = PctAutoEnrollmentService(self.user).sync_pending_poor_households(
                            district_code=district_code,
                            region_code=region_code,
                        )
                        logger.info("PCT downstream enrollment sync result: %s", pct_sync_result)

                    logger.info("Auto-enrollment workflow completed successfully")

                    # Update progress with enrollment count
                    if progress:
                        progress.enrollments_created = enrollments_count
                        progress.poor_groups_found = enrollments_count
                        progress.status = PmtRunProgress.Status.COMPLETED
                        progress.completed_at = timezone.now()
                        progress.save()

                except Exception as e:
                    logger.error(f"Auto-enrollment workflow failed: {str(e)}", exc_info=True)
                    # Don't fail the whole mutation if auto-enrollment fails
                    errors.append(f"Auto-enrollment warning: {str(e)}")

                    # Mark as completed with error
                    if progress:
                        progress.status = PmtRunProgress.Status.COMPLETED
                        progress.completed_at = timezone.now()
                        progress.save()

            elapsed = time.time() - start_time
            logger.info(
                f"PMT rerun completed: {updated_groups_count} groups, "
                f"{updated_individuals_count} individuals processed in {elapsed:.2f}s"
            )

            return {
                "success": len(errors) == 0,
                "errors": errors,
                "updated_individuals": updated_individuals_count,
                "updated_groups": updated_groups_count,
                "district_code": district_code,
            }

        except Exception as e:
            logger.error(f"Unexpected error in rerun_pmt: {str(e)}", exc_info=True)
            return {
                "success": False,
                "errors": ["An unexpected error occurred - please contact administrator"],
                "updated_individuals": 0,
                "updated_groups": 0,
            }

    @transaction.atomic()
    def adjust_pmt_cutoff(self, district_code, region_code=None, pmt_cutoff=11.01, mutation_id=None):
        """
        Reclassify households and members using an updated cutoff while reusing the
        stored household PMT score instead of recalculating it from survey data.
        """
        start_time = time.time()
        logger.info(
            f"PMT cutoff adjustment started: district={district_code}, "
            f"region={region_code}, cutoff={pmt_cutoff}, mutation_id={mutation_id}"
        )

        progress = None
        if mutation_id:
            try:
                from individual.models import PmtRunProgress
                progress, created = PmtRunProgress.objects.update_or_create(
                    mutation_id=mutation_id,
                    defaults={
                        'status': PmtRunProgress.Status.STARTED,
                        'district_code': district_code or region_code or '',
                    }
                )
                logger.info(f"PMT cutoff adjustment tracking initialized for mutation {mutation_id}")
            except Exception as e:
                logger.warning(f"Failed to initialize PMT cutoff adjustment tracking: {str(e)}")

        try:
            if not district_code and not region_code:
                return {
                    "success": False,
                    "errors": ["district_code or region_code is required"],
                    "updated_individuals": 0,
                    "updated_groups": 0,
                }

            try:
                pmt_cutoff = float(pmt_cutoff)
            except (TypeError, ValueError):
                return {
                    "success": False,
                    "errors": ["Invalid pmt_cutoff value - must be a valid number"],
                    "updated_individuals": 0,
                    "updated_groups": 0,
                }

            if pmt_cutoff < 0 or pmt_cutoff > 50:
                return {
                    "success": False,
                    "errors": [f"PMT cutoff must be between 0 and 50, received {pmt_cutoff}"],
                    "updated_individuals": 0,
                    "updated_groups": 0,
                }

            member_prefetch = Prefetch(
                "groupindividuals",
                queryset=GroupIndividual.objects.filter(
                    is_deleted=False,
                    individual__is_deleted=False,
                ).select_related("individual"),
            )
            groups_query = self._apply_location_filter(
                Group.objects.filter(is_deleted=False),
                district_code=district_code,
                region_code=region_code,
            ).prefetch_related(member_prefetch)

            groups = Group.get_queryset(groups_query, self.user)
            groups_list = list(groups)
            total_groups = len(groups_list)
            total_individuals = sum(len(group.groupindividuals.all()) for group in groups_list)

            if progress:
                from individual.models import PmtRunProgress
                progress.total_groups = total_groups
                progress.total_individuals = total_individuals
                progress.status = PmtRunProgress.Status.CALCULATING
                progress.save()

            updated_individuals_count = 0
            updated_groups_count = 0
            errors = []

            for group in groups_list:
                try:
                    group_individuals = list(group.groupindividuals.all())
                    members = [group_individual.individual for group_individual in group_individuals]
                    if not members:
                        continue

                    existing_pmt_score = self._get_existing_household_pmt_score(group, members)
                    if existing_pmt_score is None:
                        errors.append(
                            f"Household {group.code} has no stored PMT score - skipped during cutoff adjustment"
                        )
                        continue

                    new_pmt_class = self._classify_pmt(existing_pmt_score, pmt_cutoff)

                    for member in members:
                        member.json_ext = member.json_ext or {}
                        member.json_ext["pmt_score"] = existing_pmt_score
                        if new_pmt_class:
                            member.json_ext["pmt_class"] = new_pmt_class
                        self._annotate_pmt_audit_metadata(
                            member.json_ext,
                            operation="CUTOFF_ADJUSTMENT",
                            pmt_cutoff=pmt_cutoff,
                            mutation_id=mutation_id,
                            district_code=district_code,
                        )
                        try:
                            member.save(user=self.user)
                        except ValidationError as ve:
                            if 'no changes in fields' not in str(ve):
                                raise
                        updated_individuals_count += 1

                    group.json_ext = group.json_ext or {}
                    group.json_ext["pmt_score_household"] = existing_pmt_score
                    if new_pmt_class:
                        group.json_ext["pmt_class_household"] = new_pmt_class
                    self._remember_previous_cutoff(group.json_ext, pmt_cutoff)
                    group.json_ext["pmt_cutoff_used"] = float(pmt_cutoff)
                    self._annotate_pmt_audit_metadata(
                        group.json_ext,
                        operation="CUTOFF_ADJUSTMENT",
                        pmt_cutoff=pmt_cutoff,
                        mutation_id=mutation_id,
                        district_code=district_code,
                    )

                    try:
                        group.save(user=self.user)
                    except ValidationError as ve:
                        if 'no changes in fields' not in str(ve):
                            raise
                    updated_groups_count += 1

                    if progress and (updated_groups_count % 10 == 0 or updated_groups_count == total_groups):
                        progress.processed_groups = updated_groups_count
                        progress.processed_individuals = updated_individuals_count
                        progress.save()

                except (IntegrityError, ValueError, TypeError) as e:
                    logger.error(
                        f"Error adjusting PMT cutoff for group {group.code}: {str(e)}",
                        exc_info=True
                    )
                    errors.append(
                        f"Failed to adjust household {group.code} - verify stored PMT score data"
                    )
                except Exception as e:
                    logger.error(
                        f"Unexpected error in PMT cutoff adjustment for group {group.code}: {str(e)}",
                        exc_info=True,
                        extra={"group_code": group.code}
                    )
                    errors.append("An unexpected error occurred - the operation may be incomplete")
                    break

            if updated_groups_count > 0:
                logger.info(f"Triggering auto-enrollment after cutoff adjustment for {updated_groups_count} groups")

                if progress:
                    from individual.models import PmtRunProgress
                    progress.status = PmtRunProgress.Status.ENROLLING
                    progress.save()

                try:
                    enrollments_count = self._auto_enroll_poor_households(
                        district_code=district_code,
                        pmt_cutoff=pmt_cutoff,
                        progress=progress,
                        region_code=region_code,
                    )

                    pct_sync_result = None
                    if IndividualConfig.pct_auto_enroll_on_rerun:
                        pct_sync_result = PctAutoEnrollmentService(self.user).sync_pending_poor_households(
                            district_code=district_code,
                            region_code=region_code,
                        )
                        logger.info(
                            "PCT downstream enrollment sync after cutoff adjustment: %s",
                            pct_sync_result
                        )

                    if progress:
                        from individual.models import PmtRunProgress
                        progress.enrollments_created = enrollments_count
                        progress.poor_groups_found = enrollments_count
                        progress.status = PmtRunProgress.Status.COMPLETED
                        progress.completed_at = timezone.now()
                        progress.save()

                except Exception as e:
                    logger.error(f"Cutoff adjustment auto-enrollment failed: {str(e)}", exc_info=True)
                    errors.append(f"Auto-enrollment warning: {str(e)}")
                    if progress:
                        from individual.models import PmtRunProgress
                        progress.status = PmtRunProgress.Status.COMPLETED
                        progress.completed_at = timezone.now()
                        progress.save()

            elapsed = time.time() - start_time
            logger.info(
                f"PMT cutoff adjustment completed: {updated_groups_count} groups, "
                f"{updated_individuals_count} individuals processed in {elapsed:.2f}s"
            )

            return {
                "success": len(errors) == 0,
                "errors": errors,
                "updated_individuals": updated_individuals_count,
                "updated_groups": updated_groups_count,
                "district_code": district_code,
            }

        except Exception as e:
            logger.error(f"Unexpected error in adjust_pmt_cutoff: {str(e)}", exc_info=True)
            return {
                "success": False,
                "errors": ["An unexpected error occurred - please contact administrator"],
                "updated_individuals": 0,
                "updated_groups": 0,
            }

    ADJUST_ALL_CHUNK = 5000
    _NUMERIC_SCORE = r'^-?[0-9]+(\.[0-9]+)?$'

    def adjust_pmt_cutoff_all(self, pmt_cutoff, mutation_id=None):
        from django.db import connection
        from individual.models import PmtRunProgress

        start_time = time.time()
        try:
            pmt_cutoff = float(pmt_cutoff)
        except (TypeError, ValueError):
            return {"success": False, "errors": ["Invalid pmt_cutoff value - must be a valid number"],
                    "updated_individuals": 0, "updated_groups": 0}
        if pmt_cutoff < 0 or pmt_cutoff > 50:
            return {"success": False, "errors": [f"PMT cutoff must be between 0 and 50, received {pmt_cutoff}"],
                    "updated_individuals": 0, "updated_groups": 0}

        group_ids = list(
            Group.get_queryset(Group.objects.filter(is_deleted=False), self.user)
            .filter(json_ext__has_key="pmt_score_household")
            .values_list("id", flat=True)
        )
        if mutation_id:
            PmtRunProgress.objects.filter(mutation_id=mutation_id).update(
                total_groups=len(group_ids), status=PmtRunProgress.Status.CALCULATING)

        now = timezone.now()
        stamp = {
            "pmt_cutoff_used": pmt_cutoff,
            "pmt_last_operation": "CUTOFF_ADJUSTMENT",
            "pmt_last_cutoff": pmt_cutoff,
            "pmt_last_updated_at": now.isoformat(),
        }
        if mutation_id:
            stamp["pmt_last_mutation_id"] = str(mutation_id)
        member_stamp = {k: v for k, v in stamp.items() if k != "pmt_cutoff_used"}
        user_id = getattr(self.user, "id", None)
        score = """("Json_ext"->>'pmt_score_household')::numeric"""

        updated_groups = updated_individuals = 0
        for offset in range(0, len(group_ids), self.ADJUST_ALL_CHUNK):
            chunk = [str(g) for g in group_ids[offset:offset + self.ADJUST_ALL_CHUNK]]
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    f"""UPDATE individual_group SET
                          "Json_ext" = "Json_ext" || %s::jsonb || jsonb_build_object(
                              'pmt_score_household', {score},
                              'pmt_class_household', CASE WHEN {score} <= %s THEN 'POOR' ELSE 'NON_POOR' END,
                              'pmt_cutoff_previous', CASE
                                  WHEN "Json_ext"->'pmt_cutoff_used' IS DISTINCT FROM to_jsonb(%s::float8)
                                  THEN "Json_ext"->'pmt_cutoff_used'
                                  ELSE "Json_ext"->'pmt_cutoff_previous' END),
                          "DateUpdated" = %s, "UserUpdatedUUID" = %s
                        WHERE "UUID" = ANY(%s::uuid[])
                          AND "Json_ext"->>'pmt_score_household' ~ %s""",
                    [json.dumps(stamp), pmt_cutoff, pmt_cutoff, now, user_id, chunk, self._NUMERIC_SCORE],
                )
                updated_groups += cursor.rowcount
                cursor.execute(
                    """UPDATE individual_individual i SET
                          "Json_ext" = i."Json_ext" || %s::jsonb || jsonb_build_object(
                              'pmt_score', g."Json_ext"->'pmt_score_household',
                              'pmt_class', g."Json_ext"->'pmt_class_household'),
                          "DateUpdated" = %s, "UserUpdatedUUID" = %s
                        FROM individual_groupindividual gi
                        JOIN individual_group g ON g."UUID" = gi.group_id
                        WHERE gi.individual_id = i."UUID" AND NOT gi."isDeleted" AND NOT i."isDeleted"
                          AND g."UUID" = ANY(%s::uuid[])
                          AND g."Json_ext"->>'pmt_last_updated_at' = %s""",
                    [json.dumps(member_stamp), now, user_id, chunk, stamp["pmt_last_updated_at"]],
                )
                updated_individuals += cursor.rowcount
            if mutation_id:
                PmtRunProgress.objects.filter(mutation_id=mutation_id).update(
                    processed_groups=offset + len(chunk), processed_individuals=updated_individuals)

        skipped = len(group_ids) - updated_groups
        errors = [f"{skipped} households have a non-numeric stored PMT score and were skipped"] if skipped else []

        enrollments_count = 0
        pct_sync_result = None
        if updated_groups:
            if mutation_id:
                PmtRunProgress.objects.filter(mutation_id=mutation_id).update(
                    total_individuals=updated_individuals, status=PmtRunProgress.Status.ENROLLING)
            try:
                with transaction.atomic():
                    enrollments_count = self._auto_enroll_poor_households(district_code=None, pmt_cutoff=pmt_cutoff)
                if IndividualConfig.pct_auto_enroll_on_rerun:
                    pct_sync_result = PctAutoEnrollmentService(self.user).sync_pending_poor_households()
                    logger.info("PCT sync after whole-database cutoff adjustment: %s", pct_sync_result)
            except Exception as e:
                logger.error("Whole-database cutoff adjustment auto-enrollment failed: %s", e, exc_info=True)
                errors.append(f"Auto-enrollment warning: {e}")

        if mutation_id:
            PmtRunProgress.objects.filter(mutation_id=mutation_id).update(
                total_individuals=updated_individuals,
                enrollments_created=enrollments_count,
                poor_groups_found=enrollments_count,
                status=PmtRunProgress.Status.COMPLETED,
                completed_at=timezone.now(),
                errors=errors,
            )
        logger.info(
            "PMT cutoff adjustment (all households): cutoff=%s groups=%s individuals=%s skipped=%s in %.1fs",
            pmt_cutoff, updated_groups, updated_individuals, skipped, time.time() - start_time,
        )
        return {
            "success": not errors,
            "errors": errors,
            "updated_individuals": updated_individuals,
            "updated_groups": updated_groups,
            "enrollments_created": enrollments_count,
            "pct_sync": pct_sync_result,
            "district_code": None,
        }

    def _get_existing_household_pmt_score(self, group, members):
        """
        Resolve the stored household PMT score from canonical group storage first,
        then fall back to member-level mirrors for older data.
        """
        group_json_ext = group.json_ext or {}
        candidates = [
            group_json_ext.get("pmt_score_household"),
            group_json_ext.get("pmt_score"),
        ]

        for member in members:
            member_json_ext = member.json_ext or {}
            candidates.extend([
                member_json_ext.get("pmt_score"),
                member_json_ext.get("pmt_score_household"),
            ])

        for candidate in candidates:
            if candidate in (None, ""):
                continue
            try:
                return float(candidate)
            except (TypeError, ValueError):
                logger.warning(
                    "Invalid stored PMT score for group %s: %s",
                    getattr(group, "code", None),
                    candidate,
                )
        return None

    def _annotate_pmt_audit_metadata(self, json_ext, operation, pmt_cutoff, mutation_id=None, district_code=None):
        if json_ext is None:
            return

        json_ext["pmt_last_operation"] = operation
        json_ext["pmt_last_cutoff"] = float(pmt_cutoff)
        json_ext["pmt_last_updated_at"] = timezone.now().isoformat()
        if mutation_id:
            json_ext["pmt_last_mutation_id"] = str(mutation_id)
        if district_code:
            json_ext["pmt_last_district_code"] = str(district_code)

    def _auto_enroll_poor_households(self, district_code, pmt_cutoff, progress=None, region_code=None):
        """
        Auto-enrollment workflow after PMT rerun.
        Creates PmtEnrollment records for all POOR households in the district.

        Args:
            district_code: District code
            pmt_cutoff: PMT cutoff threshold used for classification
            progress: Optional PmtRunProgress object to update with enrollment count

        Returns:
            int: Number of enrollments created
        """
        try:
            logger.info(f"Starting auto-enrollment workflow for district {district_code}")

            # Find all groups with POOR classification (including child locations)
            poor_groups = self._apply_location_filter(
                filter_by_pmt_class(
                    Group.objects.filter(is_deleted=False), "POOR"
                ).exclude(non_consented_household_q()),
                district_code=district_code,
                region_code=region_code,
            )

            poor_groups_list = list(poor_groups)
            logger.info(f"Found {len(poor_groups_list)} POOR groups in district {district_code}")

            existing_enrollment_group_ids = set(
                PmtEnrollment.objects.filter(
                    group_id__in=[group.id for group in poor_groups_list],
                    is_deleted=False,
                    status__in=[PmtEnrollment.Status.PENDING, PmtEnrollment.Status.ENROLLED],
                ).values_list("group_id", flat=True)
            )

            enrolled_count = 0
            for group in poor_groups_list:
                try:
                    if group.id in existing_enrollment_group_ids:
                        logger.debug(f"Group {group.code} already has active enrollment record")
                        continue

                    # Get PMT data
                    pmt_score = group.json_ext.get("pmt_score_household")
                    pmt_class = group.json_ext.get("pmt_class_household", "POOR")

                    if not pmt_score:
                        logger.warning(f"Missing PMT score for group {group.code}, skipping")
                        continue

                    # Create enrollment record
                    enrollment = PmtEnrollment(
                        group=group,
                        pmt_class=pmt_class,
                        pmt_score=pmt_score,
                        status=PmtEnrollment.Status.PENDING,
                        enrollment_date=timezone.now(),
                        json_ext={
                            "trigger": "auto_enrollment_after_rerun",
                            "cutoff_used": pmt_cutoff,
                            "created_by": str(self.user.id) if self.user else None,
                        }
                    )
                    enrollment.save(user=self.user)
                    enrolled_count += 1
                    logger.debug(f"Created enrollment for group {group.code}")

                except Exception as e:
                    logger.error(
                        f"Error auto-enrolling group {group.code}: {str(e)}",
                        exc_info=True
                    )
                    continue

            logger.info(f"Auto-enrollment completed: {enrolled_count} households enrolled")
            return enrolled_count

        except Exception as e:
            logger.error(f"Error in auto-enrollment workflow: {str(e)}", exc_info=True)
            raise  # Re-raise so caller knows about the error


class PctAutoEnrollmentService(BaseService):
    """
    Bridge PMT-based household eligibility into the downstream PCT group-beneficiary
    enrollment used by payroll and payment modules.

    Performance design:
    - resolve the target PCT BenefitPlan once
    - load candidate PmtEnrollments in one query
    - load existing GroupBeneficiaries for the district in one query
    - only write changed rows

    Safety design:
    - no-op when social_protection is unavailable
    - no-op when the PCT benefit plan is not configured or not found
    - idempotent across repeated reruns
    """

    SYNC_MARKER = "pct_auto_enrollment"

    def __init__(self, user):
        super().__init__(user)

    def sync_pending_poor_households(self, district_code=None, region_code=None, group_ids=None):
        if not IndividualConfig.pct_auto_enroll_enabled:
            return {
                "success": True,
                "created": 0,
                "updated": 0,
                "linked": 0,
                "processed": 0,
                "detail": "pct_auto_enroll_disabled",
            }

        deps = self._resolve_social_protection_dependencies()
        if not deps:
            return {
                "success": True,
                "created": 0,
                "updated": 0,
                "linked": 0,
                "processed": 0,
                "detail": "social_protection_unavailable",
            }

        benefit_plan = self._resolve_pct_benefit_plan(deps["BenefitPlan"])
        if not benefit_plan:
            return {
                "success": True,
                "created": 0,
                "updated": 0,
                "linked": 0,
                "processed": 0,
                "detail": "pct_benefit_plan_not_found",
            }

        enrollments = self._get_target_enrollments(
            district_code=district_code,
            region_code=region_code,
            group_ids=group_ids,
        )
        if not enrollments:
            return {
                "success": True,
                "created": 0,
                "updated": 0,
                "linked": 0,
                "processed": 0,
                "detail": "no_pending_poor_households",
            }

        group_ids = [enrollment.group_id for enrollment in enrollments]
        GroupBeneficiary = deps["GroupBeneficiary"]
        existing_beneficiaries = (
            GroupBeneficiary.objects
            .filter(
                group_id__in=group_ids,
                benefit_plan=benefit_plan,
                is_deleted=False,
            )
            .select_related("group", "benefit_plan")
            .order_by("date_created")
        )

        existing_by_group = {}
        for beneficiary in existing_beneficiaries:
            existing_by_group.setdefault(beneficiary.group_id, beneficiary)

        created = 0
        updated = 0
        linked = 0
        kept = 0
        target_status = str(IndividualConfig.pct_group_beneficiary_status or "ACTIVE")
        keep_statuses = {str(x).upper() for x in (IndividualConfig.pct_auto_enroll_keep_statuses or [])}
        synced_at = timezone.now()

        with transaction.atomic():
            for enrollment in enrollments:
                beneficiary = existing_by_group.get(enrollment.group_id)
                if beneficiary is not None and str(beneficiary.status).upper() in keep_statuses:
                    kept += 1
                    continue
                if beneficiary is None:
                    beneficiary = GroupBeneficiary(
                        group=enrollment.group,
                        benefit_plan=benefit_plan,
                        status=target_status,
                        json_ext=self._build_group_beneficiary_json_ext(
                            existing_json_ext=None,
                            enrollment=enrollment,
                            synced_at=synced_at,
                            benefit_plan_code=getattr(benefit_plan, "code", None),
                        ),
                    )
                    beneficiary.save(user=self.user)
                    existing_by_group[enrollment.group_id] = beneficiary
                    created += 1
                else:
                    beneficiary_changed = False
                    desired_json_ext = self._build_group_beneficiary_json_ext(
                        existing_json_ext=beneficiary.json_ext,
                        enrollment=enrollment,
                        synced_at=synced_at,
                        benefit_plan_code=getattr(benefit_plan, "code", None),
                    )
                    if beneficiary.json_ext != desired_json_ext:
                        beneficiary.json_ext = desired_json_ext
                        beneficiary_changed = True
                    if beneficiary.status != target_status:
                        beneficiary.status = target_status
                        beneficiary_changed = True
                    if beneficiary_changed:
                        beneficiary.save(user=self.user)
                        updated += 1

                enrollment_changed = False
                beneficiary_reference = self._get_enrollment_beneficiary_reference(beneficiary)
                if beneficiary_reference is not None and enrollment.beneficiary_id != beneficiary_reference:
                    enrollment.beneficiary_id = beneficiary_reference
                    enrollment_changed = True
                if enrollment.status != PmtEnrollment.Status.ENROLLED:
                    enrollment.status = PmtEnrollment.Status.ENROLLED
                    enrollment_changed = True
                if enrollment.enrollment_date is None:
                    enrollment.enrollment_date = synced_at
                    enrollment_changed = True

                desired_enrollment_json = self._build_enrollment_json_ext(
                    existing_json_ext=enrollment.json_ext,
                    beneficiary=beneficiary,
                    benefit_plan_code=getattr(benefit_plan, "code", None),
                    synced_at=synced_at,
                )
                if enrollment.json_ext != desired_enrollment_json:
                    enrollment.json_ext = desired_enrollment_json
                    enrollment_changed = True

                if enrollment_changed:
                    enrollment.save(user=self.user)
                    linked += 1

        logger.info(
            "PCT auto-enrollment sync completed: processed=%s created=%s updated=%s linked=%s kept=%s "
            "district=%s region=%s",
            len(enrollments), created, updated, linked, kept, district_code, region_code,
        )
        return {
            "success": True,
            "created": created,
            "updated": updated,
            "linked": linked,
            "kept": kept,
            "processed": len(enrollments),
            "detail": "ok",
        }

    def _resolve_social_protection_dependencies(self):
        try:
            from social_protection.models import BenefitPlan, GroupBeneficiary
        except Exception as exc:
            logger.warning("PCT auto-enrollment skipped: social_protection unavailable: %s", exc)
            return None
        return {
            "BenefitPlan": BenefitPlan,
            "GroupBeneficiary": GroupBeneficiary,
        }

    def _resolve_pct_benefit_plan(self, BenefitPlan):
        benefit_plan_code = (IndividualConfig.pct_benefit_plan_code or "").strip()
        if not benefit_plan_code:
            logger.warning("PCT auto-enrollment skipped: pct_benefit_plan_code not configured")
            return None

        benefit_plan = BenefitPlan.objects.filter(
            code=benefit_plan_code,
            is_deleted=False,
            type=BenefitPlan.BenefitPlanType.GROUP_TYPE,
        ).first()
        if not benefit_plan:
            logger.warning(
                "PCT auto-enrollment skipped: no GROUP benefit plan found for code=%s",
                benefit_plan_code,
            )
        return benefit_plan

    def _get_target_enrollments(self, district_code=None, region_code=None, group_ids=None):
        queryset = PmtEnrollment.objects.filter(
            is_deleted=False,
            pmt_class=PmtEnrollment.PmtClass.POOR,
        ).filter(
            Q(status=PmtEnrollment.Status.PENDING)
            | Q(
                status=PmtEnrollment.Status.ENROLLED,
                beneficiary_id__isnull=True,
                json_ext__pct_auto_enrollment__beneficiary_id__isnull=True,
            )
        )
        if group_ids is not None:
            queryset = queryset.filter(group_id__in=group_ids)
        queryset = self._apply_enrollment_location_filter(
            queryset,
            district_code=district_code,
            region_code=region_code,
        ).exclude(non_consented_household_q("group_id"))
        return list(queryset.select_related("group"))

    @staticmethod
    def _apply_enrollment_location_filter(queryset, district_code=None, region_code=None):
        if district_code:
            return queryset.filter(
                Q(group__location__code=district_code)
                | Q(group__location__parent__code=district_code)
                | Q(group__location__parent__parent__code=district_code)
            )

        if region_code:
            return queryset.filter(
                Q(group__location__code=region_code)
                | Q(group__location__parent__code=region_code)
                | Q(group__location__parent__parent__code=region_code)
                | Q(group__location__parent__parent__parent__code=region_code)
            )

        return queryset

    def _build_group_beneficiary_json_ext(self, existing_json_ext, enrollment, synced_at, benefit_plan_code):
        json_ext = dict(existing_json_ext or {})
        json_ext[self.SYNC_MARKER] = {
            "source": "pmt_enrollment",
            "benefit_plan_code": benefit_plan_code,
            "pmt_enrollment_id": str(enrollment.id),
            "pmt_class": enrollment.pmt_class,
            "pmt_score": float(enrollment.pmt_score),
            "synced_at": synced_at.isoformat(),
            "synced_by": getattr(self.user, "username", None),
        }
        return json_ext

    def _build_enrollment_json_ext(self, existing_json_ext, beneficiary, benefit_plan_code, synced_at):
        json_ext = dict(existing_json_ext or {})
        json_ext[self.SYNC_MARKER] = {
            "beneficiary_id": str(beneficiary.id),
            "benefit_plan_code": benefit_plan_code,
            "synced_at": synced_at.isoformat(),
            "synced_by": getattr(self.user, "username", None),
        }
        return json_ext

    @staticmethod
    def _get_enrollment_beneficiary_reference(beneficiary):
        """
        PmtEnrollment.beneficiary_id is an IntegerField, but downstream
        beneficiaries may use UUID primary keys. Persist the integer only when
        it fits; the canonical link is stored in enrollment.json_ext.
        """
        beneficiary_id = getattr(beneficiary, "id", None)
        if isinstance(beneficiary_id, int) and -(2 ** 31) <= beneficiary_id <= (2 ** 31 - 1):
            return beneficiary_id
        return None


class PmtConfigService(BaseService):
    """
    Service for managing PMT Configuration (CRUD operations).
    """

    def __init__(self, user):
        super().__init__(user)

    def create(self, data):
        """
        Create a new PMT Configuration.

        Args:
            data: dict with location_id, pmt_cutoff, is_active, json_ext

        Returns:
            dict with success status and error messages
        """
        try:
            from location.models import Location

            location_id = data.get('location_id')
            pmt_cutoff = data.get('pmt_cutoff', 11.01)
            is_active = data.get('is_active', True)
            json_ext = data.get('json_ext', {})

            if not location_id:
                return {"success": False, "error": "location_id is required"}

            # Verify location exists
            try:
                location = Location.objects.get(id=location_id)
            except Location.DoesNotExist:
                return {"success": False, "error": "Location not found"}

            # Check if config already exists for this location
            existing = PmtConfig.objects.filter(location=location, is_deleted=False).first()
            if existing:
                return {"success": False, "error": f"PMT Config already exists for {location.name}"}

            config = PmtConfig(
                location=location,
                pmt_cutoff=pmt_cutoff,
                is_active=is_active,
                json_ext=json_ext,
                user_updated=self.user
            )
            config.save(user=self.user)

            logger.info(f"Created PMT Config for location {location.name} with cutoff {pmt_cutoff}")
            return {"success": True, "data": config}

        except Exception as e:
            logger.error(f"Error creating PMT Config: {str(e)}", exc_info=True)
            return {"success": False, "error": str(e)}

    def update(self, data):
        """
        Update an existing PMT Configuration.

        Args:
            data: dict with id and fields to update

        Returns:
            dict with success status and error messages
        """
        try:
            config_id = data.get('id')
            if not config_id:
                return {"success": False, "error": "id is required"}

            try:
                config = PmtConfig.objects.get(id=config_id)
            except PmtConfig.DoesNotExist:
                return {"success": False, "error": "PMT Config not found"}

            # Update fields
            if 'pmt_cutoff' in data:
                config.pmt_cutoff = data['pmt_cutoff']
            if 'is_active' in data:
                config.is_active = data['is_active']
            if 'json_ext' in data:
                config.json_ext = data['json_ext']

            config.save(user=self.user)

            logger.info(f"Updated PMT Config {config.id} (location: {config.location.name})")
            return {"success": True, "data": config}

        except Exception as e:
            logger.error(f"Error updating PMT Config: {str(e)}", exc_info=True)
            return {"success": False, "error": str(e)}

    def delete(self, data):
        """
        Delete a PMT Configuration.

        Args:
            data: dict with id

        Returns:
            dict with success status
        """
        try:
            config_id = data.get('id')
            if not config_id:
                return {"success": False, "error": "id is required"}

            try:
                config = PmtConfig.objects.get(id=config_id)
            except PmtConfig.DoesNotExist:
                return {"success": False, "error": "PMT Config not found"}

            config.delete(user=self.user)

            logger.info(f"Deleted PMT Config {config.id}")
            return {"success": True}

        except Exception as e:
            logger.error(f"Error deleting PMT Config: {str(e)}", exc_info=True)
            return {"success": False, "error": str(e)}


class PmtEnrollmentService(BaseService):
    """
    Service for managing PMT Enrollment (CRUD operations).
    """

    def __init__(self, user):
        super().__init__(user)

    def create(self, data):
        """
        Create a new PMT Enrollment record.

        Args:
            data: dict with group_id, pmt_class, pmt_score, status, enrollment_date, beneficiary_id, json_ext

        Returns:
            dict with success status and error messages
        """
        try:
            group_id = data.get('group_id')
            pmt_class = data.get('pmt_class')
            pmt_score = data.get('pmt_score')
            status = data.get('status', PmtEnrollment.Status.PENDING)
            enrollment_date = data.get('enrollment_date', timezone.now())
            beneficiary_id = data.get('beneficiary_id')
            json_ext = data.get('json_ext', {})

            if not group_id:
                return {"success": False, "error": "group_id is required"}
            if not pmt_class:
                return {"success": False, "error": "pmt_class is required"}
            if pmt_score is None:
                return {"success": False, "error": "pmt_score is required"}

            # Verify group exists
            try:
                group = Group.objects.get(id=group_id)
            except Group.DoesNotExist:
                return {"success": False, "error": "Group not found"}

            enrollment = PmtEnrollment(
                group=group,
                pmt_class=pmt_class,
                pmt_score=pmt_score,
                status=status,
                enrollment_date=enrollment_date,
                beneficiary_id=beneficiary_id,
                json_ext=json_ext,
                user_updated=self.user
            )
            enrollment.save(user=self.user)

            logger.info(f"Created PMT Enrollment for group {group.code} (class: {pmt_class})")
            return {"success": True, "data": enrollment}

        except Exception as e:
            logger.error(f"Error creating PMT Enrollment: {str(e)}", exc_info=True)
            return {"success": False, "error": str(e)}

    def update(self, data):
        """
        Update an existing PMT Enrollment record.

        Args:
            data: dict with id and fields to update

        Returns:
            dict with success status
        """
        try:
            enrollment_id = data.get('id')
            if not enrollment_id:
                return {"success": False, "error": "id is required"}

            try:
                enrollment = PmtEnrollment.objects.get(id=enrollment_id)
            except PmtEnrollment.DoesNotExist:
                return {"success": False, "error": "PMT Enrollment not found"}

            # Update fields
            if 'pmt_class' in data:
                enrollment.pmt_class = data['pmt_class']
            if 'pmt_score' in data:
                enrollment.pmt_score = data['pmt_score']
            if 'status' in data:
                enrollment.status = data['status']
            if 'enrollment_date' in data:
                enrollment.enrollment_date = data['enrollment_date']
            if 'beneficiary_id' in data:
                enrollment.beneficiary_id = data['beneficiary_id']
            if 'json_ext' in data:
                enrollment.json_ext = data['json_ext']

            enrollment.save(user=self.user)

            logger.info(f"Updated PMT Enrollment {enrollment.id}")
            return {"success": True, "data": enrollment}

        except Exception as e:
            logger.error(f"Error updating PMT Enrollment: {str(e)}", exc_info=True)
            return {"success": False, "error": str(e)}


class PmtGlobalFormulaService(BaseService, UpdateCheckerLogicServiceMixin):
    """
    Maker-checker service for the single global PMT formula.

    The GraphQL mutation calls ``create_update_task`` (inherited from
    ``UpdateCheckerLogicServiceMixin``), which records the proposed change as a
    ``tasks_management`` Task instead of writing it. When a *second* user approves
    that task, ``on_task_complete_service_handler(PmtGlobalFormulaService)`` (bound
    in ``individual.signals``) runs the real ``update`` below. There is no public
    create/delete: the formula is a provisioned singleton.
    """
    OBJECT_TYPE = PmtGlobalFormula

    def __init__(self, user, validation_class=PmtGlobalFormulaValidation):
        super().__init__(user, validation_class)

    @register_service_signal("pmt_global_formula_service.update")
    def update(self, obj_data):
        return super().update(obj_data)

    def get_or_create_active(self):
        """
        Return the active formula, provisioning one from the engine defaults on
        first use so the maker-checker update flow always has a row to edit.
        """
        active = PmtGlobalFormula.get_active()
        if active is not None:
            return active

        try:
            from api_etl.workflows.pmt import DEFAULT_COEFFS
            defaults = DEFAULT_COEFFS
        except Exception:
            defaults = {}

        formula = {
            key: defaults.get(key)
            for key in ("cutoff", "intercept", "household_size_coef", "working_age_coef", "urban_coef")
        }
        formula["assets"] = dict(defaults.get("assets") or {})

        obj = PmtGlobalFormula(is_active=True, formula=formula)
        obj.save(user=self.user)
        logger.info("Provisioned default PMT global formula %s", obj.id)
        return obj
