"""Hand labels of the two M3.2D synthetic SOW definitions."""

from typing import get_args

from app.contract_analysis.schemas import SectionKind

PARTIES = "Synthetic Statement of Work - Acme Logistics and Nexora Technologies"
OBJECTIVE = "The objective is to forecast weekly package demand for capacity planning."
SCOPE = "Nexora will audit shipment history and build a forecast and operator dashboard."
DATA = "Acme provides de-identified daily shipment data by 2027-01-11."
EXCLUSION = "Routing optimization, production rollout and live data feeds are out of scope."
ADDITIONAL_SCOPE = "The revised dashboard will show forecast intervals and flag abnormal demand."
REPORT = "Data quality report due 2027-01-22."
VERSION_LABELS = {
    1: {
        "label": "Version 1 - Pilot baseline",
        "forecast": "Baseline and candidate forecast with evaluation due 2027-02-12.",
        "handover": "Dashboard and handover notes due 2027-03-05.",
        "forecast_date": "2027-02-12",
        "handover_date": "2027-03-05",
        "metric": "Acceptance requires weighted absolute percentage error at most 18 percent",
        "metric_context": "on the last eight held-out weeks. Acme signs off after a demo.",
        "sign_off": "Acme signs off after a demo.",
        "threshold": 18,
    },
    2: {
        "label": "Version 2 - Pilot revision",
        "forecast": "Candidate model and interval coverage report due 2027-02-19.",
        "handover": "Dashboard, threshold runbook and handover due 2027-03-12.",
        "forecast_date": "2027-02-19",
        "handover_date": "2027-03-12",
        "metric": "Acceptance requires weighted absolute percentage error at most 16 percent",
        "metric_context": "on the last eight held-out weeks and interval coverage at least 75 percent.",
        "sign_off": "Acme signs off after an operator demo and a walkthrough of alerts.",
        "threshold": 16,
    },
}


def claim(value=None, quotes=None, *, state=None, alternatives=None):
    return {"state": state or ("stated" if value is not None else "missing"), "value": value,
            "quotes": quotes or [], "alternatives": alternatives or []}


def empty_candidate():
    return {
        "identity": {name: claim() for name in
                     ("project_name", "client_name", "provider_name", "contract_reference", "version_label")},
        "sections": [{"kind": kind, "state": "missing", "quotes": []} for kind in get_args(SectionKind)],
        "facts": [], "timeline": [], "bounds": [], "dependencies": [], "gaps": [], "conflicts": [], "quotations": [],
    }


def section(candidate, kind):
    return next(item for item in candidate["sections"] if item["kind"] == kind)


def cite(candidate, page, text):
    value = {"page": page, "text": text}
    if value not in candidate["quotations"]:
        candidate["quotations"].append(value)
    return candidate["quotations"].index(value) + 1


def add_fact(candidate, key, kind, text, refs, *, modality="unspecified", qualifier=None, target=None):
    section(candidate, kind)["state"] = "stated"
    candidate["facts"].append({
        **claim(text, refs), "key": key, "kind": kind, "modality": modality, "qualifier": qualifier, "target": target,
    })


def add_time(candidate, key, phrase, refs, **timing):
    section(candidate, "timeline")["state"] = "stated"
    fields = dict(kind="absolute", relation="due", target=None, absolute_date=None, amount=None, unit=None,
                  anchor=None, direction=None)
    fields.update(timing)
    candidate["timeline"].append({**claim(phrase, refs), "key": key, **fields})


def labelled_candidate(version):
    data = VERSION_LABELS[version]
    candidate = empty_candidate()
    parties = cite(candidate, 1, PARTIES)
    candidate["identity"].update(
        client_name=claim("Acme Logistics", [parties]),
        provider_name=claim("Nexora Technologies", [parties]),
        version_label=claim(data["label"], [cite(candidate, 1, data["label"])]),
    )
    add_fact(candidate, "objective", "objectives", OBJECTIVE, [cite(candidate, 1, OBJECTIVE)])
    scope = cite(candidate, 1, SCOPE)
    add_fact(candidate, "scope", "scope_inclusions", SCOPE, [scope], modality="required")
    add_fact(candidate, "req", "requirements", SCOPE, [scope], modality="required")
    if version == 2:
        added = cite(candidate, 1, ADDITIONAL_SCOPE)
        add_fact(candidate, "extra_scope", "scope_inclusions", ADDITIONAL_SCOPE, [added], modality="required")
        add_fact(candidate, "extra_req", "requirements", ADDITIONAL_SCOPE, [added], modality="required")
    add_fact(candidate, "exclusion", "scope_exclusions", EXCLUSION, [cite(candidate, 1, EXCLUSION)])
    add_fact(candidate, "client_party", "client_information", "Acme Logistics", [parties])
    handoff = cite(candidate, 1, DATA)
    add_fact(candidate, "handoff", "client_responsibilities", DATA, [handoff], modality="required")
    add_time(candidate, "data_date", DATA, [handoff], target="handoff", absolute_date="2027-01-11")
    for key, sentence, due in (
        ("quality", REPORT, "2027-01-22"),
        ("forecast", data["forecast"], data["forecast_date"]),
        ("handover", data["handover"], data["handover_date"]),
    ):
        refs = [cite(candidate, 2, sentence)]
        add_fact(candidate, key, "deliverables", sentence, refs, modality="required")
        add_time(candidate, key + "_date", sentence, refs, target=key, absolute_date=due)
    metric = cite(candidate, 2, data["metric"])
    context = cite(candidate, 2, data["metric_context"])
    held_out = "on the last eight held-out weeks"
    add_fact(candidate, "wape", "acceptance_criteria", data["metric"], [metric, context],
             modality="required", qualifier=held_out)
    candidate["bounds"].append({
        "item": "wape", "metric": "weighted absolute percentage error", "comparator": "le",
        "threshold": data["threshold"], "unit": "percent", "condition": held_out, "quotes": [metric, context],
    })
    add_fact(candidate, "sign_off", "acceptance_criteria", data["sign_off"],
             [cite(candidate, 2, data["sign_off"])], modality="required")
    if version == 2:
        interval = "interval coverage at least 75 percent"
        add_fact(candidate, "interval", "acceptance_criteria", interval, [context])
        candidate["bounds"].append({
            "item": "interval", "metric": "interval coverage", "comparator": "ge", "threshold": 75,
            "unit": "percent", "condition": None, "quotes": [context],
        })
    return candidate
