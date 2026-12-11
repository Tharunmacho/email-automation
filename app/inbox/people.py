"""Whose phone a WhatsApp number is, among the people the CRM knows.

Every phone the agency runs on the WhatsApp Business app carries the
business's own name as its WhatsApp name, so a chat with one of them, and the
number itself, all read "Adira Enterprises". The CRM knows better: each staff
record holds that person's phone, an administrator may have named the owner of
a number, and a number may have a name of its own. This module is that
knowledge, read once per request:

* `staff_phones` and `staff_name_for`: the staff member whose own phone a
  number is, from the phone on their staff record.
* `Directory.person_of`: whose phone one of the inbox's numbers is.
* `Directory.name_for`: what to call the person at the other end of a chat
  when that person is one of us: one of the inbox's own numbers, by its name,
  or a staff member's phone, by their name.
* `Directory.is_business_name`: whether a WhatsApp name is only the business's
  own name, which names nobody.

A record that names a country has to match in full: the same last digits under
another country code is somebody else's phone. One without a country fits when
the number is it with a country code in front. Two people on one phone name
neither, and someone who has left names nothing.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from app.inbox import store

#: How a phone field holding more than one number separates them.
_SEPARATORS = re.compile(r"[,;/|\n]|\bor\b", re.IGNORECASE)

StaffPhone = tuple[str, bool, str]


def _users():
    """The CRM's user records. Looked up when needed: the routes own the repository, and tests replace it there."""
    from app.inbox import api

    return api.users


def staff_phones() -> list[StaffPhone]:
    """Every active person's own phones: the digits, whether they name a country, and whose they are."""
    found: list[StaffPhone] = []
    for person in _users().list_all(include_inactive=False):
        # The field is free text, and some records hold two numbers in it.
        for raw in _SEPARATORS.split(str(person.phone or "")):
            raw = raw.strip()
            # A leading 0 is a trunk prefix (098765 43210), not a country code.
            bare = (store.digits(raw) or "").lstrip("0")
            if len(bare) < 8:
                continue
            international = raw.startswith("+") or raw.startswith("00") or len(bare) > 10
            found.append((bare, international, person.name or person.email))
    return found


def _matches(line: str, bare: str, international: bool) -> bool:
    if international:
        return bare == line
    return line.endswith(bare) and len(line) - len(bare) <= 3


def staff_name_for(phone, phones: Iterable[StaffPhone]) -> str:
    """The one staff member whose own phone this is, or "" when it is nobody's or more than one person's."""
    line = store.digits(phone) or ""
    if not line:
        return ""
    names = {name for bare, international, name in phones if _matches(line, bare, international)}
    return names.pop() if len(names) == 1 else ""


def given_name(number: dict, numbers: Iterable[dict]) -> str:
    """The name somebody gave this number, or "" when it has none of its own.

    A number saved without a name took the business's verified name from
    WhatsApp, and every number of that business carries the same one; a name
    another number carries as well tells neither apart. Neither counts.
    """
    label = (number.get("label") or "").strip()
    if not label or label.lower() == (number.get("verified_name") or "").strip().lower():
        return ""
    for other in numbers:
        if other.get("_id") != number.get("_id") and (other.get("label") or "").strip().lower() == label.lower():
            return ""
    return label


class Directory:
    """The staff phones and the inbox's own numbers, read once and asked many times."""

    def __init__(self, phones: list[StaffPhone], numbers: list[dict]):
        self.phones = phones
        self._business = {
            str(number.get("verified_name")).strip().lower()
            for number in numbers
            if str(number.get("verified_name") or "").strip()
        }
        self._own: dict[str, str] = {}
        for number in numbers:
            digits = store.digits(number.get("display_phone_number"))
            name = given_name(number, numbers) or self.person_of(number)
            if digits and name:
                self._own.setdefault(digits, name)

    def is_business_name(self, name) -> bool:
        """Whether this is the name WhatsApp shows for one of the agency's own numbers: the business's, nobody's."""
        return str(name or "").strip().lower() in self._business

    def person_of(self, number: dict) -> str:
        """Whose phone this inbox number is: the owner an administrator chose, else the staff record that has it."""
        return (number.get("owner_name") or "").strip() or staff_name_for(number.get("display_phone_number"), self.phones)

    def name_for(self, phone) -> str:
        """What to call the person at the other end when they are one of us, or "" when they are not."""
        digits = store.digits(phone) or ""
        if not digits:
            return ""
        return self._own.get(digits) or staff_name_for(digits, self.phones)


def directory(numbers: Optional[list[dict]] = None) -> Directory:
    """Who is who right now: one read of the staff records and, unless given, of the inbox's numbers."""
    if numbers is None:
        numbers = list(store.numbers().find(
            {"status": {"$ne": store.STATUS_REMOVED}},
            {"label": 1, "verified_name": 1, "owner_name": 1, "display_phone_number": 1},
        ))
    return Directory(staff_phones(), numbers)
