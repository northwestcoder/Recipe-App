import html
import io
import ipaddress
import json
import logging
import os
import re
import socket
import threading
from html.parser import HTMLParser
from typing import List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from docx import Document
from google import genai
from google.genai import errors as genai_errors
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


_model_lock = threading.Lock()
_active_model: Optional[str] = None

_EXCLUDED_MODEL_SUBSTRINGS = (
    "embedding",
    "imagen",
    "veo",
    "live",
    "tts",
    "audio",
    "image",
    "robotics",
    "computer-use",
    "customtools",
    "transcribe",
    "translate",
    "nano-banana",
)

_MODEL_UNAVAILABLE_HINTS = (
    "not found",
    "deprecated",
    "retired",
    "unavailable",
    "does not exist",
    "is not supported",
    "publisher model",
)


def _get_active_model() -> str:
    """Return the currently cached model ID, or the configured default."""
    with _model_lock:
        return _active_model or settings.GEMINI_MODEL


def _set_active_model(model_id: Optional[str]) -> None:
    """Update the process-wide cached model ID."""
    global _active_model
    with _model_lock:
        _active_model = model_id


def _is_model_unavailable_error(exc: Exception) -> bool:
    """Return True when an exception indicates the requested model ID cannot be used."""
    if isinstance(exc, genai_errors.APIError) and getattr(exc, "code", None) == 404:
        return True
    msg = str(exc).lower()
    return any(hint in msg for hint in _MODEL_UNAVAILABLE_HINTS)


def _rank_gemini_model(model_id: str) -> Tuple[bool, int, List[int]]:
    """Sort key preferring GA models, then flash tier, then newest version numbers."""
    lower = model_id.lower()
    is_preview = any(tag in lower for tag in ("-preview", "-exp", "-experimental"))
    if "flash" in lower and "lite" not in lower:
        tier = 0
    elif "lite" in lower:
        tier = 2
    else:
        tier = 1
    nums = [-int(n) for n in re.findall(r"\d+", lower)]
    return (is_preview, tier, nums)


def _discover_candidate_models(
    client: genai.Client, failed_model: str, limit: int = 5
) -> List[str]:
    """Query Vertex AI for available Gemini models and return the top ranked candidates."""
    candidates: List[str] = []
    for model_info in client.models.list(config={"query_base": True}):
        name = (getattr(model_info, "name", None) or "").split("/")[-1]
        if not name.startswith("gemini-") or name == failed_model:
            continue
        lower = name.lower()
        if any(bad in lower for bad in _EXCLUDED_MODEL_SUBSTRINGS):
            continue
        candidates.append(name)
    candidates.sort(key=_rank_gemini_model)
    return candidates[:limit]


def _generate_structured_recipe(contents: List[object]) -> Optional[ExtractedRecipe]:
    """
    Call Vertex AI to extract an ExtractedRecipe, automatically discovering and
    caching a replacement Gemini model if the configured/cached model is unavailable.
    """
    client = genai.Client(
        vertexai=True,
        project=settings.GCP_PROJECT,
        location=settings.GCP_LOCATION,
    )
    gen_config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=ExtractedRecipe,
        temperature=0.1,
    )

    initial_model = _get_active_model()
    try:
        response = client.models.generate_content(
            model=initial_model,
            contents=contents,
            config=gen_config,
        )
        parsed = response.parsed
        if isinstance(parsed, ExtractedRecipe):
            return parsed
        return None
    except Exception as exc:
        if not _is_model_unavailable_error(exc):
            raise
        logger.warning(
            "Vertex AI model %s unavailable (%s); discovering replacement models...",
            initial_model,
            exc,
        )

    candidates = _discover_candidate_models(client, initial_model)
    for candidate in candidates:
        try:
            response = client.models.generate_content(
                model=candidate,
                contents=contents,
                config=gen_config,
            )
            parsed = response.parsed
            if isinstance(parsed, ExtractedRecipe):
                _set_active_model(candidate)
                logger.info("Switched active Vertex AI model from %s to %s", initial_model, candidate)
                return parsed
        except Exception as candidate_exc:
            logger.warning("Candidate model %s failed: %s", candidate, candidate_exc)

    raise RuntimeError(f"All discovered Vertex AI candidate models failed (initial={initial_model})")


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
        parsed = _generate_structured_recipe(contents)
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
        prompt = (
            f"{EXTRACTION_PROMPT}\n"
            f"User-provided title: {title}\n"
            f"--- Recipe Text ---\n{plain_text}"
        )
        parsed = _generate_structured_recipe([prompt])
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


MAX_URL_BYTES = 5 * 1024 * 1024
MAX_URL_TEXT_CHARS = 30000


def _validate_remote_url(url: str) -> str:
    """Validate that a user-supplied URL is a public http(s) URL."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("Please enter a recipe URL.")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Please enter a valid http:// or https:// URL.")

    hostname = parsed.hostname
    try:
        addr_infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve hostname '{hostname}'.") from exc

    for info in addr_infos:
        ip_str = info[4][0]
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError("Private or local network URLs are not allowed.")
    return cleaned


def _fetch_url_content(url: str) -> Tuple[str, str]:
    """Fetch remote HTML/text content from a validated URL."""
    clean_url = _validate_remote_url(url)
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; FamilyRecipeArchive/1.0)",
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
    }
    with httpx.Client(follow_redirects=True, timeout=15.0, headers=headers) as client:
        resp = client.get(clean_url)
        resp.raise_for_status()
        if str(resp.url) != clean_url:
            _validate_remote_url(str(resp.url))
        if len(resp.content) > MAX_URL_BYTES:
            raise ValueError("Remote page is too large to import (limit 5 MB).")
        return resp.text, resp.headers.get("content-type", "")


def _html_to_readable_text(raw_html: str) -> str:
    """Strip non-content tags from HTML and convert to readable plain text."""
    cleaned = re.sub(
        r"<(script|style|noscript|svg)[^>]*>.*?</\1>",
        " ",
        raw_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    return html_to_plain_text(cleaned)


def _is_recipe_ld_type(type_val: object) -> bool:
    if isinstance(type_val, str):
        return type_val.lower() == "recipe" or type_val.lower().endswith("/recipe")
    if isinstance(type_val, list):
        return any(_is_recipe_ld_type(item) for item in type_val)
    return False


def _collect_recipe_ld_objects(node: object, out: List[dict]) -> None:
    if isinstance(node, dict):
        if _is_recipe_ld_type(node.get("@type")):
            out.append(node)
        for val in node.values():
            if isinstance(val, (dict, list)):
                _collect_recipe_ld_objects(val, out)
    elif isinstance(node, list):
        for item in node:
            _collect_recipe_ld_objects(item, out)


def _extract_json_ld_recipes(raw_html: str) -> List[dict]:
    """Extract schema.org Recipe JSON-LD objects from an HTML document."""
    found: List[dict] = []
    pattern = re.compile(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        re.IGNORECASE | re.DOTALL,
    )
    for match in pattern.finditer(raw_html):
        blob = html.unescape(match.group(1)).strip()
        if not blob:
            continue
        try:
            data = json.loads(blob)
            _collect_recipe_ld_objects(data, found)
        except Exception:
            continue
    return found


def _format_iso_duration(val: object) -> str:
    if not isinstance(val, str):
        return ""
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?", val.strip(), flags=re.IGNORECASE)
    if not m:
        return val.strip()
    days, hours, mins = m.groups()
    parts: List[str] = []
    if days and int(days):
        parts.append(f"{int(days)} day{'s' if int(days) != 1 else ''}")
    if hours and int(hours):
        parts.append(f"{int(hours)} hr{'s' if int(hours) != 1 else ''}")
    if mins and int(mins):
        parts.append(f"{int(mins)} min{'s' if int(mins) != 1 else ''}")
    return " ".join(parts) if parts else val.strip()


def _flatten_ld_instructions(raw_instructions: object) -> List[str]:
    steps: List[str] = []
    if isinstance(raw_instructions, str):
        steps.extend(line.strip() for line in raw_instructions.splitlines() if line.strip())
    elif isinstance(raw_instructions, list):
        for item in raw_instructions:
            if isinstance(item, str) and item.strip():
                steps.append(html.unescape(item.strip()))
            elif isinstance(item, dict):
                if "itemListElement" in item:
                    steps.extend(_flatten_ld_instructions(item["itemListElement"]))
                else:
                    text = item.get("text") or item.get("name") or ""
                    if isinstance(text, str) and text.strip():
                        steps.append(html.unescape(text.strip()))
    return steps


def _recipe_from_json_ld(recipe_obj: dict, url: str, extra_notes: str = "", raw_text: str = "") -> ExtractedRecipe:
    title = html.unescape(str(recipe_obj.get("name") or "Imported Recipe")).strip()
    raw_cat = recipe_obj.get("recipeCategory")
    if isinstance(raw_cat, list):
        raw_cat = raw_cat[0] if raw_cat else ""
    category = str(raw_cat).strip() if raw_cat else "Other"
    if category not in CATEGORIES:
        category = "Other"

    raw_keywords = recipe_obj.get("keywords") or []
    if isinstance(raw_keywords, str):
        tags = [t.strip().lower() for t in raw_keywords.split(",") if t.strip()][:8]
    elif isinstance(raw_keywords, list):
        tags = [str(t).strip().lower() for t in raw_keywords if str(t).strip()][:8]
    else:
        tags = []

    raw_ingredients = recipe_obj.get("recipeIngredient") or []
    ingredients = [html.unescape(str(i).strip()) for i in raw_ingredients if str(i).strip()]
    instructions = _flatten_ld_instructions(recipe_obj.get("recipeInstructions"))

    raw_yield = recipe_obj.get("recipeYield")
    if isinstance(raw_yield, list):
        raw_yield = raw_yield[0] if raw_yield else ""
    servings = str(raw_yield).strip() if raw_yield else ""

    note_parts = [f"Source: {url}"]
    desc = recipe_obj.get("description")
    if isinstance(desc, str) and desc.strip():
        note_parts.append(html.unescape(desc.strip()))
    if extra_notes.strip():
        note_parts.append(extra_notes.strip())

    return ExtractedRecipe(
        title=title or "Imported Recipe",
        category=category,
        tags=tags,
        prep_time=_format_iso_duration(recipe_obj.get("prepTime")),
        cook_time=_format_iso_duration(recipe_obj.get("cookTime")),
        servings=servings,
        ingredients=ingredients,
        instructions=instructions,
        notes="\n".join(note_parts),
        raw_text=raw_text or f"{title}\n" + "\n".join(ingredients + instructions),
    )


def extract_recipe_from_url(url: str, extra_notes: str = "") -> ExtractedRecipe:
    """Fetch a remote URL and extract a structured ExtractedRecipe using Vertex AI with JSON-LD/text fallback."""
    body_text, content_type = _fetch_url_content(url)
    is_html = "html" in content_type.lower() or "<html" in body_text[:1000].lower() or "<script" in body_text[:2000].lower()

    json_ld_recipes = _extract_json_ld_recipes(body_text) if is_html else []
    readable_text = _html_to_readable_text(body_text) if is_html else body_text.strip()
    if not readable_text and not json_ld_recipes:
        raise ValueError("No readable recipe content was found at that URL.")

    prompt_parts = [
        EXTRACTION_PROMPT,
        f"Source URL: {url}",
    ]
    if extra_notes.strip():
        prompt_parts.append(f"Additional note from the uploader: {extra_notes.strip()}")
    if json_ld_recipes:
        prompt_parts.append(f"--- Structured Recipe JSON-LD ---\n{json.dumps(json_ld_recipes[0], ensure_ascii=False)[:15000]}")
    if readable_text:
        prompt_parts.append(f"--- Webpage Text ---\n{readable_text[:MAX_URL_TEXT_CHARS]}")

    try:
        parsed = _generate_structured_recipe(["\n\n".join(prompt_parts)])
        if isinstance(parsed, ExtractedRecipe):
            if parsed.category not in CATEGORIES:
                parsed.category = "Other"
            note_lines = [parsed.notes.strip()] if parsed.notes.strip() else []
            if url not in parsed.notes:
                note_lines.append(f"Source: {url}")
            if extra_notes.strip() and extra_notes.strip() not in parsed.notes:
                note_lines.append(extra_notes.strip())
            parsed.notes = "\n".join(note_lines).strip()
            if not parsed.raw_text:
                parsed.raw_text = readable_text[:MAX_URL_TEXT_CHARS]
            return parsed
    except Exception as exc:
        logger.warning("Vertex AI URL extraction failed, using fallback parser: %s", exc)

    if json_ld_recipes:
        return _recipe_from_json_ld(json_ld_recipes[0], url, extra_notes=extra_notes, raw_text=readable_text[:MAX_URL_TEXT_CHARS])

    parsed = _fallback_parse_text(readable_text, [url], extra_notes=extra_notes)
    if url not in parsed.notes:
        parsed.notes = f"Source: {url}\n{parsed.notes}".strip()
    return parsed
