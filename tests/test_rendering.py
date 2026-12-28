"""Tests for rendering.py — raster encoding of all input types.

No real hardware or BLE involved. Run with:  uv run pytest tests/test_rendering.py -v
"""
from __future__ import annotations

import sys

import pytest
from PIL import Image

from luckjingle import rendering


# ---------------------------------------------------------------------------
# image_to_raster — the shared final step
# ---------------------------------------------------------------------------

def test_image_to_raster_dimensions_384px():
    img = Image.new("1", (384, 10), color=255)
    raster, bpr, height = rendering.image_to_raster(img)
    assert bpr == 48   # 384/8
    assert height == 10
    assert len(raster) == 48 * 10


def test_image_to_raster_non_byte_aligned_width():
    # 12 px wide -> 2 bytes per row, last 4 bits of byte 2 are padding
    img = Image.new("1", (12, 1), color=255)
    raster, bpr, height = rendering.image_to_raster(img)
    assert bpr == 2
    assert len(raster) == 2


def test_image_to_raster_black_pixel_is_bit_one():
    img = Image.new("1", (8, 1), color=255)  # all white
    img.putpixel((0, 0), 0)  # leftmost pixel = black
    raster, bpr, height = rendering.image_to_raster(img)
    assert bpr == 1
    # MSB-first: leftmost pixel is bit 7 -> 0x80
    assert raster[0] == 0x80


def test_image_to_raster_all_black():
    img = Image.new("1", (8, 1), color=0)  # all black
    raster, _, _ = rendering.image_to_raster(img)
    assert raster[0] == 0xFF


def test_image_to_raster_padding_bits_stay_zero():
    # 12 px all black -> per row: 0xFF, then 4 black bits + 4 padding bits.
    img = Image.new("1", (12, 2), color=0)
    raster, bpr, height = rendering.image_to_raster(img)
    assert (bpr, height) == (2, 2)
    assert raster == bytes([0xFF, 0xF0]) * 2


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def test_text_to_image_basic_dimensions():
    img = rendering.text_to_image("Hello", width=384, font_size=32)
    assert img.mode == "1"
    assert img.width == 384
    assert img.height > 0


def test_text_to_image_multiline():
    img = rendering.text_to_image("Line one\nLine two\nLine three", width=384, font_size=24)
    assert img.width == 384
    assert img.height > 10  # multiple lines


def test_text_to_image_wraps_long_lines():
    long = "word " * 200  # far wider than 384px
    img = rendering.text_to_image(long, width=384, font_size=32)
    # Should wrap; the height should be many line-heights.
    assert img.height > 32 * 5


def test_text_to_image_breaks_unbreakable_long_word():
    # A single word wider than the print width must wrap by character
    # instead of overflowing past the right edge.
    single_line = rendering.text_to_image("A", width=384, font_size=32)
    long_word = rendering.text_to_image("A" * 300, width=384, font_size=32)
    assert long_word.height > single_line.height * 3


def test_text_to_image_alignment_changes_pixel_offset():
    left = rendering.text_to_image("X", width=384, font_size=40, align="left")
    right = rendering.text_to_image("X", width=384, font_size=40, align="right")
    center = rendering.text_to_image("X", width=384, font_size=40, align="center")
    def first_black_col(img):
        pixels = img.load()
        assert pixels is not None
        for x in range(img.width):
            for y in range(img.height):
                if pixels[x, y] == 0:
                    return x
        return None
    lx = first_black_col(left)
    cx = first_black_col(center)
    rx = first_black_col(right)
    assert lx is not None and cx is not None and rx is not None
    assert lx < cx < rx


def test_text_to_image_bold_uses_different_pixels_than_regular():
    regular = rendering.text_to_image("Test", width=384, font_size=40, bold=False)
    bold = rendering.text_to_image("Test", width=384, font_size=40, bold=True)
    # Bold produces more black pixels than regular.
    reg_blacks = sum(1 for b in regular.tobytes() for bit in range(8) if not (b >> (7 - bit)) & 1)
    bold_blacks = sum(1 for b in bold.tobytes() for bit in range(8) if not (b >> (7 - bit)) & 1)
    assert bold_blacks > reg_blacks


# ---------------------------------------------------------------------------
# Image file rendering + dithering
# ---------------------------------------------------------------------------

def test_image_file_to_image_scales_to_width(tmp_path):
    src = Image.new("RGB", (200, 100), color=(128, 128, 128))
    path = tmp_path / "src.png"
    src.save(path)
    img = rendering.image_file_to_image(path, width=384)
    assert img.mode == "1"
    assert img.width == 384
    # Aspect ratio preserved: 200x100 -> 384x192.
    assert img.height == 192


def test_image_file_transparent_rgba_composites_white(tmp_path):
    src = Image.new("RGBA", (32, 32), color=(0, 0, 0, 0))
    path = tmp_path / "transparent.png"
    src.save(path)
    out = rendering.image_file_to_image(path, width=32, dither="threshold")
    # Transparent black must become white (all 0xFF), not solid black.
    assert set(out.tobytes()) == {0xFF}


def test_image_file_16bit_grayscale_normalizes_midtones(tmp_path):
    src = Image.new("I;16", (4, 1))
    src.putpixel((0, 0), 0)
    src.putpixel((1, 0), 16384)  # 25% gray -> ~64 -> below threshold 128 -> black
    src.putpixel((2, 0), 49152)  # 75% gray -> ~192 -> above threshold 128 -> white
    src.putpixel((3, 0), 65535)
    path = tmp_path / "gray16.png"
    src.save(path)
    out = rendering.image_file_to_image(path, width=4, dither="threshold", threshold=128)
    px = out.load()
    assert px is not None
    assert (px[0, 0], px[1, 0], px[2, 0], px[3, 0]) == (0, 0, 255, 255)


def test_image_file_applies_exif_orientation(tmp_path):
    src = Image.new("RGB", (40, 20), color=(255, 255, 255))
    exif = src.getexif()
    exif[274] = 6  # Rotate 90 CW -> 20x40 portrait -> scaled to 384x768
    path = tmp_path / "rotated.jpg"
    src.save(path, exif=exif)
    out = rendering.image_file_to_image(path, width=384)
    assert out.size == (384, 768)


def test_image_file_bilevel_downscale_preserves_ink(tmp_path):
    src = Image.new("1", (8, 1), color=255)
    for x in range(0, 8, 2):
        src.putpixel((x, 0), 0)
    path = tmp_path / "checker.png"
    src.save(path)
    out = rendering.image_file_to_image(path, width=4, dither="threshold", threshold=130)
    # 50% alternating pixels downscaled via grayscale must not vanish to all-white.
    assert any(b != 0xFF for b in out.tobytes())


def test_binarise_floyd_returns_mode_1():
    src = Image.new("L", (20, 20), color=128)
    out = rendering.binarise(src, dither="floyd")
    assert out.mode == "1"
    assert out.size == (20, 20)


def test_binarise_threshold_extremes():
    src = Image.new("L", (4, 1))
    src.putpixel((0, 0), 50)   # below threshold -> black
    src.putpixel((1, 0), 200)  # above threshold -> white
    src.putpixel((2, 0), 50)
    src.putpixel((3, 0), 200)
    out = rendering.binarise(src, dither="threshold", threshold=128)
    px = out.load()
    assert px is not None
    assert px[0, 0] == 0
    assert px[1, 0] == 255
    assert px[2, 0] == 0
    assert px[3, 0] == 255


def test_binarise_unknown_raises():
    with pytest.raises(ValueError):
        rendering.binarise(Image.new("L", (1, 1)), dither="bogus")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Stack
# ---------------------------------------------------------------------------

def test_stack_images_vertical_concatenates():
    a = Image.new("1", (100, 10), color=255)
    b = Image.new("1", (100, 20), color=255)
    out = rendering.stack_images_vertical([a, b])
    assert out.width == 100
    assert out.height == 30


def test_stack_images_vertical_empty_raises():
    with pytest.raises(ValueError):
        rendering.stack_images_vertical([])


# ---------------------------------------------------------------------------
# to_width_bilevel — resize in grayscale, threshold without dithering
# ---------------------------------------------------------------------------

def test_to_width_bilevel_thresholds_uniformly_without_dither():
    # A uniform light-gray source must come out uniformly white. The old
    # convert("1")-then-resize path dithered it into speckles.
    src = Image.new("L", (100, 50), color=200)
    out = rendering.to_width_bilevel(src, 64)
    assert out.mode == "1"
    assert out.width == 64
    assert set(out.tobytes()) == {0xFF}


def test_to_width_bilevel_preserves_solid_bar_on_downscale():
    src = Image.new("L", (100, 20), color=255)
    for x in range(40, 60):
        for y in range(20):
            src.putpixel((x, y), 0)
    out = rendering.to_width_bilevel(src, 50)
    assert out.size == (50, 10)
    px = out.load()
    assert px is not None
    assert px[25, 5] == 0
    assert px[5, 5] == 255


# ---------------------------------------------------------------------------
# QR
# ---------------------------------------------------------------------------

def test_qr_to_image_basic():
    img = rendering.qr_to_image("hello", width=200)
    assert img.mode == "1"
    assert img.width == 200
    # A QR code has both black and white pixels.
    px = img.load()
    assert px is not None
    has_black = any(px[x, y] == 0 for x in range(img.width) for y in range(img.height))
    has_white = any(px[x, y] == 255 for x in range(img.width) for y in range(img.height))
    assert has_black and has_white


def test_qr_to_image_missing_dep_message(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "qrcode" or name.startswith("qrcode."):
            raise ImportError("simulated")
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    # Also purge from sys.modules so the import retry runs.
    for k in list(sys.modules):
        if k == "qrcode" or k.startswith("qrcode."):
            del sys.modules[k]
    with pytest.raises(rendering.MissingDependencyError) as exc:
        rendering.qr_to_image("hi", width=100)
    assert "qrcode" in str(exc.value)


# ---------------------------------------------------------------------------
# Barcode
# ---------------------------------------------------------------------------

def test_barcode_to_image_basic():
    img = rendering.barcode_to_image("code128", "12345", width=300)
    assert img.mode == "1"
    assert img.width == 300


def test_barcode_10_digit_code128_decodes_with_zbar(tmp_path):
    import shutil
    import subprocess

    img = rendering.barcode_to_image("code128", "1234567890", width=384)
    assert img.mode == "1"
    assert img.width == 384
    if shutil.which("zbarimg"):
        p = tmp_path / "bc.png"
        img.save(p)
        res = subprocess.run(["zbarimg", "--quiet", "--raw", str(p)],
                             capture_output=True, text=True, check=True)
        assert res.stdout.strip() == "1234567890"


def test_barcode_unknown_type_raises():
    with pytest.raises(ValueError):
        rendering.barcode_to_image("nonsense_type", "data", width=200)


# ---------------------------------------------------------------------------
# Grid / ruled / lined
# ---------------------------------------------------------------------------

def test_grid_dimensions():
    img = rendering.grid_to_image("grid", width=384, rows=10, cols=6)
    assert img.mode == "1"
    assert img.width == 384
    assert img.height > 0


def test_ruled_paper_has_horizontal_lines_only():
    # A ruled image's first row should contain black pixels (top line).
    img = rendering.grid_to_image("ruled", width=200, rows=5, line_spacing=20)
    px = img.load()
    assert px is not None
    top_row_blacks = sum(1 for x in range(img.width) if px[x, 0] == 0)
    assert top_row_blacks > 100  # most of the row is the line


def test_grid_unknown_style_raises():
    with pytest.raises(ValueError):
        rendering.grid_to_image("bogus")  # type: ignore[arg-type]


def test_grid_invalid_cols_or_rows_raises():
    with pytest.raises(ValueError):
        rendering.grid_to_image("grid", rows=5, cols=0)
    with pytest.raises(ValueError):
        rendering.grid_to_image("ruled", rows=0)
    with pytest.raises(ValueError):
        rendering.grid_to_image("ruled", rows=3, line_spacing=0)


def test_grid_right_border_is_visible_even_for_non_divisor_cols():
    img = rendering.grid_to_image("grid", width=384, rows=4, cols=7)
    px = img.load()
    assert px is not None
    # Sample middle of a row (not the top horizontal border) to verify the vertical edge.
    assert px[383, 10] == 0


# ---------------------------------------------------------------------------
# Page-range parser
# ---------------------------------------------------------------------------

def test_parse_page_range_none_returns_all():
    assert rendering._parse_page_range(None, 5) == [0, 1, 2, 3, 4]


def test_parse_page_range_single():
    assert rendering._parse_page_range("3", 10) == [2]


def test_parse_page_range_list():
    assert rendering._parse_page_range("1,3,5", 10) == [0, 2, 4]


def test_parse_page_range_span():
    assert rendering._parse_page_range("2-4", 10) == [1, 2, 3]


def test_parse_page_range_mixed():
    assert rendering._parse_page_range("1,3-5,7", 10) == [0, 2, 3, 4, 6]


def test_parse_page_range_open_ended_span():
    assert rendering._parse_page_range("3-", 5) == [2, 3, 4]


def test_parse_page_range_open_start_span():
    assert rendering._parse_page_range("-3", 5) == [0, 1, 2]


def test_parse_page_range_invalid_raises():
    with pytest.raises(ValueError, match="invalid page range"):
        rendering._parse_page_range("abc", 5)


def test_parse_page_range_out_of_bounds_clamped():
    assert rendering._parse_page_range("8-12", 5) == []
    assert rendering._parse_page_range("1-100", 5) == [0, 1, 2, 3, 4]


# ---------------------------------------------------------------------------
# PDF rendering (poppler-backed)
# ---------------------------------------------------------------------------

def _make_test_pdf(path, pages: int):
    """Write a simple N-page PDF using Pillow (no extra test deps)."""
    imgs = [Image.new("L", (200, 100), color=255 * (i % 2)) for i in range(pages)]
    imgs[0].save(str(path), save_all=True, append_images=imgs[1:])


PDF_TOOLS_AVAILABLE = all(
    __import__("shutil").which(t) for t in ("pdftoppm", "pdfinfo")
)


@pytest.mark.skipif(not PDF_TOOLS_AVAILABLE, reason="poppler-utils not installed")
def test_pdf_pages_to_images_all_pages(tmp_path):
    pdf = tmp_path / "doc.pdf"
    _make_test_pdf(pdf, pages=3)
    images = rendering.pdf_pages_to_images(pdf, width=384)
    assert len(images) == 3
    for img in images:
        assert img.mode == "1"
        assert img.width == 384


@pytest.mark.skipif(not PDF_TOOLS_AVAILABLE, reason="poppler-utils not installed")
def test_pdf_pages_to_images_respects_page_range(tmp_path):
    pdf = tmp_path / "doc.pdf"
    _make_test_pdf(pdf, pages=5)
    images = rendering.pdf_pages_to_images(pdf, width=384, page_range="2,4")
    assert len(images) == 2


@pytest.mark.skipif(not PDF_TOOLS_AVAILABLE, reason="poppler-utils not installed")
def test_pdf_pages_to_images_out_of_order_range(tmp_path):
    pdf = tmp_path / "doc.pdf"
    _make_test_pdf(pdf, pages=4)
    images = rendering.pdf_pages_to_images(pdf, width=384, page_range="4,1")
    assert len(images) == 2


@pytest.mark.skipif(not PDF_TOOLS_AVAILABLE, reason="poppler-utils not installed")
def test_pdf_pages_to_images_span_range(tmp_path):
    pdf = tmp_path / "doc.pdf"
    _make_test_pdf(pdf, pages=6)
    images = rendering.pdf_pages_to_images(pdf, width=384, page_range="3-5")
    assert len(images) == 3


@pytest.mark.skipif(not PDF_TOOLS_AVAILABLE, reason="poppler-utils not installed")
def test_pdf_pages_to_images_empty_range_raises(tmp_path):
    pdf = tmp_path / "doc.pdf"
    _make_test_pdf(pdf, pages=2)
    with pytest.raises(ValueError, match="selects no pages"):
        rendering.pdf_pages_to_images(pdf, width=384, page_range="5-10")


def test_pdf_pages_to_images_missing_file_raises(tmp_path):
    if not PDF_TOOLS_AVAILABLE:
        pytest.skip("poppler-utils not installed")
    with pytest.raises(FileNotFoundError):
        rendering.pdf_pages_to_images(tmp_path / "nope.pdf", width=384)


def test_pdf_missing_poppler_raises(monkeypatch):
    """Simulate poppler-utils not being on PATH and verify the error message
    mentions the OS package."""
    import shutil as real_shutil

    def fake_which(name, *a, **kw):
        return None  # simulate neither pdftoppm nor pdfinfo being found

    monkeypatch.setattr(rendering.shutil, "which", fake_which)
    with pytest.raises(rendering.MissingDependencyError) as exc:
        rendering.pdf_pages_to_images("whatever.pdf", width=384)
    assert "poppler" in str(exc.value)
    assert "pdftoppm" in str(exc.value)


# ---------------------------------------------------------------------------
# ODT rendering (LibreOffice + poppler-backed) and 58mm roll template
# ---------------------------------------------------------------------------

REPO_ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
TEMPLATE_ODT = REPO_ROOT / "templates" / "luckjingle-58mm.odt"
TEMPLATE_PSD = REPO_ROOT / "templates" / "luckjingle-58mm.psd"


def test_psd_template_exists_and_renders_to_384px_bilevel():
    assert TEMPLATE_PSD.is_file()
    src = Image.open(TEMPLATE_PSD)
    assert src.format == "PSD"
    assert src.size == (384, 800)
    out = rendering.image_file_to_image(TEMPLATE_PSD, width=384)
    assert out.mode == "1"
    assert out.size == (384, 800)

ODT_TOOLS_AVAILABLE = PDF_TOOLS_AVAILABLE and bool(
    __import__("shutil").which("soffice") or __import__("shutil").which("libreoffice")
)


def _make_test_odt(path, pages: list[str]) -> None:
    """Create a 58mm-wide ODT with one paragraph per page."""
    import zipfile
    from xml.sax.saxutils import escape

    with zipfile.ZipFile(TEMPLATE_ODT, "r") as src:
        styles_xml = src.read("styles.xml")
        manifest_xml = src.read("META-INF/manifest.xml")
        meta_xml = src.read("meta.xml")

    body_parts = []
    for idx, text in enumerate(pages):
        style = "PageBreakPara" if idx > 0 else "Standard"
        body_parts.append(f'<text:p text:style-name="{style}">{escape(text)}</text:p>')
    content_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-content
    xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
    xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
    xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
    office:version="1.2">
  <office:automatic-styles>
    <style:style style:name="PageBreakPara" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:break-before="page"/>
    </style:style>
  </office:automatic-styles>
  <office:body>
    <office:text>
      {''.join(body_parts)}
    </office:text>
  </office:body>
</office:document-content>
"""
    with zipfile.ZipFile(path, "w") as dst:
        dst.writestr("mimetype", "application/vnd.oasis.opendocument.text", compress_type=zipfile.ZIP_STORED)
        dst.writestr("META-INF/manifest.xml", manifest_xml, compress_type=zipfile.ZIP_DEFLATED)
        dst.writestr("meta.xml", meta_xml, compress_type=zipfile.ZIP_DEFLATED)
        dst.writestr("styles.xml", styles_xml, compress_type=zipfile.ZIP_DEFLATED)
        dst.writestr("content.xml", content_xml, compress_type=zipfile.ZIP_DEFLATED)


def test_odt_template_exists_and_matches_48mm_printable_width():
    import zipfile

    assert TEMPLATE_ODT.is_file()
    with zipfile.ZipFile(TEMPLATE_ODT, "r") as zf:
        assert zf.namelist()[0] == "mimetype"
        assert zf.read("mimetype") == b"application/vnd.oasis.opendocument.text"
        styles = zf.read("styles.xml").decode("utf-8")
        assert 'fo:page-width="48mm"' in styles


@pytest.mark.skipif(not ODT_TOOLS_AVAILABLE, reason="LibreOffice or poppler-utils not installed")
def test_odt_template_renders_to_384px_bilevel_image():
    images = rendering.odt_pages_to_images(TEMPLATE_ODT, width=384)
    assert len(images) == 1
    img = images[0]
    assert img.mode == "1"
    assert img.width == 384
    expected_h = round(384 * (100.0 / 48.0))
    assert abs(img.height - expected_h) <= 4


@pytest.mark.skipif(not ODT_TOOLS_AVAILABLE, reason="LibreOffice or poppler-utils not installed")
def test_odt_pages_to_images_renders_text_and_respects_page_range(tmp_path):
    odt = tmp_path / "note.odt"
    _make_test_odt(odt, ["Hello LuckJingle", "Second page"])
    images = rendering.odt_pages_to_images(odt, width=384)
    assert len(images) == 2
    for img in images:
        assert img.mode == "1"
        assert img.width == 384
        # Rendered text must produce black ink pixels (bit 0 in mode "1").
        assert any(b != 0xFF for b in img.tobytes())

    only_second = rendering.odt_pages_to_images(odt, width=384, page_range="2")
    assert len(only_second) == 1


@pytest.mark.skipif(not ODT_TOOLS_AVAILABLE, reason="LibreOffice or poppler-utils not installed")
def test_odt_pages_to_images_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        rendering.odt_pages_to_images(tmp_path / "nope.odt", width=384)


def test_odt_missing_libreoffice_raises(monkeypatch):
    def fake_which(name, *a, **kw):
        return None

    monkeypatch.setattr(rendering.shutil, "which", fake_which)
    with pytest.raises(rendering.MissingDependencyError) as exc:
        rendering.odt_pages_to_images("whatever.odt", width=384)
    assert "libreoffice" in str(exc.value).lower()
    assert "soffice" in str(exc.value).lower()
