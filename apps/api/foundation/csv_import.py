import csv
from io import StringIO

from django.http import HttpResponse
from rest_framework import serializers

MAX_BYTES = 512 * 1024


class ImportIssue(serializers.Serializer):
    line = serializers.IntegerField()
    message = serializers.CharField()


def csv_template(row_schema, filename):
    output = StringIO(newline="")
    csv.writer(output).writerow(row_schema().fields)
    response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def csv_rows(upload, row_schema, *, max_rows):
    raw = upload.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise serializers.ValidationError({"file": ["Choose a CSV file up to 512 KiB."]})
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise serializers.ValidationError({"file": ["Save the CSV in UTF-8 encoding."]}) from error
    if "\0" in content:
        raise serializers.ValidationError({"file": ["The file contains invalid text."]})
    reader = csv.reader(StringIO(content, newline=""), strict=True)
    fields = row_schema().fields
    required = {name for name, field in fields.items() if field.required}
    line = 1
    count = 0
    rows = []
    issues = []
    try:
        header = [name.strip() for name in next(reader, [])]
        if (
            not required.issubset(header)
            or set(header) - set(fields)
            or len(set(header)) != len(header)
        ):
            raise serializers.ValidationError(
                {"file": ["Use the template headers, including all required columns."]}
            )
        while True:
            line = reader.line_num + 1
            cells = next(reader, None)
            if cells is None:
                break
            if not any(cell.strip() for cell in cells):
                continue
            count += 1
            if count > max_rows:
                raise serializers.ValidationError(
                    {"file": [f"Use CSV batches of {max_rows} rows or fewer."]}
                )
            if len(cells) != len(header):
                issues.append(
                    {"line": line, "message": "The row does not match the header columns."}
                )
                continue
            data = row_schema(
                data={name: cell for name, cell in zip(header, cells, strict=True) if cell.strip()}
            )
            if data.is_valid():
                rows.append((line, data.validated_data))
            else:
                issues.extend(
                    {"line": line, "message": f"{field}: {message}"}
                    for field, errors in data.errors.items()
                    for message in errors
                )
    except csv.Error as error:
        raise serializers.ValidationError(
            {"file": [f"Check the CSV format around line {line}."]}
        ) from error
    if not count:
        raise serializers.ValidationError({"file": ["Add at least one record below the headers."]})
    return count, rows, issues
