from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Runtime
    app_env: str = "development"

    # PostgreSQL
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "aoriarh"
    postgres_user: str = "aoriarh"
    postgres_password: str  # OBLIGATOIRE — pas de défaut
    # Pools dimensionnés par processus. En production, quatre workers Gunicorn
    # partagent le plafond PostgreSQL : 4 × (8 + 4) = 48 connexions maximum.
    db_pool_size: int = Field(default=8, ge=1, le=50)
    db_max_overflow: int = Field(default=4, ge=0, le=50)
    db_pool_timeout: int = Field(default=10, ge=1, le=120)
    # Le worker ARQ a son propre moteur SQLAlchemy et une concurrence distincte.
    worker_db_pool_size: int = Field(default=4, ge=1, le=20)
    worker_db_max_overflow: int = Field(default=4, ge=0, le=20)
    worker_max_jobs: int = Field(default=3, ge=1, le=16)

    # Broad CA collection is suspended pending a reviewed RH scope and budget.
    judilibre_ca_collection_enabled: bool = False
    # Internal daily admission budgets, distinct from provider rate limits.
    social_ca_max_documents_per_day: int = Field(default=200, ge=1, le=5000)
    social_ca_max_tokens_per_day: int = Field(default=2_000_000, ge=50_000, le=50_000_000)
    social_ca_max_detail_checks: int = Field(default=500, ge=1, le=5000)

    # Qdrant
    qdrant_host: str = "localhost"
    qdrant_port: int = 6333
    qdrant_api_key: str = ""
    qdrant_collection_name: str = "aoriarh_documents"
    # Activate french-v1 only after the separate vector build and coverage check.
    rag_lexical_profile: Literal["legacy-en", "french-v1"] = "legacy-en"

    # MinIO
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str  # OBLIGATOIRE — pas de défaut
    minio_secret_key: str  # OBLIGATOIRE — pas de défaut
    minio_bucket: str = "aoriarh-documents"
    minio_use_ssl: bool = False

    # Available to every organisation; global operational switch, no legacy backfill.
    document_extraction_enabled: bool = True
    # Retrait du hors sujet évident parmi les sources avant la rédaction (coupure : false).
    rag_offtopic_filter_enabled: bool = True
    # Vérification des articles cités après la rédaction, note si erreur nette (coupure : false).
    rag_citation_check_enabled: bool = True
    # Analyse approfondie d'une pièce longue jointe à la question (coupure : false).
    deep_analysis_enabled: bool = True
    storage_recovery_enabled: bool = False

    def document_extraction_enabled_for(self, organisation_id: UUID | None) -> bool:
        return self.document_extraction_enabled and organisation_id is not None

    # OpenAI
    openai_api_key: str  # OBLIGATOIRE — pas de défaut

    # Voyage AI
    voyage_api_key: str  # OBLIGATOIRE — pas de défaut
    voyage_embedding_model: str = "voyage-law-2"

    # LLM — modèle de génération de la réponse finale
    llm_model: str = "gpt-5.6-terra"
    llm_reasoning_effort: str = "medium"
    # Coupure d'urgence du contrôle qualité automatisé, quel que soit le réglage admin.
    quality_review_force_off: bool = False

    # Reporting des coûts — les fournisseurs (OpenAI, Voyage) facturent en USD.
    # Le cockpit business convertit ces coûts en EUR pour les rapprocher du MRR.
    # À ajuster si le taux dérive significativement.
    usd_eur_rate: float = 0.92

    # Auth / JWT
    secret_key: str  # OBLIGATOIRE — pas de défaut
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 3
    # Several Next.js runtimes (middleware, route handlers) can refresh the same
    # expired session at the same instant. A token rotated less than this many
    # seconds ago may be presented again without being treated as theft.
    refresh_token_reuse_grace_seconds: int = 30
    algorithm: str = "HS256"
    google_client_id: str = ""

    # Brevo (email + contacts)
    brevo_api_key: str  # OBLIGATOIRE — pas de défaut
    brevo_list_id: int = 0  # ID de la liste "Clients AORIA RH" dans Brevo (0 = désactivé)
    # Secret partagé pour authentifier le webhook entrant Brevo (?token=...).
    # Vide = pas de vérification (rétro-compatible).
    brevo_webhook_secret: str = ""
    support_email: str = "hello@aoriarh.fr"
    # Alertes best-effort sur les demandes sensibles dans le chat authentifié.
    # Elles sont dédupliquées via Redis et ne bloquent jamais la réponse.
    security_alerts_enabled: bool = True
    security_alert_email: str = "vanessa@aoriarh.fr"
    frontend_url: str = "http://localhost:3000"
    # URL publique de l'API (pour les liens cliquables dans les emails, ex.
    # désinscription). En prod : https://api.aoriarh.fr
    api_base_url: str = "http://localhost:8000"

    # Stripe
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_publishable_key: str = ""
    # Our own VAT number registered in Stripe (txi_…), printed on invoices.
    # Stripe only lets the dashboard set an account-wide default.
    stripe_account_tax_id: str = ""

    # Stripe price IDs — fill in from the Stripe dashboard once products are created.
    # If empty, billing endpoints return 501 Not Implemented (module disabled).
    stripe_price_solo_monthly: str = ""
    stripe_price_solo_yearly: str = ""
    stripe_price_equipe_monthly: str = ""
    stripe_price_equipe_yearly: str = ""
    stripe_price_groupe_monthly: str = ""
    stripe_price_groupe_yearly: str = ""

    # Add-ons (all monthly recurring, prorated when added mid-cycle)
    stripe_price_addon_user: str = ""
    stripe_price_addon_org: str = ""
    stripe_price_addon_docs: str = ""

    # Booster (one-shot, +200 questions)
    stripe_price_booster: str = ""

    # Redirect URLs after Stripe checkout / portal
    stripe_checkout_success_url: str = ""  # defaults to frontend_url + "/billing?success=1"
    stripe_checkout_cancel_url: str = ""  # defaults to frontend_url + "/billing?canceled=1"
    stripe_portal_return_url: str = ""  # defaults to frontend_url + "/billing"

    # Lien « Laisser un avis » de l'email envoyé après la fin de l'essai.
    # Vide : le bloc avis n'est pas affiché dans l'email.
    google_review_url: str = "https://share.google/oACvT309uniEJYaDI"

    # Admin seed
    seed_admin: bool = False  # Activer uniquement en dev / premier déploiement
    admin_email: str = "hello@aoriarh.fr"
    admin_password: str = ""  # OBLIGATOIRE si seed_admin=true

    # Judilibre API (PISTE — OAuth2 Client Credentials)
    judilibre_client_id: str = ""
    judilibre_client_secret: str = ""
    judilibre_base_url: str = "https://api.piste.gouv.fr/cassation/judilibre/v1.0"
    judilibre_oauth_url: str = "https://oauth.piste.gouv.fr/api/oauth/token"

    # Légifrance / KALI API (PISTE — même OAuth2, API différente)
    # Si client_id/secret vides, utilise les credentials Judilibre (même app PISTE)
    legifrance_client_id: str = ""
    legifrance_client_secret: str = ""
    legifrance_base_url: str = "https://api.piste.gouv.fr/dila/legifrance/lf-engine-app"
    legifrance_oauth_url: str = "https://oauth.piste.gouv.fr/api/oauth/token"

    # Redis (task queue)
    redis_url: str = "redis://localhost:6379"

    # CORS
    backend_cors_origins: str = '["http://localhost:3000"]'

    # --- Démo publique (hero du site marketing → réponse dans l'app) ----------
    # Endpoint public /api/v1/public/ask : un visiteur non authentifié pose une
    # question et obtient une réponse sourcée sur le CORPUS COMMUN uniquement
    # (org démo sans CCN installée). Trois garde-fous : Turnstile + rate-limit
    # IP (dans l'endpoint) + ce plafond de dépense quotidien.
    demo_enabled: bool = True
    # Plafond de dépense LLM/embeddings par JOUR pour toute la démo, en EUR.
    # Au-delà, l'endpoint bascule en « démo pleine, créez un compte ». Le coût
    # réel est en USD (api_usage_logs) : on convertit via usd_eur_rate.
    demo_daily_budget_eur: float = 2.0
    # Bornes de longueur de la question (anti-abus / anti-coût).
    demo_min_question_chars: int = 8
    demo_max_question_chars: int = 1000
    # Rate-limit par IP RÉELLE du visiteur (X-Forwarded-For), partagé entre les
    # workers via Redis (fail-open : si Redis est indisponible on laisse passer,
    # le plafond de budget reste le garde-fou financier).
    demo_max_questions_per_ip_per_minute: int = 2
    demo_max_questions_per_ip_per_day: int = 3
    # Plafond global (toutes IP) par minute — garde-fou anti-flood distribué.
    demo_max_questions_global_per_minute: int = 120
    # Modèle de génération FORCÉ pour la démo : même modèle que l'application
    # (choix produit : la démo doit refléter la qualité réelle). Le plafond
    # demo_daily_budget_eur borne le coût quotidien.
    demo_llm_model: str = "gpt-5.6-terra"
    # Cloudflare Turnstile — secret serveur. Vide = vérification désactivée
    # (dev / rétro-compatible, même logique que brevo_webhook_secret).
    turnstile_secret: str = ""
    # Identité de l'org + user techniques « démo publique » (seedés au démarrage).
    demo_org_name: str = "AORIA RH — Démo publique"
    demo_user_email: str = "demo-public@aoriarh.fr"

    # --- Notifications d'utilisation des outils publics ---------------------
    # Les calculateurs du site marketing envoient uniquement un résumé
    # agrégé/anonymisé après un calcul abouti. Aucun salaire, montant, date,
    # user-agent ou IP en clair n'entre dans l'email.
    tool_usage_notifications_enabled: bool = True
    tool_usage_notification_email: str = "vanessa@aoriarh.fr"
    tool_usage_allowed_origins: str = (
        "https://aoriarh.fr,http://localhost:4321,http://127.0.0.1:4321"
    )
    tool_usage_turnstile_hostnames: str = "aoriarh.fr,localhost,127.0.0.1"

    @field_validator("secret_key")
    @classmethod
    def secret_key_must_be_strong(cls, v: str) -> str:
        if v in ("dev-secret-key", "changeme", "secret", ""):
            raise ValueError(
                "SECRET_KEY non sécurisé. "
                'Générer avec : python -c "import secrets; print(secrets.token_urlsafe(64))"'
            )
        if len(v) < 32:
            raise ValueError("SECRET_KEY doit faire au moins 32 caractères")
        return v

    @model_validator(mode="after")
    def validate_admin_seed(self) -> "Settings":
        if self.app_env.lower() in {"production", "prod"}:
            if not self.brevo_webhook_secret:
                raise ValueError("BREVO_WEBHOOK_SECRET est obligatoire en production")
            if self.demo_enabled and not self.turnstile_secret:
                raise ValueError(
                    "TURNSTILE_SECRET est obligatoire quand la démo est active en production"
                )
        if not self.seed_admin:
            return self
        if not self.admin_password or self.admin_password in ("admin123", "password", "changeme"):
            raise ValueError(
                "SEED_ADMIN=true mais ADMIN_PASSWORD non sécurisé — choisir un mot de passe fort"
            )
        if len(self.admin_password) < 16:
            raise ValueError(
                "SEED_ADMIN=true mais ADMIN_PASSWORD trop court — minimum 16 caractères"
            )
        if not self.admin_email:
            raise ValueError("SEED_ADMIN=true mais ADMIN_EMAIL non défini")
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() in {"production", "prod"}

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def cors_origins(self) -> list[str]:
        import json

        value = self.backend_cors_origins.strip()
        if value.startswith("["):
            configured = json.loads(value)
        else:
            configured = [origin.strip() for origin in value.split(",") if origin.strip()]
        if self.tool_usage_notifications_enabled:
            configured.extend(self.tool_usage_origins)
        return sorted(set(configured))

    @property
    def tool_usage_origins(self) -> set[str]:
        return {
            origin.strip().rstrip("/")
            for origin in self.tool_usage_allowed_origins.split(",")
            if origin.strip()
        }

    @property
    def tool_usage_hostnames(self) -> set[str]:
        return {
            hostname.strip().lower()
            for hostname in self.tool_usage_turnstile_hostnames.split(",")
            if hostname.strip()
        }


settings = Settings()
