import re
from copy import deepcopy
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError

MODULES = {
    "projects": {"label": "Work references", "available": True},
    "purchasing": {"label": "Purchasing", "available": True},
    "inventory": {"label": "Stock control", "available": True},
    "finance": {"label": "General ledger", "available": True},
    "sales": {"label": "Sales orders", "available": True},
    "people": {"label": "People", "available": False},
    "manufacturing": {"label": "Manufacturing", "available": False},
}
DEFAULT_CONFIGURATION = {
    "brand": {"display_name": "Tessuvra ERP", "accent": "#176b5b"},
    "modules": ["projects"],
    "labels": {"work_reference": "Work reference", "customer": "Customer", "supplier": "Supplier"},
}


def default_configuration():
    return deepcopy(DEFAULT_CONFIGURATION)


def validate_timezone(value):
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationError("Select an IANA timezone, for example Asia/Dhaka.") from None


def validate_configuration(value):
    def check_keys(obj, expected):
        if not isinstance(obj, dict) or set(obj) != set(expected):
            raise ValidationError("Configuration keys do not match the supported schema.")

    def text(value, maximum):
        if not isinstance(value, str) or not value.strip() or len(value) > maximum:
            raise ValidationError(f"Labels must contain 1–{maximum} characters.")

    check_keys(value, DEFAULT_CONFIGURATION)
    check_keys(value["brand"], DEFAULT_CONFIGURATION["brand"])
    text(value["brand"]["display_name"], 80)
    accent = value["brand"]["accent"]
    if not isinstance(accent, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
        raise ValidationError("Accent must be a six-digit hex color.")
    modules = value["modules"]
    if (
        not isinstance(modules, list)
        or not all(isinstance(x, str) for x in modules)
        or len(set(modules)) != len(modules)
        or any(x not in MODULES for x in modules)
    ):
        raise ValidationError("Select unique, supported module keys.")
    # Planned modules are visible in the roadmap, never falsely advertised as usable.
    if any(not MODULES[x]["available"] for x in modules):
        raise ValidationError("This build cannot enable modules that are not implemented yet.")
    check_keys(value["labels"], DEFAULT_CONFIGURATION["labels"])
    for label in value["labels"].values():
        text(label, 50)
