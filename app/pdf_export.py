"""Compile recipes (without original file attachments) into a single PDF."""

import html
import re
from html.parser import HTMLParser
from typing import List, Optional, Tuple

from fpdf import FPDF
from fpdf.enums import XPos, YPos

from app.models import Recipe

FONT_FAMILIES = {
    "sans": "Helvetica",
    "serif": "Times",
    "mono": "Courier",
}


def resolve_pdf_font(font: str) -> str:
    """Map UI font choice ('sans', 'serif', 'mono') to a PDF core font family."""
    return FONT_FAMILIES.get((font or "").strip().lower(), "Helvetica")

_UNICODE_REPLACEMENTS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2026": "...",
        "\u2022": "-",
        "\u00a0": " ",
        "\u2153": "1/3",
        "\u2154": "2/3",
        "\u215b": "1/8",
        "\u215c": "3/8",
        "\u215d": "5/8",
        "\u215e": "7/8",
    }
)


def _pdf_text(value: str) -> str:
    """Normalize text so it renders safely with standard PDF core fonts."""
    if not value:
        return ""
    normalized = value.translate(_UNICODE_REPLACEMENTS)
    return normalized.encode("latin-1", errors="replace").decode("latin-1")


class _RichBodyBlockParser(HTMLParser):
    """Extract simple block elements (headings, list items, paragraphs) from rich HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: List[Tuple[str, str]] = []
        self._buf: List[str] = []
        self._list_stack: List[Tuple[str, int]] = []
        self._current_kind = "p"

    def _flush(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        self._buf = []
        if text:
            self.blocks.append((self._current_kind, text))

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in {"h1", "h2", "h3"}:
            self._flush()
            self._current_kind = "heading"
        elif tag == "ul":
            self._flush()
            self._list_stack.append(("ul", 0))
        elif tag == "ol":
            self._flush()
            self._list_stack.append(("ol", 0))
        elif tag == "li":
            self._flush()
            if self._list_stack:
                kind, count = self._list_stack[-1]
                count += 1
                self._list_stack[-1] = (kind, count)
                self._current_kind = f"ol:{count}" if kind == "ol" else "ul"
            else:
                self._current_kind = "ul"
        elif tag in {"p", "div", "blockquote"}:
            self._flush()
            self._current_kind = "p"
        elif tag == "br":
            self._buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"h1", "h2", "h3", "p", "div", "blockquote", "li"}:
            self._flush()
            self._current_kind = "p"
        elif tag in {"ul", "ol"}:
            self._flush()
            if self._list_stack:
                self._list_stack.pop()

    def handle_data(self, data: str) -> None:
        self._buf.append(html.unescape(data))


class _RecipeBookPDF(FPDF):
    """FPDF subclass with a clean page-number footer."""

    def __init__(self, app_title: str, font_family: str = "Helvetica") -> None:
        super().__init__(orientation="P", unit="mm", format="letter")
        self.app_title = _pdf_text(app_title)
        self.font_family = font_family
        self.set_margins(18, 18, 18)
        self.set_auto_page_break(auto=True, margin=18)
        self.alias_nb_pages()

    def footer(self) -> None:
        self.set_y(-13)
        self.set_font(self.font_family, "I", 8.5)
        self.set_text_color(120, 113, 108)
        self.cell(0, 8, f"{self.app_title}  |  Page {self.page_no()} of {{nb}}", align="C")


def _render_rich_body(pdf: _RecipeBookPDF, raw_html: str) -> None:
    parser = _RichBodyBlockParser()
    parser.feed(raw_html)
    parser.close()
    parser._flush()

    for kind, text in parser.blocks:
        safe = _pdf_text(text)
        if kind == "heading":
            pdf.ln(2)
            pdf.set_font(pdf.font_family, "B", 12.5)
            pdf.set_text_color(40, 35, 30)
            pdf.multi_cell(pdf.epw, 6.5, safe, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(1)
        elif kind == "ul":
            pdf.set_font(pdf.font_family, "", 10.5)
            pdf.set_text_color(30, 27, 24)
            pdf.set_x(pdf.l_margin + 4)
            pdf.multi_cell(pdf.epw - 4, 5.5, f"- {safe}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(0.5)
        elif kind.startswith("ol:"):
            num = kind.split(":", 1)[1]
            pdf.set_font(pdf.font_family, "", 10.5)
            pdf.set_text_color(30, 27, 24)
            pdf.set_x(pdf.l_margin + 4)
            pdf.multi_cell(pdf.epw - 4, 5.5, f"{num}. {safe}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(1)
        else:
            pdf.set_font(pdf.font_family, "", 10.5)
            pdf.set_text_color(30, 27, 24)
            pdf.multi_cell(pdf.epw, 5.5, safe, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(1.5)


def compile_recipes_pdf(
    recipes: List[Recipe],
    app_title: str = "Family Recipes",
    query: str = "",
    category: str = "All",
    font: str = "sans",
) -> bytes:
    """Render a list of Recipe objects (excluding original files) into a single PDF."""
    font_family = resolve_pdf_font(font)
    pdf = _RecipeBookPDF(app_title=app_title, font_family=font_family)

    for idx, recipe in enumerate(recipes):
        pdf.add_page()

        # Subtle filter/export banner at top of first page
        if idx == 0:
            filter_parts: List[str] = [f"{len(recipes)} {'recipe' if len(recipes) == 1 else 'recipes'}"]
            if category and category != "All":
                filter_parts.append(f"Category: {category}")
            if query:
                filter_parts.append(f'Search: "{query}"')
            pdf.set_font(font_family, "I", 9)
            pdf.set_text_color(120, 113, 108)
            pdf.cell(pdf.epw, 5, _pdf_text("  |  ".join(filter_parts)), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(2)

        # Category
        pdf.set_font(font_family, "B", 9)
        pdf.set_text_color(154, 52, 18)
        pdf.cell(pdf.epw, 5, _pdf_text((recipe.category or "Other").upper()), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

        # Title
        pdf.set_font(font_family, "B", 18)
        pdf.set_text_color(30, 27, 24)
        pdf.multi_cell(pdf.epw, 8.5, _pdf_text(recipe.title or "Untitled Recipe"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(1)

        # Metadata strip
        meta_parts: List[str] = []
        if recipe.prep_time:
            meta_parts.append(f"Prep: {recipe.prep_time}")
        if recipe.cook_time:
            meta_parts.append(f"Cook: {recipe.cook_time}")
        if recipe.servings:
            meta_parts.append(f"Servings: {recipe.servings}")
        if meta_parts:
            pdf.set_font(font_family, "", 10)
            pdf.set_text_color(87, 83, 78)
            pdf.multi_cell(pdf.epw, 5.5, _pdf_text("   |   ".join(meta_parts)), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

        if recipe.tags:
            tags_str = "  ".join(f"#{t}" for t in recipe.tags)
            pdf.set_font(font_family, "I", 9.5)
            pdf.set_text_color(120, 113, 108)
            pdf.multi_cell(pdf.epw, 5, _pdf_text(tags_str), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

        if recipe.uploaded_by:
            pdf.set_font(font_family, "", 9)
            pdf.set_text_color(120, 113, 108)
            pdf.cell(pdf.epw, 5, _pdf_text(f"Added by {recipe.uploaded_by}"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

        # Divider line
        pdf.ln(2)
        y = pdf.get_y()
        pdf.set_draw_color(214, 211, 209)
        pdf.line(pdf.l_margin, y, pdf.w - pdf.r_margin, y)
        pdf.ln(4)

        # Notes
        if recipe.notes:
            pdf.set_font(font_family, "B", 11.5)
            pdf.set_text_color(30, 27, 24)
            pdf.cell(pdf.epw, 6, "Notes", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.set_font(font_family, "", 10.5)
            pdf.set_text_color(55, 50, 46)
            pdf.multi_cell(pdf.epw, 5.5, _pdf_text(recipe.notes), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(3)

        # Body: rich HTML or structured ingredients + instructions
        if recipe.rich_body_html:
            _render_rich_body(pdf, recipe.rich_body_html)
        else:
            if recipe.ingredients:
                pdf.set_font(font_family, "B", 12.5)
                pdf.set_text_color(30, 27, 24)
                pdf.cell(pdf.epw, 7, "Ingredients", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
                pdf.set_font(font_family, "", 10.5)
                for ing in recipe.ingredients:
                    pdf.set_x(pdf.l_margin + 4)
                    pdf.multi_cell(pdf.epw - 4, 5.5, _pdf_text(f"- {ing}"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
                    pdf.ln(0.5)
                pdf.ln(3)

            if recipe.instructions:
                pdf.set_font(font_family, "B", 12.5)
                pdf.set_text_color(30, 27, 24)
                pdf.cell(pdf.epw, 7, "Instructions", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
                pdf.set_font(font_family, "", 10.5)
                for step_num, step in enumerate(recipe.instructions, start=1):
                    pdf.set_x(pdf.l_margin + 4)
                    pdf.multi_cell(pdf.epw - 4, 5.5, _pdf_text(f"{step_num}. {step}"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
                    pdf.ln(1.5)

    return bytes(pdf.output())
