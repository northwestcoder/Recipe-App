import os
from pathlib import Path
from typing import List, Optional, Tuple

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.config import settings
from app.extractor import (
    extract_recipe_from_files,
    extract_recipe_from_pasted_text,
    extract_recipe_from_url,
    html_to_plain_text,
    is_supported_filename,
    sanitize_rich_html,
)
from app.models import CATEGORIES, Recipe
from app.pdf_export import compile_recipes_pdf
from app.storage import IMAGE_EXTENSIONS, RecipeStorage, describe_file_type

BASE_DIR = Path(__file__).resolve().parent.parent
PAGE_SIZE = 48

app = FastAPI(title=settings.APP_TITLE)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

storage = RecipeStorage()


def get_current_user(request: Request) -> str:
    raw = request.headers.get("X-Goog-Authenticated-User-Email", "").strip()
    if raw.startswith("accounts.google.com:"):
        return raw.split(":", 1)[1]
    return raw or "Family Member"


def format_file_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def is_browser_image(filename: str) -> bool:
    return os.path.splitext(filename.lower())[1] in IMAGE_EXTENSIONS


def is_pdf(filename: str) -> bool:
    return os.path.splitext(filename.lower())[1] == ".pdf"


templates.env.filters["filesize"] = format_file_size
templates.env.filters["filetype"] = describe_file_type
templates.env.tests["browser_image"] = is_browser_image
templates.env.tests["pdf_file"] = is_pdf


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def index_page(
    request: Request,
    q: str = "",
    category: str = "All",
    page: int = 1,
    deleted: str = "",
    added_count: int = 0,
):
    entries, category_counts = storage.list_index(query=q, category=category)
    total_count = sum(category_counts.values())
    total_matches = len(entries)
    total_pages = max(1, (total_matches + PAGE_SIZE - 1) // PAGE_SIZE)
    current_page = max(1, min(page, total_pages))
    start_idx = (current_page - 1) * PAGE_SIZE
    page_entries = entries[start_idx : start_idx + PAGE_SIZE]
    range_start = start_idx + 1 if total_matches > 0 else 0
    range_end = start_idx + len(page_entries)

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "app_title": settings.APP_TITLE,
            "user_email": get_current_user(request),
            "recipes": page_entries,
            "query": q,
            "selected_category": category or "All",
            "categories": CATEGORIES,
            "category_counts": category_counts,
            "total_count": total_count,
            "total_matches": total_matches,
            "page": current_page,
            "total_pages": total_pages,
            "range_start": range_start,
            "range_end": range_end,
            "deleted": deleted == "1",
            "added_count": added_count,
        },
    )


@app.get("/api/recipes")
def api_list_recipes(q: str = "", category: str = "All"):
    entries, category_counts = storage.list_index(query=q, category=category)
    return {
        "total": len(entries),
        "category_counts": category_counts,
        "recipes": [e.model_dump() for e in entries],
    }


@app.get("/api/recipes/export")
def api_export_recipes(q: str = "", category: str = "All", font: str = "sans"):
    entries, _ = storage.list_index(query=q, category=category)
    recipes = storage.get_recipes_bulk([entry.id for entry in entries])
    if not recipes:
        raise HTTPException(status_code=404, detail="No recipes match the current search.")
    pdf_bytes = compile_recipes_pdf(
        recipes,
        app_title=settings.APP_TITLE,
        query=q,
        category=category,
        font=font,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="family-recipes.pdf"'},
    )


@app.get("/upload", response_class=HTMLResponse)
def upload_page(request: Request, mode: str = "file"):
    active_mode = mode if mode in {"file", "manual", "url"} else "file"
    return templates.TemplateResponse(
        request,
        "upload.html",
        {
            "app_title": settings.APP_TITLE,
            "user_email": get_current_user(request),
            "categories": CATEGORIES,
            "mode": active_mode,
            "error": "",
        },
    )


def _create_recipe_from_single_upload(
    filename: str,
    content_type: str,
    data: bytes,
    extra_notes: str,
    user_email: str,
) -> Recipe:
    """Extract and save one uploaded file as its own recipe."""
    extracted = extract_recipe_from_files([(filename, content_type, data)], extra_notes=extra_notes)
    recipe = Recipe(
        id="",
        title=extracted.title or "Untitled Recipe",
        category=extracted.category if extracted.category in CATEGORIES else "Other",
        tags=extracted.tags,
        prep_time=extracted.prep_time,
        cook_time=extracted.cook_time,
        servings=extracted.servings,
        ingredients=extracted.ingredients,
        instructions=extracted.instructions,
        notes=extracted.notes,
        raw_text=extracted.raw_text,
        uploaded_by=user_email,
    )
    return storage.create_recipe(recipe, [(filename, content_type, data)])


@app.post("/api/upload-one")
async def api_upload_one(
    request: Request,
    file: UploadFile = File(...),
    extra_notes: str = Form(default=""),
):
    """Upload and process a single file as one recipe, returning JSON for the progress modal."""
    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
    if not file.filename:
        return Response(
            content='{"ok": false, "error": "No file provided."}',
            media_type="application/json",
            status_code=400,
        )
    if not is_supported_filename(file.filename):
        return Response(
            content='{"ok": false, "error": "Unsupported file type. Use JPG, PNG, WEBP, HEIC, PDF, or DOCX."}',
            media_type="application/json",
            status_code=400,
        )
    data = await file.read()
    if not data:
        return Response(
            content='{"ok": false, "error": "File is empty."}',
            media_type="application/json",
            status_code=400,
        )
    if len(data) > max_bytes:
        return Response(
            content=f'{{"ok": false, "error": "File exceeds {settings.MAX_UPLOAD_MB} MB limit."}}',
            media_type="application/json",
            status_code=400,
        )

    saved = _create_recipe_from_single_upload(
        file.filename,
        file.content_type or "",
        data,
        extra_notes,
        get_current_user(request),
    )
    return {
        "ok": True,
        "id": saved.id,
        "title": saved.title,
        "category": saved.category,
        "url": f"/recipes/{saved.id}",
    }


@app.post("/api/merge-stage")
async def api_merge_stage(
    batch_id: str = Form(...),
    index: int = Form(...),
    file: UploadFile = File(...),
):
    """Stage a single file for a merged multi-file recipe upload."""
    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
    if not file.filename:
        return Response(content='{"ok": false, "error": "No file provided."}', media_type="application/json", status_code=400)
    if not is_supported_filename(file.filename):
        return Response(
            content=f'{{"ok": false, "error": "Unsupported file type: {file.filename}"}}',
            media_type="application/json",
            status_code=400,
        )
    data = await file.read()
    if not data:
        return Response(
            content=f'{{"ok": false, "error": "File is empty: {file.filename}"}}',
            media_type="application/json",
            status_code=400,
        )
    if len(data) > max_bytes:
        return Response(
            content=f'{{"ok": false, "error": "File exceeds {settings.MAX_UPLOAD_MB} MB: {file.filename}"}}',
            media_type="application/json",
            status_code=400,
        )
    safe_name = storage.stage_merge_file(batch_id, index, file.filename, file.content_type or "", data)
    return {"ok": True, "filename": safe_name}


@app.post("/api/merge-finish")
async def api_merge_finish(
    request: Request,
    batch_id: str = Form(...),
    extra_notes: str = Form(default=""),
):
    """Extract and save one merged recipe from all staged files in batch_id."""
    staged_files = storage.pop_staged_merge_files(batch_id)
    if not staged_files:
        return Response(
            content='{"ok": false, "error": "No staged files found for merge."}',
            media_type="application/json",
            status_code=400,
        )
    extracted = extract_recipe_from_files(staged_files, extra_notes=extra_notes)
    recipe = Recipe(
        id="",
        title=extracted.title or "Untitled Recipe",
        category=extracted.category if extracted.category in CATEGORIES else "Other",
        tags=extracted.tags,
        prep_time=extracted.prep_time,
        cook_time=extracted.cook_time,
        servings=extracted.servings,
        ingredients=extracted.ingredients,
        instructions=extracted.instructions,
        notes=extracted.notes,
        raw_text=extracted.raw_text,
        uploaded_by=get_current_user(request),
    )
    saved = storage.create_recipe(recipe, staged_files)
    return {
        "ok": True,
        "id": saved.id,
        "title": saved.title,
        "category": saved.category,
        "url": f"/recipes/{saved.id}",
    }


@app.post("/api/upload-merge")
async def api_upload_merge(
    request: Request,
    files: List[UploadFile] = File(default=[]),
    extra_notes: str = Form(default=""),
):
    """Upload and merge multiple files into a single recipe, returning JSON for the progress modal."""
    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
    valid_uploads: List[Tuple[str, str, bytes]] = []
    for f in files:
        if not f.filename:
            continue
        if not is_supported_filename(f.filename):
            return Response(
                content=f'{{"ok": false, "error": "Unsupported file type: {f.filename}"}}',
                media_type="application/json",
                status_code=400,
            )
        data = await f.read()
        if not data:
            return Response(
                content=f'{{"ok": false, "error": "File is empty: {f.filename}"}}',
                media_type="application/json",
                status_code=400,
            )
        if len(data) > max_bytes:
            return Response(
                content=f'{{"ok": false, "error": "File exceeds {settings.MAX_UPLOAD_MB} MB: {f.filename}"}}',
                media_type="application/json",
                status_code=400,
            )
        valid_uploads.append((f.filename, f.content_type or "", data))

    if not valid_uploads:
        return Response(
            content='{"ok": false, "error": "No files provided."}',
            media_type="application/json",
            status_code=400,
        )

    extracted = extract_recipe_from_files(valid_uploads, extra_notes=extra_notes)
    recipe = Recipe(
        id="",
        title=extracted.title or "Untitled Recipe",
        category=extracted.category if extracted.category in CATEGORIES else "Other",
        tags=extracted.tags,
        prep_time=extracted.prep_time,
        cook_time=extracted.cook_time,
        servings=extracted.servings,
        ingredients=extracted.ingredients,
        instructions=extracted.instructions,
        notes=extracted.notes,
        raw_text=extracted.raw_text,
        uploaded_by=get_current_user(request),
    )
    saved = storage.create_recipe(recipe, valid_uploads)
    return {
        "ok": True,
        "id": saved.id,
        "title": saved.title,
        "category": saved.category,
        "url": f"/recipes/{saved.id}",
    }


@app.post("/upload", response_class=HTMLResponse)
async def handle_upload(
    request: Request,
    files: List[UploadFile] = File(default=[]),
    extra_notes: str = Form(default=""),
    merge: str = Form(default=""),
):
    valid_uploads: List[Tuple[str, str, bytes]] = []
    errors: List[str] = []
    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024

    for f in files:
        if not f.filename:
            continue
        if not is_supported_filename(f.filename):
            errors.append(
                f"'{f.filename}' is not a supported file type. Please upload a photo (JPG, PNG, WEBP, HEIC), PDF, or Word (.docx) file."
            )
            continue
        data = await f.read()
        if not data:
            errors.append(f"'{f.filename}' appears to be empty.")
            continue
        if len(data) > max_bytes:
            errors.append(f"'{f.filename}' is larger than {settings.MAX_UPLOAD_MB} MB.")
            continue
        valid_uploads.append((f.filename, f.content_type or "", data))

    if errors or not valid_uploads:
        error_msg = " ".join(errors) if errors else "Please choose at least one photo, PDF, or Word (.docx) file."
        return templates.TemplateResponse(
            request,
            "upload.html",
            {
                "app_title": settings.APP_TITLE,
                "user_email": get_current_user(request),
                "categories": CATEGORIES,
                "mode": "file",
                "error": error_msg,
            },
            status_code=400,
        )

    user_email = get_current_user(request)
    if merge.lower() in {"1", "true", "on", "yes"}:
        extracted = extract_recipe_from_files(valid_uploads, extra_notes=extra_notes)
        recipe = Recipe(
            id="",
            title=extracted.title or "Untitled Recipe",
            category=extracted.category if extracted.category in CATEGORIES else "Other",
            tags=extracted.tags,
            prep_time=extracted.prep_time,
            cook_time=extracted.cook_time,
            servings=extracted.servings,
            ingredients=extracted.ingredients,
            instructions=extracted.instructions,
            notes=extracted.notes,
            raw_text=extracted.raw_text,
            uploaded_by=user_email,
        )
        saved = storage.create_recipe(recipe, valid_uploads)
        return RedirectResponse(url=f"/recipes/{saved.id}?added=1", status_code=303)

    created: List[Recipe] = []
    for filename, content_type, data in valid_uploads:
        created.append(
            _create_recipe_from_single_upload(filename, content_type, data, extra_notes, user_email)
        )

    if len(created) == 1:
        return RedirectResponse(url=f"/recipes/{created[0].id}?added=1", status_code=303)
    return RedirectResponse(url=f"/?added_count={len(created)}", status_code=303)


@app.post("/manual", response_class=HTMLResponse)
async def handle_manual_create(
    request: Request,
    title: str = Form(...),
    category: str = Form(default="Other"),
    prep_time: str = Form(default=""),
    cook_time: str = Form(default=""),
    servings: str = Form(default=""),
    tags: str = Form(default=""),
    ingredients_text: str = Form(default=""),
    instructions_text: str = Form(default=""),
    rich_body_html: str = Form(default=""),
    notes: str = Form(default=""),
):
    clean_title = title.strip()
    if not clean_title:
        return templates.TemplateResponse(
            request,
            "upload.html",
            {
                "app_title": settings.APP_TITLE,
                "user_email": get_current_user(request),
                "categories": CATEGORIES,
                "mode": "manual",
                "error": "Please enter a recipe title.",
            },
            status_code=400,
        )

    tag_list = [t.strip().lower() for t in tags.split(",") if t.strip()]
    chosen_category = category if category in CATEGORIES else "Other"

    if rich_body_html.strip():
        safe_html = sanitize_rich_html(rich_body_html)
        plain_text = html_to_plain_text(safe_html)
        extracted = extract_recipe_from_pasted_text(clean_title, plain_text, extra_notes=notes)
        if not tag_list:
            tag_list = extracted.tags
        if category not in CATEGORIES:
            chosen_category = extracted.category if extracted.category in CATEGORIES else "Other"
        ingredients = extracted.ingredients
        instructions = extracted.instructions
        final_prep = prep_time.strip() or extracted.prep_time
        final_cook = cook_time.strip() or extracted.cook_time
        final_servings = servings.strip() or extracted.servings
        final_notes = notes.strip() or extracted.notes
        raw_text = "\n".join([clean_title, plain_text, notes.strip()]).strip()
    else:
        safe_html = ""
        ingredients = [line.strip() for line in ingredients_text.splitlines() if line.strip()]
        instructions = [line.strip() for line in instructions_text.splitlines() if line.strip()]
        final_prep = prep_time.strip()
        final_cook = cook_time.strip()
        final_servings = servings.strip()
        final_notes = notes.strip()
        raw_text = "\n".join([clean_title, *ingredients, *instructions, final_notes]).strip()

    recipe = Recipe(
        id="",
        title=clean_title,
        category=chosen_category,
        tags=tag_list,
        prep_time=final_prep,
        cook_time=final_cook,
        servings=final_servings,
        ingredients=ingredients,
        instructions=instructions,
        notes=final_notes,
        rich_body_html=safe_html,
        raw_text=raw_text,
        uploaded_by=get_current_user(request),
    )
    saved = storage.create_recipe(recipe, [])
    return RedirectResponse(url=f"/recipes/{saved.id}?added=1", status_code=303)


def _create_recipe_from_url(url: str, extra_notes: str, user_email: str) -> Recipe:
    """Fetch a recipe URL, extract structured fields, and save it."""
    extracted = extract_recipe_from_url(url, extra_notes=extra_notes)
    recipe = Recipe(
        id="",
        title=extracted.title or "Imported Recipe",
        category=extracted.category if extracted.category in CATEGORIES else "Other",
        tags=extracted.tags,
        prep_time=extracted.prep_time,
        cook_time=extracted.cook_time,
        servings=extracted.servings,
        ingredients=extracted.ingredients,
        instructions=extracted.instructions,
        notes=extracted.notes,
        raw_text=extracted.raw_text,
        uploaded_by=user_email,
    )
    return storage.create_recipe(recipe, [])


def _friendly_url_error(exc: Exception) -> str:
    if isinstance(exc, ValueError):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        return f"The website returned HTTP {exc.response.status_code} and could not be read."
    if isinstance(exc, httpx.TimeoutException):
        return "Timed out while trying to read that URL."
    if isinstance(exc, httpx.RequestError):
        return "Could not connect to that URL. Please check the web address and try again."
    return "Could not import a recipe from that URL."


@app.post("/api/import-url")
async def api_import_url(
    request: Request,
    url: str = Form(default=""),
    extra_notes: str = Form(default=""),
):
    """Fetch and import a recipe from a remote URL, returning JSON for the progress modal."""
    try:
        saved = _create_recipe_from_url(url, extra_notes, get_current_user(request))
    except Exception as exc:
        return JSONResponse({"ok": False, "error": _friendly_url_error(exc)}, status_code=400)
    return {
        "ok": True,
        "id": saved.id,
        "title": saved.title,
        "category": saved.category,
        "url": f"/recipes/{saved.id}",
    }


@app.post("/import-url", response_class=HTMLResponse)
async def handle_url_import(
    request: Request,
    url: str = Form(default=""),
    extra_notes: str = Form(default=""),
):
    """Standard form POST fallback for importing a recipe from a remote URL."""
    try:
        saved = _create_recipe_from_url(url, extra_notes, get_current_user(request))
    except Exception as exc:
        return templates.TemplateResponse(
            request,
            "upload.html",
            {
                "app_title": settings.APP_TITLE,
                "user_email": get_current_user(request),
                "categories": CATEGORIES,
                "mode": "url",
                "error": _friendly_url_error(exc),
                "url_value": url,
                "extra_notes_value": extra_notes,
            },
            status_code=400,
        )
    return RedirectResponse(url=f"/recipes/{saved.id}?added=1", status_code=303)


@app.get("/recipes/{recipe_id}", response_class=HTMLResponse)
def recipe_detail_page(
    request: Request,
    recipe_id: str,
    added: str = "",
    saved: str = "",
):
    recipe = storage.get_recipe(recipe_id)
    if recipe is None:
        raise HTTPException(status_code=404, detail="Recipe not found")
    return templates.TemplateResponse(
        request,
        "detail.html",
        {
            "app_title": settings.APP_TITLE,
            "user_email": get_current_user(request),
            "recipe": recipe,
            "added": added == "1",
            "saved": saved == "1",
        },
    )


@app.get("/recipes/{recipe_id}/edit", response_class=HTMLResponse)
def edit_recipe_page(request: Request, recipe_id: str):
    recipe = storage.get_recipe(recipe_id)
    if recipe is None:
        raise HTTPException(status_code=404, detail="Recipe not found")
    return templates.TemplateResponse(
        request,
        "edit.html",
        {
            "app_title": settings.APP_TITLE,
            "user_email": get_current_user(request),
            "recipe": recipe,
            "categories": CATEGORIES,
            "error": "",
        },
    )


@app.post("/recipes/{recipe_id}/edit", response_class=HTMLResponse)
async def handle_edit_recipe(
    request: Request,
    recipe_id: str,
    title: str = Form(...),
    category: str = Form(default="Other"),
    prep_time: str = Form(default=""),
    cook_time: str = Form(default=""),
    servings: str = Form(default=""),
    tags: str = Form(default=""),
    ingredients_text: str = Form(default=""),
    instructions_text: str = Form(default=""),
    rich_body_html: str = Form(default=""),
    notes: str = Form(default=""),
    more_files: List[UploadFile] = File(default=[]),
):
    recipe = storage.get_recipe(recipe_id)
    if recipe is None:
        raise HTTPException(status_code=404, detail="Recipe not found")

    clean_title = title.strip()
    if not clean_title:
        return templates.TemplateResponse(
            request,
            "edit.html",
            {
                "app_title": settings.APP_TITLE,
                "user_email": get_current_user(request),
                "recipe": recipe,
                "categories": CATEGORIES,
                "error": "Recipe title cannot be empty.",
            },
            status_code=400,
        )

    additional_uploads: List[Tuple[str, str, bytes]] = []
    for f in more_files:
        if not f.filename:
            continue
        if not is_supported_filename(f.filename):
            return templates.TemplateResponse(
                request,
                "edit.html",
                {
                    "app_title": settings.APP_TITLE,
                    "user_email": get_current_user(request),
                    "recipe": recipe,
                    "categories": CATEGORIES,
                    "error": f"'{f.filename}' is not a supported file type (photo, PDF, or .docx).",
                },
                status_code=400,
            )
        data = await f.read()
        if data:
            additional_uploads.append((f.filename, f.content_type or "", data))

    recipe.title = clean_title
    recipe.category = category if category in CATEGORIES else "Other"
    recipe.prep_time = prep_time.strip()
    recipe.cook_time = cook_time.strip()
    recipe.servings = servings.strip()
    recipe.tags = [t.strip().lower() for t in tags.split(",") if t.strip()]
    if rich_body_html.strip():
        recipe.rich_body_html = sanitize_rich_html(rich_body_html)
        plain_text = html_to_plain_text(recipe.rich_body_html)
        recipe.raw_text = "\n".join([clean_title, plain_text, notes.strip()]).strip()
    else:
        recipe.ingredients = [line.strip() for line in ingredients_text.splitlines() if line.strip()]
        recipe.instructions = [line.strip() for line in instructions_text.splitlines() if line.strip()]
    recipe.notes = notes.strip()

    storage.update_recipe(recipe, additional_files=additional_uploads)
    return RedirectResponse(url=f"/recipes/{recipe.id}?saved=1", status_code=303)


@app.post("/recipes/{recipe_id}/delete")
def handle_delete_recipe(recipe_id: str):
    deleted = storage.delete_recipe(recipe_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Recipe not found")
    return RedirectResponse(url="/?deleted=1", status_code=303)


@app.get("/recipes/{recipe_id}/originals/{filename}")
def serve_original_file(recipe_id: str, filename: str, download: Optional[str] = None):
    result = storage.get_original_bytes(recipe_id, filename)
    if result is None:
        raise HTTPException(status_code=404, detail="Original file not found")
    data, content_type = result
    disposition = "attachment" if download == "1" else "inline"
    headers = {
        "Content-Disposition": f'{disposition}; filename="{filename}"',
        "Cache-Control": "private, max-age=86400",
    }
    return Response(content=data, media_type=content_type, headers=headers)
