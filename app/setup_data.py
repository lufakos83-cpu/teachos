"""Αρχική παραμετροποίηση από αρχείο JSON (`teachos setup <αρχείο>`).

Είναι idempotent: αν το τρέξεις δεύτερη φορά, δεν δημιουργεί διπλά.
Οι μαθητές δεν μπαίνουν από εδώ, αλλά από την εισαγωγή CSV/Excel της εφαρμογής.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

import app.models_all  # noqa: F401  (φορτώνει όλα τα μοντέλα)
from app.core.models import Setting
from app.core.money import parse_eur
from app.modules.agreements.service import (
    AgreementInput,
    agreements_for_group,
    create_agreement,
    default_cancellation_rule,
)
from app.modules.directory.models import ClassGroup
from app.modules.directory.service import (
    get_or_create_activity,
    get_or_create_organization,
    save_class_group,
)

IGNORED_TITLES_KEY = "calendar.ignored_titles"


@dataclass
class SetupReport:
    created: list[str] = field(default_factory=list)
    existing: list[str] = field(default_factory=list)


def load_setup(s: Session, data: dict) -> SetupReport:
    report = SetupReport()
    default_cancellation_rule(s)
    activities = {}
    for a in data.get("activities", []):
        act = get_or_create_activity(s, a["name"], a["kind"])
        activities[a["name"]] = act

    for o in data.get("organizations", []):
        act = activities.get(o["activity"]) or get_or_create_activity(s, o["activity"],
                                                                      "institutional")
        org = get_or_create_organization(s, o["name"], act)
        defaults = o.get("agreement", {})
        for g in o.get("class_groups", []):
            existing = s.scalar(select(ClassGroup).where(ClassGroup.organization_id == org.id,
                                                         ClassGroup.name == g["name"]))
            if existing:
                report.existing.append(f"{org.name} / {g['name']}")
                group = existing
            else:
                group = save_class_group(
                    s, organization_id=org.id, name=g["name"], subject=g.get("subject"),
                    calendar_title=g.get("calendar_title"),
                    units_per_meeting=int(g.get("units_per_meeting", 2)),
                    notes=g.get("notes"),
                )
                report.created.append(f"{org.name} / {g['name']}")
            if defaults and not agreements_for_group(s, group.id):
                create_agreement(s, AgreementInput(
                    activity_id=act.id, class_group_id=group.id,
                    subject=g.get("subject"),
                    pay_model=defaults.get("pay_model", "monthly_arrears"),
                    rate_cents=parse_eur(str(defaults["rate"])),
                    unit_minutes=int(defaults.get("unit_minutes", 45)),
                    valid_from=date.fromisoformat(defaults.get("valid_from", "2026-01-01")),
                    delivery_mode=defaults.get("delivery_mode", "in_person"),
                    amount_basis=defaults.get("amount_basis", "net"),
                    pay_day_from=defaults.get("pay_day_from"),
                    pay_day_to=defaults.get("pay_day_to"),
                    starts_on=date.fromisoformat(defaults["starts_on"])
                    if defaults.get("starts_on") else None,
                ))

    ignored = data.get("ignored_calendar_titles")
    if ignored is not None:
        setting = s.get(Setting, IGNORED_TITLES_KEY)
        value = json.dumps(sorted(set(ignored)), ensure_ascii=False)
        if setting is None:
            s.add(Setting(key=IGNORED_TITLES_KEY, value=value))
        else:
            setting.value = value
    s.flush()
    return report


def load_setup_file(s: Session, path: Path) -> SetupReport:
    return load_setup(s, json.loads(path.read_text(encoding="utf-8")))
