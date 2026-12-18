"""Organisation inscrite « non soumise à une convention collective »."""

from unittest.mock import AsyncMock

from app.models.ccn import CcnReference
from app.models.organisation import Organisation
from app.rag.agent import RAGAgent
from app.services.ccn_hors_legifrance import reference_rows
from app.services.ccn_service import CcnService
from tests.conftest import test_session_factory as session_factory


def test_profile_without_ccn_points_to_documents_instead_of_denying():
    agent = object.__new__(RAGAgent)
    block = agent._build_org_context_block({"nom": "rema", "not_subject_to_ccn": True})

    assert "Convention collective : **aucune**" in block
    assert "n'affirme pas qu'aucune convention ne s'applique" in block
    assert "**Documents** (menu de gauche)" in block
    assert "indique qu'elle ne s'applique pas" not in block


def test_profile_with_ccn_has_no_documents_hint():
    agent = object.__new__(RAGAgent)
    block = agent._build_org_context_block(
        {"nom": "Ange", "convention_collective": "Boulangerie (IDCC 0843)"}
    )

    assert "- Convention collective : Boulangerie (IDCC 0843)" in block
    assert "menu de gauche" not in block


async def test_installing_a_convention_clears_the_no_ccn_flag(monkeypatch):
    monkeypatch.setattr("app.rag.tasks.enqueue_kali_install", AsyncMock())
    row = next(r for r in reference_rows() if r["idcc"] == "2389")
    async with session_factory() as db:
        org = Organisation(name="Sans convention", not_subject_to_ccn=True)
        db.add(org)
        db.add(CcnReference(**row, kali_id=None))
        await db.commit()

        await CcnService(db).install_convention(org.id, "2389", user_id=org.id)

        await db.refresh(org)
        assert org.not_subject_to_ccn is False
