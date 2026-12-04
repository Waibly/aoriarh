import logging
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from qdrant_client.models import FieldCondition, Filter, FilterSelector, MatchValue
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.account import Account, default_workspace_name
from app.models.ccn import OrganisationConvention
from app.models.conversation import Conversation, Message
from app.models.document import Document
from app.models.dossier import Dossier
from app.models.fiche import Fiche
from app.models.invitation import Invitation
from app.models.membership import Membership
from app.models.organisation import Organisation
from app.models.user import User
from app.rag.qdrant_store import COLLECTION_NAME, get_qdrant_client
from app.schemas.organisation import (
    MembershipCreate,
    MembershipUpdate,
    OrganisationCreate,
    OrganisationUpdate,
)
from app.services.email.welcome import schedule_welcome_email
from app.services.storage_service import StorageService

logger = logging.getLogger(__name__)

# Au-delà, une première organisation n'est plus une fin d'inscription (ex. compte
# dont toutes les organisations ont été supprimées) : pas de mail de bienvenue.
WELCOME_EMAIL_WINDOW = timedelta(days=2)


class OrganisationService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def creation_account(self, user: User, account_id: uuid.UUID | None) -> Account | None:
        if account_id is None:
            if user.owned_account:
                account_id = user.owned_account.id
            elif user.account_memberships:
                account_id = user.account_memberships[0].account_id
        if account_id is None:
            if user.role == "admin":
                return None
            raise HTTPException(
                403, "Aucun espace de travail disponible pour créer une organisation"
            )
        account = await self.db.scalar(
            select(Account)
            .where(Account.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        allowed = account is not None and (
            user.role == "admin"
            or (account.owner_id == user.id and user.role == "manager")
            or any(
                m.account_id == account_id and m.role_in_org == "manager"
                for m in user.account_memberships
            )
        )
        if not allowed:
            raise HTTPException(403, "Vous ne pouvez pas créer d'organisation dans cet espace")
        return account

    async def create_organisation(self, data: OrganisationCreate, user: User) -> Organisation:
        from app.services.billing_service import BillingService

        account = await self.creation_account(user, data.account_id)
        account_id = account.id if account else None
        if user.role != "admin":
            billing = BillingService(self.db)
            billing.ensure_plan_active(account)
            await billing.check_organisation_limit(account)

        # The workspace still carries its signup placeholder: name it after
        # the first organisation, which is what the client recognises.
        owned = user.owned_account
        welcome: dict | None = None
        if owned is not None and owned.id == account_id:
            existing = await self.db.scalar(
                select(func.count(Organisation.id)).where(Organisation.account_id == account_id)
            )
            if not existing and owned.name == default_workspace_name(user.full_name):
                owned.name = data.name.strip()[:255] or owned.name
            # Première organisation d'un compte tout juste créé = fin de
            # l'inscription. Valeurs lues avant le commit (objets expirés après).
            created_at = owned.created_at
            if created_at is not None and created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            if (
                not existing
                and created_at is not None
                and datetime.now(UTC) - created_at < WELCOME_EMAIL_WINDOW
            ):
                welcome = {
                    "full_name": user.full_name or "",
                    "email": user.email,
                    "organisation_name": data.name.strip(),
                    "convention_label": None
                    if data.not_subject_to_ccn
                    else (data.convention_collective or None),
                    "trial_ends_at": owned.plan_expires_at if owned.plan == "gratuit" else None,
                    "google_login": user.auth_provider == "google",
                }

        org = Organisation(
            name=data.name,
            forme_juridique=data.forme_juridique.value if data.forme_juridique else None,
            taille=data.taille.value if data.taille else None,
            convention_collective=data.convention_collective,
            secteur_activite=data.secteur_activite,
            not_subject_to_ccn=data.not_subject_to_ccn,
            territoire=data.territoire.value,
            account_id=account_id,
        )
        self.db.add(org)
        await self.db.flush()

        membership = Membership(
            user_id=user.id,
            organisation_id=org.id,
            role_in_org="manager",
        )
        self.db.add(membership)
        await self.db.flush()

        # Sync account members with access_all=true into this new org
        if org.account_id:
            from app.services.account_member_service import AccountMemberService

            account_service = AccountMemberService(self.db)
            await account_service.sync_memberships_for_new_org(org)

        await self.db.commit()
        await self.db.refresh(org)
        if welcome is not None:
            schedule_welcome_email(**welcome)
        return org

    async def list_organisations(self, user: User) -> list[Organisation]:
        from app.models.account import Account

        # Team invitations also create Memberships for the authorised orgs.
        # Include these alongside owned orgs, even when the user has a personal
        # account. Account membership alone does not grant access to every org.
        owned_accounts = select(Account.id).where(Account.owner_id == user.id)
        member_orgs = select(Membership.organisation_id).where(Membership.user_id == user.id)
        result = await self.db.execute(
            select(Organisation).where(
                or_(
                    Organisation.account_id.in_(owned_accounts),
                    Organisation.id.in_(member_orgs),
                )
            )
        )
        return list(result.scalars().all())

    async def get_organisation(self, org_id: uuid.UUID, user: User) -> Organisation:
        result = await self.db.execute(select(Organisation).where(Organisation.id == org_id))
        org = result.scalar_one_or_none()
        if org is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Organisation non trouvée",
            )

        if user.role != "admin":
            member_result = await self.db.execute(
                select(Membership).where(
                    Membership.organisation_id == org_id,
                    Membership.user_id == user.id,
                )
            )
            if member_result.scalar_one_or_none() is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Vous n'êtes pas membre de cette organisation",
                )
        return org

    async def update_organisation(
        self, org_id: uuid.UUID, data: OrganisationUpdate, user: User
    ) -> Organisation:
        org = await self.get_organisation(org_id, user)

        if user.role != "admin":
            member_result = await self.db.execute(
                select(Membership).where(
                    Membership.organisation_id == org_id,
                    Membership.user_id == user.id,
                )
            )
            membership = member_result.scalar_one_or_none()
            if membership is None or membership.role_in_org != "manager":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Seul un manager peut modifier l'organisation",
                )

        update_data = data.model_dump(exclude_unset=True)
        if "forme_juridique" in update_data and update_data["forme_juridique"] is not None:
            update_data["forme_juridique"] = update_data["forme_juridique"].value
        if "taille" in update_data and update_data["taille"] is not None:
            update_data["taille"] = update_data["taille"].value
        if "territoire" in update_data:
            # Champ obligatoire : un null explicite ne vide pas le territoire.
            if update_data["territoire"] is None:
                del update_data["territoire"]
            else:
                update_data["territoire"] = update_data["territoire"].value

        for field, value in update_data.items():
            setattr(org, field, value)

        await self.db.commit()
        await self.db.refresh(org)
        return org

    async def delete_organisation(
        self, org_id: uuid.UUID, user: User, *, commit: bool = True
    ) -> None:
        org = await self.get_organisation(org_id, user)

        if user.role != "admin":
            member_result = await self.db.execute(
                select(Membership).where(
                    Membership.organisation_id == org_id,
                    Membership.user_id == user.id,
                )
            )
            membership = member_result.scalar_one_or_none()
            if membership is None or membership.role_in_org != "manager":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Seul un manager peut supprimer l'organisation",
                )

        # Journal object erasure with the relational deletion. External cleanup
        # must wait until the whole operation (possibly an account) has committed.
        docs_result = await self.db.execute(
            select(Document).where(Document.organisation_id == org_id)
        )
        documents = docs_result.scalars().all()
        storage = StorageService()
        from app.services.document_extraction_service import delete_extraction_artifacts
        from app.services.storage_operation_service import queue_storage_delete

        await delete_extraction_artifacts(self.db, storage, [doc.id for doc in documents])
        for doc in documents:
            await queue_storage_delete(self.db, storage, doc.id, doc.storage_path)

        await self.db.execute(delete(Fiche).where(Fiche.organisation_id == org_id))

        # Private pieces reference conversations/dossiers, so remove them first.
        await self.db.execute(delete(Document).where(Document.organisation_id == org_id))

        # Collect the conversation and dossier cases before breaking their links.
        conv_result = await self.db.execute(
            select(Conversation.id).where(Conversation.organisation_id == org_id)
        )
        conv_ids = [row[0] for row in conv_result.all()]
        dossier_case_ids = list(
            (
                await self.db.scalars(
                    select(Dossier.case_file_id).where(Dossier.organisation_id == org_id)
                )
            ).all()
        )
        # Break the dossier/conversation/case-file cycle, including empty and
        # archived dossiers and dossiers owned by other members of this org.
        await self.db.execute(
            update(Conversation)
            .where(Conversation.organisation_id == org_id)
            .values(dossier_id=None)
        )
        await self.db.execute(delete(Dossier).where(Dossier.organisation_id == org_id))
        from app.services.case_file_service import delete_case_files_for_conversations

        await delete_case_files_for_conversations(
            self.db, conv_ids, additional_case_ids=dossier_case_ids
        )
        if conv_ids:
            await self.db.execute(delete(Message).where(Message.conversation_id.in_(conv_ids)))

        await self.db.execute(delete(Conversation).where(Conversation.organisation_id == org_id))

        await self.db.execute(delete(Invitation).where(Invitation.organisation_id == org_id))

        await self.db.execute(
            delete(OrganisationConvention).where(OrganisationConvention.organisation_id == org_id)
        )

        # Remove access grants while preserving the members' user accounts.
        await self.db.execute(delete(Membership).where(Membership.organisation_id == org_id))

        await self.db.delete(org)
        await self.db.flush()
        self.db.info.setdefault("organisation_cleanup_ids", []).append(org_id)
        if commit:
            await self.db.commit()
            await self.finish_deletions()

    async def finish_deletions(self) -> None:
        """Finish external cleanup only after the caller's transaction commits."""
        from app.services.storage_operation_service import finish_pending_storage_deletes

        org_ids = list(dict.fromkeys(self.db.info.pop("organisation_cleanup_ids", [])))
        for org_id in org_ids:
            try:
                get_qdrant_client().delete(
                    collection_name=COLLECTION_NAME,
                    points_selector=FilterSelector(
                        filter=Filter(
                            must=[
                                FieldCondition(
                                    key="organisation_id", match=MatchValue(value=str(org_id))
                                )
                            ]
                        )
                    ),
                )
            except Exception:
                logger.warning("Failed to delete Qdrant vectors for org %s", org_id)
        await finish_pending_storage_deletes(self.db, StorageService())

    # --- Member management ---

    async def list_members(self, org_id: uuid.UUID) -> list[dict]:
        result = await self.db.execute(
            select(Membership)
            .options(selectinload(Membership.user))
            .where(Membership.organisation_id == org_id)
        )
        memberships = result.scalars().all()
        return [
            {
                "id": m.id,
                "user_id": m.user_id,
                "organisation_id": m.organisation_id,
                "role_in_org": m.role_in_org,
                "created_at": m.created_at,
                "user_email": m.user.email if m.user else None,
                "user_full_name": m.user.full_name if m.user else None,
            }
            for m in memberships
        ]

    async def add_member(self, org_id: uuid.UUID, data: MembershipCreate) -> dict:
        result = await self.db.execute(select(User).where(User.email == data.email))
        user = result.scalar_one_or_none()
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Aucun utilisateur trouvé avec cet email",
            )

        existing = await self.db.execute(
            select(Membership).where(
                Membership.organisation_id == org_id,
                Membership.user_id == user.id,
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cet utilisateur est déjà membre de l'organisation",
            )

        membership = Membership(
            user_id=user.id,
            organisation_id=org_id,
            role_in_org=data.role_in_org.value,
        )
        self.db.add(membership)
        await self.db.commit()
        await self.db.refresh(membership)

        return {
            "id": membership.id,
            "user_id": membership.user_id,
            "organisation_id": membership.organisation_id,
            "role_in_org": membership.role_in_org,
            "created_at": membership.created_at,
            "user_email": user.email,
            "user_full_name": user.full_name,
        }

    async def update_member_role(
        self, org_id: uuid.UUID, membership_id: uuid.UUID, data: MembershipUpdate
    ) -> dict:
        result = await self.db.execute(
            select(Membership)
            .options(selectinload(Membership.user))
            .where(
                Membership.id == membership_id,
                Membership.organisation_id == org_id,
            )
        )
        membership = result.scalar_one_or_none()
        if membership is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Membre non trouvé",
            )

        membership.role_in_org = data.role_in_org.value
        await self.db.commit()
        await self.db.refresh(membership)

        return {
            "id": membership.id,
            "user_id": membership.user_id,
            "organisation_id": membership.organisation_id,
            "role_in_org": membership.role_in_org,
            "created_at": membership.created_at,
            "user_email": membership.user.email if membership.user else None,
            "user_full_name": membership.user.full_name if membership.user else None,
        }

    async def remove_member(self, org_id: uuid.UUID, membership_id: uuid.UUID) -> None:
        result = await self.db.execute(
            select(Membership).where(
                Membership.id == membership_id,
                Membership.organisation_id == org_id,
            )
        )
        membership = result.scalar_one_or_none()
        if membership is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Membre non trouvé",
            )

        if membership.role_in_org == "manager":
            count_result = await self.db.execute(
                select(func.count(Membership.id)).where(
                    Membership.organisation_id == org_id,
                    Membership.role_in_org == "manager",
                )
            )
            manager_count = count_result.scalar()
            if manager_count is not None and manager_count <= 1:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Impossible de retirer le dernier manager de l'organisation",
                )

        await self.db.delete(membership)
        await self.db.commit()
