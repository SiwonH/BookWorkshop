"""Standalone book typesetting and multi-format export (DOCX, EPUB 3, TXT, Markdown)."""

from __future__ import annotations

import hashlib
import html
import mimetypes
import re
import shutil
import unicodedata
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from docx import Document
    from docx.enum.style import WD_STYLE_TYPE
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Mm, Pt, RGBColor
    HAS_DOCX = True
except ImportError:
    Document = None  # type: ignore[assignment]
    WD_STYLE_TYPE = None  # type: ignore[assignment]
    WD_ALIGN_PARAGRAPH = None  # type: ignore[assignment]
    OxmlElement = None  # type: ignore[assignment]
    qn = None  # type: ignore[assignment]
    Inches = Mm = Pt = RGBColor = None  # type: ignore[assignment]
    HAS_DOCX = False

from app.book_manager import BookManager, atomic_write_json, atomic_write_text, now_iso
from app.editor_store import EditorStore

ALLOWED_FORMATS: tuple[str, ...] = ("docx", "epub", "txt", "md")
INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

PAGE_SIZES_MM: dict[str, tuple[float, float]] = {
    "a5": (148.0, 210.0),      # 국판 단행본
    "b5": (152.0, 225.0),      # 신국판 단행본
    "a4": (210.0, 297.0),      # 투고용 A4
    "letter": (215.9, 279.4),
}

MARGIN_PRESETS_MM: dict[str, float] = {
    "normal": 25.0,
    "wide": 30.0,
    "narrow": 18.0,
}

SCENE_DIVIDERS: dict[str, str] = {
    "asterisks": "* * *",
    "blank": "",
    "hr": "---",
}


def safe_filename(value: str, fallback: str = "단행본") -> str:
    cleaned = INVALID_FILENAME_RE.sub("_", str(value or "")).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)[:120]
    return cleaned or fallback


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def clean_text(content: str) -> str:
    """Normalize line endings/NFC and compress excessive blank lines without mutating source files."""
    text = unicodedata.normalize("NFC", str(content or "").replace("\r\n", "\n").replace("\r", "\n"))
    lines = [CONTROL_RE.sub("", line).rstrip() for line in text.split("\n")]
    result: list[str] = []
    blank_count = 0
    for line in lines:
        if not line.strip():
            blank_count += 1
            if blank_count <= 2:
                result.append("")
        else:
            blank_count = 0
            result.append(line)
    while result and not result[0].strip():
        result.pop(0)
    while result and not result[-1].strip():
        result.pop()
    return "\n".join(result)


def strip_inline_markdown(text: str, preserve_leading_whitespace: bool = False) -> str:
    value = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", str(text or ""))
    value = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", value)
    cleaned = value.replace("**", "").replace("__", "").replace("~~", "").replace("`", "")
    if preserve_leading_whitespace:
        m = re.match(r"^([\s\u3000]*)", cleaned)
        leading = m.group(1) if m else ""
        return leading + cleaned[len(leading) :].rstrip()
    return cleaned.strip()


def set_run_font(
    run: Any,
    *,
    name: str,
    size: float,
    color: str = "000000",
    bold: bool | None = None,
    italic: bool | None = None,
) -> None:
    run.font.name = name
    rpr = run._element.get_or_add_rPr()
    rpr.rFonts.set(qn("w:ascii"), name)
    rpr.rFonts.set(qn("w:hAnsi"), name)
    rpr.rFonts.set(qn("w:eastAsia"), name)
    run.font.size = Pt(size)
    run.font.color.rgb = RGBColor.from_string(color)
    if bold is not None:
        run.bold = bold
    if italic is not None:
        run.italic = italic


def set_style_font(style: Any, name: str, size: float, color: str = "000000", bold: bool | None = None) -> None:
    style.font.name = name
    rpr = style._element.get_or_add_rPr()
    rpr.rFonts.set(qn("w:ascii"), name)
    rpr.rFonts.set(qn("w:hAnsi"), name)
    rpr.rFonts.set(qn("w:eastAsia"), name)
    style.font.size = Pt(size)
    style.font.color.rgb = RGBColor.from_string(color)
    if bold is not None:
        style.font.bold = bold


def add_docx_page_number(paragraph: Any, font_name: str = "Malgun Gothic") -> None:
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = paragraph.add_run()
    set_run_font(run, name=font_name, size=9, color="777777")
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instruction = OxmlElement("w:instrText")
    instruction.set(qn("xml:space"), "preserve")
    instruction.text = " PAGE "
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.extend((begin, instruction, end))


class ExportManager:
    """Book-first typesetting exporter producing DOCX, EPUB 3, TXT, and Markdown."""

    def __init__(self, book_dir: Path, book_manager: BookManager, editor_store: EditorStore) -> None:
        self.book_dir = Path(book_dir).resolve()
        self.book_manager = book_manager
        self.editor_store = editor_store

    def _resolve_cover_path(self, raw_cover: str) -> Path | None:
        clean = str(raw_cover or "").strip()
        if not clean:
            return None
        cand = Path(clean)
        if not cand.is_absolute():
            cand = (self.book_dir / clean).resolve()
        if cand.is_file() and cand.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            return cand
        return None

    def _collect_book_structure(self, *, cleanup: bool = True) -> dict[str, Any]:
        self.editor_store.flush_all()
        book = self.book_manager.get_book()
        parts_out: list[dict[str, Any]] = []
        total_chapters = 0
        total_scenes = 0
        total_chars = 0

        for part in book.get("parts", []):
            chapters_out: list[dict[str, Any]] = []
            for ch in part.get("chapters", []):
                scenes_texts: list[str] = []
                for sc in ch.get("scenes", []):
                    doc = self.editor_store.ensure_scene(sc["id"])
                    raw = str(doc["content"] or "")
                    body = clean_text(raw) if cleanup else unicodedata.normalize("NFC", raw.replace("\r\n", "\n").replace("\r", "\n"))
                    if body.strip():
                        scenes_texts.append(body)
                        total_chars += len(body)
                    total_scenes += 1
                chapters_out.append({
                    "id": ch["id"],
                    "title": str(ch.get("title") or "장"),
                    "scenes": scenes_texts,
                })
                total_chapters += 1
            parts_out.append({
                "id": part["id"],
                "title": str(part.get("title") or "부"),
                "chapters": chapters_out,
            })

        return {
            "title": str(book.get("title") or "단행본"),
            "subtitle": str(book.get("subtitle") or ""),
            "author": str(book.get("author") or ""),
            "front_matter": book.get("front_matter") or {},
            "back_matter": book.get("back_matter") or {},
            "parts": parts_out,
            "total_chapters": total_chapters,
            "total_scenes": total_scenes,
            "total_chars": total_chars,
        }

    def export_book(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = dict(options or {})
        raw_formats = opts.get("formats") or ["docx", "epub"]
        formats = list(dict.fromkeys(str(f).strip().lower() for f in raw_formats if str(f).strip()))
        if not formats or any(f not in ALLOWED_FORMATS for f in formats):
            raise ValueError("DOCX, EPUB, TXT, MD 형식 중 하나 이상을 선택하세요.")

        page_size = str(opts.get("page_size") or "a5").lower()
        if page_size not in PAGE_SIZES_MM:
            page_size = "a5"
        margin_key = str(opts.get("margin") or "normal").lower()
        margin_mm = MARGIN_PRESETS_MM.get(margin_key, 25.0)
        font_family = str(opts.get("font_family") or "Malgun Gothic").strip() or "Malgun Gothic"
        font_size = max(8.0, min(18.0, float(opts.get("font_size") or 10.5)))
        line_spacing = max(1.1, min(2.4, float(opts.get("line_spacing") or 1.55)))
        first_line_indent = bool(opts.get("first_line_indent", True))
        divider_key = str(opts.get("scene_divider") or "asterisks").lower()
        divider_text = SCENE_DIVIDERS.get(divider_key, "* * *")
        include_cover = bool(opts.get("include_cover", True))
        include_toc = bool(opts.get("include_toc", True))
        include_front = bool(opts.get("include_front_matter", True))
        include_back = bool(opts.get("include_back_matter", True))
        include_part_pages = bool(opts.get("include_part_pages", True))
        chapter_page_break = bool(opts.get("chapter_page_break", True))
        page_numbers = bool(opts.get("page_numbers", True))
        cleanup = bool(opts.get("cleanup", True))

        data = self._collect_book_structure(cleanup=cleanup)
        cover_path = self._resolve_cover_path((data["front_matter"] or {}).get("cover_image", ""))

        export_id = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}-{uuid.uuid4().hex[:6]}"
        export_dir = self.book_dir / "exports" / export_id
        export_dir.mkdir(parents=True, exist_ok=False)

        base_name = safe_filename(data["title"])
        generated: list[dict[str, Any]] = []
        render_cfg = {
            "page_size": page_size,
            "margin_mm": margin_mm,
            "font_family": font_family,
            "font_size": font_size,
            "line_spacing": line_spacing,
            "first_line_indent": first_line_indent,
            "divider_text": divider_text,
            "include_cover": include_cover,
            "include_toc": include_toc,
            "include_front": include_front,
            "include_back": include_back,
            "include_part_pages": include_part_pages,
            "chapter_page_break": chapter_page_break,
            "page_numbers": page_numbers,
            "cover_path": cover_path,
        }

        try:
            for fmt in formats:
                out_file = export_dir / f"{base_name}.{fmt}"
                if fmt == "docx":
                    self._write_docx(out_file, data, render_cfg)
                elif fmt == "epub":
                    self._write_epub(out_file, data, render_cfg)
                elif fmt == "txt":
                    self._write_txt(out_file, data, render_cfg)
                elif fmt == "md":
                    self._write_md(out_file, data, render_cfg)
                generated.append({
                    "format": fmt,
                    "name": out_file.name,
                    "path": str(out_file),
                    "size": out_file.stat().st_size,
                    "sha256": sha256_file(out_file),
                })

            manifest = {
                "schema_version": 1,
                "id": export_id,
                "title": data["title"],
                "subtitle": data["subtitle"],
                "author": data["author"],
                "created_at": now_iso(),
                "chapter_count": data["total_chapters"],
                "scene_count": data["total_scenes"],
                "total_chars": data["total_chars"],
                "options": {
                    "formats": formats,
                    "page_size": page_size,
                    "margin": margin_key,
                    "font_family": font_family,
                    "font_size": font_size,
                    "line_spacing": line_spacing,
                    "first_line_indent": first_line_indent,
                    "scene_divider": divider_key,
                    "include_cover": include_cover,
                    "include_toc": include_toc,
                    "include_front_matter": include_front,
                    "include_back_matter": include_back,
                    "include_part_pages": include_part_pages,
                    "chapter_page_break": chapter_page_break,
                    "page_numbers": page_numbers,
                    "cleanup": cleanup,
                },
                "files": generated,
            }
            atomic_write_json(export_dir / "export_manifest.json", manifest)
            return manifest
        except Exception:
            shutil.rmtree(export_dir, ignore_errors=True)
            raise

    @staticmethod
    def _write_docx(path: Path, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        if not HAS_DOCX:
            raise RuntimeError(
                "현재 환경(안드로이드 프로토타입)에는 DOCX 모듈이 포함되어 있지 않습니다. "
                "EPUB·TXT·MD 내보내기를 사용하거나 PC에서 DOCX를 생성하세요."
            )
        doc = Document()
        w_mm, h_mm = PAGE_SIZES_MM[cfg["page_size"]]
        margin = Mm(cfg["margin_mm"])
        sec = doc.sections[0]
        sec.page_width = Mm(w_mm)
        sec.page_height = Mm(h_mm)
        sec.top_margin = sec.bottom_margin = sec.left_margin = sec.right_margin = margin
        sec.header_distance = sec.footer_distance = Mm(12.0)

        font_name = cfg["font_family"]
        normal = doc.styles["Normal"]
        set_style_font(normal, font_name, cfg["font_size"], "1F1F1F")
        normal.paragraph_format.space_before = Pt(0)
        normal.paragraph_format.space_after = Pt(4)
        normal.paragraph_format.line_spacing = cfg["line_spacing"]
        normal.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        normal.paragraph_format.first_line_indent = Inches(0.24 if cfg["first_line_indent"] else 0)

        for name, size, color, before, after in (
            ("Heading 1", 17, "1C2A3A", 18, 12),
            ("Heading 2", 14, "243B53", 14, 8),
            ("Heading 3", 11.5, "334E68", 10, 4),
        ):
            st = doc.styles[name]
            set_style_font(st, font_name, size, color, bold=True)
            st.paragraph_format.space_before = Pt(before)
            st.paragraph_format.space_after = Pt(after)
            st.paragraph_format.keep_with_next = True
            st.paragraph_format.first_line_indent = Inches(0)

        if "Book Quote" not in doc.styles:
            q_style = doc.styles.add_style("Book Quote", WD_STYLE_TYPE.PARAGRAPH)
        else:
            q_style = doc.styles["Book Quote"]
        set_style_font(q_style, font_name, max(8.5, cfg["font_size"] - 0.5), "4A4A4A")
        q_style.paragraph_format.left_indent = Inches(0.28)
        q_style.paragraph_format.first_line_indent = Inches(0)
        q_style.paragraph_format.space_after = Pt(6)

        header = sec.header.paragraphs[0]
        header.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        set_run_font(header.add_run(data["title"]), name=font_name, size=8.5, color="888888")
        if cfg["page_numbers"]:
            add_docx_page_number(sec.footer.paragraphs[0], font_name=font_name)

        # Cover image & title page
        if cfg["include_cover"]:
            cover_path = cfg.get("cover_path")
            if cover_path is not None:
                p_img = doc.add_paragraph()
                p_img.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p_img.paragraph_format.first_line_indent = Inches(0)
                p_img.add_run().add_picture(str(cover_path), width=Inches(min(4.2, (w_mm - 2 * cfg["margin_mm"]) / 25.4)))
                doc.add_page_break()

            sp = doc.add_paragraph()
            sp.paragraph_format.first_line_indent = Inches(0)
            sp.paragraph_format.space_after = Pt(72)

            p_title = doc.add_paragraph()
            p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p_title.paragraph_format.first_line_indent = Inches(0)
            p_title.paragraph_format.space_after = Pt(10)
            set_run_font(p_title.add_run(data["title"]), name=font_name, size=24, color="1A1A1A", bold=True)

            if data["subtitle"]:
                p_sub = doc.add_paragraph()
                p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p_sub.paragraph_format.first_line_indent = Inches(0)
                p_sub.paragraph_format.space_after = Pt(14)
                set_run_font(p_sub.add_run(data["subtitle"]), name=font_name, size=13, color="555555")

            if data["author"]:
                p_auth = doc.add_paragraph()
                p_auth.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p_auth.paragraph_format.first_line_indent = Inches(0)
                set_run_font(p_auth.add_run(f"{data['author']} 지음"), name=font_name, size=11.5, color="444444")

            doc.add_page_break()

        fm = data.get("front_matter") or {}
        if cfg["include_front"]:
            dedication = str(fm.get("dedication") or "").strip()
            if dedication:
                sp = doc.add_paragraph()
                sp.paragraph_format.first_line_indent = Inches(0)
                sp.paragraph_format.space_after = Pt(48)
                for line in dedication.splitlines():
                    p = doc.add_paragraph()
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    p.paragraph_format.first_line_indent = Inches(0)
                    set_run_font(p.add_run(line), name=font_name, size=10.5, color="444444", italic=True)
                doc.add_page_break()

            preface = str(fm.get("preface") or "").strip()
            if preface:
                h = doc.add_paragraph(style="Heading 2")
                h.add_run("서문")
                for line in preface.splitlines():
                    p = doc.add_paragraph(style="Normal")
                    if not line.strip():
                        p.paragraph_format.first_line_indent = Inches(0)
                    else:
                        p.add_run(line)
                doc.add_page_break()

        if cfg["include_toc"]:
            h_toc = doc.add_paragraph(style="Heading 1")
            h_toc.add_run("목차")
            multi_part = len(data["parts"]) > 1
            for part in data["parts"]:
                if multi_part:
                    pt_p = doc.add_paragraph()
                    pt_p.paragraph_format.first_line_indent = Inches(0)
                    pt_p.paragraph_format.space_before = Pt(8)
                    set_run_font(pt_p.add_run(part["title"]), name=font_name, size=11, color="243B53", bold=True)
                for ch in part["chapters"]:
                    cp = doc.add_paragraph()
                    cp.paragraph_format.first_line_indent = Inches(0)
                    cp.paragraph_format.left_indent = Inches(0.2 if multi_part else 0)
                    set_run_font(cp.add_run(ch["title"]), name=font_name, size=10, color="333333")
            doc.add_page_break()

        multi_part = len(data["parts"]) > 1
        first_chapter = True
        for part in data["parts"]:
            if cfg["include_part_pages"] and multi_part:
                if not first_chapter:
                    doc.add_page_break()
                sp = doc.add_paragraph()
                sp.paragraph_format.first_line_indent = Inches(0)
                sp.paragraph_format.space_after = Pt(64)
                p_part = doc.add_paragraph(style="Heading 1")
                p_part.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p_part.add_run(part["title"])
                doc.add_page_break()
                first_chapter = True

            for ch in part["chapters"]:
                if not first_chapter and cfg["chapter_page_break"]:
                    doc.add_page_break()
                first_chapter = False

                h_ch = doc.add_paragraph(style="Heading 1")
                h_ch.add_run(ch["title"])

                for sc_idx, sc_text in enumerate(ch["scenes"]):
                    if sc_idx > 0:
                        if cfg["divider_text"]:
                            div_p = doc.add_paragraph()
                            div_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                            div_p.paragraph_format.first_line_indent = Inches(0)
                            div_p.paragraph_format.space_before = Pt(12)
                            div_p.paragraph_format.space_after = Pt(12)
                            set_run_font(div_p.add_run(cfg["divider_text"]), name=font_name, size=cfg["font_size"], color="777777")
                        else:
                            b_p = doc.add_paragraph()
                            b_p.paragraph_format.first_line_indent = Inches(0)

                    for raw_line in sc_text.splitlines():
                        stripped = raw_line.strip()
                        if not stripped:
                            bp = doc.add_paragraph()
                            bp.paragraph_format.first_line_indent = Inches(0)
                            continue
                        hm = HEADING_RE.match(stripped)
                        if hm:
                            lvl = min(3, max(2, len(hm.group(1))))
                            hp = doc.add_paragraph(style=f"Heading {lvl}")
                            hp.add_run(strip_inline_markdown(hm.group(2)))
                        elif stripped.startswith(">"):
                            qp = doc.add_paragraph(style="Book Quote")
                            r = qp.add_run(strip_inline_markdown(stripped.lstrip("> ")))
                            r.italic = True
                        else:
                            np = doc.add_paragraph(style="Normal")
                            np.add_run(strip_inline_markdown(raw_line, preserve_leading_whitespace=True))

        bm = data.get("back_matter") or {}
        if cfg["include_back"]:
            afterword = str(bm.get("afterword") or "").strip()
            if afterword:
                doc.add_page_break()
                h = doc.add_paragraph(style="Heading 2")
                h.add_run("작가의 말")
                for line in afterword.splitlines():
                    p = doc.add_paragraph(style="Normal")
                    if not line.strip():
                        p.paragraph_format.first_line_indent = Inches(0)
                    else:
                        p.add_run(line)

            colophon = str(bm.get("colophon") or "").strip()
            if colophon:
                doc.add_page_break()
                h = doc.add_paragraph(style="Heading 3")
                h.add_run("판권지")
                for line in colophon.splitlines():
                    p = doc.add_paragraph()
                    p.paragraph_format.first_line_indent = Inches(0)
                    set_run_font(p.add_run(line), name=font_name, size=9.5, color="555555")

        doc.core_properties.title = data["title"]
        doc.core_properties.author = data["author"]
        doc.core_properties.comments = "BookWorkshop Lite"
        doc.save(path)

    @staticmethod
    def _write_epub(path: Path, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        book_id = f"urn:uuid:{uuid.uuid4()}"
        modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        manifest_items: list[str] = []
        spine_items: list[str] = []
        nav_items: list[str] = []
        files: list[tuple[str, bytes]] = []

        cover_path: Path | None = cfg.get("cover_path")
        cover_asset_href = ""
        if cfg["include_cover"] and cover_path is not None:
            ext = cover_path.suffix.lower() or ".png"
            mime = mimetypes.guess_type(str(cover_path))[0] or "image/png"
            cover_asset_href = f"images/cover{ext}"
            manifest_items.append(
                f'<item id="cover-image" href="{cover_asset_href}" media-type="{mime}" properties="cover-image"/>'
            )
            files.append((cover_asset_href, cover_path.read_bytes()))

        def _add_xhtml(item_id: str, href: str, title: str, body_html: str, *, toc_label: str | None = None) -> None:
            manifest_items.append(f'<item id="{item_id}" href="{href}" media-type="application/xhtml+xml"/>')
            spine_items.append(f'<itemref idref="{item_id}"/>')
            if toc_label:
                nav_items.append(f'<li><a href="{href}">{html.escape(toc_label)}</a></li>')
            xhtml = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<!DOCTYPE html>'
                '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="ko" lang="ko">'
                f'<head><title>{html.escape(title)}</title><link rel="stylesheet" href="style.css" type="text/css"/></head>'
                f'<body><article>{body_html}</article></body></html>'
            )
            files.append((href, xhtml.encode("utf-8")))

        if cfg["include_cover"]:
            img_tag = f'<p class="cover-img"><img src="{cover_asset_href}" alt="표지"/></p>' if cover_asset_href else ""
            sub_tag = f'<p class="cover-sub">{html.escape(data["subtitle"])}</p>' if data["subtitle"] else ""
            auth_tag = f'<p class="cover-author">{html.escape(data["author"])} 지음</p>' if data["author"] else ""
            _add_xhtml(
                "cover",
                "cover.xhtml",
                data["title"],
                f'<div class="cover">{img_tag}<h1 class="cover-title">{html.escape(data["title"])}</h1>{sub_tag}{auth_tag}</div>',
            )

        fm = data.get("front_matter") or {}
        if cfg["include_front"]:
            dedication = str(fm.get("dedication") or "").strip()
            if dedication:
                d_html = "".join(f"<p>{html.escape(ln)}</p>" for ln in dedication.splitlines() if ln.strip())
                _add_xhtml("dedication", "dedication.xhtml", "헌사", f'<div class="dedication">{d_html}</div>', toc_label="헌사")
            preface = str(fm.get("preface") or "").strip()
            if preface:
                p_html = "".join(f"<p>{html.escape(ln)}</p>" if ln.strip() else '<p class="blank">&#160;</p>' for ln in preface.splitlines())
                _add_xhtml("preface", "preface.xhtml", "서문", f"<h1>서문</h1>{p_html}", toc_label="서문")

        multi_part = len(data["parts"]) > 1
        ch_seq = 0
        for p_idx, part in enumerate(data["parts"], 1):
            if cfg["include_part_pages"] and multi_part:
                _add_xhtml(
                    f"part-{p_idx}",
                    f"part-{p_idx:02d}.xhtml",
                    part["title"],
                    f'<div class="part-page"><h1>{html.escape(part["title"])}</h1></div>',
                    toc_label=part["title"],
                )
            for ch in part["chapters"]:
                ch_seq += 1
                parts_html: list[str] = [f"<h1>{html.escape(ch['title'])}</h1>"]
                for sc_idx, sc_text in enumerate(ch["scenes"]):
                    if sc_idx > 0:
                        if cfg["divider_text"]:
                            parts_html.append(f'<p class="scene-break">{html.escape(cfg["divider_text"])}</p>')
                        else:
                            parts_html.append('<p class="blank">&#160;</p>')
                    for raw_line in sc_text.splitlines():
                        stripped = raw_line.strip()
                        if not stripped:
                            parts_html.append('<p class="blank">&#160;</p>')
                            continue
                        hm = HEADING_RE.match(stripped)
                        if hm:
                            lvl = min(3, max(2, len(hm.group(1))))
                            parts_html.append(f"<h{lvl}>{html.escape(strip_inline_markdown(hm.group(2)))}</h{lvl}>")
                        elif stripped.startswith(">"):
                            parts_html.append(f"<blockquote>{html.escape(strip_inline_markdown(stripped.lstrip('> ')))}</blockquote>")
                        else:
                            parts_html.append(f"<p>{html.escape(strip_inline_markdown(raw_line, preserve_leading_whitespace=True))}</p>")

                _add_xhtml(
                    f"chapter-{ch_seq}",
                    f"chapter-{ch_seq:04d}.xhtml",
                    ch["title"],
                    "".join(parts_html),
                    toc_label=ch["title"],
                )

        bm = data.get("back_matter") or {}
        if cfg["include_back"]:
            afterword = str(bm.get("afterword") or "").strip()
            if afterword:
                a_html = "".join(f"<p>{html.escape(ln)}</p>" if ln.strip() else '<p class="blank">&#160;</p>' for ln in afterword.splitlines())
                _add_xhtml("afterword", "afterword.xhtml", "작가의 말", f"<h1>작가의 말</h1>{a_html}", toc_label="작가의 말")
            colophon = str(bm.get("colophon") or "").strip()
            if colophon:
                c_html = "".join(f"<p>{html.escape(ln)}</p>" for ln in colophon.splitlines() if ln.strip())
                _add_xhtml("colophon", "colophon.xhtml", "판권지", f'<div class="colophon"><h2>판권지</h2>{c_html}</div>', toc_label="판권지")

        container_xml = (
            '<?xml version="1.0"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            "</container>"
        )
        nav_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="ko">'
            f'<head><title>목차</title><link rel="stylesheet" href="style.css" type="text/css"/></head>'
            f'<body><nav epub:type="toc" id="toc"><h1>목차</h1><ol>{"".join(nav_items)}</ol></nav></body></html>'
        )
        toc_spine = '<itemref idref="nav"/>' if cfg["include_toc"] else ""
        opf = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id" xml:lang="ko">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:identifier id="book-id">{book_id}</dc:identifier>'
            f'<dc:title>{html.escape(data["title"])}</dc:title>'
            '<dc:language>ko</dc:language>'
            f'<dc:creator>{html.escape(data["author"])}</dc:creator>'
            f'<meta property="dcterms:modified">{modified}</meta>'
            "</metadata>"
            f'<manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            f'<item id="css" href="style.css" media-type="text/css"/>{"".join(manifest_items)}</manifest>'
            f'<spine>{toc_spine}{"".join(spine_items)}</spine></package>'
        )
        indent_css = "1em" if cfg["first_line_indent"] else "0"
        css = (
            'body{font-family:"Noto Serif KR","Batang",serif;line-height:1.85;margin:5%;color:#202020}'
            "article{max-width:42em;margin:auto}"
            "h1{font-size:1.5em;margin:1.8em 0 1.4em;text-align:center}"
            "h2,h3{margin-top:1.6em}"
            f"p{{margin:.45em 0;text-indent:{indent_css};white-space:pre-wrap}}"
            "p.blank{margin:0;min-height:1em;text-indent:0}"
            "p.scene-break{text-indent:0;text-align:center;letter-spacing:.5em;margin:1.4em 0;color:#666}"
            "blockquote{color:#555;margin:1em 1.4em;text-indent:0}"
            ".cover,.part-page,.dedication{text-align:center;padding:14% 6%}"
            ".cover-img img{max-width:80%;height:auto;margin-bottom:1.5em}"
            ".cover-title{font-size:1.9em;margin:.2em 0}"
            ".cover-sub,.cover-author,.dedication p,.colophon p{text-indent:0}"
            ".colophon{margin-top:20%;border-top:1px solid #ccc;padding-top:1em;font-size:.9em;color:#555}"
        )

        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", container_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("OEBPS/content.opf", opf.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("OEBPS/nav.xhtml", nav_xhtml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr("OEBPS/style.css", css.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
            for href, payload in files:
                zf.writestr(f"OEBPS/{href}", payload, compress_type=zipfile.ZIP_DEFLATED)

    @staticmethod
    def _write_txt(path: Path, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        parts: list[str] = []
        if cfg["include_cover"]:
            parts.extend(["=" * 48, data["title"]])
            if data["subtitle"]:
                parts.append(data["subtitle"])
            if data["author"]:
                parts.append(f"지은이: {data['author']}")
            parts.extend(["=" * 48, ""])

        fm = data.get("front_matter") or {}
        if cfg["include_front"]:
            for label, key in (("헌사", "dedication"), ("서문", "preface")):
                val = str(fm.get(key) or "").strip()
                if val:
                    parts.extend([f"[{label}]", val, "", "-" * 48, ""])

        multi_part = len(data["parts"]) > 1
        for part in data["parts"]:
            if multi_part and cfg["include_part_pages"]:
                parts.extend([f"=== {part['title']} ===", ""])
            for ch in part["chapters"]:
                parts.extend(["-" * 48, ch["title"], "-" * 48, ""])
                for sc_idx, sc_text in enumerate(ch["scenes"]):
                    if sc_idx > 0:
                        parts.extend(["", cfg["divider_text"] or "", ""])
                    parts.append(sc_text)
                parts.append("")

        bm = data.get("back_matter") or {}
        if cfg["include_back"]:
            for label, key in (("작가의 말", "afterword"), ("판권지", "colophon")):
                val = str(bm.get(key) or "").strip()
                if val:
                    parts.extend(["-" * 48, f"[{label}]", val, ""])

        path.write_text("\n".join(parts).replace("\n", "\r\n"), encoding="utf-8-sig", newline="")

    @staticmethod
    def _write_md(path: Path, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        lines: list[str] = []
        if cfg["include_cover"]:
            lines.append(f"# {data['title']}")
            if data["subtitle"]:
                lines.append(f"*{data['subtitle']}*")
            if data["author"]:
                lines.append(f"**지은이:** {data['author']}")
            lines.extend(["", "---", ""])

        fm = data.get("front_matter") or {}
        if cfg["include_front"]:
            for label, key in (("헌사", "dedication"), ("서문", "preface")):
                val = str(fm.get(key) or "").strip()
                if val:
                    lines.extend([f"## {label}", "", val, "", "---", ""])

        if cfg["include_toc"]:
            lines.append("## 목차")
            lines.append("")
            for part in data["parts"]:
                if len(data["parts"]) > 1:
                    lines.append(f"- **{part['title']}**")
                for ch in part["chapters"]:
                    lines.append(f"  - {ch['title']}")
            lines.extend(["", "---", ""])

        multi_part = len(data["parts"]) > 1
        for part in data["parts"]:
            if multi_part and cfg["include_part_pages"]:
                lines.extend([f"# {part['title']}", ""])
            for ch in part["chapters"]:
                lines.extend([f"## {ch['title']}", ""])
                for sc_idx, sc_text in enumerate(ch["scenes"]):
                    if sc_idx > 0:
                        lines.extend(["", cfg["divider_text"] or "", ""])
                    lines.append(sc_text)
                lines.extend(["", "---", ""])

        bm = data.get("back_matter") or {}
        if cfg["include_back"]:
            for label, key in (("작가의 말", "afterword"), ("판권지", "colophon")):
                val = str(bm.get(key) or "").strip()
                if val:
                    lines.extend([f"## {label}", "", val, ""])

        atomic_write_text(path, "\n".join(lines).rstrip() + "\n")

    def build_combined_reading_markdown(self) -> str:
        """Render a clean combined Markdown file for optional mobile reading library sync."""
        data = self._collect_book_structure(cleanup=True)
        lines: list[str] = [f"# {data['title']}"]
        if data["author"]:
            lines.append(f"**지은이:** {data['author']}")
        lines.extend(["", "---", ""])
        for part in data["parts"]:
            if len(data["parts"]) > 1:
                lines.extend([f"# {part['title']}", ""])
            for ch in part["chapters"]:
                lines.extend([f"## {ch['title']}", ""])
                for sc_idx, sc_text in enumerate(ch["scenes"]):
                    if sc_idx > 0:
                        lines.extend(["", "* * *", ""])
                    lines.append(sc_text)
                lines.extend(["", "---", ""])
        return "\n".join(lines).rstrip() + "\n"

    def list_exports(self, limit: int = 30) -> list[dict[str, Any]]:
        exports_root = self.book_dir / "exports"
        if not exports_root.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for manifest_path in sorted(exports_root.glob("*/export_manifest.json"), reverse=True):
            try:
                raw = manifest_path.read_text(encoding="utf-8")
                import json
                items.append(json.loads(raw))
                if len(items) >= limit:
                    break
            except Exception:
                continue
        return items
