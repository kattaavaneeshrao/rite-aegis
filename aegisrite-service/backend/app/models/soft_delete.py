"""Soft-deleted applications and environments are hidden from every ORM read.

An Admin who deletes an application or environment that has incidents keeps its rows as history
(migration 0072): the product or environment row is marked deleted, and so is everything that
names it. This hook adds the filter to every ORM SELECT in every process (API, worker, signals,
Celery, CLI), so the console never shows them and Aegis stops working on them:

- `products` and `environments` rows with `deleted_at` set;
- rows of every table that names its product and environment by key (`product`, `environment`
  columns: incidents, approvals, action runs, fix records, signals, detection, narratives,
  security, notifications, oversight...) when that product or environment is deleted.

Code that must see them (deleting, renaming, the audit of a delete) runs its statement with
`execution_options(include_deleted=True)`. Raw SQL (`text(...)`) is never filtered.

The subqueries are built on the tables, not the ORM classes, so the filter does not filter itself.
"""

from functools import lru_cache
from typing import Any

from sqlalchemy import ColumnElement, and_, event, or_, select, tuple_
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria

from app.models.base import Base
from app.models.product import Environment, Product

INCLUDE_DELETED = "include_deleted"

_products = Product.__table__
_environments = Environment.__table__

_DELETED_PRODUCTS = select(_products.c.key).where(_products.c.deleted_at.is_not(None))
_DELETED_ENVIRONMENTS = (
    select(_products.c.key, _environments.c.key)
    .select_from(_environments.join(_products, _products.c.id == _environments.c.product_id))
    .where(_environments.c.deleted_at.is_not(None))
)


def _keyed_criteria(cls: type[Any]) -> ColumnElement[bool]:
    """Rows whose product (and environment) are not deleted. A row with no product or no
    environment (a global row) is never hidden: `NULL NOT IN (...)` would hide it."""
    product = cls.product
    keep: ColumnElement[bool] = or_(product.is_(None), product.not_in(_DELETED_PRODUCTS))
    if hasattr(cls, "environment"):
        environment = cls.environment
        keep = and_(
            keep,
            or_(
                product.is_(None),
                environment.is_(None),
                tuple_(product, environment).not_in(_DELETED_ENVIRONMENTS),
            ),
        )
    return keep


@lru_cache(maxsize=1)
def keyed_models() -> tuple[type[Any], ...]:
    """Every mapped class that names its product by key in a `product` column."""
    return tuple(
        mapper.class_
        for mapper in Base.registry.mappers
        if "product" in mapper.columns and mapper.class_ not in (Product, Environment)
    )


@lru_cache(maxsize=1)
def _options() -> tuple[Any, ...]:
    return (
        with_loader_criteria(Product, _products.c.deleted_at.is_(None), include_aliases=True),
        with_loader_criteria(
            Environment, _environments.c.deleted_at.is_(None), include_aliases=True
        ),
        *(
            with_loader_criteria(cls, _keyed_criteria(cls), include_aliases=True)
            for cls in keyed_models()
        ),
    )


@event.listens_for(Session, "do_orm_execute")
def _hide_deleted(state: ORMExecuteState) -> None:
    if not state.is_select or state.execution_options.get(INCLUDE_DELETED, False):
        return
    state.statement = state.statement.options(*_options())
