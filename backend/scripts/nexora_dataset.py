"""The static fictional company manifest for the initial business tables."""

import re
from collections import Counter
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class OrganizationSeed:
    slug: str
    name: str
    time_zone: str


@dataclass(frozen=True)
class EmployeeSeed:
    code: str
    name: str
    specialization: str
    weekly_minutes: int
    skills: tuple[str, ...]


@dataclass(frozen=True)
class ClientSeed:
    code: str
    name: str
    contact_name: str
    contact_email: str


@dataclass(frozen=True)
class CompanyDataset:
    organization: OrganizationSeed
    employees: tuple[EmployeeSeed, ...]
    skills: tuple[tuple[str, str], ...]
    clients: tuple[ClientSeed, ...]


class DatasetError(ValueError):
    """The manifest failed local validation."""


AI_ML = "AI/ML engineer"
BACKEND = "Backend developer"
FRONTEND = "Frontend developer"
DATA = "Data engineer"
DEVOPS = "DevOps engineer"
QA = "QA engineer"
PM_BA = "Project manager/business analyst"
DESIGN = "UI/UX designer"
NEXORA_SLUG = "nexora-technologies"

NEXORA = CompanyDataset(
    organization=OrganizationSeed(NEXORA_SLUG, "Nexora Technologies", "Asia/Colombo"),
    employees=(
        EmployeeSeed("EMP-001", "Dinuka Senadeera", AI_ML, 2400,
                     ("machine-learning", "deep-learning", "computer-vision", "python")),
        EmployeeSeed("EMP-002", "Anjali Wickramatunga", AI_ML, 2400,
                     ("llm-engineering", "rag", "natural-language-processing", "python")),
        EmployeeSeed("EMP-003", "Kavish Rodrigo", AI_ML, 2100,
                     ("machine-learning", "llm-engineering", "rag", "fastapi")),
        EmployeeSeed("EMP-004", "Nethmi Illangakoon", AI_ML, 1800,
                     ("machine-learning", "deep-learning", "natural-language-processing", "computer-vision")),
        EmployeeSeed("EMP-005", "Ravindu Weerasinghe", BACKEND, 2400,
                     ("python", "fastapi", "postgresql", "rest-api-development")),
        EmployeeSeed("EMP-006", "Shalini de Alwis", BACKEND, 2400,
                     ("java", "spring-boot", "postgresql", "rest-api-development")),
        EmployeeSeed("EMP-007", "Tharindu Abeywickrama", BACKEND, 2100,
                     ("java", "spring-boot", "docker", "rest-api-development")),
        EmployeeSeed("EMP-008", "Mihiri Kotelawala", BACKEND, 1800,
                     ("python", "fastapi", "postgresql", "sql")),
        EmployeeSeed("EMP-009", "Pasindu Wickramaratne", FRONTEND, 2400,
                     ("react", "typescript", "rest-api-development", "software-testing")),
        EmployeeSeed("EMP-010", "Yasara Gamage", FRONTEND, 2100,
                     ("react", "typescript", "ui-ux-design", "rest-api-development")),
        EmployeeSeed("EMP-011", "Sachin Peiris", FRONTEND, 1500,
                     ("react", "typescript", "software-testing", "ui-ux-design")),
        EmployeeSeed("EMP-012", "Imesha Samarasinghe", DATA, 2400,
                     ("data-engineering", "etl-pipelines", "sql", "python")),
        EmployeeSeed("EMP-013", "Malith Karunatilleke", DATA, 1800,
                     ("data-engineering", "etl-pipelines", "postgresql", "data-analytics")),
        EmployeeSeed("EMP-014", "Hiruni Ekanayake", DEVOPS, 2400,
                     ("docker", "ci-cd", "cloud-deployment", "python")),
        EmployeeSeed("EMP-015", "Akeel Noordeen", DEVOPS, 2100,
                     ("docker", "ci-cd", "cloud-deployment", "postgresql")),
        EmployeeSeed("EMP-016", "Hasini Jayawardena", QA, 1800,
                     ("software-testing", "ci-cd", "rest-api-development", "sql")),
        EmployeeSeed("EMP-017", "Dilan Ratnayake", QA, 1500,
                     ("software-testing", "typescript", "rest-api-development", "ci-cd")),
        EmployeeSeed("EMP-018", "Samadhi Munasinghe", PM_BA, 2400,
                     ("project-management", "business-analysis", "data-analytics", "software-testing")),
        EmployeeSeed("EMP-019", "Ashan Dissanayake", PM_BA, 1200,
                     ("project-management", "business-analysis", "sql", "data-analytics")),
        EmployeeSeed("EMP-020", "Ishari Amarasekara", DESIGN, 1200,
                     ("ui-ux-design", "react", "business-analysis", "software-testing")),
    ),
    skills=(
        ("machine-learning", "Machine Learning"),
        ("deep-learning", "Deep Learning"),
        ("llm-engineering", "LLM Engineering"),
        ("rag", "RAG"),
        ("computer-vision", "Computer Vision"),
        ("natural-language-processing", "Natural Language Processing"),
        ("python", "Python"),
        ("fastapi", "FastAPI"),
        ("java", "Java"),
        ("spring-boot", "Spring Boot"),
        ("postgresql", "PostgreSQL"),
        ("rest-api-development", "REST API Development"),
        ("react", "React"),
        ("typescript", "TypeScript"),
        ("ui-ux-design", "UI/UX Design"),
        ("sql", "SQL"),
        ("data-engineering", "Data Engineering"),
        ("etl-pipelines", "ETL Pipelines"),
        ("data-analytics", "Data Analytics"),
        ("docker", "Docker"),
        ("ci-cd", "CI/CD"),
        ("cloud-deployment", "Cloud Deployment"),
        ("software-testing", "Software Testing"),
        ("project-management", "Project Management"),
        ("business-analysis", "Business Analysis"),
    ),
    clients=(
        ClientSeed("CLT-001", "Vertex Retail", "Meera Nanayakkara", "meera.nanayakkara@vertex-retail.example.test"),
        ClientSeed("CLT-002", "Meridian Finance", "Nimal Fonseka", "nimal.fonseka@meridian-finance.example.test"),
        ClientSeed("CLT-003", "NovaCare Health", "Leena Hettige", "leena.hettige@novacare-health.example.test"),
        ClientSeed("CLT-004", "Atlas Logistics", "Roshan Liyanage", "roshan.liyanage@atlas-logistics.example.test"),
        ClientSeed("CLT-005", "EduBridge Learning", "Ayesha Gunatilake", "ayesha.gunatilake@edubridge-learning.example.test"),
    ),
)

CAPACITY_DISTRIBUTION = {1200: 2, 1500: 2, 1800: 4, 2100: 4, 2400: 8}
SPECIALIZATION_DISTRIBUTION = {AI_ML: 4, BACKEND: 4, FRONTEND: 3, DATA: 2, DEVOPS: 2, QA: 2, PM_BA: 2, DESIGN: 1}
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_EMAIL = re.compile(
    r"(?P<local>[a-z0-9]+(?:[._+-][a-z0-9]+)*)@"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*example\.test",
    re.ASCII,
)


def _nonblank(*values: str) -> bool:
    return all(isinstance(value, str) and bool(value.strip()) for value in values)


def validate_dataset(dataset: CompanyDataset) -> None:
    org = dataset.organization
    if org.slug != NEXORA_SLUG or not _nonblank(org.name, org.time_zone):
        raise DatasetError("Organization requires the Nexora slug, a name, and a time zone.")
    try:
        ZoneInfo(org.time_zone)
    except (ValueError, ZoneInfoNotFoundError):
        raise DatasetError("Organization requires a valid IANA time zone.") from None
    if (len(dataset.employees), len(dataset.skills), len(dataset.clients)) != (20, 25, 5):
        raise DatasetError("Expected 20 employees, 25 skills, and five clients.")

    skill_slugs = {slug for slug, _ in dataset.skills}
    if len(skill_slugs) != len(dataset.skills):
        raise DatasetError("Duplicate skill slug.")
    if any(
        not _nonblank(slug, name) or not _SLUG.fullmatch(slug)
        or slug != re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        for slug, name in dataset.skills
    ):
        raise DatasetError("Skills require a name and its normalized slug.")

    if len({employee.code for employee in dataset.employees}) != len(dataset.employees):
        raise DatasetError("Duplicate employee code.")
    assigned_skills = set()
    for employee in dataset.employees:
        if (
            not _nonblank(employee.code, employee.name, employee.specialization)
            or not re.fullmatch(r"EMP-[0-9]{3}", employee.code)
        ):
            raise DatasetError("Employees require a stable code, name, and specialization.")
        if type(employee.weekly_minutes) is not int or not 0 <= employee.weekly_minutes <= 2400:
            raise DatasetError("Weekly capacity must be an integer from 0 to 2400 minutes.")
        if len(set(employee.skills)) != len(employee.skills):
            raise DatasetError("Duplicate employee-skill mapping.")
        if not employee.skills or not skill_slugs.issuperset(employee.skills):
            raise DatasetError("Employees must reference known skills.")
        assigned_skills.update(employee.skills)
    if Counter(employee.specialization for employee in dataset.employees) != SPECIALIZATION_DISTRIBUTION:
        raise DatasetError("Unexpected employee specialization distribution.")
    if Counter(employee.weekly_minutes for employee in dataset.employees) != CAPACITY_DISTRIBUTION:
        raise DatasetError("Unexpected weekly capacity distribution.")
    if sum(len(employee.skills) for employee in dataset.employees) != 80 or assigned_skills != skill_slugs:
        raise DatasetError("Expected 80 employee-skill mappings covering all 25 skills.")

    if len({client.code for client in dataset.clients}) != len(dataset.clients):
        raise DatasetError("Duplicate client code.")
    for client in dataset.clients:
        if not _nonblank(client.code, client.name, client.contact_name) or not re.fullmatch(r"CLT-[0-9]{3}", client.code):
            raise DatasetError("Clients require a stable code, name, and contact name.")
        match = _EMAIL.fullmatch(client.contact_email) if isinstance(client.contact_email, str) else None
        if match is None or len(client.contact_email) > 254 or len(match["local"]) > 64:
            raise DatasetError("Client contacts require a valid email address at example.test or a subdomain.")
