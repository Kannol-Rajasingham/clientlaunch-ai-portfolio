"""Local synthetic SOWs shared by the upload and extraction diagnostics."""

from io import BytesIO

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


def _pdf(pages: tuple[tuple[str, ...], ...]) -> bytes:
    writer = PdfWriter()
    for lines in pages:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/F1"): DictionaryObject({
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }),
            }),
        })
        escaped = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in lines]
        commands = "\nT* ".join(f"({line}) Tj" for line in escaped)
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 11 Tf 15 TL 48 736 Td {commands} ET".encode("ascii"))
        page.replace_contents(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def synthetic_sows() -> tuple[bytes, bytes]:
    introduction = (
        "Synthetic Statement of Work - Acme Logistics and Nexora Technologies",
        "The objective is to forecast weekly package demand for capacity planning.",
        "Nexora will audit shipment history and build a forecast and operator dashboard.",
        "Acme provides de-identified daily shipment data by 2027-01-11.",
        "Routing optimization, production rollout and live data feeds are out of scope.",
    )
    v1 = _pdf((("Version 1 - Pilot baseline", *introduction), (
        "Deliverables and acceptance - Version 1",
        "Data quality report due 2027-01-22.",
        "Baseline and candidate forecast with evaluation due 2027-02-12.",
        "Dashboard and handover notes due 2027-03-05.",
        "Acceptance requires weighted absolute percentage error at most 18 percent",
        "on the last eight held-out weeks. Acme signs off after a demo.",
    )))
    v2 = _pdf((("Version 2 - Pilot revision", *introduction,
               "The revised dashboard will show forecast intervals and flag abnormal demand."), (
        "Deliverables and acceptance - Version 2",
        "Data quality report due 2027-01-22.",
        "Candidate model and interval coverage report due 2027-02-19.",
        "Dashboard, threshold runbook and handover due 2027-03-12.",
        "Acceptance requires weighted absolute percentage error at most 16 percent",
        "on the last eight held-out weeks and interval coverage at least 75 percent.",
        "Acme signs off after an operator demo and a walkthrough of alerts.",
    )))
    return v1, v2


def atlas_sow() -> bytes:
    return _pdf(((
        "Synthetic Statement of Work - Atlas Logistics and Nexora Technologies",
        "The objective is to forecast weekly outbound pallet demand to plan dock staffing.",
        "Nexora will use de-identified dispatch history to build a forecast and dashboard.",
        "Atlas supplies de-identified dispatch records for the pilot.",
        "Route optimization and live data feeds are out of scope.",
        "The project duration is six weeks.",
    ), (
        "Pilot deliverables and acceptance",
        "Dispatch data quality report due 2027-04-16.",
        "Weekly pallet demand forecast and evaluation report due 2027-04-30.",
        "Dock staffing dashboard and handover notes due 2027-05-14.",
        "Acceptance requires weighted absolute percentage error at most 15 percent.",
        "Acceptance requires interval coverage at least 80 percent.",
    )))
