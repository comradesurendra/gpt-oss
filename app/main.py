import io
import os
import logging
from typing import Optional

from fastapi import FastAPI, File, Form, UploadFile, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from openai import OpenAI

try:
    from pypdf import PdfReader
except Exception:  # pragma: no cover
    PdfReader = None  # type: ignore

try:
    from docx import Document  # type: ignore
except Exception:  # pragma: no cover
    Document = None  # type: ignore


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("app")

app = FastAPI(title="FastAPI OSS LLM Gateway", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class AskResponse(BaseModel):
    model: str
    response: str
    input_characters: int
    truncated: bool


def get_openai_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY", "nokey")

    if not base_url:
        raise RuntimeError(
            "OPENAI_BASE_URL is not set. Point it to an OpenAI-compatible endpoint (e.g., Ollama/vLLM/LM Studio)."
        )

    client = OpenAI(base_url=base_url, api_key=api_key)
    return client


def extract_text_from_upload(filename: str, data: bytes) -> str:
    name_lower = (filename or "").lower()

    # TXT
    if name_lower.endswith(".txt") or name_lower == "":
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("latin-1", errors="ignore")

    # PDF
    if name_lower.endswith(".pdf"):
        if PdfReader is None:
            raise HTTPException(status_code=400, detail="PDF support not installed (pypdf)")
        reader = PdfReader(io.BytesIO(data))
        text_chunks = []
        for page in reader.pages:
            text_chunks.append(page.extract_text() or "")
        return "\n".join(text_chunks).strip()

    # DOCX
    if name_lower.endswith(".docx"):
        if Document is None:
            raise HTTPException(status_code=400, detail="DOCX support not installed (python-docx)")
        doc = Document(io.BytesIO(data))
        paragraphs = [p.text for p in doc.paragraphs]
        return "\n".join(paragraphs).strip()

    raise HTTPException(status_code=415, detail="Unsupported file type. Use .txt, .pdf, or .docx")


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.post("/v1/ask", response_model=AskResponse)
async def ask(
    prompt: str = Form(..., description="Instruction or question to the model"),
    text: Optional[str] = Form(None, description="Optional inline text content"),
    file: Optional[UploadFile] = File(None, description="Optional file: .txt, .pdf, .docx"),
    model: Optional[str] = Form(None, description="Override model id; defaults to env MODEL_ID"),
    temperature: float = Form(0.2),
    max_tokens: int = Form(512),
):
    client = get_openai_client()
    model_id = model or os.getenv("MODEL_ID", "gpt-oss")

    attached_text = text or ""
    if file is not None:
        file_bytes = await file.read()
        if len(file_bytes) == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty")
        extracted = extract_text_from_upload(file.filename, file_bytes)
        attached_text = (attached_text + "\n\n" + extracted).strip() if attached_text else extracted

    # Basic safety limits for extremely large inputs
    max_chars = int(os.getenv("MAX_ATTACHED_CHARS", "120000"))
    truncated = False
    if len(attached_text) > max_chars:
        attached_text = attached_text[:max_chars]
        truncated = True

    user_message_parts = [f"PROMPT:\n{prompt}" ]
    if attached_text:
        user_message_parts.append("\nATTACHED_CONTENT (use if relevant):\n" + attached_text)
    user_message = "\n\n".join(user_message_parts)

    try:
        completion = client.chat.completions.create(
            model=model_id,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a careful assistant. Follow the user's prompt strictly. "
                        "When additional content is provided, use it only to the extent it helps answer the prompt."
                    ),
                },
                {"role": "user", "content": user_message},
            ],
            temperature=temperature,
            max_tokens=max_tokens,
        )
    except Exception as exc:  # Surface backend errors clearly
        logger.exception("LLM call failed")
        raise HTTPException(status_code=502, detail=f"LLM backend error: {exc}")

    text_out = completion.choices[0].message.content if completion.choices else ""

    return AskResponse(
        model=model_id,
        response=text_out or "",
        input_characters=len(attached_text),
        truncated=truncated,
    )
