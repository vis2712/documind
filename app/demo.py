"""One-click public demo: "Try the demo" signs a visitor in to a temporary guest account that already
contains the sample documents, so they can ask questions straight away without signing up.

- The sample files (DEMO_DOCS_DIR) are ingested once, through the normal pipeline, into a template account.
- Each guest gets its own copy of the template's documents and chunks (embeddings included) in one
  transaction. Starting a demo makes no OCR or embedding calls, and guests never see each other's chats.
- Guests are limited (questions, documents, new guests per hour) and are deleted with their chats and
  files DEMO_TTL_HOURS after they start. Nobody can sign in to a guest or template account with a password."""

import logging
import secrets
import uuid
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, HTTPException, status
from fastapi.responses import JSONResponse

from app.auth import Token, create_access_token, password_hasher
from app.config import settings
from app.db import get_pool
from app.jobs import enqueue_ingestion
from app.storage import get_storage

log = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["demo"])

# The .invalid domain can't be registered through /auth/register, so these never clash with real users.
TEMPLATE_EMAIL = "demo-template@documind.invalid"
CONTENT_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
UNFINISHED = {"pending", "queued", "processing"}
SUGGESTED_QUESTIONS = [  # match the sample corpus in evals/corpus
    "What is the total amount due on invoice KL-2026-0147?",
    "How many days of paid annual leave do employees get?",
    "When is the server maintenance window?",  # only in the scanned notice: needs OCR
    "Who is the CEO of Kestrel Labs?",  # not in the documents: the answer should say so
]
_TEMPLATE_LOCK = 7_301_975  # Postgres advisory lock id: one process at a time sets up the template
_unusable_hash: str | None = None


class DemoSession(Token):
    max_questions: int
    max_documents: int
    ttl_hours: int
    suggested_questions: list[str]


def _no_password() -> str:
    """The hash of a random secret that nobody knows, so password login to these accounts always fails."""
    global _unusable_hash
    if _unusable_hash is None:
        _unusable_hash = password_hasher.hash(secrets.token_urlsafe(32))
    return _unusable_hash


def sample_files() -> list[Path]:
    root = Path(settings.demo_docs_dir)
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.suffix.lower() in CONTENT_TYPES)


async def _template() -> tuple[str | None, list[dict]]:
    """The template account's id and documents (None and [] if it doesn't exist yet)."""
    async with get_pool().connection() as conn:
        cur = await conn.execute("SELECT id FROM users WHERE email = %s", (TEMPLATE_EMAIL,))
        row = await cur.fetchone()
        if row is None:
            return None, []
        template_id = str(row["id"])
        cur = await conn.execute(
            "SELECT id, filename, content_type, status, num_pages, num_chunks, ocr_pages, storage_key "
            "FROM documents WHERE owner_id = %s ORDER BY filename",
            (template_id,),
        )
        return template_id, await cur.fetchall()


async def prepare_template(background: BackgroundTasks, retry_unfinished: bool = False) -> None:
    """Adds any missing sample file to the template account and queues its ingestion.

    With retry_unfinished (used at startup) it also re-queues sample documents that failed or never
    finished, e.g. because the stack was restarted mid-ingestion. Ingestion is idempotent, so that's safe."""
    files = sample_files()
    if not files:
        log.warning("DEMO_ENABLED is on but %s has no PDF, PNG or JPG files", settings.demo_docs_dir)
    queued = []
    async with get_pool().connection() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_TEMPLATE_LOCK,))
        cur = await conn.execute("SELECT id FROM users WHERE email = %s", (TEMPLATE_EMAIL,))
        row = await cur.fetchone()
        if row is None:
            cur = await conn.execute(
                "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id",
                (TEMPLATE_EMAIL, _no_password()),
            )
            row = await cur.fetchone()
        template_id = str(row["id"])

        cur = await conn.execute("SELECT id, filename, status FROM documents WHERE owner_id = %s", (template_id,))
        existing = {d["filename"]: d for d in await cur.fetchall()}
        for path in files:
            doc = existing.get(path.name)
            if doc is None:
                doc_id = uuid.uuid4()
                content_type = CONTENT_TYPES[path.suffix.lower()]
                key = f"{template_id}/{doc_id}{path.suffix.lower()}"
                await get_storage().save(key, path.read_bytes(), content_type)
                await conn.execute(
                    "INSERT INTO documents (id, owner_id, filename, content_type, status, storage_key) "
                    "VALUES (%s, %s, %s, %s, 'queued', %s)",
                    (doc_id, template_id, path.name, content_type, key),
                )
                queued.append(doc_id)
            elif retry_unfinished and doc["status"] != "ready":
                await conn.execute("UPDATE documents SET status = 'queued', error = NULL WHERE id = %s", (doc["id"],))
                queued.append(doc["id"])

    for doc_id in queued:  # after the commit, so the worker can see the rows
        await enqueue_ingestion(doc_id, background)
    if queued:
        log.info("Demo: queued %d sample document(s) for ingestion", len(queued))


async def create_guest(template_id: str, template_docs: list[dict]) -> str:
    """Creates a guest account holding copies of the template's ready documents and their chunks."""
    storage = get_storage()
    async with get_pool().connection() as conn, conn.transaction():
        cur = await conn.execute(
            "INSERT INTO users (email, password_hash, expires_at) "
            "VALUES (%s, %s, now() + make_interval(hours => %s)) RETURNING id",
            (f"guest-{uuid.uuid4().hex[:12]}@demo.invalid", _no_password(), settings.demo_ttl_hours),
        )
        guest_id = str((await cur.fetchone())["id"])
        for doc in template_docs:
            if doc["status"] != "ready":
                continue
            new_id = uuid.uuid4()
            # Each guest gets its own file, so deleting a document never affects anyone else.
            key = f"{guest_id}/{new_id}{Path(doc['storage_key']).suffix}"
            await storage.save(key, await storage.read(doc["storage_key"]), doc["content_type"])
            await conn.execute(
                "INSERT INTO documents (id, owner_id, filename, content_type, status, num_pages, num_chunks, "
                "ocr_pages, attempts, storage_key, created_at) "
                "VALUES (%s, %s, %s, %s, 'ready', %s, %s, %s, 1, %s, clock_timestamp())",
                (
                    new_id,
                    guest_id,
                    doc["filename"],
                    doc["content_type"],
                    doc["num_pages"],
                    doc["num_chunks"],
                    doc["ocr_pages"],
                    key,
                ),
            )
            await conn.execute(
                "INSERT INTO chunks (document_id, owner_id, page, chunk_index, content, embedding, is_ocr) "
                "SELECT %s, %s, page, chunk_index, content, embedding, is_ocr FROM chunks WHERE document_id = %s",
                (new_id, guest_id, doc["id"]),
            )
    return guest_id


async def delete_expired_guests() -> int:
    """Deletes guest accounts past their expiry, with their documents, chunks, chats and files."""
    async with get_pool().connection() as conn, conn.transaction():
        cur = await conn.execute("SELECT id::text AS id FROM users WHERE expires_at < now()")
        ids = [r["id"] for r in await cur.fetchall()]
        if not ids:
            return 0
        cur = await conn.execute(
            "DELETE FROM documents WHERE owner_id = ANY(%s) RETURNING storage_key", (ids,)
        )  # chunks cascade
        keys = [r["storage_key"] for r in await cur.fetchall() if r["storage_key"]]
        await conn.execute("DELETE FROM conversations WHERE owner_id = ANY(%s)", (ids,))  # messages cascade
        await conn.execute("DELETE FROM users WHERE id = ANY(%s::uuid[])", (ids,))
    for key in keys:
        try:
            await get_storage().delete(key)
        except Exception:
            log.warning("Could not delete file %s of an expired demo guest", key, exc_info=True)
    log.info("Demo: deleted %d expired guest account(s)", len(ids))
    return len(ids)


async def _guest_usage(user_id: str) -> dict | None:
    """Questions asked and documents held by a guest; None for a regular account."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            """
            SELECT (SELECT count(*) FROM messages m JOIN conversations c ON c.id = m.conversation_id
                    WHERE c.owner_id = %(u)s AND m.role = 'assistant') AS questions,
                   (SELECT count(*) FROM documents WHERE owner_id = %(u)s) AS documents
            FROM users WHERE id = %(u)s::uuid AND expires_at IS NOT NULL
            """,
            {"u": user_id},
        )
        return await cur.fetchone()


async def check_question_quota(user_id: str) -> None:
    """Raises 429 once a guest has used up their questions. Regular accounts aren't limited."""
    usage = await _guest_usage(user_id)
    if usage and usage["questions"] >= settings.demo_max_questions:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"This demo session allows {settings.demo_max_questions} questions. "
            "Sign out and start a new demo to keep going.",
        )


async def check_document_quota(user_id: str) -> None:
    """Raises 429 when a guest already holds the maximum number of documents."""
    usage = await _guest_usage(user_id)
    if usage and usage["documents"] >= settings.demo_max_documents:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Demo accounts can hold up to {settings.demo_max_documents} documents. Delete one to upload another.",
        )


@router.get("/demo")
async def demo_status():
    """Whether this server offers the one-click demo (the UI shows its button only if it does)."""
    return {"enabled": settings.demo_enabled}


@router.post(
    "/demo",
    response_model=DemoSession,
    responses={
        404: {"description": "The demo is not enabled"},
        429: {"description": "Too many demo sessions started in the last hour"},
        503: {"description": "The sample documents are still being indexed; retry shortly"},
    },
)
async def start_demo(background: BackgroundTasks):
    """Signs in to a new temporary guest account that already contains the sample documents."""
    if not settings.demo_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The demo is not enabled on this server")
    await delete_expired_guests()

    template_id, docs = await _template()
    missing = {p.name for p in sample_files()} - {d["filename"] for d in docs}
    if template_id is None or missing or any(d["status"] in UNFINISHED for d in docs):
        await prepare_template(background)  # FastAPI still runs `background` for a returned response
        return JSONResponse(
            {"detail": "The demo is being prepared (indexing the sample documents). Try again in a minute."},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={"Retry-After": "30"},
        )

    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT count(*) AS n FROM users WHERE expires_at IS NOT NULL AND created_at > now() - interval '1 hour'"
        )
        if (await cur.fetchone())["n"] >= settings.demo_max_new_per_hour:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "The demo is busy right now. Try again later.")

    guest_id = await create_guest(template_id, docs)
    log.info("Demo: started guest %s", guest_id)
    return DemoSession(
        access_token=create_access_token(guest_id),
        expires_in=settings.jwt_expire_minutes * 60,
        max_questions=settings.demo_max_questions,
        max_documents=settings.demo_max_documents,
        ttl_hours=settings.demo_ttl_hours,
        suggested_questions=SUGGESTED_QUESTIONS,
    )
