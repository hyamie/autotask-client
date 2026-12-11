import pytest

from autotask.models.base import get_model_class


@pytest.mark.parametrize(
    ("entity", "removed_fields"),
    [
        ("Tasks", {"hoursWorked", "sortOrder"}),
        ("TimeEntries", {"type"}),
        ("Companies", {"country"}),
        ("Services", {"allocationCodeID", "lastModifiedBy", "updateDate", "vendorAccountID"}),
        ("ServiceBundles", {"allocationCodeID", "lastModifiedBy", "updateDate"}),
    ],
)
def test_model_omits_fields_missing_from_autotask(entity, removed_fields):
    model = get_model_class(entity)
    assert model is not None
    assert not (removed_fields & model.model_fields.keys())


@pytest.mark.parametrize(
    ("entity", "live_fields"),
    [
        (
            "ContractServiceAdjustments",
            {
                "adjustedUnitCost", "adjustedUnitPrice", "allowRepeatService", "contractID",
                "contractServiceID", "effectiveDate", "id", "quoteItemID", "serviceID", "unitChange",
            },
        ),
        (
            "ContractServiceBundleAdjustments",
            {
                "adjustedUnitPrice", "allowRepeatServiceBundle", "contractID",
                "contractServiceBundleID", "effectiveDate", "id", "quoteItemID", "serviceBundleID",
                "unitChange",
            },
        ),
    ],
)
def test_adjustment_model_declares_the_live_fields(entity, live_fields):
    model = get_model_class(entity)
    assert model is not None
    assert set(model.model_fields) == live_fields
