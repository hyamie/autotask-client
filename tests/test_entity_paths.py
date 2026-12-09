"""Write routes come from Autotask's published REST spec (src/autotask/entity_paths.json)."""

import pytest

import autotask.models  # noqa: F401 - registers every model
from autotask.entity_paths import WriteRouteError, child_routes, top_level_methods, write_path
from autotask.models.base import _MODEL_REGISTRY


def test_table_covers_the_spec():
    assert top_level_methods("Opportunities") == ("PATCH", "POST")
    assert len(child_routes("TicketChecklistItems")) == 1


@pytest.mark.parametrize(
    ("entity", "method", "parent_id", "path"),
    [
        ("Opportunities", "PATCH", None, "Opportunities"),
        ("Opportunities", "POST", None, "Opportunities"),
        ("TicketChecklistItems", "POST", 5, "Tickets/5/ChecklistItems"),
        ("QuoteItems", "PATCH", 8, "Quotes/8/Items"),
        ("TicketCharges", "POST", 2, "Tickets/2/Charges"),
        ("Tasks", "POST", 3, "Projects/3/Tasks"),
        ("CompanyContacts", "PATCH", 9, "Companies/9/Contacts"),
    ],
)
def test_write_path(entity, method, parent_id, path):
    assert write_path(entity, method, parent_id=parent_id) == path


def test_contacts_are_written_through_company_contacts():
    assert write_path("Contacts", "POST", parent_id=9) == "Companies/9/Contacts"


def test_children_are_found_by_exact_name_only():
    # Resources is not the ServiceCallTicketResources collection that sits at .../Resources.
    with pytest.raises(WriteRouteError, match="no child route for Resources"):
        write_path("Resources", "POST", parent_id=1)


def test_child_needs_its_parent():
    with pytest.raises(WriteRouteError, match="pass parent_id"):
        write_path("TicketChecklistItems", "POST")


def test_method_the_spec_does_not_offer():
    with pytest.raises(WriteRouteError, match="offers POST"):
        write_path("TicketSecondaryResources", "PATCH", parent_id=1)


def test_entity_with_no_write_route():
    with pytest.raises(WriteRouteError, match="no write route"):
        write_path("BillingCodes", "POST")


def test_parent_entity_must_match_the_spec():
    with pytest.raises(WriteRouteError, match="no child route for TicketNotes under Projects"):
        write_path("TicketNotes", "POST", parent_id=1, parent_entity="Projects")


@pytest.mark.parametrize("name", sorted(n for n, c in _MODEL_REGISTRY.items() if c._parent_entity))
def test_registered_child_models_match_the_spec(name):
    cls = _MODEL_REGISTRY[name]
    routes = {(r.parent, r.path) for r in child_routes(name)}
    assert (cls._parent_entity, cls._child_path or name) in routes
