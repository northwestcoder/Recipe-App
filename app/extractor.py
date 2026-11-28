import html
import io
import logging
import os
import re
from html.parser import HTMLParser
from typing import List, Tuple

from docx import Document
from google import genai
from google.genai import types
from PIL import Image, ImageOps
from pypdf import PdfReader

from app.config import settings
from app.models import CATEGORIES, ExtractedRecipe

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:  # pragma: no cover - optional runtime codec
    pass

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"}
SUPPORTED_EXTENSIONS = IMAGE_EXTENSIONS | {".pdf", ".docx"}

EXTRACTION_PROMPT = f"""You are helping organize a family recipe collection.
Extract the recipe from the provided file(s) (which may be a photo of a handwritten or printed recipe card, a cookbook page, a PDF, or a Word document).

Guidelines:
- Be faithful to what is written: do NOT invent ingredients, quantities, or steps that are not in the source.
- Fix only obvious OCR/typo glitches when unambiguous; preserve family notes, attributions (like "From Grandma Rose"), and original measurements.
- Choose the single best category from this exact list: {", ".join(CATEGORIES)}.
- Add 3 to 8 helpful lowercase search tags (key ingredients, cuisine, meal type, holiday, or dietary notes).
- Put every ingredient on its own item in `ingredients`, and every cooking step on its own item in `instructions`.
- In `raw_text`, include a complete plain-text transcription of the source so full-text search can find any word in the recipe.
"""


def is_supported_filename(filename: str) -> bool:
    ext = os.path.splitext((filename or "").lower())[1]
    return ext in SUPPORTED_EXTENSIONS


def extract_docx_text(data: bytes) -> str:
    """Extract paragraphs and tables from a .docx file in readable order."""
    doc = Document(io.BytesIO(data))
    parts: List[str] = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            parts.append(text)
    for table in doc.tables:
        for row in table.rows:
            row_cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if row_cells:
                parts.append(" | ".join(row_cells))
    return "\n".join(parts)


def extract_pdf_text(data: bytes) -> str:
    """Extract selectable text from a PDF using pypdf."""
    reader = PdfReader(io.BytesIO(data))
    pages: List[str] = []
    for page in reader.pages:
        text = (page.extract_text() or "").strip()
        if text:
            pages.append(text)
    return "\n\n".join(pages)


def _prepare_image_for_gemini(filename: str, content_type: str, data: bytes) -> Tuple[bytes, str]:
    """Convert HEIC/oversized images to a clean JPEG copy for model inference."""
    ext = os.path.splitext(filename.lower())[1]
    needs_convert = ext in {".heic", ".heif"} or len(data) > 6 * 1024 * 1024
    if not needs_convert and content_type in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
        return data, content_type

    with Image.open(io.BytesIO(data)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.thumbnail((2400, 2400))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=88)
        return out.getvalue(), "image/jpeg"


_INGREDIENT_START_RE = re.compile(
    r"^(?:\d+(?:\s+\d+/\d+|\s*/\s*\d+|\.\d+)?|[½⅓⅔¼¾⅛⅜⅝⅞])\s+"
)
_INGREDIENT_PHRASE_RE = re.compile(
    r"\b(?:to taste|cup|cups|tbsp|tbs|tsp|oz|lb|lbs|pound|pounds|gram|grams|kg|ml|clove|cloves|pinch|dash|can|cans|jar|jars|juice of)\b",
    re.IGNORECASE,
)


def _looks_like_ingredient(line: str) -> bool:
    """Heuristic for ingredient lines when no explicit 'Ingredients:' header exists."""
    stripped = line.lstrip("-*• ").strip()
    if not stripped or len(stripped) > 95:
        return False
    if _INGREDIENT_START_RE.match(stripped):
        return True
    if len(stripped.split()) <= 6 and _INGREDIENT_PHRASE_RE.search(stripped):
        return True
    return False


def _fallback_parse_text(raw_text: str, filenames: List[str], extra_notes: str = "") -> ExtractedRecipe:
    """Deterministic fallback parser if Vertex AI is unavailable."""
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    fallback_title = (
        os.path.splitext(os.path.basename(filenames[0]))[0]
        .replace("_", " ")
        .replace("-", " ")
        .strip()
        .title()
        or "Untitled Recipe"
    )

    if lines and not _looks_like_ingredient(lines[0]) and len(lines[0]) <= 80:
        title = lines[0]
        body_lines = lines[1:]
    else:
        title = fallback_title
        body_lines = lines

    ingredients: List[str] = []
    instructions: List[str] = []
    section = "auto"

    for line in body_lines:
        lower = line.lower().rstrip(":")
        if lower in {"ingredients", "ingredient list", "what you need"}:
            section = "ingredients"
            continue
        if lower in {"instructions", "directions", "method", "steps", "preparation"}:
            section = "instructions"
            continue
        if section == "ingredients":
            ingredients.append(line.lstrip("-*• "))
        elif section == "instructions":
            instructions.append(line.lstrip("-*•0123456789. "))
        elif _looks_like_ingredient(line):
            ingredients.append(line.lstrip("-*• "))
        else:
            instructions.append(line)

    notes = extra_notes.strip()
    return ExtractedRecipe(
        title=title,
        category="Other",
        tags=[],
        ingredients=ingredients,
        instructions=instructions,
        notes=notes,
        raw_text=raw_text or fallback_title,
    )


def extract_recipe_from_files(
    files: List[Tuple[str, str, bytes]],
    extra_notes: str = "",
) -> ExtractedRecipe:
    """
    Convert uploaded photo(s), PDF(s), or DOCX file(s) into a structured ExtractedRecipe.
    Falls back gracefully if Vertex AI is unreachable.
    """
    contents: List[object] = [EXTRACTION_PROMPT]
    if extra_notes.strip():
        contents.append(f"Additional note from the uploader: {extra_notes.strip()}")

    collected_text_parts: List[str] = []
    filenames: List[str] = []

    for filename, content_type, data in files:
        filenames.append(filename)
        ext = os.path.splitext(filename.lower())[1]

        if ext == ".docx":
            docx_text = extract_docx_text(data)
            if docx_text:
                collected_text_parts.append(docx_text)
                contents.append(f"--- Word document ({filename}) ---\n{docx_text}")
            else:
                contents.append(f"--- Word document ({filename}) was empty ---")

        elif ext == ".pdf":
            pdf_text = ""
            try:
                pdf_text = extract_pdf_text(data)
            except Exception as exc:
                logger.warning("pypdf failed on %s: %s", filename, exc)
            if pdf_text:
                collected_text_parts.append(pdf_text)
            if len(data) <= 20 * 1024 * 1024:
                contents.append(types.Part.from_bytes(data=data, mime_type="application/pdf"))
            elif pdf_text:
                contents.append(f"--- PDF ({filename}) ---\n{pdf_text}")

        elif ext in IMAGE_EXTENSIONS:
            try:
                img_bytes, img_mime = _prepare_image_for_gemini(filename, content_type, data)
                contents.append(types.Part.from_bytes(data=img_bytes, mime_type=img_mime))
            except Exception as exc:
                logger.warning("Image prep failed for %s: %s", filename, exc)

    try:
        client = genai.Client(
            vertexai=True,
            project=settings.GCP_PROJECT,
            location=settings.GCP_LOCATION,
        )
        response = client.models.generate_content(
            model=settings.GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ExtractedRecipe,
                temperature=0.1,
            ),
        )
        parsed = response.parsed
        if isinstance(parsed, ExtractedRecipe):
            if parsed.category not in CATEGORIES:
                parsed.category = "Other"
            if extra_notes.strip() and extra_notes.strip() not in parsed.notes:
                parsed.notes = f"{parsed.notes}\n{extra_notes.strip()}".strip()
            if not parsed.raw_text and collected_text_parts:
                parsed.raw_text = "\n\n".join(collected_text_parts)
            return parsed
    except Exception as exc:
        logger.warning("Vertex AI extraction failed, using fallback parser: %s", exc)

    return _fallback_parse_text("\n\n".join(collected_text_parts), filenames, extra_notes=extra_notes)


ALLOWED_HTML_TAGS = {
    "p",
    "br",
    "b",
    "strong",
    "i",
    "em",
    "u",
    "h2",
    "h3",
    "ul",
    "ol",
    "li",
    "blockquote",
    "div",
}
VOID_HTML_TAGS = {"br"}
SKIP_CONTENT_TAGS = {"script", "style"}


class _SafeHTMLSanitizer(HTMLParser):
    """Strip unsafe tags and attributes while keeping simple recipe formatting."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in SKIP_CONTENT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0 or tag not in ALLOWED_HTML_TAGS:
            return
        clean_tag = "p" if tag == "div" else tag
        self.out.append(f"<{clean_tag}>")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in SKIP_CONTENT_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or tag not in ALLOWED_HTML_TAGS or tag in VOID_HTML_TAGS:
            return
        clean_tag = "p" if tag == "div" else tag
        self.out.append(f"</{clean_tag}>")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        self.out.append(html.escape(data, quote=False))


def sanitize_rich_html(raw_html: str) -> str:
    """Return safe, clean HTML from the rich text editor."""
    if not raw_html or not raw_html.strip():
        return ""
    parser = _SafeHTMLSanitizer()
    parser.feed(raw_html)
    parser.close()
    return "".join(parser.out).strip()


def html_to_plain_text(raw_html: str) -> str:
    """Convert rich HTML into readable plain text for search indexing."""
    if not raw_html:
        return ""
    text = re.sub(r"<(br|/p|/div|/li|/h[1-6])[^>]*>", "\n", raw_html, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


def extract_recipe_from_pasted_text(title: str, plain_text: str, extra_notes: str = "") -> ExtractedRecipe:
    """Structure pasted recipe text for search/indexing using Vertex AI with fallback."""
    if not plain_text.strip():
        return ExtractedRecipe(title=title, notes=extra_notes, raw_text=title)

    try:
        client = genai.Client(
            vertexai=True,
            project=settings.GCP_PROJECT,
            location=settings.GCP_LOCATION,
        )
        prompt = (
            f"{EXTRACTION_PROMPT}\n"
            f"User-provided title: {title}\n"
            f"--- Recipe Text ---\n{plain_text}"
        )
        response = client.models.generate_content(
            model=settings.GEMINI_MODEL,
            contents=[prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ExtractedRecipe,
                temperature=0.1,
            ),
        )
        parsed = response.parsed
        if isinstance(parsed, ExtractedRecipe):
            parsed.title = title or parsed.title
            if parsed.category not in CATEGORIES:
                parsed.category = "Other"
            if extra_notes.strip() and extra_notes.strip() not in parsed.notes:
                parsed.notes = f"{parsed.notes}\n{extra_notes.strip()}".strip()
            if not parsed.raw_text:
                parsed.raw_text = plain_text
            return parsed
    except Exception as exc:
        logger.warning("Vertex AI text structuring failed, using fallback: %s", exc)

    parsed = _fallback_parse_text(f"{title}\n{plain_text}", [title or "recipe"], extra_notes=extra_notes)
    parsed.title = title or parsed.title
    parsed.raw_text = plain_text
    return parsed
