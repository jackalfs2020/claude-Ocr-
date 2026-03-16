# -*- coding: utf-8 -*-
"""
Folio-OCR Server - 智谱 GLM-OCR 云端 API 版
三栏文档 OCR 工作台（无需本地 Ollama/GPU）
"""
import os
import uuid
import time
import asyncio
import base64
import logging
import shutil
import sqlite3
from contextlib import contextmanager
import httpx
from pathlib import Path
from datetime import datetime
from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, UploadFile, File, HTTPException, Query
import json
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import re
from html.parser import HTMLParser
from urllib.parse import quote
import fitz
from PIL import Image
import io
from pydantic import BaseModel
from docx import Document as DocxDocument
from docx.shared import Pt, RGBColor
from docx.oxml.ns import qn
from docx.enum.section import WD_SECTION_START
from docx.enum.text import WD_ALIGN_PARAGRAPH

# 智谱 GLM-OCR API 配置
GLM_API_KEY = os.getenv("GLM_API_KEY", "").strip()
GLM_API_BASE = os.getenv("GLM_API_BASE", "https://open.bigmodel.cn/api/paas/v4").rstrip("/")
GLM_MODEL = os.getenv("GLM_MODEL", "glm-ocr")

LOG_FILE = Path(__file__).parent / "server.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger.info(f"=== Server starting (GLM API), log: {LOG_FILE} ===")

app = FastAPI(title="Folio-OCR Service (GLM API)", version="4.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

# LaTeX → Unicode
_LATEX_MAP_FILE = Path(__file__).parent / "latex_unicode.json"
with open(_LATEX_MAP_FILE, "r", encoding="utf-8") as _f:
    _LATEX_DATA = json.load(_f)
_LATEX_SIMPLE: list[tuple[str, str]] = sorted(
    _LATEX_DATA["simple"].items(), key=lambda x: -len(x[0])
)
_LATEX_FRACTIONS: dict[str, str] = _LATEX_DATA.get("fractions", {})
_CIRCLED = {str(i): chr(0x2460 + i - 1) for i in range(1, 21)}

DB_PATH = Path(os.environ.get("DB_PATH", Path(__file__).parent / "folio_ocr.db"))


def _init_db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS documents (
            doc_id TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pages (
            doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
            num INTEGER NOT NULL,
            filename TEXT NOT NULL,
            ocr_text TEXT,
            ocr_regions TEXT,
            ocr_time REAL,
            PRIMARY KEY (doc_id, num)
        );
    """)
    conn.commit()
    conn.close()


@contextmanager
def get_db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_init_db()

_http_client: httpx.AsyncClient | None = None

# --- 智谱 GLM-OCR 云端 API ---
MIME_MAP = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "webp": "image/webp",
}


def _postprocess(text: str) -> str:
    """Strip markdown fences and convert LaTeX to Unicode."""
    text = re.sub(r"^```\w*\n?", "", text.strip())
    text = re.sub(r"\n?```$", "", text.strip())
    text = _latex_to_unicode(text)
    return text.strip()


def _latex_to_unicode(text: str) -> str:
    text = re.sub(
        r"\$\\textcircled\{(\d+)\}\$",
        lambda m: _CIRCLED.get(m.group(1), m.group(0)),
        text,
    )

    def _replace_frac(m):
        num, den = m.group(1), m.group(2)
        key = f"{num}/{den}"
        return _LATEX_FRACTIONS.get(key, f"{num}/{den}")

    text = re.sub(r"\$\\frac\{([^}]+)\}\{([^}]+)\}\$", _replace_frac, text)

    for latex_cmd, unicode_char in _LATEX_SIMPLE:
        token = f"${latex_cmd}$"
        if token in text:
            text = text.replace(token, unicode_char)

    text = re.sub(r"\$\\\([a-zA-Z]+)\$", lambda m: "\\" + m.group(1), text)
    return text


async def ocr_with_glm_api(image_path: str) -> str:
    """调用智谱 GLM-OCR 云端 API 进行 OCR，返回整页 Markdown 文本。"""
    img_path = Path(image_path)
    suffix = img_path.suffix.lower().lstrip(".")
    mime = MIME_MAP.get(suffix, "image/png")

    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()

    data_uri = f"data:{mime};base64,{b64}"

    url = f"{GLM_API_BASE}/layout_parsing"
    headers = {
        "Authorization": GLM_API_KEY,
        "Content-Type": "application/json",
    }
    payload = {"model": GLM_MODEL, "file": data_uri}

    async with httpx.AsyncClient(timeout=180.0) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        result = resp.json()

    content = result.get("content", "")
    if not content and "choices" in result:
        content = (
            result["choices"][0].get("message", {}).get("content", "")
            if result["choices"]
            else ""
        )
    return content or ""


def pdf_to_images(pdf_path: str, output_dir: Path) -> list[str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    filenames = []
    mat = fitz.Matrix(2.0, 2.0)
    doc = fitz.open(pdf_path)
    for page_num, page in enumerate(doc):
        pix = page.get_pixmap(matrix=mat)
        filename = f"page_{page_num + 1:03d}.png"
        pix.save(str(output_dir / filename))
        filenames.append(filename)
    doc.close()
    return filenames


def _safe_doc_path(doc_id: str, filename: str = "") -> Path:
    doc_dir = (UPLOAD_DIR / doc_id).resolve()
    if not str(doc_dir).startswith(str(UPLOAD_DIR.resolve())):
        raise HTTPException(403, "Invalid document ID")
    if filename:
        file_path = (doc_dir / filename).resolve()
        if not str(file_path).startswith(str(doc_dir)):
            raise HTTPException(403, "Invalid filename")
        return file_path
    return doc_dir


@app.on_event("startup")
async def startup_event():
    global _http_client
    _http_client = httpx.AsyncClient(timeout=httpx.Timeout(300.0))
    with get_db() as conn:
        rows = conn.execute("SELECT doc_id FROM documents").fetchall()
        known_ids = {r["doc_id"] for r in rows}
    for child in UPLOAD_DIR.iterdir():
        if child.is_dir() and child.name not in known_ids:
            logger.info(f"[cleanup] Removing orphan directory: {child}")
            shutil.rmtree(child, ignore_errors=True)


@app.on_event("shutdown")
async def shutdown_event():
    global _http_client
    if _http_client:
        await _http_client.aclose()


@app.get("/", response_class=HTMLResponse)
async def root():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()


@app.get("/api/status")
async def status():
    """检查 API Key 是否配置及智谱服务是否可达。"""
    api_configured = bool(GLM_API_KEY)
    api_reachable = False
    if api_configured:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(
                    f"{GLM_API_BASE}/models",
                    headers={"Authorization": GLM_API_KEY},
                )
                api_reachable = resp.status_code == 200
        except Exception:
            pass
    return {
        "status": "ready" if api_configured else "no_api_key",
        "api_configured": api_configured,
        "api_reachable": api_reachable,
        "model": GLM_MODEL,
        "model_loaded": api_configured,
        "layout_loaded": True,
    }


@app.post("/api/load-model")
async def load_model_endpoint():
    """云端 API 无需加载模型，直接返回成功。"""
    return {"success": True, "message": "使用云端 API，无需加载模型"}


ALLOWED_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".pdf"}


@app.post("/api/upload")
async def upload_files(files: list[UploadFile] = File(...)):
    if not files:
        raise HTTPException(400, "No files provided")
    for f in files:
        if Path(f.filename).suffix.lower() not in ALLOWED_SUFFIXES:
            raise HTTPException(400, f"Unsupported file type: {f.filename}")

    file_data: list[tuple[str, str, bytes]] = []
    for f in files:
        suffix = Path(f.filename).suffix.lower()
        content = await f.read()
        file_data.append((f.filename, suffix, content))

    doc_id = str(uuid.uuid4())
    doc_dir = UPLOAD_DIR / doc_id
    doc_dir.mkdir(parents=True, exist_ok=True)

    display_name = file_data[0][0] if len(file_data) == 1 else f"{len(file_data)} files"
    created_at = datetime.now().isoformat()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO documents (doc_id, filename, created_at) VALUES (?, ?, ?)",
            (doc_id, display_name, created_at),
        )

    async def generate():
        page_num = 0
        yield f"data: {json.dumps({'type': 'init', 'doc_id': doc_id, 'filename': display_name})}\n\n"

        for fname, suffix, content in file_data:
            if suffix == ".pdf":
                pdf_path = doc_dir / f"src_{uuid.uuid4().hex[:8]}.pdf"
                with open(pdf_path, "wb") as fp:
                    fp.write(content)
                mat = fitz.Matrix(2.0, 2.0)
                doc = fitz.open(str(pdf_path))
                for fitz_page in doc:
                    page_num += 1
                    pix = fitz_page.get_pixmap(matrix=mat)
                    img_name = f"page_{page_num:03d}.png"
                    pix.save(str(doc_dir / img_name))
                    with get_db() as conn:
                        conn.execute(
                            "INSERT INTO pages (doc_id, num, filename) VALUES (?, ?, ?)",
                            (doc_id, page_num, img_name),
                        )
                    page_info = {
                        "num": page_num,
                        "filename": img_name,
                        "image_url": f"/api/images/{doc_id}/{img_name}",
                        "ocr_text": None,
                        "ocr_regions": None,
                        "ocr_time": None,
                    }
                    yield f"data: {json.dumps({'type': 'page', 'page': page_info})}\n\n"
                    await asyncio.sleep(0)
                doc.close()
                pdf_path.unlink(missing_ok=True)
            else:
                page_num += 1
                img_name = f"page_{page_num:03d}{suffix}"
                with open(doc_dir / img_name, "wb") as fp:
                    fp.write(content)
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO pages (doc_id, num, filename) VALUES (?, ?, ?)",
                        (doc_id, page_num, img_name),
                    )
                page_info = {
                    "num": page_num,
                    "filename": img_name,
                    "image_url": f"/api/images/{doc_id}/{img_name}",
                    "ocr_text": None,
                    "ocr_regions": None,
                    "ocr_time": None,
                }
                yield f"data: {json.dumps({'type': 'page', 'page': page_info})}\n\n"
                await asyncio.sleep(0)

        yield f"data: {json.dumps({'type': 'done', 'page_count': page_num})}\n\n"
        logger.info(f"[upload] {display_name} -> {doc_id}, {page_num} page(s)")

    return StreamingResponse(generate(), media_type="text/event-stream")


@app.get("/api/images/{doc_id}/{filename}")
async def get_image(doc_id: str, filename: str):
    file_path = _safe_doc_path(doc_id, filename)
    if not file_path.exists():
        raise HTTPException(404, "Image not found")
    return FileResponse(file_path, media_type="image/png")


@app.post("/api/ocr/{doc_id}/{page_num}")
async def ocr_single_page(doc_id: str, page_num: int, layout: bool = Query(True)):
    with get_db() as conn:
        page = conn.execute(
            "SELECT * FROM pages WHERE doc_id=? AND num=?", (doc_id, page_num)
        ).fetchone()
    if page is None:
        raise HTTPException(404, f"Page {page_num} not found")

    if page["ocr_text"] is not None:
        return {
            "doc_id": doc_id,
            "page_num": page_num,
            "text": page["ocr_text"],
            "regions": json.loads(page["ocr_regions"]) if page["ocr_regions"] else [],
            "time": page["ocr_time"],
            "cached": True,
        }

    image_path = _safe_doc_path(doc_id, page["filename"])
    if not image_path.exists():
        raise HTTPException(404, "Image file not found")

    if not GLM_API_KEY:
        raise HTTPException(500, "请在 .env 中配置 GLM_API_KEY")

    try:
        t0 = time.time()
        raw = await ocr_with_glm_api(str(image_path))
        text = _postprocess(raw)
        elapsed = round(time.time() - t0, 2)
        regions = []

        with get_db() as conn:
            conn.execute(
                "UPDATE pages SET ocr_text=?, ocr_regions=?, ocr_time=? WHERE doc_id=? AND num=?",
                (text, json.dumps(regions), elapsed, doc_id, page_num),
            )

        return {
            "doc_id": doc_id,
            "page_num": page_num,
            "text": text,
            "regions": regions,
            "time": elapsed,
            "cached": False,
        }
    except httpx.HTTPStatusError as e:
        logger.error(f"[OCR] API error: {e.response.text}", exc_info=True)
        raise HTTPException(500, f"OCR API 错误: {e.response.status_code}")
    except Exception as e:
        logger.error(f"[OCR] Error: {e}", exc_info=True)
        raise HTTPException(500, f"OCR 失败: {e}")


@app.post("/api/ocr/{doc_id}/all")
async def ocr_all_pages(doc_id: str, layout: bool = Query(True)):
    with get_db() as conn:
        doc_row = conn.execute(
            "SELECT * FROM documents WHERE doc_id=?", (doc_id,)
        ).fetchone()
        if doc_row is None:
            raise HTTPException(404, "Document not found")
        pages = conn.execute(
            "SELECT * FROM pages WHERE doc_id=? ORDER BY num", (doc_id,)
        ).fetchall()

    results = []
    for page in pages:
        if page["ocr_text"] is not None:
            results.append({
                "page_num": page["num"],
                "text": page["ocr_text"],
                "regions": json.loads(page["ocr_regions"]) if page["ocr_regions"] else [],
                "time": page["ocr_time"],
                "cached": True,
            })
            continue

        image_path = _safe_doc_path(doc_id, page["filename"])
        try:
            t0 = time.time()
            raw = await ocr_with_glm_api(str(image_path))
            text = _postprocess(raw)
            elapsed = round(time.time() - t0, 2)
            regions = []
            with get_db() as conn:
                conn.execute(
                    "UPDATE pages SET ocr_text=?, ocr_regions=?, ocr_time=? WHERE doc_id=? AND num=?",
                    (text, json.dumps(regions), elapsed, doc_id, page["num"]),
                )
            results.append({
                "page_num": page["num"],
                "text": text,
                "regions": regions,
                "time": elapsed,
                "cached": False,
            })
        except Exception as e:
            logger.error(f"[OCR] Page {page['num']} error: {e}", exc_info=True)
            results.append({
                "page_num": page["num"],
                "text": None,
                "regions": [],
                "time": None,
                "error": str(e),
            })

    return {
        "doc_id": doc_id,
        "filename": doc_row["filename"],
        "results": results,
    }


@app.delete("/api/documents/{doc_id}")
async def delete_document(doc_id: str):
    with get_db() as conn:
        row = conn.execute("SELECT doc_id FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Document not found")
        conn.execute("DELETE FROM documents WHERE doc_id=?", (doc_id,))
    doc_dir = _safe_doc_path(doc_id)
    if doc_dir.exists():
        shutil.rmtree(doc_dir, ignore_errors=True)
    logger.info(f"[delete] Document {doc_id} removed")
    return {"success": True}


class _SaveTextRequest(BaseModel):
    text: str


@app.put("/api/pages/{doc_id}/{page_num}/text")
async def save_page_text(doc_id: str, page_num: int, req: _SaveTextRequest):
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE pages SET ocr_text=? WHERE doc_id=? AND num=?",
            (req.text, doc_id, page_num),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Page not found")
    return {"success": True}


@app.get("/api/documents")
async def list_documents():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT d.doc_id, d.filename, d.created_at,
                   COUNT(p.num) AS page_count,
                   SUM(CASE WHEN p.ocr_text IS NOT NULL THEN 1 ELSE 0 END) AS ocr_count
            FROM documents d
            LEFT JOIN pages p ON d.doc_id = p.doc_id
            GROUP BY d.doc_id
            ORDER BY d.created_at DESC
        """).fetchall()
    return [
        {
            "doc_id": r["doc_id"],
            "filename": r["filename"],
            "created_at": r["created_at"],
            "page_count": r["page_count"],
            "ocr_count": r["ocr_count"],
        }
        for r in rows
    ]


@app.get("/api/documents/{doc_id}")
async def get_document(doc_id: str):
    with get_db() as conn:
        doc_row = conn.execute(
            "SELECT * FROM documents WHERE doc_id=?", (doc_id,)
        ).fetchone()
        if doc_row is None:
            raise HTTPException(404, "Document not found")
        pages = conn.execute(
            "SELECT * FROM pages WHERE doc_id=? ORDER BY num", (doc_id,)
        ).fetchall()

    return {
        "doc_id": doc_row["doc_id"],
        "filename": doc_row["filename"],
        "created_at": doc_row["created_at"],
        "pages": [
            {
                "num": p["num"],
                "filename": p["filename"],
                "image_url": f"/api/images/{doc_id}/{p['filename']}",
                "ocr_text": p["ocr_text"],
                "ocr_regions": json.loads(p["ocr_regions"]) if p["ocr_regions"] else None,
                "ocr_time": p["ocr_time"],
            }
            for p in pages
        ],
    }


# --- DOCX Export ---
class _ExportPage(BaseModel):
    num: int
    text: str


class _ExportRequest(BaseModel):
    pages: list[_ExportPage]
    title: str | None = None


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows: list[list[str]] = []
        self._in_cell = False
        self._cell_text = ""
        self._current_row: list[str] = []
        self._is_header_row = False
        self.header_row_indices: set[int] = set()

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "tr":
            self._current_row = []
            self._is_header_row = False
        elif tag in ("td", "th"):
            self._in_cell = True
            self._cell_text = ""
            if tag == "th":
                self._is_header_row = True

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("td", "th"):
            self._in_cell = False
            self._current_row.append(self._cell_text.strip())
        elif tag == "tr":
            if self._current_row:
                if self._is_header_row:
                    self.header_row_indices.add(len(self.rows))
                self.rows.append(self._current_row)

    def handle_data(self, data):
        if self._in_cell:
            self._cell_text += data


def _parse_md_table(lines: list[str]) -> list[list[str]]:
    rows = []
    for line in lines:
        stripped = line.strip()
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if all(re.match(r"^[-:]+$", c) for c in cells if c):
            continue
        rows.append(cells)
    return rows


def _parse_ocr_text(text: str) -> list[dict]:
    elements = []
    parts = re.split(r"(<table[^>]*>[\s\S]*?</table>)", text, flags=re.IGNORECASE)

    for part in parts:
        if part.strip().lower().startswith("<table"):
            parser = _TableParser()
            parser.feed(part)
            if parser.rows:
                elements.append({
                    "type": "table",
                    "rows": parser.rows,
                    "header_rows": parser.header_row_indices,
                })
            continue

        lines = part.split("\n")
        md_table_buf = []

        def flush_md_table():
            if not md_table_buf:
                return
            rows = _parse_md_table(md_table_buf)
            if rows:
                elements.append({
                    "type": "table",
                    "rows": rows,
                    "header_rows": {0},
                })
            md_table_buf.clear()

        for line in lines:
            trimmed = line.strip()
            if "|" in trimmed and (trimmed.startswith("|") or re.search(r"\w\s*\|", trimmed)):
                md_table_buf.append(trimmed)
                continue
            if md_table_buf:
                flush_md_table()
            if trimmed.startswith("### "):
                elements.append({"type": "heading", "level": 3, "text": trimmed[4:]})
            elif trimmed.startswith("## "):
                elements.append({"type": "heading", "level": 2, "text": trimmed[3:]})
            elif trimmed.startswith("# "):
                elements.append({"type": "heading", "level": 1, "text": trimmed[2:]})
            elif trimmed:
                elements.append({"type": "paragraph", "text": trimmed})

        flush_md_table()

    return elements


def _build_docx(title: str, pages: list[_ExportPage]) -> io.BytesIO:
    doc = DocxDocument()
    style = doc.styles["Normal"]
    font = style.font
    font.name = "Calibri"
    font.size = Pt(11)
    rpr = style.element.get_or_add_rPr()
    ea_font = rpr.makeelement(qn("w:rFonts"), {qn("w:eastAsia"): "微软雅黑"})
    rpr.append(ea_font)

    multi_page = len(pages) > 1
    if multi_page:
        doc.add_heading(title, level=0)

    for idx, page in enumerate(pages):
        if multi_page and idx > 0:
            doc.add_section(WD_SECTION_START.NEW_PAGE)

        elements = _parse_ocr_text(page.text or "")

        for elem in elements:
            if elem["type"] == "heading":
                doc.add_heading(elem["text"], level=elem["level"])
            elif elem["type"] == "paragraph":
                para = doc.add_paragraph()
                text = elem["text"]
                parts = re.split(r"(\*\*.*?\*\*|\*.*?\*)", text)
                for p in parts:
                    if p.startswith("**") and p.endswith("**"):
                        run = para.add_run(p[2:-2])
                        run.bold = True
                    elif p.startswith("*") and p.endswith("*") and len(p) > 2:
                        run = para.add_run(p[1:-1])
                        run.italic = True
                    else:
                        para.add_run(p)
            elif elem["type"] == "table":
                rows = elem["rows"]
                if not rows:
                    continue
                n_cols = max(len(r) for r in rows)
                tbl = doc.add_table(rows=len(rows), cols=n_cols)
                tbl.style = "Table Grid"
                header_rows = elem.get("header_rows", set())
                for i, row_data in enumerate(rows):
                    row = tbl.rows[i]
                    for j, cell_text in enumerate(row_data):
                        if j < n_cols:
                            row.cells[j].text = cell_text
                        if i in header_rows:
                            for para in row.cells[j].paragraphs:
                                for run in para.runs:
                                    run.bold = True

    if multi_page:
        for idx, section in enumerate(doc.sections):
            footer = section.footer
            footer.is_linked_to_previous = False
            para = footer.paragraphs[0]
            para.text = f"— {pages[idx].num} —"
            para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            for run in para.runs:
                run.font.size = Pt(9)
                run.font.color.rgb = RGBColor(0x99, 0x99, 0x99)

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf


@app.post("/api/export/{doc_id}")
async def export_docx(doc_id: str, req: _ExportRequest):
    with get_db() as conn:
        doc_meta = conn.execute(
            "SELECT * FROM documents WHERE doc_id=?", (doc_id,)
        ).fetchone()
        if doc_meta is None:
            raise HTTPException(404, "Document not found")

    fallback = (doc_meta["filename"] or "Document").replace(".pdf", "")
    title = req.title or fallback
    buf = _build_docx(title, req.pages)
    safe_name = f"{title}.docx"
    encoded_name = quote(safe_name)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}"},
    )


app.mount("/", StaticFiles(directory="."), name="static")

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 3000))
    uvicorn.run(app, host="0.0.0.0", port=port)
