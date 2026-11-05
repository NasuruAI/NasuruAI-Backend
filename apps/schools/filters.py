import django_filters
from django.db.models import TextField
from django.db.models.functions import Cast
from django.utils import timezone

from .models import Programme, School


class PublicProgrammeFilter(django_filters.FilterSet):
    country = django_filters.CharFilter(field_name="school__country__iso_code", lookup_expr="iexact")
    level = django_filters.ChoiceFilter(choices=Programme.Level.choices)
    city = django_filters.CharFilter(field_name="school__city", lookup_expr="icontains")
    school_type = django_filters.ChoiceFilter(field_name="school__kind", choices=School.Kind.choices)
    tuition_min = django_filters.NumberFilter(field_name="tuition_amount", lookup_expr="gte", min_value=0)
    tuition_max = django_filters.NumberFilter(field_name="tuition_amount", lookup_expr="lte", min_value=0)
    currency = django_filters.CharFilter(field_name="tuition_currency", lookup_expr="iexact")
    duration_min = django_filters.NumberFilter(field_name="duration_months", lookup_expr="gte", min_value=1)
    duration_max = django_filters.NumberFilter(field_name="duration_months", lookup_expr="lte", min_value=1)
    language = django_filters.CharFilter(field_name="language_of_instruction", lookup_expr="icontains")
    intake_year = django_filters.NumberFilter(method="filter_intake_year")
    deadline_before = django_filters.DateFilter(field_name="application_deadline", lookup_expr="lte")
    deadline_after = django_filters.DateFilter(field_name="application_deadline", lookup_expr="gte")

    class Meta:
        model = Programme
        fields: tuple[str, ...] = ()

    def filter_intake_year(self, queryset, name, value):
        if value < 1900 or value > timezone.localdate().year + 20 or value % 1:
            return queryset.none()
        year = str(int(value))
        return queryset.annotate(_intake_dates=Cast("intakes", output_field=TextField())).filter(
            _intake_dates__contains=year
        )
