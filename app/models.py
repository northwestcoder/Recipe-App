from typing import List, Optional
from pydantic import BaseModel, Field


CATEGORIES = [
    "Main Dishes",
    "Sides",
    "Soups & Salads",
    "Breads & Baking",
    "Desserts",
    "Breakfast",
    "Appetizers",
    "Drinks",
    "Sauces & Condiments",
    "Other",
]


class OriginalFile(BaseModel):
    """Metadata for an original uploaded file stored alongside a recipe."""

    filename: str
    content_type: str
    size_bytes: int
    gcs_path: str
    uploaded_at: str


class ExtractedRecipe(BaseModel):
    """Structured recipe fields produced by document/photo extraction."""

    title: str = Field(description="Clear, concise recipe title")
    category: str = Field(
        description="One of: Main Dishes, Sides, Soups & Salads, Breads & Baking, Desserts, Breakfast, Appetizers, Drinks, Sauces & Condiments, Other"
    )
    tags: List[str] = Field(
        default_factory=list,
        description="3 to 8 lowercase search tags (key ingredients, cuisine, occasion, dietary notes)",
    )
    prep_time: str = Field(default="", description="Prep time if stated, e.g. '15 mins'")
    cook_time: str = Field(default="", description="Cook time if stated, e.g. '45 mins'")
    servings: str = Field(default="", description="Yield or servings if stated, e.g. '6 servings'")
    ingredients: List[str] = Field(
        default_factory=list,
        description="List of ingredients with quantities and prep notes",
    )
    instructions: List[str] = Field(
        default_factory=list,
        description="Ordered list of clear cooking/baking steps",
    )
    notes: str = Field(
        default="",
        description="Any tips, source attribution, variations, or extra notes",
    )
    raw_text: str = Field(
        default="",
        description="Complete verbatim text transcribed or extracted from the upload for search",
    )


class Recipe(BaseModel):
    """Full stored recipe record."""

    id: str
    title: str
    category: str = "Other"
    tags: List[str] = Field(default_factory=list)
    prep_time: str = ""
    cook_time: str = ""
    servings: str = ""
    ingredients: List[str] = Field(default_factory=list)
    instructions: List[str] = Field(default_factory=list)
    notes: str = ""
    rich_body_html: str = ""
    raw_text: str = ""
    originals: List[OriginalFile] = Field(default_factory=list)
    uploaded_by: str = ""
    created_at: str = ""
    updated_at: str = ""


class RecipeIndexEntry(BaseModel):
    """Lightweight index entry stored in index.json for fast browsing and search."""

    id: str
    title: str
    category: str = "Other"
    tags: List[str] = Field(default_factory=list)
    prep_time: str = ""
    cook_time: str = ""
    servings: str = ""
    ingredients_preview: List[str] = Field(default_factory=list)
    original_count: int = 0
    original_types: List[str] = Field(default_factory=list)
    preview_image: Optional[str] = None
    uploaded_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    search_text: str = ""
