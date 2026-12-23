"""Authenticating a request must not pull the request history into memory."""

from sqlalchemy import inspect

from app.db.models import APIKey, Tenant


def test_no_collection_is_loaded_along_with_its_owner():
    for model in (Tenant, APIKey):
        for relation in inspect(model).relationships:
            if relation.uselist:
                assert relation.lazy == "raise", f"{model.__name__}.{relation.key}"
