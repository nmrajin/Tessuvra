from datetime import date

from django.db.models import DecimalField, F, Q, Sum
from rest_framework import serializers

from foundation.api import StrictInput

TOTAL = DecimalField(max_digits=38, decimal_places=4)


class AgingQuery(StrictInput, serializers.Serializer):
    as_of = serializers.DateField()
    page = serializers.IntegerField(min_value=1, required=False)


class AgingBuckets(serializers.Serializer):
    current = serializers.DecimalField(max_digits=38, decimal_places=4)
    overdue_1_30 = serializers.DecimalField(max_digits=38, decimal_places=4)
    overdue_31_60 = serializers.DecimalField(max_digits=38, decimal_places=4)
    overdue_61_90 = serializers.DecimalField(max_digits=38, decimal_places=4)
    overdue_91_plus = serializers.DecimalField(max_digits=38, decimal_places=4)


def aging_buckets(as_of, *, balance, credits):
    def before(days):
        return date.fromordinal(max(1, as_of.toordinal() - days))

    ranges = {
        "current": Q(due_date__gte=as_of),
        "overdue_1_30": Q(due_date__gte=before(30), due_date__lt=as_of),
        "overdue_31_60": Q(due_date__gte=before(60), due_date__lt=before(30)),
        "overdue_61_90": Q(due_date__gte=before(90), due_date__lt=before(60)),
        "overdue_91_plus": Q(due_date__lt=before(90)),
    }
    positive = Q(**{f"{balance}__gt": 0})
    negative = Q(**{f"{balance}__lt": 0})
    return {
        **{
            label: Sum(balance, filter=window & positive, default=0, output_field=TOTAL)
            for label, window in ranges.items()
        },
        credits: Sum(-F(balance), filter=negative, default=0, output_field=TOTAL),
        "net": Sum(balance, default=0, output_field=TOTAL),
    }
