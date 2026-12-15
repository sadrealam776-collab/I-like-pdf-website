import os
import io
import re
import uuid
import shutil
import base64
import subprocess
import zipfile
import html as _html
import cv2
import numpy as np
import pytesseract
from PIL import Image, ImageEnhance
from flask import Flask, request, jsonify, send_file, make_response, send_from_directory, after_this_request
from werkzeug.utils import secure_filename
from pypdf import PdfReader, PdfWriter
from pdf2docx import Converter
import img2pdf
import openpyxl
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Paragraph
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
from reportlab.lib import colors
from datetime import datetime
import fitz  # PyMuPDF

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 35 * 1024 * 1024  # 35 MB upload limit (matches site copy)
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 31536000

# Base working directories
UPLOAD_FOLDER = 'uploads'
OUTPUT_FOLDER = 'outputs'
BASE_TEMP_DIR = os.path.join(os.getcwd(), "editor_sessions")

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)
os.makedirs(BASE_TEMP_DIR, exist_ok=True)

ALLOWED_EXTENSIONS = {"pdf", "docx", "xlsx", "pptx", "jpg", "jpeg", "png", "webp", "bmp"}
MAX_FILE_SIZE_MB = 35

# Resolve Windows Tesseract binary location automatically if present
if os.name == 'nt':
    standard_tesseract_paths = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        os.path.expanduser(r"~\AppData\Local\Programs\Tesseract-OCR\tesseract.exe")
    ]
    for t_path in standard_tesseract_paths:
        if os.path.exists(t_path):
            pytesseract.pytesseract.tesseract_cmd = t_path
            break

# Resolve Unicode-compatible font (Linux vs Windows fallback)
def get_unicode_font_path():
    possible_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "C:\\Windows\\Fonts\\arial.ttf",
        "C:\\Windows\\Fonts\\segoeui.ttf"
    ]
    for path in possible_paths:
        if os.path.exists(path):
            return path
    return None

UNICODE_FONT_PATH = get_unicode_font_path()


def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def require_file(field='file'):
    f = request.files.get(field)
    if not f or not f.filename:
        return None, (jsonify({"error": "Please choose a file first."}), 400)
    return f, None

def clamp_int(value, default, lo, hi):
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default

def to_rgb(img):
    if img.mode in ('RGBA', 'LA', 'P'):
        bg = Image.new('RGB', img.size, (255, 255, 255))
        img = img.convert('RGBA')
        bg.paste(img, mask=img.split()[-1])
        return bg
    return img.convert('RGB') if img.mode != 'RGB' else img

import time as _time
_last_purge = 0
@app.before_request
def purge_old_files():
    """Delete uploads/outputs/editor sessions older than 60 minutes (site privacy promise)."""
    global _last_purge
    now = _time.time()
    if now - _last_purge < 600:
        return
    _last_purge = now
    for folder in (UPLOAD_FOLDER, OUTPUT_FOLDER, BASE_TEMP_DIR):
        try:
            for name in os.listdir(folder):
                path = os.path.join(folder, name)
                try:
                    if now - os.path.getmtime(path) > 3600:
                        shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) else os.remove(path)
                except OSError:
                    pass
        except OSError:
            pass

@app.after_request
def security_headers(resp):
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    resp.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    resp.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    if request.path.startswith('/static/'):
        resp.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    return resp

@app.errorhandler(413)
def too_large(e):
    return jsonify({"error": "File is too large. Maximum size is 35 MB."}), 413

@app.route('/healthz')
def healthz():
    return jsonify({"status": "ok"}), 200

@app.route('/ads.txt')
def ads_txt():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'ads.txt', mimetype='text/plain')

def safe_render(template_name: str) -> str:
    template_path = os.path.join(app.root_path, 'templates', template_name)
    with open(template_path, 'r', encoding='utf-8', errors='ignore') as f:
        content = f.read()
    # Sitewide favicon: red PDF badge matching the in-page logo.
    # Strip any per-template icon links, then inject one standard set.
    if '</head>' in content:
        content = re.sub(r'<link[^>]*rel="(?:shortcut )?icon"[^>]*>', '', content, flags=re.I)
        content = re.sub(r'<link[^>]*rel="apple-touch-icon"[^>]*>', '', content, flags=re.I)
        icons = ('<link rel="icon" href="/favicon.ico?v=2" sizes="16x16 32x32 48x48">'
                 '<link rel="icon" type="image/png" sizes="32x32" href="/static/favicon-32.png?v=2">'
                 '<link rel="icon" type="image/png" sizes="192x192" href="/static/icon-192.png?v=2">'
                 '<link rel="icon" type="image/png" sizes="512x512" href="/static/favicon.png?v=2">'
                 '<link rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png?v=2">')
        content = content.replace('</head>', icons + '</head>', 1)
    # Sitewide: PWA manifest + theme colour + brand theme + cookie banner
    if 'manifest.webmanifest' not in content and '</head>' in content:
        content = content.replace('</head>',
            '<link rel="manifest" href="/manifest.webmanifest">'
            '<meta name="theme-color" content="#0b3b5e"></head>', 1)
    if '/static/style.css' not in content and '</head>' in content:
        content = content.replace('</head>',
            '<link rel="stylesheet" href="/static/style.css"></head>', 1)
    # Brand strip (tagline + pill badges) under the header on tool/info pages;
    # the homepage hero already carries it, so skip there.
    content = content.replace('>LikePDF</span>',
        '>Like<span style="color:#f7b731">PDF</span></span>')
    if template_name != 'home.html' and 'lp-strip' not in content and '</header>' in content:
        strip = ('<div class="lp-strip"><div class="lp-tag">Merge &bull; Compress '
                 '&bull; Convert &bull; Resize</div><div class="lp-pills">'
                 '<span class="lp-pill">No sign-up</span>'
                 '<span class="lp-pill">No watermark</span>'
                 '<span class="lp-pill">Free online</span></div></div>')
        content = content.replace('</header>', '</header>' + strip, 1)
    if 'cookie-consent.js' not in content and '</body>' in content:
        content = content.replace('</body>',
            '<script src="/static/cookie-consent.js" defer></script></body>', 1)
    return content


def convert_to_pdf_libreoffice(input_path: str, output_dir: str) -> str:
    """Converts DOCX, XLSX, PPTX, or image formats to standard PDF via headless LibreOffice."""
    cmd = [
        "libreoffice",
        "--headless",
        "--convert-to", "pdf",
        "--outdir", output_dir,
        input_path
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"LibreOffice conversion failed: {result.stderr.decode('utf-8', errors='ignore')}")

    base_name = os.path.splitext(os.path.basename(input_path))[0]
    expected_pdf = os.path.join(output_dir, f"{base_name}.pdf")
    if not os.path.exists(expected_pdf):
        raise FileNotFoundError("Generated PDF was not produced by LibreOffice.")
    return expected_pdf


def is_scanned_page(page: fitz.Page) -> bool:
    """Checks if a page contains no extractable digital text."""
    return len(page.get_text("text").strip()) == 0


def run_ocr_on_page(page: fitz.Page) -> list:
    """Safely attempts OCR; returns an empty list without crashing if Tesseract is not installed."""
    try:
        zoom = 300 / 72
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)

        ocr_data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
        n_boxes = len(ocr_data['level'])
        text_blocks = []

        for i in range(n_boxes):
            text = ocr_data['text'][i].strip()
            if not text:
                continue

            x0 = float(ocr_data['left'][i]) / zoom
            y0 = float(ocr_data['top'][i]) / zoom
            w = float(ocr_data['width'][i]) / zoom
            h = float(ocr_data['height'][i]) / zoom

            text_blocks.append({
                "block_id": uuid.uuid4().hex[:12],
                "text": text,
                "bbox": [x0, y0, x0 + w, y0 + h],
                "font_size": max(h * 0.8, 8.0),
                "font": "OCR-Detected",
                "color": 0
            })
        return text_blocks
    except Exception as e:
        app.logger.warning(f"OCR bypass triggered (Tesseract unavailable): {e}")
        return []


# ==========================================
# FAVICON & SEO ROUTES
# ==========================================

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'favicon.ico', mimetype='image/vnd.microsoft.icon')


@app.route('/robots.txt')
def robots_txt():
    content = "User-agent: *\nAllow: /\n\nSitemap: https://likepdf.in/sitemap.xml"
    response = make_response(content)
    response.headers["Content-Type"] = "text/plain"
    return response


@app.route('/sitemap.xml')
def sitemap_xml():
    today = datetime.now().strftime('%Y-%m-%d')
    pages = [
        {"url": "", "priority": "1.0", "change": "daily"},
        {"url": "edit-pdf", "priority": "0.9", "change": "weekly"},
        {"url": "compress-pdf", "priority": "0.9", "change": "weekly"},
        {"url": "pdf-to-word", "priority": "0.9", "change": "weekly"},
        {"url": "merge-pdf", "priority": "0.9", "change": "weekly"},
        {"url": "split-pdf", "priority": "0.8", "change": "weekly"},
        {"url": "blur-to-clear", "priority": "0.9", "change": "weekly"},
        {"url": "full-hd-photo", "priority": "0.8", "change": "weekly"},
        {"url": "excel-to-pdf", "priority": "0.8", "change": "weekly"},
        {"url": "jpg-to-pdf", "priority": "0.8", "change": "weekly"},
        {"url": "unlock-pdf", "priority": "0.8", "change": "weekly"},
        {"url": "unlock-pdf-without-password", "priority": "0.8", "change": "weekly"},
        {"url": "protect-pdf", "priority": "0.8", "change": "weekly"},
        {"url": "watermark-remover", "priority": "0.7", "change": "weekly"},
        {"url": "rotate-pdf", "priority": "0.7", "change": "weekly"},
        {"url": "resize-image", "priority": "0.7", "change": "weekly"},
        {"url": "compress-image", "priority": "0.7", "change": "weekly"},
        {"url": "convert-image", "priority": "0.7", "change": "weekly"},
        {"url": "compress-image-to-kb", "priority": "0.9", "change": "weekly"},
        {"url": "passport-photo", "priority": "0.9", "change": "weekly"},
        {"url": "signature-resize", "priority": "0.9", "change": "weekly"},
        {"url": "pdf-to-jpg", "priority": "0.9", "change": "weekly"},
        {"url": "word-to-pdf", "priority": "0.9", "change": "weekly"},
        {"url": "about", "priority": "0.5", "change": "monthly"},
        {"url": "faq", "priority": "0.6", "change": "monthly"},
        {"url": "privacy-policy", "priority": "0.5", "change": "monthly"},
        {"url": "terms-of-service", "priority": "0.5", "change": "monthly"},
        {"url": "contact", "priority": "0.5", "change": "monthly"}
    ]
    xml_content = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    for page in pages:
        loc = f"https://likepdf.in/{page['url']}" if page['url'] else "https://likepdf.in/"
        xml_content += f'  <url>\n    <loc>{loc}</loc>\n    <lastmod>{today}</lastmod>\n    <changefreq>{page["change"]}</changefreq>\n    <priority>{page["priority"]}</priority>\n  </url>\n'
    xml_content += '</urlset>'
    response = make_response(xml_content)
    response.headers["Content-Type"] = "application/xml"
    return response


@app.route('/google53035f8b66856dae.html')
def google_verification():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'google53035f8b66856dae.html')


# ==========================================
# PAGE ROUTERS (ALL TOOLS INCLUDED)
# ==========================================

@app.route('/')
def home(): return safe_render('home.html')

@app.route('/edit-pdf')
def edit_pdf_page(): return safe_render('edit_pdf.html')

@app.route('/unlock-pdf-without-password')
def unlock_without_password_page(): return safe_render('unlock_without_password.html')

@app.route('/unlock-pdf')
def unlock_pdf_page(): return safe_render('unlock_pdf.html')

@app.route('/pdf-to-word')
def pdf_to_word_page(): return safe_render('pdf_to_word.html')

@app.route('/compress-pdf')
def compress_pdf_page(): return safe_render('compress_pdf.html')

@app.route('/excel-to-pdf')
def excel_to_pdf_page(): return safe_render('excel_to_pdf.html')

@app.route('/jpg-to-pdf')
def jpg_to_pdf_page(): return safe_render('jpg_to_pdf.html')

@app.route('/merge-pdf')
def merge_pdf_page(): return safe_render('merge_pdf.html')

@app.route('/split-pdf')
def split_pdf_page(): return safe_render('split_pdf.html')

@app.route('/blur-to-clear')
def blur_to_clear_page(): return safe_render('blur_to_clear.html')

@app.route('/full-hd-photo')
def full_hd_photo_page(): return safe_render('full_hd_photo.html')

@app.route('/protect-pdf')
def protect_pdf_page(): return safe_render('protect_pdf.html')

@app.route('/watermark-remover')
def watermark_remover_page(): return safe_render('watermark_remover.html')

@app.route('/rotate-pdf')
def rotate_pdf_page(): return safe_render('rotate_pdf.html')

@app.route('/resize-image')
def resize_image_page(): return safe_render('resize_image.html')

@app.route('/compress-image')
def compress_image_page(): return safe_render('compress_image.html')

@app.route('/convert-image')
def convert_image_page(): return safe_render('convert_image.html')

@app.route('/privacy-policy')
def privacy_policy_page(): return safe_render('privacy_policy.html')

@app.route('/terms-of-service')
def terms_of_service_page(): return safe_render('terms_of_service.html')

@app.route('/contact')
def contact_page(): return safe_render('contact.html')

@app.route('/compress-image-to-kb')
def compress_image_to_kb_page(): return safe_render('compress_image_to_kb.html')

@app.route('/passport-photo')
def passport_photo_page(): return safe_render('passport_photo.html')

@app.route('/signature-resize')
def signature_resize_page(): return safe_render('signature_resize.html')

@app.route('/pdf-to-jpg')
def pdf_to_jpg_page(): return safe_render('pdf_to_jpg.html')

@app.route('/word-to-pdf')
def word_to_pdf_page(): return safe_render('word_to_pdf.html')

@app.route('/about')
def about_page(): return safe_render('about.html')

@app.route('/faq')
def faq_page(): return safe_render('faq.html')

@app.route('/manifest.webmanifest')
def manifest():
    return send_from_directory(os.path.join(app.root_path, 'static'),
                               'manifest.webmanifest',
                               mimetype='application/manifest+json')

@app.errorhandler(404)
def page_not_found(e):
    if request.path.startswith('/api/'):
        return jsonify({"error": "Not found."}), 404
    return safe_render('404.html'), 404


# ===========================================================================
# 1. PREPARE EDIT: Multi-Format Upload -> Normalization -> Spans
# ===========================================================================

@app.route("/api/pdf/prepare-edit", methods=["POST"])
def prepare_edit():
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded"}), 400

    file = request.files["file"]
    if file.filename == "" or not allowed_file(file.filename):
        return jsonify({"error": "Unsupported file format."}), 400

    session_id = uuid.uuid4().hex
    session_dir = os.path.join(BASE_TEMP_DIR, session_id)
    os.makedirs(session_dir, exist_ok=True)

    filename = secure_filename(file.filename)
    raw_path = os.path.join(session_dir, filename)
    file.save(raw_path)

    ext = filename.rsplit(".", 1)[1].lower()
    pdf_path = os.path.join(session_dir, "working_document.pdf")

    try:
        if ext == "pdf":
            shutil.copy(raw_path, pdf_path)
        else:
            converted_path = convert_to_pdf_libreoffice(raw_path, session_dir)
            shutil.move(converted_path, pdf_path)

        doc = fitz.open(pdf_path)
        pages_data = []

        for page_index in range(len(doc)):
            page = doc[page_index]

            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))
            img_b64 = base64.b64encode(pix.tobytes("png")).decode("utf-8")

            text_blocks = []

            if is_scanned_page(page):
                text_blocks = run_ocr_on_page(page)
            else:
                page_dict = page.get_text("dict")
                for block in page_dict.get("blocks", []):
                    if block.get("type") != 0:
                        continue
                    for line in block.get("lines", []):
                        for span in line.get("spans", []):
                            clean_text = span.get("text", "")
                            if not clean_text.strip():
                                continue
                            text_blocks.append({
                                "block_id": uuid.uuid4().hex[:12],
                                "text": clean_text,
                                "bbox": span["bbox"],
                                "font_size": span["size"],
                                "font": span.get("font", "Arial"),
                                "color": span.get("color", 0)
                            })

            pages_data.append({
                "page_number": page_index,
                "width": page.rect.width,
                "height": page.rect.height,
                "image_base64": img_b64,
                "text_blocks": text_blocks
            })

        doc.close()

        return jsonify({
            "session_id": session_id,
            "page_count": len(pages_data),
            "pages": pages_data
        })

    except Exception as e:
        shutil.rmtree(session_dir, ignore_errors=True)
        return jsonify({"error": f"Failed to prepare document: {str(e)}"}), 500


# ===========================================================================
# 2. ADD BLANK PAGE ROUTE
# ===========================================================================

@app.route("/api/pdf/add-page", methods=["POST"])
def add_new_page():
    data = request.get_json(silent=True) or {}
    session_id = secure_filename(str(data.get("session_id", "")))
    session_dir = os.path.join(BASE_TEMP_DIR, session_id)
    pdf_path = os.path.join(session_dir, "working_document.pdf")

    if not os.path.exists(pdf_path):
        return jsonify({"error": "Session expired"}), 404

    try:
        doc = fitz.open(pdf_path)
        new_page = doc.new_page(width=595, height=842)
        pix = new_page.get_pixmap(matrix=fitz.Matrix(2, 2))
        img_b64 = base64.b64encode(pix.tobytes("png")).decode("utf-8")
        page_num = len(doc) - 1
        doc.save(pdf_path, incremental=True, encryption=fitz.PDF_ENCRYPT_KEEP)
        doc.close()

        return jsonify({
            "success": True,
            "page": {
                "page_number": page_num,
                "width": 595,
                "height": 842,
                "image_base64": img_b64,
                "text_blocks": []
            }
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ===========================================================================
# 3. APPLY EDITS: Tight Boundary Math & Clean PDF Export
# ===========================================================================

@app.route("/api/pdf/apply-edit", methods=["POST"])
def apply_edit():
    data = request.get_json(silent=True)
    if not data or "session_id" not in data:
        return jsonify({"error": "Missing session_id or edit payload."}), 400

    session_id = secure_filename(str(data["session_id"]))
    session_dir = os.path.join(BASE_TEMP_DIR, session_id)
    pdf_path = os.path.join(session_dir, "working_document.pdf")

    if not os.path.exists(pdf_path):
        return jsonify({"error": "Session expired or not found. Please re-upload your document."}), 404

    def parse_hex_color(col):
        if isinstance(col, str) and col.startswith("#"):
            col = col.lstrip("#")
            return tuple(int(col[i:i+2], 16) / 255.0 for i in (0, 2, 4))
        elif isinstance(col, int):
            r = ((col >> 16) & 255) / 255.0
            g = ((col >> 8) & 255) / 255.0
            b = (col & 255) / 255.0
            return (r, g, b)
        return (0.0, 0.0, 0.0)

    try:
        doc = fitz.open(pdf_path)

        # 1. Apply Redactions with strict vertical bounds (prevents merging below)
        for edit in data.get("edits", []):
            page_idx = int(edit.get("page_number", 0))
            bbox = edit.get("bbox")
            if bbox and page_idx < len(doc):
                page = doc[page_idx]
                y0 = float(bbox[1])
                y1 = float(bbox[3])
                f_size = float(edit.get("font_size", 10))
                rect = fitz.Rect(float(bbox[0]), y0, float(bbox[2]), min(y1, y0 + f_size * 1.05))
                page.add_redact_annot(rect, fill=(1, 1, 1))

        # Commit redactions across pages
        for p in doc:
            p.apply_redactions()

        # 2. Draw Replacement Text (Strict Typographical Baseline)
        for edit in data.get("edits", []):
            page_idx = int(edit.get("page_number", 0))
            bbox = edit.get("bbox")
            new_text = str(edit.get("new_text", "")).strip()
            font_size = float(edit.get("font_size", 10.0))
            color = parse_hex_color(edit.get("color", 0))

            if not new_text or bbox is None or page_idx >= len(doc):
                continue

            page = doc[page_idx]
            x0 = float(bbox[0])
            y0 = float(bbox[1])
            baseline_y = y0 + (font_size * 0.82)

            font_kw = {"fontfile": UNICODE_FONT_PATH} if (UNICODE_FONT_PATH and os.path.exists(UNICODE_FONT_PATH)) else {"fontname": "helv"}
            page.insert_text(
                fitz.Point(x0, baseline_y),
                new_text,
                fontsize=font_size,
                color=color,
                **font_kw
            )

        # 3. Add Custom Free-Placed Text Additions
        for item in data.get("new_texts", []):
            page_idx = int(item.get("page_number", 0))
            if page_idx >= len(doc):
                continue

            page = doc[page_idx]
            x = float(item.get("x", 50))
            y = float(item.get("y", 50))
            txt = str(item.get("text", "")).strip()
            size = float(item.get("font_size", 10.0))
            color = parse_hex_color(item.get("color", "#000000"))

            baseline_y = y + (size * 0.82)

            font_kw = {"fontfile": UNICODE_FONT_PATH} if (UNICODE_FONT_PATH and os.path.exists(UNICODE_FONT_PATH)) else {"fontname": "helv"}
            page.insert_text(fitz.Point(x, baseline_y), txt, fontsize=size, color=color, **font_kw)

        # 4. Insert Images & Signatures
        combined_media = data.get("images", []) + data.get("signatures", [])
        for media in combined_media:
            page_idx = int(media.get("page_number", 0))
            bbox = media.get("bbox")
            b64_data = media.get("image_base64", "")

            if not bbox or not b64_data or page_idx >= len(doc):
                continue

            if "," in b64_data:
                b64_data = b64_data.split(",")[1]

            image_bytes = base64.b64decode(b64_data)
            page = doc[page_idx]
            rect = fitz.Rect(float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
            page.insert_image(rect, stream=image_bytes)

        output_pdf_path = os.path.join(session_dir, "final_edited_document.pdf")
        doc.save(output_pdf_path, garbage=4, deflate=True)
        doc.close()

        @after_this_request
        def cleanup(response):
            try:
                shutil.rmtree(session_dir, ignore_errors=True)
            except Exception as ex:
                app.logger.error(f"Error purging session: {ex}")
            return response

        return send_file(
            output_pdf_path,
            as_attachment=True,
            download_name="edited_document.pdf",
            mimetype="application/pdf"
        )

    except Exception as e:
        app.logger.error(f"Error compiling output PDF: {e}")
        return jsonify({"error": f"Failed to apply modifications: {str(e)}"}), 500


# ===========================================================================
# 4. ALL CONVERSION & UTILITY API ENDPOINTS
# ===========================================================================

@app.route('/api/unlock-without-password', methods=['POST'])
def api_unlock_without_password():
    file = request.files.get('file')
    if not file: 
        return jsonify({"error": "No file uploaded"}), 400
    
    try:
        file_bytes = file.read()
        reader = PdfReader(io.BytesIO(file_bytes))
        writer = PdfWriter()

        if reader.is_encrypted:
            decrypted = False
            fallback_passwords = [""]  # empty/owner-permission only; never guess passwords
            
            for k in fallback_passwords:
                try:
                    if reader.decrypt(k) > 0: 
                        decrypted = True
                        break
                except Exception:
                    pass
            
            if not decrypted:
                form_password = request.form.get('password', '')
                if form_password:
                    try:
                        if reader.decrypt(form_password) > 0:
                            decrypted = True
                    except Exception:
                        pass

            if not decrypted:
                return jsonify({
                    "error": "This PDF has a strong open password and cannot be opened without it. If you know the password, use the Unlock PDF tool. Only remove restrictions from documents you own or have rights to use."
                }), 400

        for p in reader.pages: 
            writer.add_page(p)
            
        buf = io.BytesIO()
        writer.write(buf)
        buf.seek(0)
        
        return send_file(
            buf, 
            mimetype='application/pdf', 
            as_attachment=True, 
            download_name=f"unlocked_{secure_filename(file.filename)}"
        )
    except Exception as e: 
        return jsonify({"error": str(e)}), 500

@app.route('/api/unlock-pdf', methods=['POST'])
def api_unlock_pdf():
    file, err = require_file()
    if err: return err
    pw = request.form.get('password') or ''
    try:
        r = PdfReader(file)
        if r.is_encrypted and r.decrypt(pw) == 0:
            return jsonify({"error": "Wrong password. Please check the password and try again."}), 400
        w = PdfWriter()
        for p in r.pages: w.add_page(p)
        buf = io.BytesIO()
        w.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name='unlocked.pdf')
    except Exception as e: return jsonify({"error": str(e)}), 400


@app.route('/api/protect-pdf', methods=['POST'])
def api_protect_pdf():
    file, err = require_file()
    if err: return err
    pw = request.form.get('password')
    if not pw:
        return jsonify({"error": "Please enter a password to protect the PDF."}), 400
    try:
        r = PdfReader(file)
        w = PdfWriter()
        for p in r.pages: w.add_page(p)
        w.encrypt(pw)
        buf = io.BytesIO()
        w.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name='protected.pdf')
    except Exception as e: return jsonify({"error": str(e)}), 400


@app.route('/api/pdf-to-word', methods=['POST'])
def api_pdf_to_word():
    file = request.files.get('pdf_file')
    if not file: return "No file uploaded", 400
    uid = uuid.uuid4().hex
    pdf_path = os.path.join(UPLOAD_FOLDER, uid + '.pdf')
    docx_path = os.path.join(OUTPUT_FOLDER, uid + '.docx')
    file.save(pdf_path)
    try:
        cv = Converter(pdf_path)
        cv.convert(docx_path, start=0, end=None)
        cv.close()
        with open(docx_path, 'rb') as fh:
            data = io.BytesIO(fh.read())
        os.remove(docx_path)
        return send_file(data, as_attachment=True, download_name='converted.docx',
                         mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    except Exception as e: return str(e), 500
    finally:
        if os.path.exists(pdf_path): os.remove(pdf_path)


@app.route('/api/compress-pdf', methods=['POST'])
def api_compress_pdf():
    file, err = require_file()
    if err: return err
    level = request.form.get('compression_level', '2')
    try:
        reader = PdfReader(file)
        writer = PdfWriter()
        for p in reader.pages:
            page = writer.add_page(p)
            if level in ('2', '3'):
                page.compress_content_streams()
        buf = io.BytesIO()
        writer.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name=f"compressed_{file.filename}")
    except Exception as e: return str(e), 500


@app.route('/api/excel-to-pdf', methods=['POST'])
def api_excel_to_pdf():
    file = request.files.get('file')
    try:
        wb = openpyxl.load_workbook(file, data_only=True)
        ws = wb.active
        rows = [[str(c) if c is not None else '' for c in row] for row in ws.iter_rows(values_only=True)]
        rows = [r for r in rows if any(r)]
        if not rows:
            return jsonify({"error": "This Excel sheet appears to be empty."}), 400
        cols = max(len(r) for r in rows)
        style = ParagraphStyle('cell', fontSize=8, leading=10)
        data = [[Paragraph((c or '').replace('&','&amp;').replace('<','&lt;'), style) for c in r] for r in rows]
        buf = io.BytesIO()
        doc = SimpleDocTemplate(buf, pagesize=landscape(letter) if cols > 6 else letter)
        table = Table(data, repeatRows=1)
        table.setStyle(TableStyle([('GRID', (0,0), (-1,-1), 1, colors.black)]))
        doc.build([table])
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name="converted.pdf")
    except Exception as e: return str(e), 500


@app.route('/api/jpg-to-pdf', methods=['POST'])
def api_jpg_to_pdf():
    uploaded_files = [f for f in request.files.getlist('files') if f and f.filename]
    if not uploaded_files:
        return jsonify({"error": "Please choose at least one image."}), 400
    img_paths = []
    pdf_path = os.path.join(OUTPUT_FOLDER, uuid.uuid4().hex + '.pdf')
    try:
        for f in uploaded_files:
            p = os.path.join(UPLOAD_FOLDER, uuid.uuid4().hex + '_' + secure_filename(f.filename))
            f.save(p)
            img_paths.append(p)
        with open(pdf_path, 'wb') as f: f.write(img2pdf.convert(img_paths))
        with open(pdf_path, 'rb') as fh: data = io.BytesIO(fh.read())
        os.remove(pdf_path)
        return send_file(data, as_attachment=True, download_name='images_combined.pdf', mimetype='application/pdf')
    except Exception as e: return str(e), 500
    finally:
        for p in img_paths:
            if os.path.exists(p): os.remove(p)


@app.route('/api/merge-pdf', methods=['POST'])
def api_merge_pdf():
    uploaded_files = [f for f in request.files.getlist('files') if f and f.filename]
    if len(uploaded_files) < 2:
        return jsonify({"error": "Please choose at least 2 PDF files to merge."}), 400
    writer = PdfWriter()
    try:
        for f in uploaded_files:
            reader = PdfReader(f)
            for p in reader.pages: writer.add_page(p)
        buf = io.BytesIO()
        writer.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name="merged.pdf")
    except Exception as e: return str(e), 500


@app.route('/api/split-pdf', methods=['POST'])
def api_split_pdf():
    file, err = require_file()
    if err: return err
    ranges = request.form.get('page_ranges', '')
    try:
        reader = PdfReader(file)
        writer = PdfWriter()
        total = len(reader.pages)
        if ranges:
            for part in ranges.split(','):
                part = part.strip()
                if not part: continue
                try:
                    if '-' in part:
                        s, e = map(int, part.split('-', 1))
                        if s < 1 or e < s: raise ValueError
                        for i in range(s-1, min(e, total)): writer.add_page(reader.pages[i])
                    else:
                        i = int(part) - 1
                        if not (0 <= i < total): raise ValueError
                        writer.add_page(reader.pages[i])
                except ValueError:
                    return jsonify({"error": f"Invalid page range '{part}'. Use like 1-3,5 (this PDF has {total} pages)."}), 400
            if len(writer.pages) == 0:
                return jsonify({"error": "No pages selected."}), 400
        else:
            writer.add_page(reader.pages[0])
        buf = io.BytesIO()
        writer.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name="split.pdf")
    except Exception as e: return str(e), 500


@app.route('/api/blur-to-clear', methods=['POST'])
def api_blur_to_clear():
    file, err = require_file()
    if err: return err
    try:
        nparr = np.frombuffer(file.read(), np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if img is None: return jsonify({"error": "Could not read this image. Try JPG or PNG."}), 400
        lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
        l_clahe = clahe.apply(l)
        enhanced_bgr = cv2.cvtColor(cv2.merge((l_clahe, a, b)), cv2.COLOR_LAB2BGR)
        denoised = cv2.bilateralFilter(enhanced_bgr, 7, 50, 50)
        gaussian = cv2.GaussianBlur(denoised, (0, 0), 2.0)
        sharpened = cv2.addWeighted(denoised, 2.2, gaussian, -1.2, 0)
        pil_img = Image.fromarray(cv2.cvtColor(sharpened, cv2.COLOR_BGR2RGB))
        pil_img = ImageEnhance.Sharpness(pil_img).enhance(2.2)
        pil_img = ImageEnhance.Contrast(pil_img).enhance(1.2)
        buf = io.BytesIO()
        pil_img.save(buf, format='JPEG', quality=95)
        buf.seek(0)
        return send_file(buf, mimetype='image/jpeg', as_attachment=True, download_name='cleared.jpg')
    except Exception as e: return jsonify({"error": str(e)}), 500


@app.route('/api/full-hd-photo', methods=['POST'])
def api_full_hd_photo():
    file, err = require_file()
    if err: return err
    try:
        with Image.open(file) as img:
            img = to_rgb(img)
            w, h = img.size
            scale = min(2.0, 3840 / max(w, h)) if max(w, h) else 1
            hd_img = img.resize((max(1,int(w*scale)), max(1,int(h*scale))), Image.Resampling.LANCZOS)
            hd_img = ImageEnhance.Sharpness(hd_img).enhance(1.2)
            buf = io.BytesIO()
            hd_img.save(buf, format='JPEG', quality=95)
            buf.seek(0)
            return send_file(buf, mimetype='image/jpeg', as_attachment=True, download_name='hd.jpg')
    except Exception as e: return jsonify({"error": str(e)}), 500


@app.route('/api/watermark-remover', methods=['POST'])
def api_watermark_remover():
    file, err = require_file()
    if err: return err
    try:
        reader = PdfReader(file)
        writer = PdfWriter()
        for page in reader.pages:
            if "/Annots" in page: del page["/Annots"]
            writer.add_page(page)
        buf = io.BytesIO()
        writer.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name='clean.pdf')
    except Exception as e: return jsonify({"error": str(e)}), 500


@app.route('/api/rotate-pdf', methods=['POST'])
def api_rotate_pdf():
    file, err = require_file()
    if err: return err
    angle = clamp_int(request.form.get('angle', 90), 90, -270, 270)
    if angle % 90 != 0: angle = 90
    try:
        r = PdfReader(file)
        w = PdfWriter()
        for p in r.pages: w.add_page(p.rotate(angle))
        buf = io.BytesIO()
        w.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name='rotated.pdf')
    except Exception as e: return jsonify({"error": str(e)}), 500


@app.route('/api/resize-image', methods=['POST'])
def api_resize_image():
    file, err = require_file()
    if err: return err
    w = clamp_int(request.form.get('width', 1920), 1920, 1, 8000)
    h = clamp_int(request.form.get('height', 1080), 1080, 1, 8000)
    try:
        with Image.open(file) as img:
            res = to_rgb(img).resize((w, h), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            res.save(buf, format='JPEG', quality=95)
            buf.seek(0)
            return send_file(buf, mimetype='image/jpeg', as_attachment=True, download_name='resized.jpg')
    except Exception as e: return jsonify({"error": str(e)}), 500


@app.route('/api/compress-image', methods=['POST'])
def api_compress_image():
    file, err = require_file()
    if err: return err
    q = clamp_int(request.form.get('quality', 80), 80, 10, 100)
    try:
        with Image.open(file) as img:
            buf = io.BytesIO()
            to_rgb(img).save(buf, format='JPEG', optimize=True, quality=q)
            buf.seek(0)
            return send_file(buf, mimetype='image/jpeg', as_attachment=True, download_name='compressed.jpg')
    except Exception as e: return jsonify({"error": str(e)}), 500


@app.route('/api/convert-image', methods=['POST'])
def api_convert_image():
    file, err = require_file()
    if err: return err
    fmt = str(request.form.get('target_format', 'PNG')).upper()
    if fmt not in ('JPEG', 'JPG', 'PNG', 'WEBP', 'BMP'):
        return jsonify({"error": "Please choose JPG, PNG, WEBP or BMP."}), 400
    if fmt == 'JPG': fmt = 'JPEG'
    try:
        with Image.open(file) as img:
            if fmt in ('JPEG', 'BMP'): img = to_rgb(img)
            buf = io.BytesIO()
            img.save(buf, format=fmt, quality=95) if fmt in ('JPEG','WEBP') else img.save(buf, format=fmt)
            buf.seek(0)
            return send_file(buf, mimetype=f'image/{fmt.lower()}', as_attachment=True, download_name=f'converted.{fmt.lower()}')
    except Exception as e: return jsonify({"error": str(e)}), 500



# ===========================================================================
# 5. HIGH-DEMAND INDIA FORM TOOLS (image-to-KB, passport, signature,
#    PDF-to-JPG, Word-to-PDF)
# ===========================================================================

def _jpeg_bytes(img, quality):
    buf = io.BytesIO()
    img.save(buf, format='JPEG', optimize=True, quality=quality)
    return buf.getvalue()

def compress_to_target_kb(img, target_kb):
    """Return JPEG bytes at/below target_kb, lowering quality then size.
    img must already be RGB. Always returns the smallest result found."""
    target = max(5, int(target_kb)) * 1024
    work = img
    best = None
    for _ in range(12):
        lo, hi, found = 5, 95, None
        while lo <= hi:
            mid = (lo + hi) // 2
            data = _jpeg_bytes(work, mid)
            if best is None or len(data) < len(best):
                best = data
            if len(data) <= target:
                found = data
                lo = mid + 1
            else:
                hi = mid - 1
        if found is not None:
            return found
        w, h = work.size
        if min(w, h) <= 60:
            break
        work = work.resize((max(40, int(w * 0.8)), max(40, int(h * 0.8))),
                           Image.Resampling.LANCZOS)
    return best

def _open_image(file):
    img = Image.open(file)
    img.load()
    # Respect phone-photo orientation
    try:
        from PIL import ImageOps
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass
    return img

@app.route('/api/compress-image-to-kb', methods=['POST'])
def api_compress_image_to_kb():
    file, err = require_file()
    if err: return err
    raw = str(request.form.get('target_kb', '50')).lower()
    if raw == 'custom':
        target = clamp_int(request.form.get('custom_kb', 50), 50, 5, 5000)
    else:
        target = clamp_int(raw, 50, 5, 5000)
    try:
        with _open_image(file) as img:
            data = compress_to_target_kb(to_rgb(img), target)
        return send_file(io.BytesIO(data), mimetype='image/jpeg',
                         as_attachment=True,
                         download_name=f'compressed-{target}kb.jpg')
    except Exception:
        return jsonify({"error": "Could not read this image. Try JPG, PNG or WEBP."}), 400

@app.route('/api/passport-photo', methods=['POST'])
def api_passport_photo():
    file, err = require_file()
    if err: return err
    sizes = {'35x45': (413, 531), '2x2': (600, 600), '35x35': (413, 413)}
    tw, th = sizes.get(str(request.form.get('size', '35x45')), (413, 531))
    background = str(request.form.get('background', 'keep'))
    sheet = str(request.form.get('sheet', 'single')) == 'sheet'
    target_kb = clamp_int(request.form.get('target_kb', 0), 0, 0, 5000)
    try:
        with _open_image(file) as img:
            if background == 'white':
                img = to_rgb(img)  # flatten transparency onto white
                arr = np.array(img).astype(np.int16)
                near_white = arr.min(axis=2) > 205
                arr[near_white] = 255
                img = Image.fromarray(arr.astype(np.uint8))
            else:
                img = to_rgb(img)
            # Centre-crop to target aspect, then resize to exact pixels
            w, h = img.size
            target_ratio = tw / th
            if w / h > target_ratio:
                new_w = int(h * target_ratio)
                x = (w - new_w) // 2
                img = img.crop((x, 0, x + new_w, h))
            else:
                new_h = int(w / target_ratio)
                y = max(0, int((h - new_h) * 0.25))  # keep headroom, crop more bottom
                img = img.crop((0, y, w, y + new_h))
            photo = img.resize((tw, th), Image.Resampling.LANCZOS)
            if sheet:
                # 4x6 inch sheet at 300 DPI with as many copies as fit
                sheet_img = Image.new('RGB', (1800, 1200), (255, 255, 255))
                gap = 24
                cols = max(1, (1800 + gap) // (tw + gap))
                rows = max(1, (1200 + gap) // (th + gap))
                for r in range(rows):
                    for c in range(cols):
                        sheet_img.paste(photo, (gap + c * (tw + gap),
                                                gap + r * (th + gap)))
                out = sheet_img
                name = 'passport-photo-sheet-4x6.jpg'
            else:
                out = photo
                name = 'passport-photo.jpg'
            if target_kb > 0 and not sheet:
                data = compress_to_target_kb(out, target_kb)
            else:
                buf = io.BytesIO()
                out.save(buf, format='JPEG', quality=95, dpi=(300, 300))
                data = buf.getvalue()
        return send_file(io.BytesIO(data), mimetype='image/jpeg',
                         as_attachment=True, download_name=name)
    except Exception:
        return jsonify({"error": "Could not read this image. Try JPG, PNG or WEBP."}), 400

@app.route('/api/signature-resize', methods=['POST'])
def api_signature_resize():
    file, err = require_file()
    if err: return err
    w = clamp_int(request.form.get('width', 300), 300, 50, 2000)
    h = clamp_int(request.form.get('height', 100), 100, 30, 1000)
    target_kb = clamp_int(request.form.get('target_kb', 20), 20, 0, 5000)
    fmt = str(request.form.get('format', 'jpg')).lower()
    try:
        with _open_image(file) as img:
            img = to_rgb(img).resize((w, h), Image.Resampling.LANCZOS)
            if fmt == 'png':
                data = None
                for colours in (256, 128, 64, 32, 16, 8, 4, 2):
                    buf = io.BytesIO()
                    img.quantize(colors=colours).save(buf, format='PNG', optimize=True)
                    data = buf.getvalue()
                    if not target_kb or len(data) <= target_kb * 1024:
                        break
                return send_file(io.BytesIO(data), mimetype='image/png',
                                 as_attachment=True, download_name='signature.png')
            if target_kb > 0:
                data = compress_to_target_kb(img, target_kb)
            else:
                data = _jpeg_bytes(img, 92)
        return send_file(io.BytesIO(data), mimetype='image/jpeg',
                         as_attachment=True, download_name='signature.jpg')
    except Exception:
        return jsonify({"error": "Could not read this image. Try JPG, PNG or WEBP."}), 400

@app.route('/api/pdf-to-jpg', methods=['POST'])
def api_pdf_to_jpg():
    file, err = require_file()
    if err: return err
    dpi = clamp_int(request.form.get('dpi', 200), 200, 72, 300)
    try:
        doc = fitz.open(stream=file.read(), filetype='pdf')
    except Exception:
        return jsonify({"error": "Could not open this PDF. It may be damaged or password-protected."}), 400
    try:
        if doc.needs_pass:
            return jsonify({"error": "This PDF is password-protected. Unlock it first, then convert."}), 400
        if len(doc) > 100:
            return jsonify({"error": f"This PDF has {len(doc)} pages. Please split it first — maximum 100 pages per conversion."}), 400
        zoom = dpi / 72.0
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            for i, page in enumerate(doc, start=1):
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
                zf.writestr(f'page-{i}.jpg', pix.tobytes('jpeg'))
        zip_buf.seek(0)
        return send_file(zip_buf, mimetype='application/zip',
                         as_attachment=True, download_name='pdf-pages-jpg.zip')
    finally:
        doc.close()

@app.route('/api/word-to-pdf', methods=['POST'])
def api_word_to_pdf():
    file, err = require_file()
    if err: return err
    if not file.filename.lower().endswith('.docx'):
        return jsonify({"error": "Please upload a .docx Word file. Old .doc files are not supported."}), 400
    try:
        from docx import Document as DocxDocument
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import Spacer, ListFlowable, ListItem
        document = DocxDocument(file)
        styles = getSampleStyleSheet()
        story = []

        def para_markup(p):
            parts = []
            for run in p.runs:
                text = _html.escape(run.text.replace('₹', 'Rs. '))
                if not text:
                    continue
                if run.bold:
                    text = f'<b>{text}</b>'
                if run.italic:
                    text = f'<i>{text}</i>'
                if run.underline:
                    text = f'<u>{text}</u>'
                parts.append(text)
            return ''.join(parts) or _html.escape(p.text.replace('₹', 'Rs. '))

        # Walk body in document order (paragraphs and tables interleaved)
        from docx.oxml.ns import qn
        body = document.element.body
        para_map = {p._element: p for p in document.paragraphs}
        table_map = {t._element: t for t in document.tables}
        for child in body.iterchildren():
            if child in para_map:
                p = para_map[child]
                style_name = (p.style.name or '') if p.style else ''
                markup = para_markup(p)
                if not markup.strip():
                    story.append(Spacer(1, 4 * mm))
                    continue
                if style_name.startswith('Heading 1') or style_name == 'Title':
                    story.append(Paragraph(markup, styles['Heading1']))
                elif style_name.startswith('Heading 2'):
                    story.append(Paragraph(markup, styles['Heading2']))
                elif style_name.startswith('Heading'):
                    story.append(Paragraph(markup, styles['Heading3']))
                elif 'List' in style_name or 'Bullet' in style_name:
                    story.append(ListFlowable(
                        [ListItem(Paragraph(markup, styles['BodyText']))],
                        bulletType='bullet', leftIndent=12 * mm))
                else:
                    story.append(Paragraph(markup, styles['BodyText']))
                    story.append(Spacer(1, 2 * mm))
            elif child in table_map:
                table = table_map[child]
                rows = []
                for row in table.rows:
                    rows.append([Paragraph(_html.escape(cell.text.strip().replace('₹', 'Rs. ')),
                                            styles['BodyText'])
                                 for cell in row.cells])
                if rows:
                    t = Table(rows, repeatRows=1)
                    t.setStyle(TableStyle([
                        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
                        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                        ('LEFTPADDING', (0, 0), (-1, -1), 6),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
                        ('TOPPADDING', (0, 0), (-1, -1), 4),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
                    ]))
                    story.append(t)
                    story.append(Spacer(1, 4 * mm))
        if not story:
            return jsonify({"error": "This Word document appears to be empty."}), 400
        buf = io.BytesIO()
        doc_tpl = SimpleDocTemplate(buf, pagesize=A4,
                                    leftMargin=20 * mm, rightMargin=20 * mm,
                                    topMargin=18 * mm, bottomMargin=18 * mm,
                                    title='Converted by LikePDF')
        doc_tpl.build(story)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf',
                         as_attachment=True, download_name='converted.pdf')
    except Exception as e:
        app.logger.warning(f"Word to PDF failed: {e}")
        return jsonify({"error": "Could not convert this Word file. Please check it is a valid .docx document."}), 400


if __name__ == '__main__':
    app.run(debug=False, host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
