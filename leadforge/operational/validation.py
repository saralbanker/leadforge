"""Identity validation shared by the operational store and historical importer."""

import re

EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z0-9-]+")
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
MESSAGE_ID = re.compile(r"[^<>@\s]+@[^<>@\s]+")
HEX = re.compile(r"[0-9a-f]{64}")
PERMANENT = frozenset({
    "UNSUBSCRIBE", "NEGATIVE_REPLY", "HARD_BOUNCE_5XX", "INVALID_DOMAIN",
    "FABRICATED_ADDRESS", "MANUAL_DNC", "PRE_POSITIVE",
})


def email(raw):
    value = raw.strip().lower().removeprefix("%20").strip()
    if not EMAIL.fullmatch(value) or not DOMAIN.fullmatch(value.rsplit("@", 1)[1]):
        raise ValueError("Invalid email address")
    return value


def suppression_key(kind, raw):
    if kind == "email":
        return email(raw)
    value = raw.strip().lower()
    if kind != "domain" or not DOMAIN.fullmatch(value):
        raise ValueError("Invalid suppression key")
    return value
