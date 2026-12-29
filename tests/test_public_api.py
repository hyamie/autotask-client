"""Check the advertised imports and package version."""

import tomllib
from pathlib import Path

from autotask import AutotaskClient, AutotaskConfig, EntityManager, Q, __version__
from autotask import client, config, entities, query
from autotask.models import Company, Project, Task, Ticket
from autotask.services import CompanyService, ProjectService, TicketService
from autotask.services import companies, projects, tickets


def test_public_classes():
    assert AutotaskClient is client.AutotaskClient
    assert AutotaskConfig is config.AutotaskConfig
    assert EntityManager is entities.EntityManager
    assert Q is query.Q
    assert TicketService is tickets.TicketService
    assert CompanyService is companies.CompanyService
    assert ProjectService is projects.ProjectService
    assert [model._entity_type for model in (Ticket, Company, Project, Task)] == [
        "Tickets",
        "Companies",
        "Projects",
        "Tasks",
    ]


def test_version_matches_project_metadata():
    project = Path(__file__).resolve().parents[1] / "pyproject.toml"
    assert __version__ == tomllib.loads(project.read_text())["project"]["version"]
