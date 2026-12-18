from app.core.config import settings

EMBEDDING_MODEL = settings.voyage_embedding_model

# --- Modèles LLM par étape (centralisés ici pour un changement en une ligne) ---
# Génération de la réponse finale (étape lourde) : piloté par settings.
LLM_MODEL = settings.llm_model
LLM_REASONING_EFFORT = settings.llm_reasoning_effort
# Rédactions (courrier, note de service, lettre, avenant…) repérées par le
# préparateur : modèle plus solide que le modèle courant. Test du 16/12/2026 :
# Luna juste sur le fond pour les questions, Terra plus complet pour un écrit long.
DRAFTING_MODEL = "gpt-5.6-terra"
# Préparateur conversationnel, distinct des recherches compactes.
CONVERSATION_PLANNER_MODEL = "gpt-6-luna"
# "low" : plans équivalents sur le banc de 5 questions (nov. 2026), 3-10 s au
# lieu de 9-28 s en "medium".
CONVERSATION_PLANNER_REASONING_EFFORT = "low"
# Planificateur compact de recherche et classifieur d'intention (démo publique,
# recherche documentaire, bac à sable). gpt-5-mini a été retiré par OpenAI
# (constaté le 18/12/2026) : même modèle que le préparateur, qui refuse
# l'effort "minimal" (valeurs : none, low, medium, high, xhigh).
EXPAND_MODEL = CONVERSATION_PLANNER_MODEL
EXPAND_REASONING_EFFORT = "low"

CHUNK_SIZE = 1024
CHUNK_OVERLAP = 100
# Plafond d'un passage indexé (tokens cl100k). Voyage compte 10 à 40 % de tokens
# de plus (mesure du 17/12/2026, le plus sur les tableaux) ; voyage-law-2 lit
# 16 000 tokens et rerank-3 refuse une paire au-delà de 32 000. Un passage plus
# long n'est pas indexé : le document passe en erreur, visible dans l'admin.
MAX_INDEXED_CHUNK_TOKENS = 8000

TOP_K = 20
RERANK_MODEL = "rerank-3"

# Legislation floor: number of "written-law" candidates pulled by the auxiliary
# legislation-only retrieval and injected into the candidate pool, so codified
# articles always reach the reranker even when jurisprudence dominates the main
# hybrid search. The reranker still decides which (if any) make the final cut.
LEGISLATION_FLOOR_TOP = 5

# Candidats CCN supplémentaires soumis au classement commun, sans repêchage.
CCN_FLOOR_TOP = 5

CONDENSE_HISTORY_LIMIT = 6

RAG_TIMEOUT_PER_STEP = 60.0

# Chemin STREAMING (le seul utilisé par le front) : filets de sécurité.
# Principe directeur (Vanessa, 28/07) : ne JAMAIS couper une réponse qui
# avance, même lentement — mieux vaut long et complet que rapide et tronqué.
# On ne coupe que ce qui est réellement MORT (plus rien à attendre).
# - CONTEXT : préparation du contexte (étapes 0-5, normal ~10 s). Chaque
#   étape a déjà sa borne RAG_TIMEOUT_PER_STEP ; cette borne globale ne
#   vise que le blocage franc → erreur propre « réessayez ».
# - STREAM_IDLE : INACTIVITÉ de la génération, réarmée à chaque token reçu.
#   Une réponse lente mais vivante n'est jamais interrompue (l'incident du
#   27/07 — 13 min 39 en continu — serait allé au bout) ; seul un flux
#   silencieux pendant 3 min est abandonné, en conservant le déjà-émis.
RAG_TIMEOUT_CONTEXT = 120.0
RAG_TIMEOUT_STREAM_IDLE = 180.0
# Au-delà de ce délai sans progression (contexte ou génération), on envoie un
# message de patience à l'utilisateur (« ça prend plus de temps que
# d'habitude… ») plutôt que de le laisser devant un écran figé. Purement
# informatif : ne coupe rien.
RAG_SLOW_NOTICE = 15.0
