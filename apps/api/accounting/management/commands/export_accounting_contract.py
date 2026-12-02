import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.urls import include, path
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.validation import validate_schema


class Command(BaseCommand):
    help = "Export or verify the versioned accounting OpenAPI contract (no business data)."

    def add_arguments(self, parser):
        parser.add_argument("--check", action="store_true")

    def handle(self, *args, **options):
        schema = SchemaGenerator(patterns=[path("api/v1/", include("accounting.urls"))]).get_schema(
            public=True
        )
        for name, component in schema.get("components", {}).get("schemas", {}).items():
            if name.endswith("Request"):
                component["additionalProperties"] = False
        validate_schema(schema)
        content = json.dumps(schema, sort_keys=True, indent=2) + "\n"
        target = Path(settings.BASE_DIR).parents[1] / "contracts" / "accounting.openapi.json"
        if options["check"]:
            if not target.exists() or target.read_text() != content:
                raise CommandError(
                    "Accounting API contract drift. "
                    "Run export_accounting_contract and regenerate types."
                )
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, newline="\n")
        self.stdout.write(
            "Accounting API contract is current." if options["check"] else str(target)
        )
