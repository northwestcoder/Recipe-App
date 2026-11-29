import json
import mimetypes
import os
import re
import threading
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from google.api_core.exceptions import NotFound
from google.cloud import storage as gcs

from app.config import settings
from app.models import CATEGORIES, OriginalFile, Recipe, RecipeIndexEntry

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
ALL_PHOTO_EXTENSIONS = IMAGE_EXTENSIONS | {".heic", ".heif"}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_filename(filename: str) -> str:
    """Return a safe single-segment filename preserving the extension."""
    base = os.path.basename(filename or "upload").strip()
    if not base:
        base = "upload"
    stem, ext = os.path.splitext(base)
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "file"
    safe_ext = re.sub(r"[^A-Za-z0-9.]+", "", ext).lower()
    return f"{safe_stem[:80]}{safe_ext}"


def describe_file_type(filename: str) -> str:
    ext = os.path.splitext(filename.lower())[1]
    if ext in ALL_PHOTO_EXTENSIONS:
        return "Photo"
    if ext == ".pdf":
        return "PDF"
    if ext == ".docx":
        return "Word Doc"
    return "File"


def build_index_entry(recipe: Recipe) -> RecipeIndexEntry:
    """Create a lightweight search/browse index entry from a full Recipe."""
    preview_image = None
    original_types: List[str] = []
    for orig in recipe.originals:
        ftype = describe_file_type(orig.filename)
        if ftype not in original_types:
            original_types.append(ftype)
        ext = os.path.splitext(orig.filename.lower())[1]
        if preview_image is None and ext in IMAGE_EXTENSIONS:
            preview_image = orig.filename

    search_parts = [
        recipe.title,
        recipe.category,
        " ".join(recipe.tags),
        " ".join(recipe.ingredients),
        " ".join(recipe.instructions),
        recipe.notes,
        recipe.raw_text,
        recipe.uploaded_by,
    ]
    search_text = " ".join(part for part in search_parts if part).lower()

    return RecipeIndexEntry(
        id=recipe.id,
        title=recipe.title,
        category=recipe.category if recipe.category in CATEGORIES else "Other",
        tags=recipe.tags,
        prep_time=recipe.prep_time,
        cook_time=recipe.cook_time,
        servings=recipe.servings,
        ingredients_preview=recipe.ingredients[:5],
        original_count=len(recipe.originals),
        original_types=original_types,
        preview_image=preview_image,
        uploaded_by=recipe.uploaded_by,
        created_at=recipe.created_at,
        updated_at=recipe.updated_at,
        search_text=search_text,
    )


class _LocalBackend:
    """Filesystem-backed storage for local development and tests."""

    def __init__(self, root_dir: str) -> None:
        self.root = Path(root_dir)
        self.root.mkdir(parents=True, exist_ok=True)

    def read_bytes(self, blob_path: str) -> Optional[bytes]:
        path = self.root / blob_path
        if not path.is_file():
            return None
        return path.read_bytes()

    def write_bytes(self, blob_path: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        path = self.root / blob_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def delete_prefix(self, prefix: str) -> None:
        target = self.root / prefix
        if target.is_dir():
            for child in sorted(target.rglob("*"), reverse=True):
                if child.is_file():
                    child.unlink()
                elif child.is_dir():
                    child.rmdir()
            target.rmdir()
        elif target.is_file():
            target.unlink()

    def list_recipe_json_paths(self) -> List[str]:
        recipes_dir = self.root / "recipes"
        if not recipes_dir.is_dir():
            return []
        return [
            str(p.relative_to(self.root)).replace(os.sep, "/")
            for p in recipes_dir.glob("*/recipe.json")
        ]

    def list_prefix(self, prefix: str) -> List[str]:
        target = self.root / prefix
        if not target.is_dir():
            return []
        return sorted(
            str(p.relative_to(self.root)).replace(os.sep, "/")
            for p in target.rglob("*")
            if p.is_file()
        )


class _GCSBackend:
    """Google Cloud Storage backend."""

    def __init__(self, project: str, bucket_name: str) -> None:
        self.client = gcs.Client(project=project)
        self.bucket = self.client.bucket(bucket_name)

    def read_bytes(self, blob_path: str) -> Optional[bytes]:
        blob = self.bucket.blob(blob_path)
        try:
            return blob.download_as_bytes()
        except NotFound:
            return None

    def write_bytes(self, blob_path: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        blob = self.bucket.blob(blob_path)
        blob.upload_from_string(data, content_type=content_type)

    def delete_prefix(self, prefix: str) -> None:
        blobs = list(self.bucket.list_blobs(prefix=prefix))
        for blob in blobs:
            blob.delete()

    def list_recipe_json_paths(self) -> List[str]:
        blobs = self.client.list_blobs(self.bucket, prefix="recipes/")
        return [b.name for b in blobs if b.name.endswith("/recipe.json")]

    def list_prefix(self, prefix: str) -> List[str]:
        blobs = self.client.list_blobs(self.bucket, prefix=prefix)
        return sorted(b.name for b in blobs)


class RecipeStorage:
    """Thread-safe recipe and original-file storage with an indexed catalog."""

    INDEX_BLOB = "index.json"
    RECIPE_CACHE_MAX = 200
    MAX_READ_WORKERS = 16

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._index_cache: Optional[List[RecipeIndexEntry]] = None
        self._recipe_cache_lock = threading.Lock()
        self._recipe_cache: OrderedDict[str, Recipe] = OrderedDict()
        if settings.LOCAL_STORAGE_DIR:
            self._backend = _LocalBackend(settings.LOCAL_STORAGE_DIR)
        else:
            self._backend = _GCSBackend(settings.GCP_PROJECT, settings.BUCKET_NAME)

    def _cache_recipe(self, recipe: Recipe) -> None:
        with self._recipe_cache_lock:
            self._recipe_cache[recipe.id] = recipe.model_copy(deep=True)
            self._recipe_cache.move_to_end(recipe.id)
            while len(self._recipe_cache) > self.RECIPE_CACHE_MAX:
                self._recipe_cache.popitem(last=False)

    def _evict_recipe(self, recipe_id: str) -> None:
        with self._recipe_cache_lock:
            self._recipe_cache.pop(recipe_id, None)

    def _load_index_unlocked(self) -> List[RecipeIndexEntry]:
        if self._index_cache is not None:
            return list(self._index_cache)
        raw = self._backend.read_bytes(self.INDEX_BLOB)
        if raw is None:
            entries = self._rebuild_index_unlocked()
            self._index_cache = entries
            return list(entries)
        data = json.loads(raw.decode("utf-8"))
        entries = [RecipeIndexEntry(**item) for item in data.get("recipes", [])]
        entries.sort(key=lambda r: r.updated_at or r.created_at, reverse=True)
        self._index_cache = entries
        return list(entries)

    def _save_index_unlocked(self, entries: List[RecipeIndexEntry]) -> None:
        entries.sort(key=lambda r: r.updated_at or r.created_at, reverse=True)
        payload = json.dumps(
            {"recipes": [e.model_dump() for e in entries]},
            indent=2,
            ensure_ascii=False,
        ).encode("utf-8")
        self._backend.write_bytes(self.INDEX_BLOB, payload, content_type="application/json")
        self._index_cache = entries

    def _rebuild_index_unlocked(self) -> List[RecipeIndexEntry]:
        paths = self._backend.list_recipe_json_paths()
        if not paths:
            return []
        workers = min(self.MAX_READ_WORKERS, len(paths))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            raw_items = list(executor.map(self._backend.read_bytes, paths))
        entries: List[RecipeIndexEntry] = []
        for raw in raw_items:
            if raw:
                recipe = Recipe(**json.loads(raw.decode("utf-8")))
                self._cache_recipe(recipe)
                entries.append(build_index_entry(recipe))
        entries.sort(key=lambda r: r.updated_at or r.created_at, reverse=True)
        if entries:
            self._save_index_unlocked(entries)
        return entries

    def list_index(self, query: str = "", category: str = "") -> Tuple[List[RecipeIndexEntry], Dict[str, int]]:
        """Return matching index entries and category counts across all recipes."""
        with self._lock:
            all_entries = self._load_index_unlocked()

        category_counts: Dict[str, int] = {cat: 0 for cat in CATEGORIES}
        for entry in all_entries:
            cat = entry.category if entry.category in category_counts else "Other"
            category_counts[cat] += 1

        filtered = all_entries
        if category and category != "All":
            filtered = [e for e in filtered if e.category == category]

        terms = [t.strip().lower() for t in query.split() if t.strip()]
        if terms:
            filtered = [e for e in filtered if all(term in e.search_text for term in terms)]

        return filtered, category_counts

    def get_recipe(self, recipe_id: str) -> Optional[Recipe]:
        with self._recipe_cache_lock:
            cached = self._recipe_cache.get(recipe_id)
            if cached is not None:
                self._recipe_cache.move_to_end(recipe_id)
                return cached.model_copy(deep=True)
        raw = self._backend.read_bytes(f"recipes/{recipe_id}/recipe.json")
        if raw is None:
            return None
        recipe = Recipe(**json.loads(raw.decode("utf-8")))
        self._cache_recipe(recipe)
        return recipe.model_copy(deep=True)

    def get_recipes_bulk(self, recipe_ids: List[str]) -> List[Recipe]:
        """Fetch multiple recipes concurrently, preserving order and skipping missing IDs."""
        if not recipe_ids:
            return []
        if len(recipe_ids) == 1:
            recipe = self.get_recipe(recipe_ids[0])
            return [recipe] if recipe is not None else []
        workers = min(self.MAX_READ_WORKERS, len(recipe_ids))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            results = list(executor.map(self.get_recipe, recipe_ids))
        return [r for r in results if r is not None]

    def create_recipe(
        self,
        recipe: Recipe,
        uploaded_files: List[Tuple[str, str, bytes]],
    ) -> Recipe:
        """Save original files, recipe.json, and update index.json."""
        now = utc_now_iso()
        if not recipe.id:
            recipe.id = uuid.uuid4().hex[:12]
        recipe.created_at = recipe.created_at or now
        recipe.updated_at = now

        used_names = set()
        originals: List[OriginalFile] = list(recipe.originals)

        for orig_name, content_type, data in uploaded_files:
            safe_name = sanitize_filename(orig_name)
            stem, ext = os.path.splitext(safe_name)
            candidate = safe_name
            counter = 2
            while candidate in used_names:
                candidate = f"{stem}_{counter}{ext}"
                counter += 1
            used_names.add(candidate)

            gcs_path = f"recipes/{recipe.id}/originals/{candidate}"
            guessed_ct = content_type or mimetypes.guess_type(candidate)[0] or "application/octet-stream"
            self._backend.write_bytes(gcs_path, data, content_type=guessed_ct)
            originals.append(
                OriginalFile(
                    filename=candidate,
                    content_type=guessed_ct,
                    size_bytes=len(data),
                    gcs_path=gcs_path,
                    uploaded_at=now,
                )
            )

        recipe.originals = originals
        recipe_bytes = recipe.model_dump_json(indent=2).encode("utf-8")
        self._backend.write_bytes(
            f"recipes/{recipe.id}/recipe.json",
            recipe_bytes,
            content_type="application/json",
        )

        with self._lock:
            entries = [e for e in self._load_index_unlocked() if e.id != recipe.id]
            entries.insert(0, build_index_entry(recipe))
            self._save_index_unlocked(entries)

        self._cache_recipe(recipe)
        return recipe

    def update_recipe(
        self,
        recipe: Recipe,
        additional_files: Optional[List[Tuple[str, str, bytes]]] = None,
    ) -> Recipe:
        """Update an existing recipe, optionally attaching more original files."""
        recipe.updated_at = utc_now_iso()
        used_names = {o.filename for o in recipe.originals}

        for orig_name, content_type, data in additional_files or []:
            safe_name = sanitize_filename(orig_name)
            stem, ext = os.path.splitext(safe_name)
            candidate = safe_name
            counter = 2
            while candidate in used_names:
                candidate = f"{stem}_{counter}{ext}"
                counter += 1
            used_names.add(candidate)

            gcs_path = f"recipes/{recipe.id}/originals/{candidate}"
            guessed_ct = content_type or mimetypes.guess_type(candidate)[0] or "application/octet-stream"
            self._backend.write_bytes(gcs_path, data, content_type=guessed_ct)
            recipe.originals.append(
                OriginalFile(
                    filename=candidate,
                    content_type=guessed_ct,
                    size_bytes=len(data),
                    gcs_path=gcs_path,
                    uploaded_at=recipe.updated_at,
                )
            )

        recipe_bytes = recipe.model_dump_json(indent=2).encode("utf-8")
        self._backend.write_bytes(
            f"recipes/{recipe.id}/recipe.json",
            recipe_bytes,
            content_type="application/json",
        )

        with self._lock:
            entries = [e for e in self._load_index_unlocked() if e.id != recipe.id]
            entries.insert(0, build_index_entry(recipe))
            self._save_index_unlocked(entries)

        self._cache_recipe(recipe)
        return recipe

    def delete_recipe(self, recipe_id: str) -> bool:
        """Delete a recipe and all its original files."""
        existing = self.get_recipe(recipe_id)
        if existing is None:
            return False
        self._backend.delete_prefix(f"recipes/{recipe_id}/")
        self._evict_recipe(recipe_id)
        with self._lock:
            entries = [e for e in self._load_index_unlocked() if e.id != recipe_id]
            self._save_index_unlocked(entries)
        return True

    def stage_merge_file(self, batch_id: str, index: int, filename: str, content_type: str, data: bytes) -> str:
        """Store one file temporarily in staging/<batch_id>/ before merging."""
        safe_batch = re.sub(r"[^A-Za-z0-9_-]+", "", batch_id)[:64] or uuid.uuid4().hex[:12]
        safe_name = sanitize_filename(filename)
        meta = {"filename": safe_name, "content_type": content_type or "application/octet-stream"}
        prefix = f"staging/{safe_batch}/{index:04d}_{safe_name}"
        self._backend.write_bytes(prefix, data, content_type=meta["content_type"])
        self._backend.write_bytes(f"{prefix}.meta.json", json.dumps(meta).encode("utf-8"), content_type="application/json")
        return safe_name

    def pop_staged_merge_files(self, batch_id: str) -> List[Tuple[str, str, bytes]]:
        """Read all staged files for a merge batch in order and clean up staging."""
        safe_batch = re.sub(r"[^A-Za-z0-9_-]+", "", batch_id)[:64]
        if not safe_batch:
            return []
        prefix = f"staging/{safe_batch}/"
        names = self._backend.list_prefix(prefix)
        files: List[Tuple[str, str, bytes]] = []
        for path in names:
            if path.endswith(".meta.json"):
                continue
            data = self._backend.read_bytes(path)
            if data is None:
                continue
            meta_raw = self._backend.read_bytes(f"{path}.meta.json")
            if meta_raw:
                meta = json.loads(meta_raw.decode("utf-8"))
                orig_name = meta.get("filename", os.path.basename(path))
                ct = meta.get("content_type", "application/octet-stream")
            else:
                orig_name = os.path.basename(path)
                ct = mimetypes.guess_type(orig_name)[0] or "application/octet-stream"
            files.append((orig_name, ct, data))
        self._backend.delete_prefix(prefix)
        return files

    def get_original_bytes(self, recipe_id: str, filename: str) -> Optional[Tuple[bytes, str]]:
        """Read an original file's bytes and content type."""
        recipe = self.get_recipe(recipe_id)
        if recipe is None:
            return None
        match = next((o for o in recipe.originals if o.filename == filename), None)
        if match is None:
            return None
        data = self._backend.read_bytes(match.gcs_path)
        if data is None:
            return None
        return data, match.content_type
