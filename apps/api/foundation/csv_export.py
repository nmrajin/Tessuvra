import csv
from io import StringIO

from django.http import HttpResponse
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.renderers import JSONRenderer

from .api import TenantAPIView

MAX_ROWS = 5000


class ExportLimit(APIException):
    status_code = 409
    default_code = "export_limit"
    default_detail = "This export exceeds 5,000 records. Narrow the filters and try again."


class ReportExportLimit(ExportLimit):
    default_code = "report_export_limit"


def text_cell(value):
    if (
        isinstance(value, str)
        and value
        and (
            value[0] in "\t\n\r"
            or value.lstrip().startswith(
                ("=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20")
            )
        )
    ):
        return "'" + value
    return value


def fetch_rows(rows, limit=None, error=ExportLimit):
    """Materialize at most `limit` rows; one more means the export is too large."""
    limit = MAX_ROWS if limit is None else limit
    result = list(rows[: limit + 1])
    if len(result) > limit:
        raise error()
    return result


def flag(value):
    return "true" if value else "false"


def export_filename(report, company, day):
    return f"tessuvra-{report}-{company.slug}-{day.isoformat()}.csv"


def reject_page(raw):
    if "page" in raw:
        raise serializers.ValidationError("Select export filters without a page.")


def csv_response(filename, header, rows):
    """Build a UTF-8 BOM CSV attachment; every cell is protected against spreadsheet formulas."""
    out = StringIO(newline="")
    writer = csv.writer(out, quoting=csv.QUOTE_ALL)
    writer.writerow([text_cell(value) for value in header])
    writer.writerows([text_cell(value) for value in row] for row in rows)
    response = HttpResponse(
        out.getvalue().encode("utf-8-sig"), content_type="text/csv; charset=utf-8"
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


class CsvExportView(TenantAPIView):
    def perform_content_negotiation(self, request, force=False):
        # Successful exports construct a CSV attachment. DRF renders errors as JSON.
        renderer = JSONRenderer()
        return renderer, renderer.media_type
