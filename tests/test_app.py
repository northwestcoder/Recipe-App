import io
import os
import tempfile
from unittest.mock import patch

import pytest
from docx import Document
from fastapi.testclient import TestClient
from PIL import Image

# Use isolated local storage during tests
_tmp_dir = tempfile.mkdtemp(prefix="recipes_test_")
os.environ["LOCAL_STORAGE_DIR"] = _tmp_dir

from app.main import app  # noqa: E402
from app.models import ExtractedRecipe  # noqa: E402


client = TestClient(app)


def _make_docx_bytes() -> bytes:
    doc = Document()
    doc.add_heading("Grandma's Lemon Cake", level=1)
    doc.add_paragraph("Ingredients")
    doc.add_paragraph("2 cups flour")
    doc.add_paragraph("1 cup sugar")
    doc.add_paragraph("2 lemons, zested and juiced")
    doc.add_paragraph("Instructions")
    doc.add_paragraph("Preheat oven to 350F.")
    doc.add_paragraph("Mix dry ingredients, add lemon juice, bake 35 minutes.")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_png_bytes() -> bytes:
    img = Image.new("RGB", (200, 120), color=(245, 240, 230))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_pdf_bytes() -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n"
        b"3 0 obj<</Type/Page/MediaBox[0 0 612 792]/Parent 2 0 R/Resources<<>>>>endobj\n"
        b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n"
        b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n190\n%%EOF\n"
    )


def test_health_and_iap_user():
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}

    home = client.get("/", headers={"X-Goog-Authenticated-User-Email": "accounts.google.com:cook@example.com"})
    assert home.status_code == 200
    assert "cook@example.com" in home.text
    assert 'data-font-choice="sans"' in home.text
    assert 'data-font-choice="serif"' in home.text
    assert 'data-font-choice="mono"' in home.text


def test_upload_docx_photo_pdf_and_browse_edit_delete():
    mocked_extract = ExtractedRecipe(
        title="Grandma's Lemon Cake",
        category="Desserts",
        tags=["lemon", "cake", "baking"],
        prep_time="15 mins",
        cook_time="35 mins",
        servings="8 servings",
        ingredients=["2 cups flour", "1 cup sugar", "2 lemons, zested and juiced"],
        instructions=["Preheat oven to 350F.", "Mix and bake 35 minutes."],
        notes="Family favorite",
        raw_text="Grandma's Lemon Cake 2 cups flour lemon juice",
    )

    with patch("app.main.extract_recipe_from_files", return_value=mocked_extract):
        # 1. Upload DOCX (1 file = 1 recipe)
        res = client.post(
            "/upload",
            files=[
                (
                    "files",
                    (
                        "lemon_cake.docx",
                        _make_docx_bytes(),
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    ),
                ),
            ],
            data={"extra_notes": "From Aunt Bea"},
            headers={"X-Goog-Authenticated-User-Email": "accounts.google.com:baker@example.com"},
            follow_redirects=False,
        )
        assert res.status_code == 303
        recipe_url = res.headers["location"].split("?")[0]
        recipe_id = recipe_url.rsplit("/", 1)[-1]

        # 1b. Per-file JSON endpoint for progress modal
        api_up = client.post(
            "/api/upload-one",
            files={"file": ("card_photo.png", _make_png_bytes(), "image/png")},
            data={"extra_notes": ""},
            headers={"X-Goog-Authenticated-User-Email": "accounts.google.com:baker@example.com"},
        )
        assert api_up.status_code == 200
        api_up_json = api_up.json()
        assert api_up_json["ok"] is True
        second_id = api_up_json["id"]
        assert second_id != recipe_id

    # 2. Detail page & originals preserved
    detail = client.get(recipe_url)
    assert detail.status_code == 200
    assert "Grandma&#39;s Lemon Cake" in detail.text or "Grandma's Lemon Cake" in detail.text
    assert "lemon_cake.docx" in detail.text
    assert "baker@example.com" in detail.text

    second_detail = client.get(f"/recipes/{second_id}")
    assert second_detail.status_code == 200
    assert "card_photo.png" in second_detail.text
    client.post(f"/recipes/{second_id}/delete", follow_redirects=False)

    # 3. Original files downloadable/viewable
    docx_dl = client.get(f"/recipes/{recipe_id}/originals/lemon_cake.docx?download=1")
    assert docx_dl.status_code == 200
    assert len(docx_dl.content) > 100

    png_view = client.get(f"/recipes/{second_id}/originals/card_photo.png")
    assert png_view.status_code == 404  # already deleted above

    # 4. Search & category index
    search = client.get("/?q=lemons&category=Desserts")
    assert search.status_code == 200
    assert recipe_id in search.text

    api_res = client.get("/api/recipes?q=flour")
    assert api_res.status_code == 200
    assert api_res.json()["total"] == 1

    # 5. Edit & attach a PDF
    edit_res = client.post(
        f"/recipes/{recipe_id}/edit",
        data={
            "title": "Grandma's Best Lemon Cake",
            "category": "Desserts",
            "prep_time": "20 mins",
            "cook_time": "35 mins",
            "servings": "10 servings",
            "tags": "lemon, cake",
            "ingredients_text": "2 cups flour\n1 cup sugar\n2 lemons",
            "instructions_text": "Preheat oven to 350F.\nBake 35 minutes.",
            "notes": "Updated note",
        },
        files=[("more_files", ("scan.pdf", _make_pdf_bytes(), "application/pdf"))],
        follow_redirects=False,
    )
    assert edit_res.status_code == 303

    updated_detail = client.get(f"/recipes/{recipe_id}")
    assert "Best Lemon Cake" in updated_detail.text
    assert "scan.pdf" in updated_detail.text

    # 6. Delete
    del_res = client.post(f"/recipes/{recipe_id}/delete", follow_redirects=False)
    assert del_res.status_code == 303
    assert client.get(f"/recipes/{recipe_id}").status_code == 404


def test_reject_unsupported_file():
    res = client.post(
        "/upload",
        files=[("files", ("malware.exe", b"nope", "application/octet-stream"))],
    )
    assert res.status_code == 400
    assert "not a supported file type" in res.text


def test_manual_rich_text_editor_and_sanitization():
    rich_html = (
        "<h2>Ingredients</h2>"
        "<ul><li><b>1 lb</b> pasta</li><li>2 tbsp olive oil</li></ul>"
        "<script>alert('xss')</script>"
        "<h2>Steps</h2>"
        "<ol><li>Boil salted water and cook pasta.</li></ol>"
    )
    res = client.post(
        "/manual",
        data={
            "title": "Simple Garlic Pasta",
            "category": "Main Dishes",
            "rich_body_html": rich_html,
            "notes": "Quick weeknight dinner",
        },
        follow_redirects=False,
    )
    assert res.status_code == 303
    recipe_url = res.headers["location"].split("?")[0]
    recipe_id = recipe_url.rsplit("/", 1)[-1]

    detail = client.get(recipe_url)
    assert detail.status_code == 200
    assert "Simple Garlic Pasta" in detail.text
    assert "<b>1 lb</b> pasta" in detail.text
    assert "alert('xss')" not in detail.text

    # Searchable by ingredient from rich text
    search = client.get("/?q=olive")
    assert recipe_id in search.text

    # Clean up
    client.post(f"/recipes/{recipe_id}/delete", follow_redirects=False)


def test_fallback_parser_handles_headerless_ingredients():
    from app.extractor import _fallback_parse_text

    sample = (
        "1 lb ground lamb\n"
        "1 16 oz jar of leaves\n"
        "salt and pepper to taste\n"
        "Mix all ingredients and simmer 25 minutes.\n"
    )
    parsed = _fallback_parse_text(sample, ["dolmas.docx"])
    assert parsed.title == "Dolmas"
    assert len(parsed.ingredients) == 3
    assert parsed.instructions == ["Mix all ingredients and simmer 25 minutes."]


def test_api_upload_merge_combines_files_into_one_recipe():
    mocked_extract = ExtractedRecipe(
        title="Two-Sided Card Recipe",
        category="Sides",
        tags=["card"],
        ingredients=["1 cup rice"],
        instructions=["Cook rice."],
        raw_text="1 cup rice Cook rice.",
    )
    with patch("app.main.extract_recipe_from_files", return_value=mocked_extract):
        res = client.post(
            "/api/upload-merge",
            files=[
                ("files", ("front.png", _make_png_bytes(), "image/png")),
                ("files", ("back.png", _make_png_bytes(), "image/png")),
            ],
            data={"extra_notes": "Front and back"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        merged_id = body["id"]

    detail = client.get(f"/recipes/{merged_id}")
    assert detail.status_code == 200
    assert "front.png" in detail.text
    assert "back.png" in detail.text
    client.post(f"/recipes/{merged_id}/delete", follow_redirects=False)


def test_staged_merge_combines_files_one_by_one():
    mocked_extract = ExtractedRecipe(
        title="Staged Merged Recipe",
        category="Main Dishes",
        tags=["staged"],
        ingredients=["2 cups flour"],
        instructions=["Bake it."],
        raw_text="2 cups flour Bake it.",
    )
    with patch("app.main.extract_recipe_from_files", return_value=mocked_extract):
        s1 = client.post(
            "/api/merge-stage",
            data={"batch_id": "batch123", "index": "0"},
            files={"file": ("page1.png", _make_png_bytes(), "image/png")},
        )
        assert s1.status_code == 200
        s2 = client.post(
            "/api/merge-stage",
            data={"batch_id": "batch123", "index": "1"},
            files={"file": ("page2.png", _make_png_bytes(), "image/png")},
        )
        assert s2.status_code == 200
        fin = client.post(
            "/api/merge-finish",
            data={"batch_id": "batch123", "extra_notes": "Two pages"},
        )
        assert fin.status_code == 200
        merged_id = fin.json()["id"]

    detail = client.get(f"/recipes/{merged_id}")
    assert detail.status_code == 200
    assert "page1.png" in detail.text
    assert "page2.png" in detail.text
    client.post(f"/recipes/{merged_id}/delete", follow_redirects=False)


def test_export_search_results_pdf_and_modal():
    from pypdf import PdfReader

    mocked_extract = ExtractedRecipe(
        title="Honey Garlic Salmon",
        category="Main Dishes",
        tags=["salmon", "dinner"],
        prep_time="10 mins",
        cook_time="15 mins",
        servings="4 servings",
        ingredients=["4 salmon fillets", "2 tbsp honey", "3 cloves garlic"],
        instructions=["Whisk honey and garlic.", "Bake at 400F for 15 minutes."],
        notes="Serve with steamed broccoli.",
        raw_text="Honey Garlic Salmon 4 salmon fillets honey garlic",
    )
    with patch("app.main.extract_recipe_from_files", return_value=mocked_extract):
        up = client.post(
            "/api/upload-one",
            files={"file": ("secret_original_scan.png", _make_png_bytes(), "image/png")},
            data={"extra_notes": ""},
        )
        assert up.status_code == 200
        salmon_id = up.json()["id"]

    manual = client.post(
        "/manual",
        data={
            "title": "Simple Berry Smoothie",
            "category": "Drinks",
            "tags": "berry, quick",
            "prep_time": "5 mins",
            "cook_time": "",
            "servings": "2 servings",
            "rich_body_html": "<h3>Ingredients</h3><ul><li>1 cup berries</li><li>1 cup yogurt</li></ul><p>Blend until smooth.</p>",
            "notes": "Use frozen berries for a thicker texture.",
        },
        follow_redirects=False,
    )
    assert manual.status_code == 303
    smoothie_id = manual.headers["location"].split("?")[0].rsplit("/", 1)[-1]

    try:
        # Index page includes export button and confirmation modal with exact count
        home = client.get("/?q=salmon")
        assert home.status_code == 200
        assert 'id="open-export-modal-btn"' in home.text
        assert "This will download the current search result (1) as a single PDF. Continue?" in home.text
        assert "Cancel" in home.text
        assert "Export" in home.text

        # Export filtered search results
        res_filtered = client.get("/api/recipes/export?q=salmon&category=Main+Dishes")
        assert res_filtered.status_code == 200
        assert res_filtered.headers["content-type"] == "application/pdf"
        assert "family-recipes.pdf" in res_filtered.headers["content-disposition"]

        reader = PdfReader(io.BytesIO(res_filtered.content))
        assert len(reader.pages) == 1
        page_text = reader.pages[0].extract_text()
        assert "Honey Garlic Salmon" in page_text
        assert "4 salmon fillets" in page_text
        assert "Whisk honey and garlic." in page_text
        assert "secret_original_scan.png" not in page_text

        # Export all matching (both structured and rich_body_html recipes)
        res_all = client.get("/api/recipes/export")
        assert res_all.status_code == 200
        all_reader = PdfReader(io.BytesIO(res_all.content))
        assert len(all_reader.pages) >= 2
        combined_text = "\n".join(p.extract_text() for p in all_reader.pages)
        assert "Honey Garlic Salmon" in combined_text
        assert "Simple Berry Smoothie" in combined_text
        assert "1 cup berries" in combined_text
        assert "Blend until smooth." in combined_text

        # Empty search returns 404
        res_empty = client.get("/api/recipes/export?q=definitely_no_such_recipe_xyz")
        assert res_empty.status_code == 404
    finally:
        client.post(f"/recipes/{salmon_id}/delete", follow_redirects=False)
        client.post(f"/recipes/{smoothie_id}/delete", follow_redirects=False)


def test_model_discovery_fails_over_and_caches_ga_flash():
    from types import SimpleNamespace
    from google.genai import errors as genai_errors
    from app import extractor

    extractor._set_active_model(None)
    calls = []

    class FakeModels:
        def list(self, config=None):
            return [
                SimpleNamespace(name="publishers/google/models/gemini-embedding-2"),
                SimpleNamespace(name="publishers/google/models/gemini-3.5-transcribe"),
                SimpleNamespace(name="publishers/google/models/gemini-3.1-flash-image"),
                SimpleNamespace(name="publishers/google/models/gemini-4-hydrogen-preview"),
                SimpleNamespace(name="publishers/google/models/gemini-3.5-flash-lite"),
                SimpleNamespace(name="publishers/google/models/gemini-3.9-flash"),
                SimpleNamespace(name="publishers/google/models/gemini-3.8-flash"),
            ]

        def generate_content(self, model, contents, config=None):
            calls.append(model)
            if model == "gemini-3.8-flash":
                raise genai_errors.ClientError(404, {"error": {"message": "Model not found"}})
            return SimpleNamespace(
                parsed=ExtractedRecipe(
                    title="Auto-Recovered Pancakes",
                    category="Breakfast",
                    tags=["pancakes", "breakfast"],
                    ingredients=["1 cup flour", "1 egg"],
                    instructions=["Mix and cook on griddle."],
                    raw_text="Auto-Recovered Pancakes",
                )
            )

    fake_client = SimpleNamespace(models=FakeModels())

    try:
        with patch("app.extractor.genai.Client", return_value=fake_client):
            first = extractor.extract_recipe_from_pasted_text("Auto-Recovered Pancakes", "1 cup flour\n1 egg")
            assert first.title == "Auto-Recovered Pancakes"
            assert first.category == "Breakfast"
            # Initial configured model failed, then discovered gemini-3.9-flash (GA Flash, newest)
            assert calls == ["gemini-3.8-flash", "gemini-3.9-flash"]

            # Second call should use the cached replacement model directly without retrying the failed one
            calls.clear()
            second = extractor.extract_recipe_from_pasted_text("Auto-Recovered Pancakes", "1 cup flour\n1 egg")
            assert second.title == "Auto-Recovered Pancakes"
            assert calls == ["gemini-3.9-flash"]
    finally:
        extractor._set_active_model(None)
