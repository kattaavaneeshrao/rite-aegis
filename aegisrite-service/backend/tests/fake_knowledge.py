"""A stand-in for kb's document API (app.knowledge.admin), for the API tests: it keeps what it was
sent, and can be made to fail as kb down would."""

import uuid
from typing import Any

from app.knowledge.admin import KnowledgeAdmin, KnowledgeAdminError


class FakeKnowledgeAdmin(KnowledgeAdmin):
    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.documents_held: list[dict[str, Any]] = []
        self.uploads: list[dict[str, Any]] = []
        self.deleted: list[uuid.UUID] = []
        self.faults: list[dict[str, Any]] = []
        self.fixes: list[dict[str, Any]] = []

    def _check(self) -> None:
        if self.down:
            raise KnowledgeAdminError("The knowledge base can't be reached (ConnectError)")

    async def documents(self, product_id: uuid.UUID) -> list[dict[str, Any]]:
        self._check()
        return list(self.documents_held)

    async def upload(self, product_id: uuid.UUID, **upload: Any) -> dict[str, Any]:
        self._check()
        self.uploads.append({"product_id": product_id, **upload})
        return {"document_id": str(uuid.uuid4()), "outcome": "indexed", "chunks": 3}

    async def delete(self, product_id: uuid.UUID, document_id: uuid.UUID) -> None:
        self._check()
        self.deleted.append(document_id)

    async def push_faults(self, product_id: uuid.UUID, faults: list[dict[str, Any]]) -> int:
        self._check()
        self.faults += faults
        return len(faults)

    async def push_fix(self, product_id: uuid.UUID, record: dict[str, Any]) -> None:
        self._check()
        self.fixes.append({"product_id": product_id, **record})
