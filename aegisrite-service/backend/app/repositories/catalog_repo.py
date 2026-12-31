import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Action, Rule
from app.models.product import Product


class CatalogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_rules(self, product_key: str | None = None) -> list[Rule]:
        stmt = (
            select(Rule)
            .join(Product, Rule.product_id == Product.id)
            .order_by(Product.key, Rule.code)
        )
        if product_key:
            stmt = stmt.where(Product.key == product_key)
        return list((await self.session.execute(stmt)).scalars().all())

    async def list_actions(self, product_key: str | None = None) -> list[Action]:
        stmt = (
            select(Action)
            .join(Product, Action.product_id == Product.id)
            .order_by(Product.key, Action.code)
        )
        if product_key:
            stmt = stmt.where(Product.key == product_key)
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_rule(self, product_id: uuid.UUID, code: str) -> Rule | None:
        stmt = select(Rule).where(Rule.product_id == product_id, Rule.code == code)
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def get_action(self, product_id: uuid.UUID, code: str) -> Action | None:
        stmt = select(Action).where(Action.product_id == product_id, Action.code == code)
        return (await self.session.execute(stmt)).scalar_one_or_none()
