from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.product import Environment, Product


class ProductRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_with_environments(self) -> list[Product]:
        """List every product with its environments in display order."""
        stmt = select(Product).options(selectinload(Product.environments)).order_by(Product.key)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_environment(self, product_key: str, environment_key: str) -> Environment | None:
        """Find one environment by its product key and environment key."""
        stmt = (
            select(Environment)
            .join(Product, Environment.product_id == Product.id)
            .where(Product.key == product_key, Environment.key == environment_key)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()
