"""LuckJingle printer — input rendering to 1-bit raster.

Every public function returns either a PIL `Image` in mode "1"
(white=255 background, black=0 ink) or a list of them (PDF, multi-page).
The Printer class feeds these through `image_to_raster()` and the `GS v 0`
command to the transport.

Optional dependencies:
- `qrcode` and `python-barcode` are Python packages installed via uv/pip.
- PDF rendering shells out to the native `poppler-utils` command line
  (pdftoppm + pdfinfo) — on Arch this is the `poppler` package, present on
  most systems by default. Nothing to install via pip.
- ODT rendering converts `.odt` to PDF via headless LibreOffice (`soffice` or
  `libreoffice`), then delegates to the PDF pipeline.

Missing deps raise `MissingDependencyError` at call time with an actionable
install hint, so the CLI runs without them until the specific feature is
invoked.
"""
from __future__ import annotations

import io
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable, Literal, Optional

from PIL import Image, ImageDraw, ImageFont, ImageOps

from . import protocol

LOGGER = logging.getLogger("luckjingle.rendering")

Dither = Literal["floyd", "threshold", "none"]
Align = Literal["left", "center", "right"]
GridStyle = Literal["grid", "ruled", "lined"]


class MissingDependencyError(RuntimeError):
    """Raised when an optional rendering dep is needed but not installed.

    For native (non-Python) dependencies like poppler-utils, the message
    points to the OS package to install rather than a pip command.
    """


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Try common Linux TrueType paths; fall back to PIL default bitmap font."""
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            continue
    LOGGER.warning("No TrueType font at expected paths; using PIL default font.")
    return ImageFont.load_default()


def to_width(img: Image.Image, width: int) -> Image.Image:
    """Scale `img` (any mode) so its width = `width`, preserving aspect ratio."""
    if img.width == width:
        return img
    new_h = max(1, round(img.height * (width / img.width)))
    return img.resize((width, new_h), Image.Resampling.LANCZOS)


def _to_grayscale(img: Image.Image) -> Image.Image:
    """Convert any PIL image to 8-bit grayscale ("L") without corrupting
    alpha channels, 16-bit depth, or 1-bit bilevel sources."""
    if img.mode == "P" and "transparency" in img.info:
        img = img.convert("RGBA")
    if img.mode in ("RGBA", "LA", "PA", "RGBa"):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(bg, rgba).convert("L")
    if img.mode == "I" or img.mode.startswith("I;16"):
        return img.point(lambda v: v * (255.0 / 65535.0)).convert("L")
    if img.mode == "L":
        return img
    return img.convert("L")


def binarise(img: Image.Image, dither: Dither = "floyd", threshold: int = 128) -> Image.Image:
    """Convert any PIL image to mode "1" using the chosen algorithm.

    `threshold` applies to both "threshold" and "none" modes — it is the
    luminance value at and above which a pixel becomes white (default 128,
    matching PrinterImageProcessor.getBitmapByteArray).
    """
    gray = _to_grayscale(img)
    if dither == "floyd":
        return gray.convert("1", dither=Image.Dither.FLOYDSTEINBERG)
    if dither in ("threshold", "none"):
        return gray.point(lambda v: 255 if v >= threshold else 0).convert(
            "1", dither=Image.Dither.NONE
        )
    raise ValueError(f"unknown dither mode: {dither!r}")


def to_width_bilevel(img: Image.Image, width: int) -> Image.Image:
    """Scale to `width` in grayscale, then threshold to mode "1" without dithering.

    Resizing must happen before binarising: PIL forces NEAREST resampling on
    mode-"1" images, which aliases thin features (barcode bars, QR modules).
    """
    gray = to_width(_to_grayscale(img), width)
    return gray.point(lambda v: 255 if v >= 128 else 0).convert("1", dither=Image.Dither.NONE)


def stack_images_vertical(images: Iterable[Image.Image]) -> Image.Image:
    """Stack images of equal width vertically into one tall image (mode "1")."""
    images = [im.convert("1") for im in images]
    if not images:
        raise ValueError("no images to stack")
    width = max(im.width for im in images)
    total_h = sum(im.height for im in images)
    canvas = Image.new("1", (width, total_h), color=255)
    y = 0
    for im in images:
        canvas.paste(im, (0, y))
        y += im.height
    return canvas


# ---------------------------------------------------------------------------
# image_to_raster — the shared final step (matches PrinterImageProcessor)
# ---------------------------------------------------------------------------

_INVERT_TABLE = bytes(b ^ 0xFF for b in range(256))


def image_to_raster(img: Image.Image) -> tuple[bytes, int, int]:
    """Convert a PIL Image to (pixel_bytes, bytes_per_row, height_px) for GS v 0.

    Mirrors com.luckprinter.sdk_new.device.normal.base.PrinterImageProcessor.
    getBitmapByteArray: 1 bit per pixel, MSB-first, 1 = black, row-padded
    to a byte boundary.

    Mode "1" `tobytes()` already produces MSB-first bytes with rows padded to
    a byte boundary, just with 1 = white — so the payload is the inverted
    buffer with the padding bits of each row's last byte masked back to 0.
    """
    img = img.convert("1")
    width, height = img.width, img.height
    bytes_per_row = (width + 7) // 8
    raw = img.tobytes().translate(_INVERT_TABLE)
    pad_bits = bytes_per_row * 8 - width
    if pad_bits:
        out = bytearray(raw)
        mask = (0xFF << pad_bits) & 0xFF
        for i in range(bytes_per_row - 1, len(out), bytes_per_row):
            out[i] &= mask
        raw = bytes(out)
    return raw, bytes_per_row, height


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def _break_long_word(word: str, fits) -> list[str]:
    """Split a single word into chunks that each satisfy `fits`."""
    if fits(word):
        return [word]
    parts: list[str] = []
    cur = ""
    for ch in word:
        if cur and not fits(cur + ch):
            parts.append(cur)
            cur = ch
        else:
            cur += ch
    parts.append(cur)
    return parts


def text_to_image(
    text: str,
    *,
    width: int = protocol.DEFAULT_PRINT_WIDTH_PX,
    font_size: int = 32,
    bold: bool = False,
    align: Align = "left",
    line_gap: int = 4,
    margin: int = 4,
) -> Image.Image:
    """Render text with auto-wrap and alignment to a 1-bit image."""
    font = load_font(font_size, bold=bold)
    # Measure with a throwaway image (textlength needs a Draw context).
    measure = Image.new("1", (max(width, 1), 1), color=255)
    measure_draw = ImageDraw.Draw(measure)

    # Wrap each hard line at word boundaries; break oversize words by character.
    max_w = width - 2 * margin

    def fits(s: str) -> bool:
        return measure_draw.textlength(s, font=font) <= max_w

    lines: list[str] = []
    for hard_line in text.splitlines() or [""]:
        words = hard_line.split(" ")
        cur = words[0]
        for w in words[1:]:
            cand = f"{cur} {w}"
            if fits(cand):
                cur = cand
            else:
                lines.extend(_break_long_word(cur, fits))
                cur = w
        lines.extend(_break_long_word(cur, fits))

    sample_bbox = font.getbbox("Ag")
    min_top = min(
        [int(sample_bbox[1])] + [int(font.getbbox(ln)[1]) for ln in lines if ln]
    )
    max_bottom = max(
        [int(sample_bbox[3])] + [int(font.getbbox(ln)[3]) for ln in lines if ln]
    )
    y_offset = max(0, -min_top)
    line_h = max(1, (max_bottom - min(0, min_top)) + line_gap)
    height = max(1, line_h * len(lines))
    img = Image.new("1", (width, height), color=255)
    draw = ImageDraw.Draw(img)
    y = y_offset
    for ln in lines:
        text_w = draw.textlength(ln, font=font)
        if align == "center":
            x = max(margin, (width - text_w) // 2)
        elif align == "right":
            x = max(margin, width - margin - text_w)
        else:
            x = margin
        draw.text((x, y), ln, font=font, fill=0)
        y += line_h
    return img


# ---------------------------------------------------------------------------
# Image file rendering
# ---------------------------------------------------------------------------

def image_file_to_image(
    path: str | Path,
    *,
    width: int = protocol.DEFAULT_PRINT_WIDTH_PX,
    dither: Dither = "floyd",
    threshold: int = 128,
) -> Image.Image:
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)
    img = to_width(_to_grayscale(img), width)
    return binarise(img, dither=dither, threshold=threshold)


# ---------------------------------------------------------------------------
# PDF rendering (via poppler-utils: pdftoppm / pdfinfo)
# ---------------------------------------------------------------------------

def pdf_pages_to_images(
    path: str | Path,
    *,
    width: int = protocol.DEFAULT_PRINT_WIDTH_PX,
    page_range: Optional[str] = None,
    dither: Dither = "floyd",
    threshold: int = 128,
) -> list[Image.Image]:
    """Render PDF pages to 1-bit images sized to the printer width.

    Shells out to poppler-utils (`pdftoppm` + `pdfinfo`), a native dependency
    on Arch Linux (package `poppler`) and widely available elsewhere
    (`poppler-utils` on Debian/Ubuntu, `brew install poppler` on macOS).
    """
    for tool in ("pdftoppm", "pdfinfo"):
        if not shutil.which(tool):
            raise MissingDependencyError(
                f"PDF rendering requires poppler-utils ({tool!r} not on PATH). "
                "Install it natively: "
                "Arch: `sudo pacman -S poppler`; "
                "Debian/Ubuntu: `sudo apt install poppler-utils`; "
                "macOS: `brew install poppler`."
            )
    pdf_path = Path(path)
    if not pdf_path.is_file():
        raise FileNotFoundError(pdf_path)

    total = _pdf_page_count(pdf_path)
    indices = _parse_page_range(page_range, total)
    if not indices:
        raise ValueError(
            f"page range {page_range!r} selects no pages of a {total}-page PDF"
        )

    # Render only the requested pages (computing DPI per page so mixed-size
    # PDFs keep 2x supersampling and sparse ranges like "1,1000" never render
    # unrequested intervening pages).
    target_raster_width = width * 2
    unique_pages = sorted({i + 1 for i in indices})  # 1-based
    dpi_by_page: dict[int, float] = {}
    for page_num in unique_pages:
        page_w_pt = _pdf_page_width_pt(pdf_path, page_num)
        page_w_in = page_w_pt / 72.0 if page_w_pt > 0 else 8.27
        dpi_by_page[page_num] = max(72.0, min(target_raster_width / page_w_in, 600.0))

    # Group contiguous pages with identical DPI into minimal pdftoppm runs.
    runs: list[tuple[int, int, float]] = []
    for page_num in unique_pages:
        dpi = dpi_by_page[page_num]
        if runs and runs[-1][1] + 1 == page_num and abs(runs[-1][2] - dpi) < 0.01:
            runs[-1] = (runs[-1][0], page_num, dpi)
        else:
            runs.append((page_num, page_num, dpi))

    images: list[Image.Image] = []
    with tempfile.TemporaryDirectory(prefix="luckjingle-pdf") as tmp:
        by_page: dict[int, Path] = {}
        for run_idx, (first, last, dpi) in enumerate(runs):
            prefix = Path(tmp) / f"run{run_idx}"
            cmd = [
                "pdftoppm", "-png", "-r", f"{dpi:.2f}",
                "-f", str(first), "-l", str(last),
            ]
            if first == last:
                cmd.append("-singlefile")
            cmd += [str(pdf_path), str(prefix)]
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as exc:
                detail = (exc.stderr or exc.stdout or "").strip()
                raise RuntimeError(
                    f"pdftoppm failed ({exc.returncode}): {detail}"
                ) from exc

            for f in Path(tmp).glob(f"{prefix.name}*.png"):
                suffix = f.stem[len(prefix.name):].lstrip("-")
                if suffix.isdigit():
                    by_page[int(suffix)] = f
                elif suffix == "" and first == last:
                    by_page[first] = f

        missing = [i + 1 for i in indices if (i + 1) not in by_page]
        if missing:
            raise RuntimeError(
                f"pdftoppm did not produce requested page(s) {missing}"
            )
        for i in indices:
            img = Image.open(by_page[i + 1])
            img = to_width(_to_grayscale(img), width)
            images.append(binarise(img, dither=dither, threshold=threshold))
    return images


def _run_pdfinfo(args: list[str]) -> str:
    try:
        result = subprocess.run(
            ["pdfinfo", *args],
            capture_output=True, text=True, check=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise RuntimeError(
            f"pdfinfo failed ({exc.returncode}): {detail}"
        ) from exc
    return result.stdout


def _pdf_page_count(pdf_path: Path) -> int:
    """Total page count via `pdfinfo`."""
    stdout = _run_pdfinfo([str(pdf_path)])
    for line in stdout.splitlines():
        if line.startswith("Pages:"):
            return int(line.split(":", 1)[1].strip())
    raise RuntimeError("could not determine page count from pdfinfo output")


def _pdf_page_width_pt(pdf_path: Path, page_num: int = 1) -> float:
    """Width of `page_num` (1-based) in points (72 pt = 1 inch) via `pdfinfo`."""
    stdout = _run_pdfinfo(["-f", str(page_num), "-l", str(page_num), str(pdf_path)])
    for line in stdout.splitlines():
        if "size:" in line and "pts" in line and line.startswith("Page"):
            dims = line.split("size:", 1)[1].split()
            try:
                return float(dims[0])
            except (ValueError, IndexError):
                break
    return 0.0


def _parse_page_range(spec: Optional[str], total: int) -> list[int]:
    """Parse '1,3,5-7' into 0-based indices; None = all."""
    if spec is None:
        return list(range(total))
    out: list[int] = []
    for raw_part in spec.split(","):
        part = raw_part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                lo_s, hi_s = part.split("-", 1)
                lo_i = int(lo_s) - 1 if lo_s.strip() else 0
                hi_i = int(hi_s) - 1 if hi_s.strip() else total - 1
                out.extend(range(max(0, lo_i), min(total, hi_i + 1)))
            else:
                i = int(part) - 1
                if 0 <= i < total:
                    out.append(i)
        except ValueError as exc:
            raise ValueError(f"invalid page range {spec!r}") from exc
    return out


# ---------------------------------------------------------------------------
# ODT rendering (via headless LibreOffice -> PDF -> poppler-utils)
# ---------------------------------------------------------------------------

def odt_pages_to_images(
    path: str | Path,
    *,
    width: int = protocol.DEFAULT_PRINT_WIDTH_PX,
    page_range: Optional[str] = None,
    dither: Dither = "floyd",
    threshold: int = 128,
) -> list[Image.Image]:
    """Render LibreOffice ODT pages to 1-bit images sized to the printer width.

    Converts the document to PDF using headless LibreOffice (`soffice` or
    `libreoffice`) in an isolated user profile, then renders the PDF via
    `pdf_pages_to_images()`.
    """
    lo_bin = shutil.which("soffice") or shutil.which("libreoffice")
    if not lo_bin:
        raise MissingDependencyError(
            "ODT rendering requires LibreOffice (`soffice` or `libreoffice` not on PATH). "
            "Install it natively: "
            "Arch: `sudo pacman -S libreoffice-fresh`; "
            "Debian/Ubuntu: `sudo apt install libreoffice-writer`; "
            "macOS: `brew install --cask libreoffice`."
        )
    odt_path = Path(path)
    if not odt_path.is_file():
        raise FileNotFoundError(odt_path)

    with tempfile.TemporaryDirectory(prefix="luckjingle-odt") as tmp:
        tmp_path = Path(tmp)
        profile_dir = tmp_path / "profile"
        out_dir = tmp_path / "out"
        out_dir.mkdir()
        cmd = [
            lo_bin,
            f"-env:UserInstallation={profile_dir.as_uri()}",
            "--headless",
            "--norestore",
            "--convert-to", "pdf",
            "--outdir", str(out_dir),
            str(odt_path),
        ]
        try:
            result = subprocess.run(
                cmd, check=True, capture_output=True, text=True, timeout=120
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"LibreOffice timed out converting {odt_path.name!r} to PDF"
            ) from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()
            raise RuntimeError(
                f"LibreOffice failed to convert {odt_path.name!r} to PDF "
                f"(exit {exc.returncode}): {detail}"
            ) from exc

        pdf_path = out_dir / f"{odt_path.stem}.pdf"
        if not pdf_path.is_file():
            candidates = sorted(out_dir.glob("*.pdf"))
            if not candidates:
                detail = (result.stderr or result.stdout or "").strip()
                raise RuntimeError(
                    f"LibreOffice did not produce a PDF for {odt_path.name!r}"
                    + (f": {detail}" if detail else "")
                )
            pdf_path = candidates[0]

        return pdf_pages_to_images(
            pdf_path,
            width=width,
            page_range=page_range,
            dither=dither,
            threshold=threshold,
        )


# ---------------------------------------------------------------------------
# QR code rendering
# ---------------------------------------------------------------------------

def qr_to_image(
    data: str,
    *,
    width: int = protocol.DEFAULT_PRINT_WIDTH_PX,
    box_size: Optional[int] = None,
    border: int = 4,
) -> Image.Image:
    """Generate a QR code sized to the printer width."""
    try:
        import qrcode  # type: ignore
        from qrcode.constants import ERROR_CORRECT_M  # type: ignore
    except ImportError as exc:
        raise MissingDependencyError(
            "qrcode is required for QR generation. "
            "Install with: pip install qrcode"
        ) from exc
    qr = qrcode.QRCode(
        version=None,
        error_correction=ERROR_CORRECT_M,
        box_size=box_size or 10,
        border=border,
    )
    qr.add_data(data)
    qr.make(fit=True)
    # qrcode's make_image returns a PyPNGImage in stubs but a PIL.Image at runtime.
    img: Image.Image = qr.make_image(fill_color="black", back_color="white")  # type: ignore[assignment]
    return to_width_bilevel(img, width)


# ---------------------------------------------------------------------------
# Barcode rendering
# ---------------------------------------------------------------------------

def barcode_to_image(
    btype: str,
    data: str,
    *,
    width: int = protocol.DEFAULT_PRINT_WIDTH_PX,
) -> Image.Image:
    """Generate a 1-D barcode of the given type centered on a `width`-px canvas.

    Preserves crisp integer module widths so scanners reliably decode the
    printed barcode (non-integer resampling aliases narrow bars).
    """
    try:
        import barcode  # type: ignore
        from barcode.writer import ImageWriter  # type: ignore
    except ImportError as exc:
        raise MissingDependencyError(
            "python-barcode is required for barcode generation. "
            "Install with: pip install python-barcode"
        ) from exc
    try:
        cls = barcode.get_barcode_class(btype)
    except barcode.errors.BarcodeNotFoundError as exc:
        raise ValueError(
            f"Unknown barcode type {btype!r}. "
            f"Try: code128, code39, ean13, ean8, upc, isbn, gs1"
        ) from exc

    # Try descending module widths (at 203 DPI -> 2px, 1px/module) until the
    # rendered barcode fits within `width` without fractional scaling.
    fitted: Optional[Image.Image] = None
    for module_w, quiet_zone in ((0.25, 3.0), (0.2, 2.5), (0.15, 2.0), (0.125, 1.5)):
        obj = cls(data, writer=ImageWriter())
        buf = io.BytesIO()
        obj.write(buf, options={
            "dpi": 203,
            "module_width": module_w,
            "quiet_zone": quiet_zone,
        })
        buf.seek(0)
        cand = Image.open(buf)
        if cand.width <= width:
            fitted = cand
            break

    if fitted is None:
        raise ValueError(
            f"{btype} barcode for {data!r} is too wide to fit cleanly in {width}px"
        )

    bw = _to_grayscale(fitted).point(lambda v: 255 if v >= 128 else 0).convert(
        "1", dither=Image.Dither.NONE
    )
    # Integer upscale only if there is room, preserving exact bar ratios.
    scale = max(1, width // bw.width)
    if scale > 1:
        bw = bw.resize((bw.width * scale, bw.height * scale), Image.Resampling.NEAREST)
    if bw.width == width:
        return bw
    canvas = Image.new("1", (width, bw.height), color=255)
    canvas.paste(bw, ((width - bw.width) // 2, 0))
    return canvas


# ---------------------------------------------------------------------------
# Grid / ruled / lined paper
# ---------------------------------------------------------------------------

def grid_to_image(
    style: GridStyle = "grid",
    *,
    width: int = protocol.DEFAULT_PRINT_WIDTH_PX,
    rows: int = 20,
    cols: int = 8,
    row_height: Optional[int] = None,
    line_spacing: int = 32,
) -> Image.Image:
    """Render ruled/grid/lined paper template."""
    if rows < 1:
        raise ValueError(f"rows must be >= 1, got {rows}")
    if style == "grid":
        if cols < 1:
            raise ValueError(f"cols must be >= 1, got {cols}")
        if row_height is not None and row_height < 1:
            raise ValueError(f"row_height must be >= 1, got {row_height}")
        rh = row_height or max(20, width // cols)
        height = rh * rows + 4
        img = Image.new("1", (width, height), color=255)
        draw = ImageDraw.Draw(img)
        for c in range(cols + 1):
            x = round(c * (width - 1) / cols)
            draw.line([(x, 0), (x, height - 1)], fill=0, width=1)
        for r in range(rows + 1):
            y = min(height - 1, r * rh)
            draw.line([(0, y), (width - 1, y)], fill=0, width=1)
        return img
    if style in ("ruled", "lined"):
        if line_spacing < 1:
            raise ValueError(f"line_spacing must be >= 1, got {line_spacing}")
        height = line_spacing * rows + 4
        img = Image.new("1", (width, height), color=255)
        draw = ImageDraw.Draw(img)
        for r in range(rows + 1):
            y = min(height - 1, r * line_spacing)
            draw.line([(0, y), (width - 1, y)], fill=0, width=1)
        return img
    raise ValueError(f"unknown grid style: {style!r}")
