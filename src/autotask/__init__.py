"""Autotask REST API client library."""

from autotask.client import AutotaskClient
from autotask.config import AutotaskConfig
from autotask.entities import EntityManager
from autotask.query import Q

__version__ = "0.5.0"

__all__ = ["AutotaskClient", "AutotaskConfig", "EntityManager", "Q", "__version__"]
