"""Typed read services for Autotask entities."""

from autotask.services.companies import CompanyService
from autotask.services.projects import ProjectService
from autotask.services.tickets import TicketService

__all__ = ["CompanyService", "ProjectService", "TicketService"]
