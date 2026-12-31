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
from flask import Flask, request, jsonify, send_file, make_response, send_from_directory, after_this_request, redirect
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
from i18n import I18nMiddleware, sitemap_lang_urls
app.wsgi_app = I18nMiddleware(app.wsgi_app)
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
def canonical_host_redirect():
    # Apex likepdf.in is the canonical host everywhere (templates, sitemap,
    # Search Console). If www is pointed at this app (Cloudflare/Render
    # domain step), send it to the apex so both work and SEO stays on one host.
    host = (request.host or '').split(':')[0].lower()
    if host == 'likepdf.in':
        return redirect('https://www.likepdf.in' + request.full_path.rstrip('?'), code=301)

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

@app.errorhandler(500)
def server_error(e):
    if request.path.startswith('/api/'):
        return jsonify({"error": "Our server hit a problem processing this file. Please try again in a minute, or try a smaller file."}), 500
    return safe_render('404.html'), 500

def pdf_reader_or_error(file):
    """Open an uploaded PDF with a clear, friendly error. Returns (reader, error)."""
    try:
        data = file.read() if hasattr(file, 'read') else file
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                if reader.decrypt('') == 0:
                    return None, (jsonify({"error": "This PDF is password-protected. Unlock it first with the Unlock PDF tool, then try again."}), 400)
            except Exception:
                return None, (jsonify({"error": "This PDF is password-protected. Unlock it first with the Unlock PDF tool, then try again."}), 400)
        if len(reader.pages) == 0:
            return None, (jsonify({"error": "This PDF has no pages."}), 400)
        return reader, None
    except Exception:
        return None, (jsonify({"error": "Could not open this PDF. It may be damaged or not a real PDF file."}), 400)

@app.route('/healthz')
def healthz():
    return jsonify({"status": "ok"}), 200

@app.route('/ads.txt')
def ads_txt():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'ads.txt', mimetype='text/plain')

# Sitewide header home symbol + all-tools sidebar (injected by safe_render)
LP_HEAD_BTNS = '<div class="lp-head-btns"><a class="lp-home-btn" href="/" aria-label="Home" title="Home">&#8962;</a><button class="lp-menu-btn" id="lpMenuBtn" type="button" aria-label="Open all tools menu" aria-controls="lpSidebar" aria-expanded="false">&#9776;</button></div>'
LP_SIDEBAR = '<div class="lp-side-overlay" id="lpSideOverlay" hidden></div><aside class="lp-sidebar" id="lpSidebar" aria-label="All tools menu" aria-hidden="true"><div class="lp-side-head"><a class="lp-side-brand" href="/" aria-label="Home"><span class="lp-side-badge">PDF</span><span>Like<span style="color:#f7b731">PDF</span></span></a><button class="lp-side-close" id="lpSideClose" type="button" aria-label="Close menu">&times;</button></div><input class="lp-side-search" id="lpSideSearch" type="search" placeholder="Search tools..." aria-label="Search tools"><nav class="lp-side-nav"><div class="lp-side-group"><h3>PDF Tools</h3><a class="lp-side-link" href="/edit-pdf">Edit PDF</a><a class="lp-side-link" href="/merge-pdf">Merge PDF</a><a class="lp-side-link" href="/split-pdf">Split PDF</a><a class="lp-side-link" href="/compress-pdf">Compress PDF</a><a class="lp-side-link" href="/compress-pdf-to-100kb">Compress PDF to 100KB</a><a class="lp-side-link" href="/compress-pdf-to-200kb">Compress PDF to 200KB</a><a class="lp-side-link" href="/compress-pdf-to-500kb">Compress PDF to 500KB</a><a class="lp-side-link" href="/jpg-to-pdf">JPG to PDF</a><a class="lp-side-link" href="/pdf-to-jpg">PDF to JPG</a><a class="lp-side-link" href="/pdf-to-word">PDF to Word</a><a class="lp-side-link" href="/word-to-pdf">Word to PDF</a><a class="lp-side-link" href="/excel-to-pdf">Excel to PDF</a><a class="lp-side-link" href="/remove-pdf-pages">Remove PDF Pages</a><a class="lp-side-link" href="/add-page-numbers-pdf">Add Page Numbers</a><a class="lp-side-link" href="/protect-pdf">Protect PDF</a><a class="lp-side-link" href="/unlock-pdf">Unlock PDF</a><a class="lp-side-link" href="/unlock-pdf-without-password">Remove PDF Restrictions</a><a class="lp-side-link" href="/rotate-pdf">Rotate PDF</a><a class="lp-side-link" href="/watermark-remover">Remove Watermark</a></div><div class="lp-side-group"><h3>Image Tools</h3><a class="lp-side-link" href="/compress-image-to-kb">Compress Image to KB</a><a class="lp-side-link" href="/compress-image-to-20kb">Compress Image to 20KB</a><a class="lp-side-link" href="/compress-image-to-50kb">Compress Image to 50KB</a><a class="lp-side-link" href="/compress-image-to-100kb">Compress Image to 100KB</a><a class="lp-side-link" href="/compress-image-to-200kb">Compress Image to 200KB</a><a class="lp-side-link" href="/passport-photo">Passport Photo</a><a class="lp-side-link" href="/signature-resize">Signature Resize</a><a class="lp-side-link" href="/signature-resize-10-20kb">Signature 10-20KB</a><a class="lp-side-link" href="/ssc-photo-with-name-and-date">SSC Photo Name & Date</a><a class="lp-side-link" href="/pan-card-photo-signature-resize">PAN Photo & Signature</a><a class="lp-side-link" href="/thumb-impression-resize">Thumb Impression</a><a class="lp-side-link" href="/handwritten-declaration-resize">Declaration Resize</a><a class="lp-side-link" href="/photo-background-white">White Background</a><a class="lp-side-link" href="/crop-image">Crop Image</a><a class="lp-side-link" href="/resize-image-pixels">Resize to Pixels</a><a class="lp-side-link" href="/image-to-text">Image to Text</a><a class="lp-side-link" href="/resize-image">Resize Image</a><a class="lp-side-link" href="/compress-image">Compress Image</a><a class="lp-side-link" href="/convert-image">Convert Image</a><a class="lp-side-link" href="/jpeg-to-jpg">JPEG to JPG</a><a class="lp-side-link" href="/png-to-jpg">PNG to JPG</a><a class="lp-side-link" href="/jpg-to-png">JPG to PNG</a><a class="lp-side-link" href="/webp-to-jpg">WEBP to JPG</a><a class="lp-side-link" href="/jpg-to-webp">JPG to WEBP</a><a class="lp-side-link" href="/png-to-webp">PNG to WEBP</a><a class="lp-side-link" href="/webp-to-png">WEBP to PNG</a><a class="lp-side-link" href="/bmp-to-jpg">BMP to JPG</a><a class="lp-side-link" href="/blur-to-clear">Blur to Clear</a><a class="lp-side-link" href="/full-hd-photo">Full HD Photo</a></div><div class="lp-side-group"><h3>Video Tools</h3><a class="lp-side-link" href="/compress-video">Compress Video</a><a class="lp-side-link" href="/trim-video">Trim Video</a><a class="lp-side-link" href="/mp4-to-mp3">MP4 to MP3</a><a class="lp-side-link" href="/video-to-gif">Video to GIF</a><a class="lp-side-link" href="/resize-video">Resize Video</a><a class="lp-side-link" href="/mute-video">Mute Video</a><a class="lp-side-link" href="/video-speed">Video Speed</a><a class="lp-side-link" href="/merge-videos">Merge Videos</a><a class="lp-side-link" href="/add-text-to-video">Add Text to Video</a><a class="lp-side-link" href="/blur-video-to-hd">Blur Video to HD</a><a class="lp-side-link" href="/clean-video">Clean Video</a></div><div class="lp-side-group"><h3>Exam & Form Tools</h3><a class="lp-side-link" href="/ssc-photo-with-name-and-date">SSC Photo Name & Date</a><a class="lp-side-link" href="/signature-resize-10-20kb">Signature 10-20KB</a><a class="lp-side-link" href="/pan-card-photo-signature-resize">PAN Photo & Signature</a><a class="lp-side-link" href="/thumb-impression-resize">Thumb Impression</a><a class="lp-side-link" href="/handwritten-declaration-resize">Declaration Resize</a><a class="lp-side-link" href="/compress-image-to-20kb">Photo to 20KB</a><a class="lp-side-link" href="/passport-photo">Passport Photo</a></div><div class="lp-side-group"><h3>New Useful Tools</h3><a class="lp-side-link" href="/id-card-front-back">ID Front & Back</a><a class="lp-side-link" href="/upsc-triple-signature">UPSC Triple Signature</a><a class="lp-side-link" href="/exam-age-eligibility-calculator">Exam Age Calculator</a><a class="lp-side-link" href="/cgpa-percentage-calculator">CGPA Calculator</a><a class="lp-side-link" href="/rent-receipt-generator">Rent Receipt Generator</a><a class="lp-side-link" href="/gst-invoice-generator">GST Invoice Generator</a><a class="lp-side-link" href="/upi-qr-code-generator">UPI QR Generator</a><a class="lp-side-link" href="/document-scan-enhance">Document Scan Enhance</a><a class="lp-side-link" href="/read-pdf-aloud">Read PDF Aloud</a><a class="lp-side-link" href="/creator-image-sizes">Creator Image Sizes</a></div><div class="lp-side-group"><h3>Resume &amp; Career</h3><a class="lp-side-link" href="/resume">Resume Builder (12 Templates)</a><a class="lp-side-link" href="/ats-resume-checker">ATS Resume Checker</a><a class="lp-side-link" href="/cover-letter-generator">Cover Letter Generator</a><a class="lp-side-link" href="/resignation-letter-generator">Resignation Letter</a><a class="lp-side-link" href="/resume-photo-resize">Resume Photo Resize</a></div><div class="lp-side-group"><h3>More</h3><a class="lp-side-link" href="/guides">Blog / Guides</a><a class="lp-side-link" href="/faq">FAQ</a><a class="lp-side-link" href="/about">About</a><a class="lp-side-link" href="/contact">Contact</a><a class="lp-side-link" href="/app">Install App</a><a class="lp-side-link" href="/privacy-policy">Privacy Policy</a><a class="lp-side-link" href="/terms-of-service">Terms of Service</a></div></nav><p class="lp-side-empty" id="lpSideEmpty" hidden>No tool found. Try another word.</p></aside>'

def safe_render(template_name: str) -> str:
    template_path = os.path.join(app.root_path, 'templates', template_name)
    with open(template_path, 'r', encoding='utf-8', errors='ignore') as f:
        content = f.read()
    # Sitewide favicon: red PDF badge matching the in-page logo.
    # Strip any per-template icon links, then inject one standard set.
    if '</head>' in content:
        content = re.sub(r'<link[^>]*rel="(?:shortcut )?icon"[^>]*>', '', content, flags=re.I)
        content = re.sub(r'<link[^>]*rel="apple-touch-icon"[^>]*>', '', content, flags=re.I)
        icons = ('<link rel="shortcut icon" href="/favicon.ico?v=3">'
                 '<link rel="icon" href="/favicon.ico?v=3" sizes="16x16 32x32 48x48">'
                 '<link rel="icon" type="image/png" sizes="32x32" href="/static/favicon-32.png?v=3">'
                 '<link rel="icon" type="image/png" sizes="192x192" href="/static/icon-192.png?v=3">'
                 '<link rel="icon" type="image/png" sizes="512x512" href="/static/favicon.png?v=3">'
                 '<link rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png?v=3">')
        content = content.replace('</head>', icons + '</head>', 1)
    # Sitewide: PWA manifest + theme colour + brand theme + cookie banner
    if 'manifest.webmanifest' not in content and '</head>' in content:
        content = content.replace('</head>',
            '<link rel="manifest" href="/manifest.webmanifest">'
            '<meta name="theme-color" content="#0b3b5e"></head>', 1)
    if 'ca-pub-8550213665496161' not in content and '</head>' in content:
        content = content.replace('</head>', '<script async src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client=ca-pub-8550213665496161" crossorigin="anonymous"></script></head>', 1)
    if '/static/style.css?v=4' not in content and '</head>' in content:
        content = content.replace('</head>',
            '<link rel="stylesheet" href="/static/style.css?v=4"></head>', 1)
    # Brand strip (tagline + pill badges) under the header on tool/info pages;
    # the homepage hero already carries it, so skip there.
    content = content.replace('>LikePDF</span>',
        '>Like<span style="color:#f7b731">PDF</span></span>')
    if template_name not in ('home.html', 'edit_pdf.html') and 'lp-strip' not in content and '</header>' in content:
        strip = ('<div class="lp-strip"><div class="lp-tag">Merge &bull; Compress '
                 '&bull; Convert &bull; Resize</div><div class="lp-pills">'
                 '<span class="lp-pill">No sign-up</span>'
                 '<span class="lp-pill">No watermark</span>'
                 '<span class="lp-pill">Free online</span></div>'
                 '<div class="lp-app-wrap"><a class="lp-app-link" href="/app">'
                 '📱 Get the FREE LikePDF App — Install Now</a></div></div>')
        content = content.replace('</header>', '</header>' + strip, 1)
    if template_name == 'home.html' and 'lp-app-link' not in content:
        content = content.replace('<p class="text-slate-500 text-sm md:text-base mb-8">',
            '<div class="lp-app-wrap" style="margin:0 0 18px"><a class="lp-app-link" href="/app">'
            '📱 Get the FREE LikePDF App — Install Now</a></div>'
            '<p class="text-slate-500 text-sm md:text-base mb-8">', 1)
    if 'lp-app-float' not in content and '</body>' in content and template_name != 'edit_pdf.html':
        content = content.replace('</body>',
            '<a class="lp-app-link lp-app-float" href="/app">📱 Install LikePDF App</a></body>', 1)
    if '/static/app.js' not in content and '</body>' in content:
        content = content.replace('</body>',
            '<script src="/static/app.js?v=4" defer></script></body>', 1)
    if 'cookie-consent.js' not in content and '</body>' in content:
        content = content.replace('</body>',
            '<script src="/static/cookie-consent.js" defer></script></body>', 1)
    if 'lpMenuBtn' not in content and '</header>' in content:
        content = content.replace('</header>', LP_HEAD_BTNS + '</header>', 1)
    if 'id="lpSidebar"' not in content and '</body>' in content:
        content = content.replace('</body>', LP_SIDEBAR + '</body>', 1)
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
    content = "User-agent: *\nAllow: /\n\nSitemap: https://www.likepdf.in/sitemap.xml"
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
        {"url": "compress-image-to-20kb", "priority": "0.9", "change": "weekly"},
        {"url": "compress-image-to-50kb", "priority": "0.9", "change": "weekly"},
        {"url": "compress-image-to-100kb", "priority": "0.8", "change": "weekly"},
        {"url": "compress-image-to-200kb", "priority": "0.9", "change": "weekly"},
        {"url": "signature-resize-10-20kb", "priority": "0.9", "change": "weekly"},
        {"url": "ssc-photo-with-name-and-date", "priority": "0.9", "change": "weekly"},
        {"url": "compress-pdf-to-100kb", "priority": "0.8", "change": "weekly"},
        {"url": "compress-pdf-to-200kb", "priority": "0.8", "change": "weekly"},
        {"url": "compress-pdf-to-500kb", "priority": "0.8", "change": "weekly"},
        {"url": "pan-card-photo-signature-resize", "priority": "0.9", "change": "weekly"},
        {"url": "thumb-impression-resize", "priority": "0.8", "change": "weekly"},
        {"url": "handwritten-declaration-resize", "priority": "0.8", "change": "weekly"},
        {"url": "photo-background-white", "priority": "0.8", "change": "weekly"},
        {"url": "crop-image", "priority": "0.8", "change": "weekly"},
        {"url": "resize-image-pixels", "priority": "0.8", "change": "weekly"},
        {"url": "remove-pdf-pages", "priority": "0.8", "change": "weekly"},
        {"url": "add-page-numbers-pdf", "priority": "0.8", "change": "weekly"},
        {"url": "image-to-text", "priority": "0.8", "change": "weekly"},
        {"url": "compress-video", "priority": "0.9", "change": "weekly"},
        {"url": "trim-video", "priority": "0.9", "change": "weekly"},
        {"url": "mp4-to-mp3", "priority": "0.9", "change": "weekly"},
        {"url": "video-to-gif", "priority": "0.9", "change": "weekly"},
        {"url": "resize-video", "priority": "0.9", "change": "weekly"},
        {"url": "mute-video", "priority": "0.9", "change": "weekly"},
        {"url": "video-speed", "priority": "0.9", "change": "weekly"},
        {"url": "merge-videos", "priority": "0.9", "change": "weekly"},
        {"url": "add-text-to-video", "priority": "0.9", "change": "weekly"},
        {"url": "blur-video-to-hd", "priority": "0.9", "change": "weekly"},
        {"url": "clean-video", "priority": "0.9", "change": "weekly"},
        {"url": "id-card-front-back", "priority": "0.9", "change": "weekly"},
        {"url": "upsc-triple-signature", "priority": "0.9", "change": "weekly"},
        {"url": "exam-age-eligibility-calculator", "priority": "0.9", "change": "weekly"},
        {"url": "cgpa-percentage-calculator", "priority": "0.9", "change": "weekly"},
        {"url": "rent-receipt-generator", "priority": "0.9", "change": "weekly"},
        {"url": "gst-invoice-generator", "priority": "0.9", "change": "weekly"},
        {"url": "upi-qr-code-generator", "priority": "0.9", "change": "weekly"},
        {"url": "document-scan-enhance", "priority": "0.9", "change": "weekly"},
        {"url": "read-pdf-aloud", "priority": "0.9", "change": "weekly"},
        {"url": "creator-image-sizes", "priority": "0.9", "change": "weekly"},
        {"url": "resume", "priority": "0.9", "change": "weekly"},
        {"url": "ats-resume-checker", "priority": "0.9", "change": "weekly"},
        {"url": "cover-letter-generator", "priority": "0.8", "change": "weekly"},
        {"url": "resignation-letter-generator", "priority": "0.8", "change": "weekly"},
        {"url": "resume-photo-resize", "priority": "0.8", "change": "weekly"},
        {"url": "jpeg-to-jpg", "priority": "0.8", "change": "weekly"},
        {"url": "png-to-jpg", "priority": "0.8", "change": "weekly"},
        {"url": "jpg-to-png", "priority": "0.8", "change": "weekly"},
        {"url": "webp-to-jpg", "priority": "0.8", "change": "weekly"},
        {"url": "jpg-to-webp", "priority": "0.8", "change": "weekly"},
        {"url": "png-to-webp", "priority": "0.8", "change": "weekly"},
        {"url": "webp-to-png", "priority": "0.8", "change": "weekly"},
        {"url": "bmp-to-jpg", "priority": "0.8", "change": "weekly"},
        {"url": "guides", "priority": "0.8", "change": "weekly"},
        {"url": "guides/resume-builder-templates-guide", "priority": "0.7", "change": "monthly"},
        {"url": "guides/ats-resume-checker-guide", "priority": "0.7", "change": "monthly"},
        {"url": "guides/cover-letter-and-resignation-guide", "priority": "0.7", "change": "monthly"},
        {"url": "guides/compress-photo-to-20kb-50kb", "priority": "0.7", "change": "monthly"},
        {"url": "guides/passport-photo-size-india", "priority": "0.7", "change": "monthly"},
        {"url": "guides/signature-resize-for-forms", "priority": "0.7", "change": "monthly"},
        {"url": "guides/compress-pdf-for-online-application", "priority": "0.7", "change": "monthly"},
        {"url": "guides/merge-pdf-documents", "priority": "0.7", "change": "monthly"},
        {"url": "guides/edit-pdf-online-free-guide", "priority": "0.7", "change": "monthly"},
        {"url": "guides/jpg-to-pdf-on-mobile", "priority": "0.7", "change": "monthly"},
        {"url": "guides/pdf-to-word-and-word-to-pdf", "priority": "0.7", "change": "monthly"},
        {"url": "guides/image-size-pixels-vs-kb", "priority": "0.7", "change": "monthly"},
        {"url": "guides/protect-pdf-with-password-safety", "priority": "0.7", "change": "monthly"},
        {"url": "guides/compress-video-for-whatsapp", "priority": "0.7", "change": "monthly"},
        {"url": "guides/mp4-to-mp3-online", "priority": "0.7", "change": "monthly"},
        {"url": "guides/blur-video-to-hd", "priority": "0.7", "change": "monthly"},
        {"url": "guides/ssc-photo-with-name-and-date-guide", "priority": "0.7", "change": "monthly"},
        {"url": "guides/compress-image-to-20kb-for-ssc", "priority": "0.7", "change": "monthly"},
        {"url": "guides/signature-size-for-bank-exams", "priority": "0.7", "change": "monthly"},
        {"url": "guides/id-card-front-back-one-page", "priority": "0.7", "change": "monthly"},
        {"url": "guides/upsc-triple-signature-how-to-make", "priority": "0.7", "change": "monthly"},
        {"url": "guides/exam-age-eligibility-cut-off-date", "priority": "0.7", "change": "monthly"},
        {"url": "guides/cgpa-to-percentage-formula", "priority": "0.7", "change": "monthly"},
        {"url": "guides/rent-receipt-for-hra", "priority": "0.7", "change": "monthly"},
        {"url": "guides/gst-invoice-format-india", "priority": "0.7", "change": "monthly"},
        {"url": "guides/upi-qr-code-for-shop", "priority": "0.7", "change": "monthly"},
        {"url": "guides/document-scan-enhance-photo-to-pdf", "priority": "0.7", "change": "monthly"},
        {"url": "guides/read-pdf-aloud-text-to-speech", "priority": "0.7", "change": "monthly"},
        {"url": "guides/creator-image-sizes-youtube-instagram", "priority": "0.7", "change": "monthly"},
        {"url": "guides/ssc-form-photo-signature-guide-hindi", "priority": "0.8", "change": "monthly"},
        {"url": "guides/bank-form-photo-signature-declaration-guide-hindi", "priority": "0.8", "change": "monthly"},
        {"url": "guides/railway-form-photo-signature-guide-hindi", "priority": "0.8", "change": "monthly"},
        {"url": "guides/jpeg-vs-jpg-difference", "priority": "0.7", "change": "monthly"},
        {"url": "guides/png-to-jpg-vs-jpg-to-png", "priority": "0.7", "change": "monthly"},
        {"url": "guides/webp-to-jpg-png-guide", "priority": "0.7", "change": "monthly"},
        {"url": "guides/bmp-to-jpg-and-image-format-guide", "priority": "0.7", "change": "monthly"},
        {"url": "app", "priority": "0.7", "change": "monthly"},
        {"url": "about", "priority": "0.5", "change": "monthly"},
        {"url": "faq", "priority": "0.6", "change": "monthly"},
        {"url": "privacy-policy", "priority": "0.5", "change": "monthly"},
        {"url": "terms-of-service", "priority": "0.5", "change": "monthly"},
        {"url": "contact", "priority": "0.5", "change": "monthly"}
    ]
    xml_content = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">\n'
    for page in pages:
        loc = f"https://www.likepdf.in/{page['url']}" if page['url'] else "https://www.likepdf.in/"
        xml_content += f'  <url>\n    <loc>{loc}</loc>\n    <lastmod>{today}</lastmod>\n    <changefreq>{page["change"]}</changefreq>\n    <priority>{page["priority"]}</priority>\n  </url>\n'
    xml_content += sitemap_lang_urls(['/', '/merge-pdf', '/compress-pdf', '/compress-image-to-20kb', '/passport-photo', '/signature-resize', '/jpg-to-pdf', '/pdf-to-word', '/edit-pdf', '/compress-image-to-kb'])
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


LANDING_PAGES = [
    'compress-image-to-20kb', 'compress-image-to-50kb', 'compress-image-to-100kb', 'compress-image-to-200kb',
    'signature-resize-10-20kb', 'ssc-photo-with-name-and-date',
    'compress-pdf-to-100kb', 'compress-pdf-to-200kb', 'compress-pdf-to-500kb',
    'pan-card-photo-signature-resize',
    'thumb-impression-resize', 'handwritten-declaration-resize', 'photo-background-white', 'crop-image', 'resize-image-pixels', 'remove-pdf-pages', 'add-page-numbers-pdf', 'image-to-text',
    'id-card-front-back', 'upsc-triple-signature', 'exam-age-eligibility-calculator',
    'cgpa-percentage-calculator', 'rent-receipt-generator', 'gst-invoice-generator',
    'upi-qr-code-generator', 'document-scan-enhance', 'read-pdf-aloud', 'creator-image-sizes',
    'compress-video', 'trim-video', 'mp4-to-mp3', 'video-to-gif', 'resize-video', 'mute-video', 'video-speed', 'merge-videos', 'add-text-to-video', 'blur-video-to-hd', 'clean-video',
    'jpeg-to-jpg', 'png-to-jpg', 'jpg-to-png', 'webp-to-jpg', 'jpg-to-webp', 'png-to-webp', 'webp-to-png', 'bmp-to-jpg',
    'resume', 'ats-resume-checker', 'cover-letter-generator',
    'resignation-letter-generator', 'resume-photo-resize',
]

@app.route('/<slug>')
def landing_page(slug):
    if slug not in LANDING_PAGES:
        return safe_render('404.html'), 404
    return safe_render(slug.replace('-', '_') + '.html')

GUIDE_SLUGS = [
    'compress-photo-to-20kb-50kb', 'passport-photo-size-india',
    'signature-resize-for-forms', 'compress-pdf-for-online-application',
    'merge-pdf-documents', 'edit-pdf-online-free-guide', 'jpg-to-pdf-on-mobile',
    'pdf-to-word-and-word-to-pdf', 'image-size-pixels-vs-kb',
    'protect-pdf-with-password-safety',
    'compress-video-for-whatsapp', 'mp4-to-mp3-online', 'blur-video-to-hd',
    'ssc-photo-with-name-and-date-guide', 'compress-image-to-20kb-for-ssc',
    'signature-size-for-bank-exams',
    'id-card-front-back-one-page', 'upsc-triple-signature-how-to-make', 'exam-age-eligibility-cut-off-date', 'cgpa-to-percentage-formula', 'rent-receipt-for-hra',
    'gst-invoice-format-india', 'upi-qr-code-for-shop', 'document-scan-enhance-photo-to-pdf', 'read-pdf-aloud-text-to-speech', 'creator-image-sizes-youtube-instagram',
    'resume-builder-templates-guide', 'ats-resume-checker-guide',
    'cover-letter-and-resignation-guide',
    'ssc-form-photo-signature-guide-hindi',
    'bank-form-photo-signature-declaration-guide-hindi',
    'railway-form-photo-signature-guide-hindi',
    'jpeg-vs-jpg-difference', 'png-to-jpg-vs-jpg-to-png',
    'webp-to-jpg-png-guide', 'bmp-to-jpg-and-image-format-guide',
]

@app.route('/guides')
def guides_page(): return safe_render('guides.html')

@app.route('/guides/<slug>')
def guide_page(slug):
    if slug not in GUIDE_SLUGS:
        return safe_render('404.html'), 404
    return safe_render('guide_' + slug.replace('-', '_') + '.html')

@app.route('/about')
def about_page(): return safe_render('about.html')

@app.route('/faq')
def faq_page(): return safe_render('faq.html')

@app.route('/app')
def app_page(): return safe_render('app.html')

@app.route('/sw.js')
def service_worker():
    resp = send_from_directory(os.path.join(app.root_path, 'static'), 'sw.js',
                               mimetype='application/javascript')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp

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
# 1. LIKEPDF STUDIO EDITOR: prepare / add page / apply
#    Original document-editor: edit existing text, text boxes, images,
#    signature, highlight, draw, shapes, whiteout, links, tables (client),
#    page add/duplicate/delete/rotate/reorder, find & replace (client).
# ===========================================================================

def _docx_to_pdf_bytes(fileobj):
    """Convert .docx to PDF bytes (content-faithful, not exact layout)."""
    from docx import Document as DocxDocument
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Spacer, ListFlowable, ListItem
    document = DocxDocument(fileobj)
    styles = getSampleStyleSheet()
    story = []
    def markup(p):
        parts = []
        for run in p.runs:
            t = _html.escape(run.text.replace('₹', 'Rs. '))
            if not t:
                continue
            if run.bold: t = f'<b>{t}</b>'
            if run.italic: t = f'<i>{t}</i>'
            if run.underline: t = f'<u>{t}</u>'
            parts.append(t)
        return ''.join(parts) or _html.escape(p.text.replace('₹', 'Rs. '))
    para_map = {pp._element: pp for pp in document.paragraphs}
    table_map = {t._element: t for t in document.tables}
    for child in document.element.body.iterchildren():
        if child in para_map:
            pp = para_map[child]
            style = (pp.style.name or '') if pp.style else ''
            m = markup(pp)
            if not m.strip():
                story.append(Spacer(1, 4 * mm)); continue
            if style.startswith('Heading 1') or style == 'Title':
                story.append(Paragraph(m, styles['Heading1']))
            elif style.startswith('Heading 2'):
                story.append(Paragraph(m, styles['Heading2']))
            elif style.startswith('Heading'):
                story.append(Paragraph(m, styles['Heading3']))
            elif 'List' in style or 'Bullet' in style:
                story.append(ListFlowable([ListItem(Paragraph(m, styles['BodyText']))],
                                           bulletType='bullet', leftIndent=12 * mm))
            else:
                story.append(Paragraph(m, styles['BodyText']))
                story.append(Spacer(1, 2 * mm))
        elif child in table_map:
            rows = [[Paragraph(_html.escape(c.text.strip().replace('₹', 'Rs. ')),
                                styles['BodyText']) for c in row.cells]
                    for row in table_map[child].rows]
            if rows:
                t = Table(rows, repeatRows=1)
                t.setStyle(TableStyle([('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
                                       ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
                story.append(t); story.append(Spacer(1, 4 * mm))
    if not story:
        raise ValueError('empty')
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm,
                      topMargin=18 * mm, bottomMargin=18 * mm).build(story)
    return buf.getvalue()

def _xlsx_to_pdf_bytes(fileobj):
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import Spacer
    wb = openpyxl.load_workbook(fileobj, data_only=True)
    story = []
    cell = ParagraphStyle('cell', fontSize=8, leading=10)
    for ws in wb.worksheets:
        rows = []
        for row in ws.iter_rows(values_only=True):
            vals = ['' if c is None else str(c) for c in row]
            if any(v.strip() for v in vals):
                rows.append(vals)
        if not rows:
            continue
        cols = max(len(r) for r in rows)
        rows = [r + [''] * (cols - len(r)) for r in rows]
        data = [[Paragraph(_html.escape(c), cell) for c in r] for r in rows]
        avail = landscape(A4)[0] - 72
        t = Table(data, colWidths=[avail / cols] * cols, repeatRows=1)
        t.setStyle(TableStyle([('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
                               ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
        story += [t, Spacer(1, 14)]
    if not story:
        raise ValueError('empty')
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=36, rightMargin=36,
                      topMargin=36, bottomMargin=36).build(story)
    return buf.getvalue()

def _pptx_to_pdf_bytes(fileobj):
    from pptx import Presentation
    from reportlab.lib.pagesizes import landscape as _ls, A4
    from reportlab.pdfgen import canvas as pdfcanvas
    prs = Presentation(fileobj)
    buf = io.BytesIO()
    w, h = _ls(A4)
    c = pdfcanvas.Canvas(buf, pagesize=(w, h))
    for slide in prs.slides:
        y = h - 60
        for shape in slide.shapes:
            if not shape.has_text_frame:
                continue
            for para in shape.text_frame.paragraphs:
                text = ''.join(run.text for run in para.runs).strip()
                if not text:
                    continue
                size = 20 if y > h - 110 else 13
                c.setFont('Helvetica-Bold' if size > 15 else 'Helvetica', size)
                for line in [text[i:i+95] for i in range(0, len(text), 95)]:
                    if y < 50:
                        c.showPage(); y = h - 60
                    c.drawString(50, y, line.encode('latin-1', 'replace').decode('latin-1'))
                    y -= size + 8
        c.showPage()
    c.save()
    return buf.getvalue()

def _image_to_pdf_bytes(fileobj):
    with _open_image(fileobj) as img:
        img = to_rgb(img)
        buf = io.BytesIO(); img.save(buf, format='JPEG', quality=92)
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        page.insert_image(fitz.Rect(36, 36, 559, 806), stream=buf.getvalue(),
                          keep_proportion=True)
        out = io.BytesIO(); doc.save(out); doc.close()
        return out.getvalue()

def _sample_bg_rgb(pix, bbox, zoom):
    """Dominant background colour around a text bbox, from rendered pixels.

    Samples rings just outside the bbox (1-7 pt away) so glyphs themselves
    are excluded; quantised majority wins, so table borders / neighbouring
    marks in the minority do not skew the result. White text on a navy
    header therefore reports navy, black text on paper reports white.
    Returns an (r, g, b) tuple of 0-1 floats.
    """
    try:
        w, h, n = pix.width, pix.height, pix.n
        samples = pix.samples
        if n < 3 or not samples:
            return (1.0, 1.0, 1.0)
        x0, y0, x1, y1 = [float(v) * zoom for v in bbox]
        counts = {}
        for dpt in (1.5, 3.0, 5.0, 7.0):
            d = dpt * zoom
            rx0, ry0, rx1, ry1 = x0 - d, y0 - d, x1 + d, y1 + d
            step = max(1.0, zoom * 1.5)
            pts = []
            x = rx0
            while x <= rx1:
                pts.append((x, ry0)); pts.append((x, ry1)); x += step
            y = ry0
            while y <= ry1:
                pts.append((rx0, y)); pts.append((rx1, y)); y += step
            for px, py in pts:
                ix, iy = int(px), int(py)
                if 0 <= ix < w and 0 <= iy < h:
                    off = (iy * w + ix) * n
                    r, g, b = samples[off], samples[off + 1], samples[off + 2]
                    key = (r >> 4, g >> 4, b >> 4)
                    agg = counts.setdefault(key, [0, 0, 0, 0])
                    agg[0] += 1; agg[1] += r; agg[2] += g; agg[3] += b
        if not counts:
            return (1.0, 1.0, 1.0)
        best = max(counts.values(), key=lambda a: a[0])
        return (best[1] / best[0] / 255.0, best[2] / best[0] / 255.0,
                best[3] / best[0] / 255.0)
    except Exception:
        return (1.0, 1.0, 1.0)

def _bg_hex(rgb):
    return '#%02x%02x%02x' % tuple(max(0, min(255, round(v * 255))) for v in rgb)

def _editor_pages_payload(doc):
    pages = []
    for i in range(len(doc)):
        page = doc[i]
        zoom = 1.6 if max(page.rect.width, page.rect.height) > 700 else 2.0
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom),
                              colorspace=fitz.csRGB, alpha=False)
        blocks = []
        if is_scanned_page(page):
            blocks = run_ocr_on_page(page)
            for b in blocks:
                b.update({'bold': False, 'italic': False, 'font_family': 'sans',
                          'color_hex': '#000000',
                          'bg_hex': _bg_hex(_sample_bg_rgb(pix, b['bbox'], zoom))})
        else:
            # Group spans into lines, then lines into paragraphs. Editing a
            # whole paragraph (not one line-fragment) keeps an added/edited
            # sentence in sequence: it wraps inside the paragraph column
            # instead of overflowing over the lines below it.
            raw_lines = []
            for block in page.get_text('dict').get('blocks', []):
                if block.get('type') != 0:
                    continue
                for line in block.get('lines', []):
                    spans = [sp for sp in line.get('spans', [])
                             if sp.get('text', '').strip()]
                    if not spans:
                        continue
                    text = ''.join(sp['text'] for sp in spans)
                    text = text.replace('\u200b', '').strip()
                    if not text:
                        continue
                    dom = max(spans, key=lambda sp: len(sp['text'].strip()))
                    raw_lines.append({
                        'text': text,
                        'bbox': [min(sp['bbox'][0] for sp in spans),
                                 min(sp['bbox'][1] for sp in spans),
                                 max(sp['bbox'][2] for sp in spans),
                                 max(sp['bbox'][3] for sp in spans)],
                        'size': dom['size'], 'span': dom,
                        'block_no': block.get('number', 0),
                    })
            raw_lines.sort(key=lambda l: (round(l['bbox'][1] / 4), l['bbox'][0]))
            groups = []
            for ln in raw_lines:
                placed = False
                for g in reversed(groups[-4:]):
                    last = g['lines'][-1]
                    gap = ln['bbox'][1] - last['bbox'][3]
                    same_col = abs(ln['bbox'][0] - g['lines'][0]['bbox'][0]) < 42
                    # continuation lines of a bullet indent past the bullet
                    bullet_cont = (g['lines'][0]['text'][:1] in '●•-*'
                                   and abs(ln['bbox'][0] - last['bbox'][0]) < 6)
                    if (ln['block_no'] == last['block_no']
                            and -2 <= gap <= max(6.0, ln['size'] * 0.9)
                            and abs(ln['size'] - g['size']) <= 1.6
                            and (same_col or bullet_cont)):
                        g['lines'].append(ln); placed = True; break
                if not placed:
                    groups.append({'lines': [ln], 'size': ln['size']})
            # merge a lone bullet glyph into the paragraph after it
            merged = []
            for g in groups:
                if (merged and len(g['lines']) >= 1
                        and len(merged[-1]['lines']) == 1
                        and merged[-1]['lines'][0]['text'] in '●•-*'
                        and abs(g['lines'][0]['bbox'][1]
                                - merged[-1]['lines'][0]['bbox'][1]) < 8):
                    g['lines'] = merged.pop()['lines'] + g['lines']
                merged.append(g)
            groups = merged
            for g in groups:
                lines = g['lines']
                dom = max((l['span'] for l in lines),
                          key=lambda sp: len(sp['text'].strip()))
                flags = dom.get('flags', 0)
                fname = (dom.get('font') or '').lower()
                col = dom.get('color', 0)
                bbox = [min(l['bbox'][0] for l in lines),
                        min(l['bbox'][1] for l in lines),
                        max(l['bbox'][2] for l in lines),
                        max(l['bbox'][3] for l in lines)]
                pitches = [lines[i+1]['bbox'][1] - lines[i]['bbox'][1]
                           for i in range(len(lines) - 1)]
                pitch = sorted(pitches)[len(pitches)//2] if pitches else g['size'] * 1.3
                text = ' '.join(l['text'] for l in lines)
                text = re.sub(r'\s+', ' ', text).strip()
                blocks.append({
                    'block_id': uuid.uuid4().hex[:12],
                    'text': text,
                    'bbox': [round(v, 2) for v in bbox],
                    'font_size': round(g['size'], 2),
                    'line_height': round(max(1.05, min(1.8, pitch / max(g['size'], 1))), 3),
                    'font': dom.get('font', 'Sans'),
                    'font_family': ('mono' if flags & 8 or 'courier' in fname
                                    else 'serif' if flags & 4 or 'times' in fname
                                    or 'georgia' in fname else 'sans'),
                    'bold': bool(flags & 16 or 'bold' in fname),
                    'italic': bool(flags & 2 or 'italic' in fname or 'oblique' in fname),
                    'color': col,
                    'color_hex': '#%02x%02x%02x' % ((col >> 16) & 255,
                                                    (col >> 8) & 255, col & 255),
                    'bg_hex': _bg_hex(_sample_bg_rgb(pix, bbox, zoom)),
                })
        pages.append({'page_number': i, 'source_index': i,
                      'width': round(page.rect.width, 2),
                      'height': round(page.rect.height, 2),
                      'rotation': page.rotation,
                      'image_base64': base64.b64encode(pix.tobytes('jpeg')).decode(),
                      'text_blocks': blocks})
    return pages

@app.route('/api/pdf/prepare-edit', methods=['POST'])
def prepare_edit():
    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({'error': 'Please choose a file first.'}), 400
    ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
    if ext not in ('pdf', 'docx', 'xlsx', 'pptx', 'jpg', 'jpeg', 'png', 'webp'):
        return jsonify({'error': 'Please upload a PDF, Word (.docx), Excel (.xlsx), '
                                 'PowerPoint (.pptx) or image file.'}), 400
    session_id = uuid.uuid4().hex
    session_dir = os.path.join(BASE_TEMP_DIR, session_id)
    os.makedirs(session_dir, exist_ok=True)
    pdf_path = os.path.join(session_dir, 'working_document.pdf')
    try:
        raw = file.read()
        if ext == 'pdf':
            pdf_bytes = raw
        elif ext == 'docx':
            pdf_bytes = _docx_to_pdf_bytes(io.BytesIO(raw))
        elif ext == 'xlsx':
            pdf_bytes = _xlsx_to_pdf_bytes(io.BytesIO(raw))
        elif ext == 'pptx':
            pdf_bytes = _pptx_to_pdf_bytes(io.BytesIO(raw))
        else:
            pdf_bytes = _image_to_pdf_bytes(io.BytesIO(raw))
        with open(pdf_path, 'wb') as fh:
            fh.write(pdf_bytes)
        doc = fitz.open(pdf_path)
        if doc.needs_pass:
            pw = request.form.get('password', '')
            if not pw or not doc.authenticate(pw):
                doc.close(); shutil.rmtree(session_dir, ignore_errors=True)
                return jsonify({'error': 'This PDF is password-protected. Enter its '
                                         'password to open it in the editor.',
                                'needs_password': True}), 401
            doc.save(os.path.join(session_dir, 'unlocked.pdf'))
            doc.close()
            shutil.move(os.path.join(session_dir, 'unlocked.pdf'), pdf_path)
            doc = fitz.open(pdf_path)
        if len(doc) == 0:
            raise ValueError('no pages')
        if len(doc) > 100:
            doc.close(); shutil.rmtree(session_dir, ignore_errors=True)
            return jsonify({'error': 'This document has more than 100 pages. '
                                     'Please split it first, then edit.'}), 400
        pages = _editor_pages_payload(doc)
        doc.close()
        return jsonify({'session_id': session_id, 'page_count': len(pages),
                        'filename': secure_filename(file.filename), 'pages': pages})
    except Exception as e:
        shutil.rmtree(session_dir, ignore_errors=True)
        app.logger.warning(f'prepare-edit failed: {e}')
        return jsonify({'error': 'Could not open this file in the editor. Check it is '
                                 'a valid PDF/Word/Excel/PowerPoint/image file.'}), 400

@app.route('/api/pdf/add-page', methods=['POST'])
def add_new_page():
    # Kept for compatibility; the new editor adds pages client-side.
    data = request.get_json(silent=True) or {}
    session_id = re.sub(r'[^a-f0-9]', '', str(data.get('session_id', '')))
    pdf_path = os.path.join(BASE_TEMP_DIR, session_id, 'working_document.pdf')
    if not session_id or not os.path.exists(pdf_path):
        return jsonify({'error': 'Session expired. Please re-upload your document.'}), 404
    doc = fitz.open(pdf_path)
    page = doc.new_page(width=595, height=842)
    pix = page.get_pixmap(matrix=fitz.Matrix(1.6, 1.6))
    payload = {'page_number': len(doc) - 1, 'source_index': len(doc) - 1,
               'width': 595, 'height': 842, 'rotation': 0,
               'image_base64': base64.b64encode(pix.tobytes('jpeg')).decode(),
               'text_blocks': []}
    doc.save(pdf_path, incremental=True, encryption=fitz.PDF_ENCRYPT_KEEP)
    doc.close()
    return jsonify({'success': True, 'page': payload})

def _parse_color(col, default=(0, 0, 0)):
    if isinstance(col, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', col or ''):
        return tuple(int(col[i:i+2], 16) / 255.0 for i in (1, 3, 5))
    if isinstance(col, int):
        return (((col >> 16) & 255) / 255.0, ((col >> 8) & 255) / 255.0,
                (col & 255) / 255.0)
    return default

def _font_name(family, bold, italic):
    table = {
        'sans': ('helv', 'hebo', 'heit', 'hebi'),
        'serif': ('tiro', 'tibo', 'tiit', 'tibi'),
        'mono': ('cour', 'cobo', 'coit', 'cobi'),
    }
    fonts = table.get(str(family or 'sans').lower(), table['sans'])
    return fonts[(2 if italic else 0) + (1 if bold else 0)]

def _draw_text_item(page, item):
    text = str(item.get('text', ''))
    if not text.strip():
        return
    x, y = float(item.get('x', 50)), float(item.get('y', 50))
    w = max(20.0, float(item.get('w', 300)))
    h = max(14.0, float(item.get('h', 60)))
    size = max(5.0, min(96.0, float(item.get('font_size', 12))))
    color = _parse_color(item.get('color', '#000000'))
    fontname = _font_name(item.get('font_family'), item.get('bold'), item.get('italic'))
    align = {'left': 0, 'center': 1, 'right': 2}.get(str(item.get('align', 'left')), 0)
    # Optional background / highlight behind the text box
    if item.get('bg'):
        shape = page.new_shape()
        shape.draw_rect(fitz.Rect(x, y, x + w, y + h))
        shape.finish(color=None, fill=_parse_color(item['bg'], (1, 1, 0)),
                     fill_opacity=float(item.get('bg_opacity', 0.45)))
        shape.commit()
    lh = float(item.get('line_height', 1.25) or 1.25)
    # Estimate wrapped line count so the box flows downward in sequence at
    # the original font size instead of shrinking text or clipping it.
    def _lines_at(sz):
        n = 0
        for para in text.split('\n'):
            words, cur = para.split(), ''
            if not words:
                n += 1; continue
            for wd in words:
                t = (cur + ' ' + wd).strip()
                if fitz.get_text_length(t, fontname=fontname, fontsize=sz) <= w - 4 or not cur:
                    cur = t
                else:
                    n += 1; cur = wd
            n += 1
        return max(1, n)
    need_h = _lines_at(size) * size * lh + size * 0.6
    rect = fitz.Rect(x, y, x + w, y + max(h, need_h) + size)
    s = size
    rc = page.insert_textbox(rect, text, fontsize=s, fontname=fontname,
                             color=color, align=align, lineheight=lh)
    while rc < 0 and s > 6:  # only shrink if it truly cannot fit the page
        s -= 0.5
        rect = fitz.Rect(x, y, x + w, page.rect.height - 18)
        rc = page.insert_textbox(rect, text, fontsize=s, fontname=fontname,
                                 color=color, align=align, lineheight=lh)
    if item.get('underline') or item.get('strike'):
        lines = text.split('\n')
        shape = page.new_shape()
        for i, line in enumerate(lines):
            tw = fitz.get_text_length(line, fontname=fontname, fontsize=s)
            lx = x + (w - tw) / 2 if align == 1 else x + w - tw if align == 2 else x
            ly = y + s * (1.05 if item.get('underline') else 0.62) + i * s * 1.25
            shape.draw_line(fitz.Point(lx, ly), fitz.Point(lx + tw, ly))
        shape.finish(color=color, width=max(0.6, s / 14))
        shape.commit()
    if item.get('link'):
        url = str(item['link']).strip()
        if url and not url.startswith(('http://', 'https://', 'mailto:')):
            url = 'https://' + url
        page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(x, y, x + w, y + h),
                          'uri': url})

@app.route('/api/pdf/apply-edit', methods=['POST'])
def apply_edit():
    data = request.get_json(silent=True) or {}
    session_id = re.sub(r'[^a-f0-9]', '', str(data.get('session_id', '')))
    session_dir = os.path.join(BASE_TEMP_DIR, session_id)
    pdf_path = os.path.join(session_dir, 'working_document.pdf')
    if not session_id or not os.path.exists(pdf_path):
        return jsonify({'error': 'Session expired. Please re-upload your document '
                                 'and apply your edits again.'}), 404
    try:
        src = fitz.open(pdf_path)
        # Build output in the client's page order (supports add blank /
        # duplicate / delete / reorder / rotate). Default: original order.
        order = data.get('page_order')
        if not isinstance(order, list) or not order:
            order = [{'source_index': i} for i in range(len(src))]
        doc = fitz.open()
        for entry in order[:120]:
            if not isinstance(entry, dict):
                continue
            if entry.get('blank'):
                doc.new_page(width=float(entry.get('width', 595)),
                             height=float(entry.get('height', 842)))
            else:
                idx = int(entry.get('source_index', 0))
                if 0 <= idx < len(src):
                    doc.insert_pdf(src, from_page=idx, to_page=idx)
                    rot = int(entry.get('rotation', 0)) % 360
                    if rot:
                        doc[-1].set_rotation((doc[-1].rotation + rot) % 360)
        src.close()
        if len(doc) == 0:
            return jsonify({'error': 'The document has no pages left.'}), 400

        edits = data.get('edits', []) or []
        # 1) Redact original text that was edited or deleted (exact bbox only).
        #    Fill = the background colour behind the text (client-detected
        #    bg_color/bg_hex, user override, or sampled here from the page),
        #    never a hardcoded white box on coloured headers/bands.
        _page_pix = {}
        for edit in edits:
            pi = int(edit.get('page_number', 0))
            bbox = edit.get('bbox')
            if bbox and 0 <= pi < len(doc):
                rect = fitz.Rect(float(bbox[0]) - 0.5, float(bbox[1]) - 0.5,
                                 float(bbox[2]) + 0.5, float(bbox[3]) + 0.5)
                fill = None
                for key in ('bg_color', 'bg_hex', 'bg'):
                    val = edit.get(key)
                    if isinstance(val, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', val):
                        fill = _parse_color(val)
                        break
                if fill is None:
                    if pi not in _page_pix:
                        _z = 2.0
                        _page_pix[pi] = (doc[pi].get_pixmap(
                            matrix=fitz.Matrix(_z, _z),
                            colorspace=fitz.csRGB, alpha=False), _z)
                    _pix, _z = _page_pix[pi]
                    fill = _sample_bg_rgb(_pix, bbox, _z)
                doc[pi].add_redact_annot(rect, fill=fill)
        for page in doc:
            if list(page.annots(types=[fitz.PDF_ANNOT_REDACT]) or []):
                page.apply_redactions()
        # 2) Replacement text (empty new_text = deleted, already redacted)
        for edit in edits:
            pi = int(edit.get('page_number', 0))
            if not (0 <= pi < len(doc)) or not str(edit.get('new_text', '')).strip():
                continue
            bbox = edit['bbox']
            _draw_text_item(doc[pi], {
                'x': float(bbox[0]), 'y': float(bbox[1]),
                'w': max(float(bbox[2]) - float(bbox[0]), 40),
                'h': max(float(bbox[3]) - float(bbox[1]),
                         float(edit.get('height', 0) or 0), 14),
                'line_height': edit.get('line_height', 1.3),
                'text': edit['new_text'],
                'font_size': edit.get('font_size', 11),
                'font_family': edit.get('font_family', 'sans'),
                'bold': edit.get('bold'), 'italic': edit.get('italic'),
                'underline': edit.get('underline'), 'strike': edit.get('strike'),
                'color': edit.get('color', '#000000'),
                'align': edit.get('align', 'left'),
            })
        # 3) Unified items + legacy payloads
        items = list(data.get('items', []) or [])
        for t in data.get('new_texts', []) or []:
            items.append({'type': 'text', 'page_number': t.get('page_number', 0),
                          'x': t.get('x', 50), 'y': t.get('y', 50), 'w': 320, 'h': 60,
                          'text': t.get('text', ''), 'font_size': t.get('font_size', 12),
                          'color': t.get('color', '#000000')})
        for m in (data.get('images', []) or []) + (data.get('signatures', []) or []):
            b = m.get('bbox') or [50, 50, 170, 170]
            items.append({'type': 'image', 'page_number': m.get('page_number', 0),
                          'x': b[0], 'y': b[1], 'w': b[2] - b[0], 'h': b[3] - b[1],
                          'image_base64': m.get('image_base64', '')})
        for item in items:
            pi = int(item.get('page_number', 0))
            if not (0 <= pi < len(doc)):
                continue
            page = doc[pi]
            x, y = float(item.get('x', 50)), float(item.get('y', 50))
            w = max(4.0, float(item.get('w', 120)))
            h = max(4.0, float(item.get('h', 60)))
            kind = str(item.get('type', 'text'))
            color = _parse_color(item.get('color', '#0b3b5e'))
            if kind == 'text':
                _draw_text_item(page, item)
            elif kind == 'image':
                b64 = str(item.get('image_base64', ''))
                if ',' in b64:
                    b64 = b64.split(',', 1)[1]
                if b64:
                    page.insert_image(fitz.Rect(x, y, x + w, y + h),
                                      stream=base64.b64decode(b64),
                                      keep_proportion=False)
            elif kind in ('highlight', 'whiteout', 'rect', 'ellipse'):
                shape = page.new_shape()
                rect = fitz.Rect(x, y, x + w, y + h)
                if kind == 'ellipse':
                    shape.draw_oval(rect)
                else:
                    shape.draw_rect(rect)
                if kind == 'highlight':
                    shape.finish(color=None, fill=_parse_color(item.get('color', '#ffd166')),
                                 fill_opacity=0.45)
                elif kind == 'whiteout':
                    # Erase cover colour: explicit fill (auto-matched or
                    # user-picked background) else white for plain paper.
                    shape.finish(color=None,
                                 fill=_parse_color(item.get('fill'), (1, 1, 1)))
                else:
                    shape.finish(color=color,
                                 fill=_parse_color(item['fill']) if item.get('fill') else None,
                                 width=float(item.get('stroke_width', 1.6)))
                shape.commit()
            elif kind == 'line':
                shape = page.new_shape()
                shape.draw_line(fitz.Point(x, y), fitz.Point(x + w, y + h))
                shape.finish(color=color, width=float(item.get('stroke_width', 1.6)))
                shape.commit()
            elif kind == 'draw':
                pts = item.get('points') or []
                if len(pts) > 1:
                    shape = page.new_shape()
                    shape.draw_polyline([fitz.Point(float(px), float(py)) for px, py in pts])
                    shape.finish(color=color, width=float(item.get('stroke_width', 2)),
                                 closePath=False)
                    shape.commit()
        title = secure_filename(str(data.get('title', 'edited_document'))) or 'edited_document'
        doc.set_metadata({'title': title.replace('_', ' '), 'producer': 'LikePDF Studio'})
        out_path = os.path.join(session_dir, 'final_edited_document.pdf')
        doc.save(out_path, garbage=4, deflate=True)
        doc.close()
        # Session stays alive so the user can keep editing / download again.
        return send_file(out_path, as_attachment=True,
                         download_name=f'{title}.pdf', mimetype='application/pdf')
    except Exception as e:
        app.logger.warning(f'apply-edit failed: {e}')
        return jsonify({'error': 'Could not create the edited PDF. Please try again.'}), 500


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
        return jsonify({"error": "Could not process this image. Try JPG, PNG or WEBP."}), 400

@app.route('/api/unlock-pdf', methods=['POST'])
def api_unlock_pdf():
    file, err = require_file()
    if err: return err
    pw = request.form.get('password') or ''
    try:
        data = file.read()
        r = PdfReader(io.BytesIO(data))
        if r.is_encrypted and r.decrypt(pw) == 0:
            return jsonify({"error": "Wrong password. Please check the password and try again."}), 400
        w = PdfWriter()
        for p in r.pages: w.add_page(p)
        buf = io.BytesIO()
        w.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name='unlocked.pdf')
    except Exception:
        return jsonify({"error": "Could not unlock this PDF. Check the file and password."}), 400


@app.route('/api/protect-pdf', methods=['POST'])
def api_protect_pdf():
    file, err = require_file()
    if err: return err
    pw = request.form.get('password')
    if not pw:
        return jsonify({"error": "Please enter a password to protect the PDF."}), 400
    r, err = pdf_reader_or_error(file)
    if err: return err
    try:
        w = PdfWriter()
        for p in r.pages: w.add_page(p)
        w.encrypt(pw)
        buf = io.BytesIO()
        w.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name='protected.pdf')
    except Exception:
        return jsonify({"error": "Could not protect this PDF. Please try again."}), 400



def _clean_docx_layout(docx_path):
    """Post-clean a pdf2docx result so sentences stay in sequence.

    pdf2docx preserves page size, sections, tables and paragraph order, but
    leaves artefacts that scramble reading in Word: zero-width characters,
    tab stops inside bullet paragraphs (text jumps sideways), leading-space
    runs used for centring in the PDF (paragraph flips to right-aligned),
    and empty spacer paragraphs. Clean those; keep fonts/sizes/bold/colour.
    Honest limit: an editable DOCX reflows text, so 0% change vs the PDF
    is impossible - this is best-effort layout preservation.
    """
    try:
        from docx import Document as _Doc
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        doc = _Doc(docx_path)
        def clean_para(p):
            for run in p.runs:
                if run.text:
                    run.text = (run.text.replace('\u200b', '')
                                .replace('\t', ' '))
            # leading spaces were PDF centring, not content
            if p.runs and p.text[:1] == ' ' and p.alignment == WD_ALIGN_PARAGRAPH.RIGHT:
                first = p.runs[0]
                first.text = first.text.lstrip()
                if p.alignment == WD_ALIGN_PARAGRAPH.RIGHT:
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            pf = p.paragraph_format
            if pf.space_after is None:
                pf.space_after = pf.space_before
        for p in doc.paragraphs:
            clean_para(p)
        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    for p in cell.paragraphs:
                        clean_para(p)
        # drop runs of empty paragraphs that push content down the page
        empties = [p for p in doc.paragraphs if not p.text.strip()]
        for p in empties[2:]:
            el = p._element
            el.getparent().remove(el)
        doc.save(docx_path)
    except Exception:
        pass  # conversion already succeeded; cleaning is best-effort

@app.route('/api/pdf-to-word', methods=['POST'])
def api_pdf_to_word():
    file = request.files.get('pdf_file') or request.files.get('file')
    if not file or not file.filename:
        return jsonify({"error": "Please choose a PDF file first."}), 400
    uid = uuid.uuid4().hex
    pdf_path = os.path.join(UPLOAD_FOLDER, uid + '.pdf')
    docx_path = os.path.join(OUTPUT_FOLDER, uid + '.docx')
    file.save(pdf_path)
    try:
        cv = Converter(pdf_path)
        # Layout-faithful settings: keep sections/page size, detect tables
        # and columns, keep line breaks inside paragraphs in order.
        cv.convert(docx_path, start=0, end=None,
                   multi_processing=False)
        cv.close()
        _clean_docx_layout(docx_path)
        with open(docx_path, 'rb') as fh:
            data = io.BytesIO(fh.read())
        os.remove(docx_path)
        return send_file(data, as_attachment=True, download_name='converted.docx',
                         mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    except Exception:
        return jsonify({"error": "Could not convert this PDF to Word. It may be scanned, damaged or password-protected."}), 400
    finally:
        if os.path.exists(pdf_path): os.remove(pdf_path)


def _compress_pdf_bytes(data, max_dpi, quality):
    doc = fitz.open(stream=data, filetype='pdf')
    if doc.needs_pass:
        doc.close()
        raise ValueError('password')
    seen = set()
    for page in doc:
        for img in page.get_images(full=True):
            xref = img[0]
            if xref in seen:
                continue
            seen.add(xref)
            try:
                pix = fitz.Pixmap(doc, xref)
                if pix.width < 80 or pix.height < 80:
                    continue
                scale = min(1.0, (max_dpi * 8.27) / pix.width)
                if pix.n > 4:
                    pix = fitz.Pixmap(fitz.csRGB, pix)
                pil = Image.frombytes('RGB' if pix.n >= 3 else 'L',
                                      [pix.width, pix.height], pix.samples)
                if scale < 1.0:
                    pil = pil.resize((max(1, int(pix.width * scale)),
                                      max(1, int(pix.height * scale))),
                                     Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                pil.convert('RGB').save(buf, format='JPEG', quality=quality, optimize=True)
                doc.replace_image(xref, stream=buf.getvalue())
            except Exception:
                continue
    out = io.BytesIO()
    doc.save(out, garbage=4, deflate=True, deflate_images=True, clean=True)
    doc.close()
    return out.getvalue()

def _rasterize_pdf_bytes(data, dpi, quality):
    """Rebuild PDF from rendered pages (last resort for scanned PDFs)."""
    src = fitz.open(stream=data, filetype='pdf')
    if src.needs_pass:
        src.close()
        raise ValueError('password')
    out_doc = fitz.open()
    zoom = dpi / 72.0
    for page in src:
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
        img = Image.frombytes('RGB', [pix.width, pix.height], pix.samples)
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=quality, optimize=True)
        rect = page.rect
        new_page = out_doc.new_page(width=rect.width, height=rect.height)
        new_page.insert_image(rect, stream=buf.getvalue())
    out = io.BytesIO()
    out_doc.save(out, garbage=4, deflate=True)
    out_doc.close(); src.close()
    return out.getvalue()

@app.route('/api/compress-pdf', methods=['POST'])
def api_compress_pdf():
    file, err = require_file()
    if err: return err
    level = str(request.form.get('compression_level', '2'))
    settings = {'1': (200, 82), '2': (150, 68), '3': (110, 50)}
    target_kb = clamp_int(request.form.get('target_kb', 0), 0, 0, 50000)
    try:
        data = file.read()
        # Validate early for a friendly password/damaged message
        probe = fitz.open(stream=data, filetype='pdf')
        if probe.needs_pass:
            probe.close()
            return jsonify({"error": "This PDF is password-protected. Unlock it first, then compress."}), 400
        probe.close()
        if target_kb > 0:
            target = target_kb * 1024
            if len(data) <= target:
                result = data
            else:
                result = None
                for max_dpi, quality in [(200, 82), (150, 68), (110, 50), (90, 38), (72, 28)]:
                    cand = _compress_pdf_bytes(data, max_dpi, quality)
                    if result is None or len(cand) < len(result):
                        result = cand
                    if len(result) <= target:
                        break
                if len(result) > target:
                    for dpi, quality in [(150, 60), (110, 45), (90, 35), (72, 25), (60, 18)]:
                        try:
                            cand = _rasterize_pdf_bytes(data, dpi, quality)
                        except Exception:
                            break
                        if len(cand) < len(result):
                            result = cand
                        if len(result) <= target:
                            break
                if len(data) < len(result):
                    result = data
        else:
            max_dpi, quality = settings.get(level, settings['2'])
            result = _compress_pdf_bytes(data, max_dpi, quality)
            if len(result) >= len(data):
                result = data
        return send_file(io.BytesIO(result), mimetype='application/pdf',
                         as_attachment=True,
                         download_name=f"compressed_{secure_filename(file.filename) or 'document.pdf'}")
    except ValueError:
        return jsonify({"error": "This PDF is password-protected. Unlock it first, then compress."}), 400
    except Exception:
        return jsonify({"error": "Could not compress this PDF. It may be damaged or password-protected."}), 400


@app.route('/api/excel-to-pdf', methods=['POST'])
def api_excel_to_pdf():
    file, err = require_file()
    if err: return err
    try:
        wb = openpyxl.load_workbook(file, data_only=True)
    except Exception:
        return jsonify({"error": "Could not open this Excel file. Please upload a valid .xlsx file."}), 400
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.platypus import PageBreak, Spacer
        story = []
        title_style = ParagraphStyle('sheet', fontSize=13, leading=16, spaceAfter=8)
        cell_style = ParagraphStyle('cell', fontSize=8, leading=10)
        for ws in wb.worksheets:
            rows = []
            for row in ws.iter_rows(values_only=True):
                vals = ['' if c is None else (c.strftime('%d-%m-%Y') if hasattr(c, 'strftime') else str(c)) for c in row]
                if any(v.strip() for v in vals):
                    rows.append(vals)
            if not rows:
                continue
            cols = max(len(r) for r in rows)
            rows = [r + [''] * (cols - len(r)) for r in rows]
            if len(wb.worksheets) > 1:
                story.append(Paragraph(_html.escape(ws.title), title_style))
            data = [[Paragraph(_html.escape(c), cell_style) for c in r] for r in rows]
            avail = (landscape(A4)[0] if cols > 6 else A4[0]) - 72
            table = Table(data, colWidths=[avail / cols] * cols, repeatRows=1)
            table.setStyle(TableStyle([
                ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0b3b5e')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('LEFTPADDING', (0, 0), (-1, -1), 4), ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                ('TOPPADDING', (0, 0), (-1, -1), 3), ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ]))
            story.append(table)
            story.append(Spacer(1, 14))
        if not story:
            return jsonify({"error": "This Excel file appears to be empty."}), 400
        buf = io.BytesIO()
        wide = any(len(r) > 6 for ws in wb.worksheets for r in ws.iter_rows(values_only=True))
        doc = SimpleDocTemplate(buf, pagesize=landscape(A4) if wide else A4,
                                leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36)
        doc.build(story)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name="converted.pdf")
    except Exception:
        return jsonify({"error": "Could not convert this Excel file. Please check the sheet and try again."}), 400


@app.route('/api/jpg-to-pdf', methods=['POST'])
def api_jpg_to_pdf():
    uploaded_files = [f for f in request.files.getlist('files') if f and f.filename]
    if not uploaded_files:
        return jsonify({"error": "Please choose at least one image."}), 400
    if len(uploaded_files) > 50:
        return jsonify({"error": "Maximum 50 images at a time."}), 400
    try:
        doc = fitz.open()
        for f in uploaded_files:
            with _open_image(f) as img:
                img = to_rgb(img)
                buf = io.BytesIO()
                img.save(buf, format='JPEG', quality=92)
                # A4 page, image fitted with margins, aspect preserved
                page = doc.new_page(width=595, height=842)
                rect = fitz.Rect(36, 36, 595 - 36, 842 - 36)
                page.insert_image(rect, stream=buf.getvalue(), keep_proportion=True)
        out = io.BytesIO()
        doc.save(out, garbage=4, deflate=True)
        doc.close()
        out.seek(0)
        return send_file(out, as_attachment=True, download_name='images_combined.pdf',
                         mimetype='application/pdf')
    except Exception:
        return jsonify({"error": "Could not convert these images. Try JPG, PNG or WEBP files."}), 400


@app.route('/api/merge-pdf', methods=['POST'])
def api_merge_pdf():
    uploaded_files = [f for f in request.files.getlist('files') if f and f.filename]
    if len(uploaded_files) < 2:
        return jsonify({"error": "Please choose at least 2 PDF files to merge."}), 400
    writer = PdfWriter()
    try:
        for f in uploaded_files:
            reader, err = pdf_reader_or_error(f)
            if err: return err
            for p in reader.pages: writer.add_page(p)
        buf = io.BytesIO()
        writer.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name="merged.pdf")
    except Exception:
        return jsonify({"error": "Could not merge these PDFs. Check every file is a valid, unlocked PDF."}), 400


@app.route('/api/split-pdf', methods=['POST'])
def api_split_pdf():
    file, err = require_file()
    if err: return err
    ranges = request.form.get('page_ranges', '')
    reader, err = pdf_reader_or_error(file)
    if err: return err
    try:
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
    except Exception:
        return jsonify({"error": "Could not split this PDF. Check the page ranges and try again."}), 400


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
    except Exception as e: return jsonify({"error": "Could not process this image. Try JPG, PNG or WEBP."}), 400


@app.route('/api/full-hd-photo', methods=['POST'])
def api_full_hd_photo():
    file, err = require_file()
    if err: return err
    try:
        with _open_image(file) as img:
            img = to_rgb(img)
            w, h = img.size
            scale = min(2.0, 3840 / max(w, h)) if max(w, h) else 1
            hd_img = img.resize((max(1,int(w*scale)), max(1,int(h*scale))), Image.Resampling.LANCZOS)
            hd_img = ImageEnhance.Sharpness(hd_img).enhance(1.2)
            buf = io.BytesIO()
            hd_img.save(buf, format='JPEG', quality=95)
            buf.seek(0)
            return send_file(buf, mimetype='image/jpeg', as_attachment=True, download_name='hd.jpg')
    except Exception as e: return jsonify({"error": "Could not process this image. Try JPG, PNG or WEBP."}), 400


@app.route('/api/watermark-remover', methods=['POST'])
def api_watermark_remover():
    file, err = require_file()
    if err: return err
    reader, err = pdf_reader_or_error(file)
    if err: return err
    try:
        writer = PdfWriter()
        for page in reader.pages:
            if "/Annots" in page: del page["/Annots"]
            writer.add_page(page)
        buf = io.BytesIO()
        writer.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name='clean.pdf')
    except Exception:
        return jsonify({"error": "Could not process this PDF. It may be damaged or password-protected."}), 400


@app.route('/api/rotate-pdf', methods=['POST'])
def api_rotate_pdf():
    file, err = require_file()
    if err: return err
    angle = clamp_int(request.form.get('angle', 90), 90, -270, 270)
    if angle % 90 != 0: angle = 90
    r, err = pdf_reader_or_error(file)
    if err: return err
    try:
        w = PdfWriter()
        for p in r.pages: w.add_page(p.rotate(angle))
        buf = io.BytesIO()
        w.write(buf)
        buf.seek(0)
        return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name='rotated.pdf')
    except Exception:
        return jsonify({"error": "Could not rotate this PDF. Please try again."}), 400


@app.route('/api/resize-image', methods=['POST'])
def api_resize_image():
    file, err = require_file()
    if err: return err
    w = clamp_int(request.form.get('width', 0), 0, 0, 8000)
    h = clamp_int(request.form.get('height', 0), 0, 0, 8000)
    try:
        with _open_image(file) as img:
            src = to_rgb(img)
            if w and not h: h = max(1, round(src.height * w / src.width))
            if h and not w: w = max(1, round(src.width * h / src.height))
            res = src.resize((w or src.width, h or src.height), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            res.save(buf, format='JPEG', quality=95)
            buf.seek(0)
            return send_file(buf, mimetype='image/jpeg', as_attachment=True, download_name='resized.jpg')
    except Exception as e: return jsonify({"error": "Could not process this image. Try JPG, PNG or WEBP."}), 400


@app.route('/api/compress-image', methods=['POST'])
def api_compress_image():
    file, err = require_file()
    if err: return err
    q = clamp_int(request.form.get('quality', 80), 80, 10, 100)
    try:
        with _open_image(file) as img:
            buf = io.BytesIO()
            to_rgb(img).save(buf, format='JPEG', optimize=True, quality=q)
            buf.seek(0)
            return send_file(buf, mimetype='image/jpeg', as_attachment=True, download_name='compressed.jpg')
    except Exception as e: return jsonify({"error": "Could not process this image. Try JPG, PNG or WEBP."}), 400


@app.route('/api/convert-image', methods=['POST'])
def api_convert_image():
    file, err = require_file()
    if err: return err
    fmt = str(request.form.get('target_format', 'PNG')).upper()
    if fmt not in ('JPEG', 'JPG', 'PNG', 'WEBP', 'BMP'):
        return jsonify({"error": "Please choose JPG, PNG, WEBP or BMP."}), 400
    if fmt == 'JPG': fmt = 'JPEG'
    try:
        with _open_image(file) as img:
            if fmt in ('JPEG', 'BMP'): img = to_rgb(img)
            elif img.mode == 'P': img = img.convert('RGBA')
            buf = io.BytesIO()
            img.save(buf, format=fmt, quality=95) if fmt in ('JPEG','WEBP') else img.save(buf, format=fmt)
            buf.seek(0)
            return send_file(buf, mimetype='image/jpeg' if fmt=='JPEG' else f'image/{fmt.lower()}', as_attachment=True, download_name='converted.jpg' if fmt=='JPEG' else f'converted.{fmt.lower()}')
    except Exception as e: return jsonify({"error": "Could not process this image. Try JPG, PNG or WEBP."}), 400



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
    sizes = {'35x45': (413, 531), '2x2': (600, 600), '35x35': (413, 413), 'pan': (197, 276)}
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
    min_kb = clamp_int(request.form.get('min_kb', 0), 0, 0, 5000)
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
            if min_kb > 0:
                data = pad_jpeg_to_min_kb(data, min_kb)
        return send_file(io.BytesIO(data), mimetype='image/jpeg',
                         as_attachment=True, download_name='signature.jpg')
    except Exception:
        return jsonify({"error": "Could not read this image. Try JPG, PNG or WEBP."}), 400


def pad_jpeg_to_min_kb(data, min_kb):
    """Pad a JPEG with a COM segment so portals with a minimum KB accept it."""
    target = int(min_kb) * 1024
    if len(data) >= target or len(data) < 4 or data[:2] != b'\xff\xd8':
        return data
    need = target - len(data)
    # COM segment: FF FE + 2-byte length (includes length bytes, max 65533 payload)
    payload = b'LikePDF' + b' ' * max(0, need - 4 - 7)
    seg = b'\xff\xfe' + (len(payload) + 2).to_bytes(2, 'big') + payload
    return data[:2] + seg + data[2:]

@app.route('/api/ssc-photo-name-date', methods=['POST'])
def api_ssc_photo_name_date():
    file, err = require_file()
    if err: return err
    name = str(request.form.get('candidate_name', '')).strip().upper()[:60]
    raw_date = str(request.form.get('photo_date', '')).strip()
    if not name or not raw_date:
        return jsonify({"error": "Please enter your name and the date of photography."}), 400
    try:
        from datetime import datetime as _dt
        date_text = _dt.strptime(raw_date, '%Y-%m-%d').strftime('%d-%m-%Y')
    except Exception:
        date_text = raw_date[:20]
    try:
        from PIL import ImageDraw, ImageFont
        with _open_image(file) as img:
            img = to_rgb(img)
            # Photo area 413x413 + strip 413x118 = 413x531 (35x45mm @300dpi)
            w, h = img.size
            ratio = 413 / 413
            if w / h > ratio:
                new_w = int(h * ratio); x = (w - new_w) // 2
                img = img.crop((x, 0, x + new_w, h))
            else:
                new_h = int(w / ratio); y = max(0, int((h - new_h) * 0.25))
                img = img.crop((0, y, w, y + new_h))
            photo = img.resize((413, 413), Image.Resampling.LANCZOS)
            canvas = Image.new('RGB', (413, 531), (255, 255, 255))
            canvas.paste(photo, (0, 0))
            draw = ImageDraw.Draw(canvas)
            font_path = get_unicode_font_path()
            def fit_font(text, max_w, start=34):
                size = start
                while size > 12:
                    try:
                        f = ImageFont.truetype(font_path, size) if font_path else ImageFont.load_default()
                    except Exception:
                        f = ImageFont.load_default()
                    if draw.textlength(text, font=f) <= max_w:
                        return f
                    size -= 2
                return f
            f1 = fit_font(name, 393, 34)
            f2 = fit_font(date_text, 393, 30)
            draw.text((413/2, 413 + 34), name, fill=(0, 0, 0), font=f1, anchor='mm')
            draw.text((413/2, 413 + 82), date_text, fill=(0, 0, 0), font=f2, anchor='mm')
            data = compress_to_target_kb(canvas, 50)
            if len(data) < 20 * 1024:
                data = pad_jpeg_to_min_kb(data, 20)
        return send_file(io.BytesIO(data), mimetype='image/jpeg',
                         as_attachment=True, download_name='ssc-photo-name-date.jpg')
    except Exception:
        return jsonify({"error": "Could not read this image. Try JPG, PNG or WEBP."}), 400


@app.route('/api/resize-image-pixels', methods=['POST'])
def api_resize_image_pixels():
    file, err = require_file()
    if err: return err
    w = clamp_int(request.form.get('width', 413), 413, 10, 4000)
    h = clamp_int(request.form.get('height', 531), 531, 10, 4000)
    target_kb = clamp_int(request.form.get('target_kb', 0), 0, 0, 5000)
    fmt = str(request.form.get('format', 'jpg')).lower()
    try:
        with _open_image(file) as img:
            img = to_rgb(img).resize((w, h), Image.Resampling.LANCZOS)
            if fmt == 'png' and not target_kb:
                buf = io.BytesIO(); img.save(buf, format='PNG', optimize=True)
                return send_file(io.BytesIO(buf.getvalue()), mimetype='image/png',
                                 as_attachment=True, download_name=f'resized-{w}x{h}.png')
            data = compress_to_target_kb(img, target_kb) if target_kb else _jpeg_bytes(img, 92)
        return send_file(io.BytesIO(data), mimetype='image/jpeg',
                         as_attachment=True, download_name=f'resized-{w}x{h}.jpg')
    except Exception:
        return jsonify({"error": "Could not read this image. Try JPG, PNG or WEBP."}), 400

def _parse_pages(text, total):
    pages = set()
    for part in str(text).split(','):
        part = part.strip()
        if not part:
            continue
        if '-' in part:
            a, b = part.split('-', 1)
            a, b = int(a), int(b)
            if a > b:
                a, b = b, a
            pages.update(range(a, b + 1))
        else:
            pages.add(int(part))
    return sorted(p for p in pages if 1 <= p <= total)

@app.route('/api/remove-pdf-pages', methods=['POST'])
def api_remove_pdf_pages():
    file, err = require_file()
    if err: return err
    mode = str(request.form.get('mode', 'remove'))
    try:
        doc = fitz.open(stream=file.read(), filetype='pdf')
        if doc.needs_pass:
            doc.close()
            return jsonify({"error": "This PDF is password-protected. Unlock it first."}), 400
        total = len(doc)
        selected = _parse_pages(request.form.get('pages', ''), total)
        if not selected:
            doc.close()
            return jsonify({"error": f"Enter valid page numbers between 1 and {total}, e.g. 2, 5-7."}), 400
        keep = selected if mode == 'keep' else [p for p in range(1, total + 1) if p not in selected]
        if not keep:
            doc.close()
            return jsonify({"error": "That would remove every page. Keep at least one page."}), 400
        out_doc = fitz.open()
        for p in keep:
            out_doc.insert_pdf(doc, from_page=p - 1, to_page=p - 1)
        out = io.BytesIO(); out_doc.save(out, garbage=4, deflate=True)
        out_doc.close(); doc.close()
        return send_file(io.BytesIO(out.getvalue()), mimetype='application/pdf',
                         as_attachment=True, download_name='likepdf-pages.pdf')
    except ValueError:
        return jsonify({"error": "Enter page numbers like 2, 5-7."}), 400
    except Exception:
        return jsonify({"error": "Could not process this PDF. It may be damaged or password-protected."}), 400

@app.route('/api/add-page-numbers', methods=['POST'])
def api_add_page_numbers():
    file, err = require_file()
    if err: return err
    position = str(request.form.get('position', 'bottom-center'))
    fmt = str(request.form.get('format', 'page'))
    start = clamp_int(request.form.get('start', 1), 1, 0, 9999)
    try:
        doc = fitz.open(stream=file.read(), filetype='pdf')
        if doc.needs_pass:
            doc.close()
            return jsonify({"error": "This PDF is password-protected. Unlock it first."}), 400
        total = len(doc)
        for i, page in enumerate(doc):
            n = start + i
            label = f"Page {n} of {start + total - 1}" if fmt == 'of' else (str(n) if fmt == 'plain' else f"Page {n}")
            rect = page.rect
            tw = fitz.get_text_length(label, fontname='helv', fontsize=10)
            if position == 'bottom-right':
                x, y = rect.width - tw - 36, rect.height - 24
            elif position == 'top-right':
                x, y = rect.width - tw - 36, 36
            elif position == 'top-center':
                x, y = (rect.width - tw) / 2, 36
            else:
                x, y = (rect.width - tw) / 2, rect.height - 24
            page.insert_text((x, y), label, fontname='helv', fontsize=10, color=(0.2, 0.2, 0.2))
        out = io.BytesIO(); doc.save(out, garbage=4, deflate=True); doc.close()
        return send_file(io.BytesIO(out.getvalue()), mimetype='application/pdf',
                         as_attachment=True, download_name='likepdf-numbered.pdf')
    except Exception:
        return jsonify({"error": "Could not process this PDF. It may be damaged or password-protected."}), 400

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


# ===========================================================================
# VIDEO TOOLS (genuine ffmpeg processing; honest limits on every page)
# Limits: max 35 MB upload, max 120 seconds, max 1920px input dimension,
# output capped at 1280px (enhance up to 1080p for clips <= 60s).
# ===========================================================================
import tempfile as _tempfile

VIDEO_EXTENSIONS = {"mp4", "mov", "webm", "mkv", "m4v"}
VIDEO_MAX_SECONDS = 120

class VideoError(Exception):
    pass
_ffmpeg_exe_cache = None

def _ffmpeg_exe():
    global _ffmpeg_exe_cache
    if _ffmpeg_exe_cache:
        return _ffmpeg_exe_cache
    exe = None
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        exe = shutil.which('ffmpeg')
    _ffmpeg_exe_cache = exe
    return exe

def _video_font_path():
    bundled = os.path.join(app.root_path, 'static', 'fonts', 'DejaVuSans-Bold.ttf')
    if os.path.exists(bundled):
        return bundled
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(p):
            return p
    return None

def _probe_video(path):
    """Return dict(duration, width, height, has_audio) or None."""
    exe = _ffmpeg_exe()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, '-nostdin', '-hide_banner', '-i', path],
                           capture_output=True, text=True, timeout=30)
        text = r.stderr or ''
    except Exception:
        return None
    dur = None
    m = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', text)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    width = height = None
    vm = re.search(r'Stream #\d+:\d+.*?: Video:.*?(\d{2,5})x(\d{2,5})', text)
    if vm:
        width, height = int(vm.group(1)), int(vm.group(2))
    has_audio = bool(re.search(r'Stream #\d+:\d+.*?: Audio:', text))
    if dur is None or not width:
        return None
    return {"duration": dur, "width": width, "height": height, "has_audio": has_audio}

def _even(n):
    n = int(round(n))
    return max(2, n - (n % 2))

def _capped_dims(w, h, cap=1280):
    scale = min(1.0, cap / max(w, h))
    return _even(w * scale), _even(h * scale)

def _run_ffmpeg(args, timeout=100):
    exe = _ffmpeg_exe()
    if not exe:
        raise RuntimeError('ffmpeg unavailable')
    r = subprocess.run([exe, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y'] + args,
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        app.logger.warning('ffmpeg failed: %s', (r.stderr or '')[-500:])
        raise RuntimeError('ffmpeg failed')
    return r

def _save_video_upload(file, folder, name='input'):
    ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
    if ext not in VIDEO_EXTENSIONS:
        return None, None, (jsonify({"error": "Please upload an MP4, MOV, WEBM or MKV video."}), 400)
    path = os.path.join(folder, f'{name}.{ext}')
    file.save(path)
    info = _probe_video(path)
    if not info:
        return None, None, (jsonify({"error": "Could not read this video. It may be damaged or in an unsupported format. Try MP4."}), 400)
    if info['duration'] > VIDEO_MAX_SECONDS:
        return None, None, (jsonify({"error": f"This video is {int(info['duration'])} seconds. Maximum is {VIDEO_MAX_SECONDS} seconds (2 minutes) per video."}), 400)
    if max(info['width'], info['height']) > 1920:
        return None, None, (jsonify({"error": "Video resolution is too large. Maximum input dimension is 1920 pixels."}), 400)
    return path, info, None

def _video_job(single=True):
    """Create temp folder; returns (folder, error_response)."""
    if not _ffmpeg_exe():
        return None, (jsonify({"error": "Video processing is temporarily unavailable. Please try again later."}), 503)
    folder = _tempfile.mkdtemp(prefix='video_', dir=os.path.abspath(OUTPUT_FOLDER))
    return folder, None

def _send_video_output(folder, out_path, download_name, mimetype='video/mp4'):
    if not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify({"error": "Processing produced no output. Please try a different video."}), 400
    @after_this_request
    def _cleanup(resp):
        shutil.rmtree(folder, ignore_errors=True)
        return resp
    return send_file(out_path, mimetype=mimetype, as_attachment=True,
                     download_name=download_name)

def _encode_args(crf=23, audio_bitrate='128k', extra_vf=None, info=None):
    args = []
    if extra_vf:
        args += ['-vf', extra_vf]
    args += ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', str(crf),
             '-pix_fmt', 'yuv420p', '-profile:v', 'high']
    if info and info.get('has_audio'):
        args += ['-c:a', 'aac', '-b:a', audio_bitrate]
    else:
        args += ['-an']
    args += ['-movflags', '+faststart']
    return args

def _cap_vf(info, cap=1280):
    w, h = _capped_dims(info['width'], info['height'], cap)
    if (w, h) == (info['width'], info['height']):
        return None
    return f'scale={w}:{h}:flags=lanczos'

def _join_vf(*parts):
    parts = [p for p in parts if p]
    return ','.join(parts) if parts else None

def _float_form(name, default, lo, hi):
    try:
        return max(lo, min(hi, float(request.form.get(name, default))))
    except (TypeError, ValueError):
        return default

def _single_video_endpoint(process):
    """Common flow: validate upload, run process(in_path, info, folder)->(out, name, mime)."""
    file, err = require_file()
    if err:
        return err
    folder, err = _video_job()
    if err:
        return err
    try:
        in_path, info, err = _save_video_upload(file, folder)
        if err:
            shutil.rmtree(folder, ignore_errors=True)
            return err
        out_path, download_name, mimetype = process(in_path, info, folder)
        return _send_video_output(folder, out_path, download_name, mimetype)
    except VideoError as e:
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify({"error": str(e)}), 400
    except subprocess.TimeoutExpired:
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify({"error": "This video took too long to process. Try a shorter or smaller video (maximum 2 minutes, 35 MB)."}), 400
    except Exception as e:
        shutil.rmtree(folder, ignore_errors=True)
        app.logger.warning('Video tool failed: %s', e)
        return jsonify({"error": "Could not process this video. It may be damaged or use an unsupported codec. Try an MP4 (H.264) video."}), 400

@app.route('/api/compress-video', methods=['POST'])
def api_compress_video():
    def process(in_path, info, folder):
        target_mb = _float_form('target_mb', 0, 0, 34)
        quality = str(request.form.get('quality', 'medium'))
        out_path = os.path.join(folder, 'compressed.mp4')
        vf = _cap_vf(info)
        if target_mb > 0:
            duration = max(info['duration'], 0.1)
            total_bps = target_mb * 1024 * 1024 * 8 / duration * 0.92
            audio_bps = 96000 if info['has_audio'] else 0
            video_bps = int(max(100000, total_bps - audio_bps))
            args = ['-i', in_path]
            if vf:
                args += ['-vf', vf]
            args += ['-c:v', 'libx264', '-preset', 'veryfast',
                     '-b:v', str(video_bps), '-maxrate', str(video_bps),
                     '-bufsize', str(video_bps * 2), '-pix_fmt', 'yuv420p']
            if info['has_audio']:
                args += ['-c:a', 'aac', '-b:a', '96k']
            else:
                args += ['-an']
            args += ['-movflags', '+faststart', out_path]
            _run_ffmpeg(args)
        else:
            crf = {'high': 20, 'medium': 24, 'small': 28}.get(quality, 24)
            _run_ffmpeg(['-i', in_path] + _encode_args(crf=crf, extra_vf=vf, info=info) + [out_path])
        return out_path, 'likepdf-compressed-video.mp4', 'video/mp4'
    return _single_video_endpoint(process)

@app.route('/api/trim-video', methods=['POST'])
def api_trim_video():
    def process(in_path, info, folder):
        start = _float_form('start', 0, 0, VIDEO_MAX_SECONDS)
        end = _float_form('end', 0, 0, VIDEO_MAX_SECONDS + 60)
        if start >= info['duration']:
            raise VideoError('Start second is beyond the end of this video.')
        duration = (end - start) if end > start else (info['duration'] - start)
        duration = max(0.5, min(duration, info['duration'] - start))
        out_path = os.path.join(folder, 'trimmed.mp4')
        _run_ffmpeg(['-ss', str(start), '-i', in_path, '-t', str(duration)] +
                    _encode_args(extra_vf=_cap_vf(info), info=info) + [out_path])
        return out_path, 'likepdf-trimmed-video.mp4', 'video/mp4'
    return _single_video_endpoint(process)

@app.route('/api/mp4-to-mp3', methods=['POST'])
def api_mp4_to_mp3():
    def process(in_path, info, folder):
        if not info['has_audio']:
            raise VideoError('This video has no audio track, so there is nothing to extract as MP3.')
        out_path = os.path.join(folder, 'audio.mp3')
        _run_ffmpeg(['-i', in_path, '-vn', '-c:a', 'libmp3lame', '-b:a', '192k', out_path])
        return out_path, 'likepdf-audio.mp3', 'audio/mpeg'
    return _single_video_endpoint(process)

@app.route('/api/video-to-gif', methods=['POST'])
def api_video_to_gif():
    def process(in_path, info, folder):
        start = _float_form('start', 0, 0, VIDEO_MAX_SECONDS)
        duration = _float_form('duration', 5, 1, 15)
        fps = clamp_int(request.form.get('fps', 12), 12, 5, 20)
        width = clamp_int(request.form.get('width', 480), 480, 160, 640)
        if start >= info['duration']:
            raise VideoError('Start second is beyond the end of this video.')
        duration = min(duration, info['duration'] - start)
        out_path = os.path.join(folder, 'animation.gif')
        vf = (f'fps={fps},scale={width}:-1:flags=lanczos,'
              'split[s0][s1];[s0]palettegen=max_colors=128[p];[s1][p]paletteuse=dither=bayer')
        _run_ffmpeg(['-ss', str(start), '-t', str(duration), '-i', in_path,
                     '-filter_complex', vf, '-loop', '0', out_path])
        return out_path, 'likepdf-animation.gif', 'image/gif'
    return _single_video_endpoint(process)

@app.route('/api/resize-video', methods=['POST'])
def api_resize_video():
    def process(in_path, info, folder):
        preset = str(request.form.get('preset', 'reels'))
        mode = str(request.form.get('mode', 'pad'))
        dims = {'reels': (720, 1280), 'square': (1080, 1080), 'youtube': (1280, 720)}.get(preset, (720, 1280))
        w, h = dims
        if mode == 'crop':
            vf = (f'scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,'
                  f'crop={w}:{h},setsar=1')
        else:
            vf = (f'scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,'
                  f'pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1')
        out_path = os.path.join(folder, 'resized.mp4')
        _run_ffmpeg(['-i', in_path] + _encode_args(extra_vf=vf, info=info) + [out_path])
        return out_path, f'likepdf-video-{preset}.mp4', 'video/mp4'
    return _single_video_endpoint(process)

@app.route('/api/mute-video', methods=['POST'])
def api_mute_video():
    def process(in_path, info, folder):
        out_path = os.path.join(folder, 'muted.mp4')
        # Stream-copy video when possible (fast, no quality loss); fall back to re-encode.
        try:
            _run_ffmpeg(['-i', in_path, '-map', '0:v:0', '-c:v', 'copy', '-an',
                         '-movflags', '+faststart', out_path], timeout=60)
            if not _probe_video(out_path):
                raise RuntimeError('copy produced unreadable file')
        except Exception:
            _run_ffmpeg(['-i', in_path, '-an'] +
                        _encode_args(extra_vf=_cap_vf(info), info={'has_audio': False}) + [out_path])
        return out_path, 'likepdf-muted-video.mp4', 'video/mp4'
    return _single_video_endpoint(process)

@app.route('/api/video-speed', methods=['POST'])
def api_video_speed():
    def process(in_path, info, folder):
        speed = _float_form('speed', 1.5, 0.25, 4)
        if speed not in (0.25, 0.5, 0.75, 1.25, 1.5, 2.0, 3.0, 4.0):
            speed = 1.5
        out_path = os.path.join(folder, 'speed.mp4')
        cap = _cap_vf(info)
        vchain = _join_vf(cap, f'setpts=PTS/{speed}')
        if info['has_audio']:
            # atempo accepts 0.5-100 per stage; chain for 0.25x
            tempos = []
            remaining = speed
            while remaining < 0.5:
                tempos.append('atempo=0.5')
                remaining /= 0.5
            tempos.append(f'atempo={remaining}')
            fc = f'[0:v]{vchain}[v];[0:a]{",".join(tempos)}[a]'
            _run_ffmpeg(['-i', in_path, '-filter_complex', fc, '-map', '[v]', '-map', '[a]',
                         '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23',
                         '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '128k',
                         '-movflags', '+faststart', out_path])
        else:
            _run_ffmpeg(['-i', in_path] +
                        _encode_args(extra_vf=vchain, info=info) + [out_path])
        return out_path, 'likepdf-speed-video.mp4', 'video/mp4'
    return _single_video_endpoint(process)

@app.route('/api/merge-videos', methods=['POST'])
def api_merge_videos():
    files = [f for f in request.files.getlist('files') if f and f.filename]
    if len(files) < 2:
        files = [f for f in request.files.getlist('file') if f and f.filename]
    if len(files) < 2 or len(files) > 5:
        return jsonify({"error": "Please choose 2 to 5 videos to merge."}), 400
    folder, err = _video_job()
    if err:
        return err
    try:
        inputs, infos = [], []
        total_duration = 0
        for i, f in enumerate(files):
            path, info, err = _save_video_upload(f, folder, name=f'input{i}')
            if err:
                shutil.rmtree(folder, ignore_errors=True)
                return err
            inputs.append(path); infos.append(info)
            total_duration += info['duration']
        if total_duration > VIDEO_MAX_SECONDS:
            shutil.rmtree(folder, ignore_errors=True)
            return jsonify({"error": f"Combined video length is {int(total_duration)} seconds. Maximum total is {VIDEO_MAX_SECONDS} seconds."}), 400
        w, h = _capped_dims(infos[0]['width'], infos[0]['height'], 1280)
        args, filters, labels = [], [], []
        for i, (path, info) in enumerate(zip(inputs, infos)):
            args += ['-i', path]
            filters.append(
                f'[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,'
                f'pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps=30,format=yuv420p[v{i}]')
            if info['has_audio']:
                filters.append(f'[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]')
            else:
                filters.append(f'anullsrc=channel_layout=stereo:sample_rate=44100,'
                               f'atrim=0:{info["duration"]:.3f}[a{i}]')
            labels.append(f'[v{i}][a{i}]')
        filters.append(''.join(labels) + f'concat=n={len(inputs)}:v=1:a=1[v][a]')
        out_path = os.path.join(folder, 'merged.mp4')
        _run_ffmpeg(args + ['-filter_complex', ';'.join(filters), '-map', '[v]', '-map', '[a]',
                            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23',
                            '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '128k',
                            '-movflags', '+faststart', out_path])
        return _send_video_output(folder, out_path, 'likepdf-merged-video.mp4')
    except subprocess.TimeoutExpired:
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify({"error": "Merging took too long. Try shorter or smaller videos."}), 400
    except Exception as e:
        shutil.rmtree(folder, ignore_errors=True)
        app.logger.warning('Merge videos failed: %s', e)
        return jsonify({"error": "Could not merge these videos. Try MP4 (H.264) videos of similar size."}), 400

@app.route('/api/add-text-to-video', methods=['POST'])
def api_add_text_to_video():
    def process(in_path, info, folder):
        text = str(request.form.get('text', '')).strip()[:80]
        if not text:
            raise VideoError('Please type the text to add to the video.')
        position = str(request.form.get('position', 'bottom-center'))
        size = clamp_int(request.form.get('size', 36), 36, 16, 96)
        colour = str(request.form.get('colour', 'white')).lower()
        if colour not in ('white', 'yellow', 'black', 'red'):
            colour = 'white'
        font = _video_font_path()
        if not font:
            raise RuntimeError('no font available')
        text_path = os.path.join(folder, 'overlay.txt')
        with open(text_path, 'w', encoding='utf-8') as fh:
            fh.write(text)
        pos = {
            'bottom-center': 'x=(w-text_w)/2:y=h-text_h-30',
            'top-center': 'x=(w-text_w)/2:y=30',
            'bottom-right': 'x=w-text_w-24:y=h-text_h-24',
            'bottom-left': 'x=24:y=h-text_h-24',
            'center': 'x=(w-text_w)/2:y=(h-text_h)/2',
        }.get(position, 'x=(w-text_w)/2:y=h-text_h-30')
        font_esc = font.replace('\\', '/').replace(':', '\\:')
        text_esc = text_path.replace('\\', '/').replace(':', '\\:')
        draw = (f"drawtext=fontfile='{font_esc}':textfile='{text_esc}':expansion=none:"
                f"fontsize={size}:fontcolor={colour}:borderw=2:bordercolor=black@0.6:"
                f"box=1:boxcolor=black@0.35:boxborderw=10:{pos}")
        out_path = os.path.join(folder, 'text-video.mp4')
        _run_ffmpeg(['-i', in_path] +
                    _encode_args(extra_vf=_join_vf(_cap_vf(info), draw), info=info) + [out_path])
        return out_path, 'likepdf-text-video.mp4', 'video/mp4'
    return _single_video_endpoint(process)

@app.route('/api/blur-video-to-hd', methods=['POST'])
def api_blur_video_to_hd():
    def process(in_path, info, folder):
        target = str(request.form.get('target', '720'))
        target_h = 1080 if target == '1080' else 720
        if target_h == 1080 and info['duration'] > 60:
            target_h = 720  # honest reliability cap, stated on the page
        # Scale up to target height (never beyond 1920 wide), denoise, sharpen, colour.
        scale = min(target_h / info['height'], 1920 / info['width'])
        if scale < 1:
            scale = 1  # already HD or larger: enhance without downscaling below input
            w, h = _capped_dims(info['width'], info['height'], 1920)
        else:
            w, h = _even(info['width'] * scale), _even(info['height'] * scale)
        vf = (f'scale={w}:{h}:flags=lanczos,hqdn3d=3:2:4:3,'
              'unsharp=5:5:0.8:5:5:0.0,eq=contrast=1.05:saturation=1.08:brightness=0.01')
        out_path = os.path.join(folder, 'enhanced.mp4')
        _run_ffmpeg(['-i', in_path] +
                    _encode_args(crf=20, extra_vf=vf, info=info) + [out_path])
        return out_path, 'likepdf-enhanced-video.mp4', 'video/mp4'
    return _single_video_endpoint(process)

@app.route('/api/clean-video', methods=['POST'])
def api_clean_video():
    def process(in_path, info, folder):
        strength = str(request.form.get('strength', 'medium'))
        denoise = {'light': 'hqdn3d=2:1.5:3:2', 'medium': 'hqdn3d=4:3:6:4',
                   'strong': 'hqdn3d=7:5:9:6'}.get(strength, 'hqdn3d=4:3:6:4')
        vf = _join_vf(_cap_vf(info), denoise,
                      'unsharp=5:5:0.5:5:5:0.0',
                      'eq=contrast=1.06:saturation=1.06:brightness=0.015')
        out_path = os.path.join(folder, 'cleaned.mp4')
        if info['has_audio']:
            fc = f'[0:v]{vf}[v];[0:a]afftdn=nf=-25,highpass=f=80[a]'
            _run_ffmpeg(['-i', in_path, '-filter_complex', fc, '-map', '[v]', '-map', '[a]',
                         '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '21',
                         '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '128k',
                         '-movflags', '+faststart', out_path])
        else:
            _run_ffmpeg(['-i', in_path] +
                        _encode_args(crf=21, extra_vf=vf, info=info) + [out_path])
        return out_path, 'likepdf-clean-video.mp4', 'video/mp4'
    return _single_video_endpoint(process)


# ===========================================================================
# MARKET-GAP TOOLS (Dec 2026): UPSC triple signature, rent receipt,
# GST invoice, UPI QR, document scan enhance, creator image sizes.
# Genuine processing only; form details are never stored.
# ===========================================================================

def _inr_words(n):
    """Indian-system amount in words (lakh/crore)."""
    n = int(round(float(n)))
    if n == 0:
        return 'Zero'
    ones = ['','One','Two','Three','Four','Five','Six','Seven','Eight','Nine','Ten',
            'Eleven','Twelve','Thirteen','Fourteen','Fifteen','Sixteen','Seventeen',
            'Eighteen','Nineteen']
    tens = ['','','Twenty','Thirty','Forty','Fifty','Sixty','Seventy','Eighty','Ninety']
    def two(x):
        return (tens[x//10] + (' ' + ones[x%10] if x % 10 else '')) if x >= 20 else ones[x]
    def three(x):
        return (ones[x//100] + ' Hundred' + (' ' + two(x%100) if x % 100 else '')) if x >= 100 else two(x)
    parts = []
    crore, rem = divmod(n, 10000000)
    lakh, rem = divmod(rem, 100000)
    thousand, rem = divmod(rem, 1000)
    if crore: parts.append(three(crore) + ' Crore')
    if lakh: parts.append(two(lakh) + ' Lakh')
    if thousand: parts.append(two(thousand) + ' Thousand')
    if rem: parts.append(three(rem))
    return ' '.join(parts)

def _pdf_canvas():
    from reportlab.pdfgen import canvas as _canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    buf = io.BytesIO()
    font = 'Helvetica'
    bold = 'Helvetica-Bold'
    try:
        path = os.path.join(app.root_path, 'static', 'fonts', 'DejaVuSans-Bold.ttf')
        if os.path.exists(path) and 'DejaVuBold' not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont('DejaVuBold', path))
        if 'DejaVuBold' in pdfmetrics.getRegisteredFontNames():
            bold = 'DejaVuBold'
    except Exception:
        pass
    return _canvas.Canvas(buf, pagesize=A4), buf, font, bold

def _wrap(c, text, font, size, max_w):
    words, lines, cur = str(text).split(), [], ''
    for w in words:
        t = (cur + ' ' + w).strip()
        if c.stringWidth(t, font, size) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur); cur = w
    if cur: lines.append(cur)
    return lines or ['']

@app.route('/api/upsc-triple-signature', methods=['POST'])
def api_upsc_triple_signature():
    file, err = require_file()
    if err: return err
    try:
        with _open_image(file) as img:
            img = to_rgb(img)
            grey = img.convert('L')
            mask = grey.point(lambda p: 255 if p < 180 else 0)
            bbox = mask.getbbox()
            if bbox:
                pad = 12
                bbox = (max(0, bbox[0]-pad), max(0, bbox[1]-pad),
                        min(img.width, bbox[2]+pad), min(img.height, bbox[3]+pad))
                sig = img.crop(bbox)
            else:
                sig = img
            # Whiten near-white background for a clean scan look
            arr = np.array(sig).astype(np.int16)
            bright = arr.min(axis=2) > 200
            arr[bright] = 255
            sig = Image.fromarray(arr.astype(np.uint8))
            canvas = Image.new('RGB', (400, 500), (255, 255, 255))
            slot_w, slot_h = 360, 140
            scale = min(slot_w / sig.width, slot_h / sig.height)
            nw, nh = max(1, int(sig.width*scale)), max(1, int(sig.height*scale))
            sig_r = sig.resize((nw, nh), Image.Resampling.LANCZOS)
            for i, y0 in enumerate((25, 180, 335)):
                canvas.paste(sig_r, ((400-nw)//2, y0 + (slot_h-nh)//2))
            data = compress_to_target_kb(canvas, 100)
            if len(data) < 20 * 1024:
                data = pad_jpeg_to_min_kb(data, 20)
        return send_file(io.BytesIO(data), mimetype='image/jpeg',
                         as_attachment=True, download_name='signature.jpg')
    except Exception:
        return jsonify({"error": "Could not read this image. Try a clear JPG or PNG of your signature."}), 400

@app.route('/api/rent-receipt', methods=['POST'])
def api_rent_receipt():
    f = request.form
    tenant = str(f.get('tenant','')).strip()[:80]
    landlord = str(f.get('landlord','')).strip()[:80]
    address = str(f.get('address','')).strip()[:300]
    mode = str(f.get('mode','Bank transfer')).strip()[:30]
    pan = str(f.get('pan','')).strip().upper()[:10]
    try:
        rent = float(f.get('rent', 0))
        months = clamp_int(f.get('months', 1), 1, 1, 12)
        start = datetime.strptime(str(f.get('start_month','')), '%Y-%m')
    except Exception:
        return jsonify({"error": "Please fill rent amount and first month correctly."}), 400
    if not tenant or not landlord or not address or rent <= 0 or rent > 10000000:
        return jsonify({"error": "Please fill tenant, landlord, address and a valid rent."}), 400
    if pan and not re.fullmatch(r'[A-Z]{5}[0-9]{4}[A-Z]', pan):
        return jsonify({"error": "Landlord PAN format looks wrong. Check it or leave it blank."}), 400
    c, buf, font, bold = _pdf_canvas()
    W, H = 595.28, 841.89
    for i in range(months):
        y = start.year + (start.month - 1 + i) // 12
        m = (start.month - 1 + i) % 12 + 1
        month_name = datetime(y, m, 1).strftime('%B %Y')
        top = H - 60
        c.setFillColorRGB(0.043, 0.231, 0.369); c.rect(0, H-46, W, 46, stroke=0, fill=1)
        c.setFillColorRGB(1, 1, 1); c.setFont(bold, 16)
        c.drawString(48, H-30, 'RENT RECEIPT')
        c.setFont(font, 10); c.drawRightString(W-48, H-30, month_name)
        c.setFillColorRGB(0, 0, 0)
        yy = top - 30
        c.setFont(font, 12)
        lines = [
            f'Received with thanks from {tenant} the sum of Rs. {rent:,.0f}/-',
            f'(Rupees {_inr_words(rent)} only) towards rent for the month of {month_name},',
            f'paid by {mode}, for the property at:',
        ]
        for line in lines:
            for wl in _wrap(c, line, font, 12, W-96):
                c.drawString(48, yy, wl); yy -= 20
        yy -= 4
        for wl in _wrap(c, address, font, 12, W-96):
            c.drawString(48, yy, wl); yy -= 20
        yy -= 18
        c.setFont(bold, 12); c.drawString(48, yy, f'Amount: Rs. {rent:,.0f}/-')
        yy -= 60
        c.setFont(font, 11)
        c.drawString(48, yy, 'Revenue stamp')
        c.rect(48, yy-52, 90, 44)
        c.drawRightString(W-48, yy, f'Landlord: {landlord}')
        if pan:
            c.drawRightString(W-48, yy-20, f'PAN: {pan}')
        c.line(W-238, yy-52, W-48, yy-52)
        c.drawRightString(W-48, yy-68, 'Signature of landlord')
        c.setFont(font, 9); c.setFillColorRGB(0.4, 0.4, 0.4)
        c.drawCentredString(W/2, 42, 'Generated with LikePDF.in — receipt must reflect rent actually paid.')
        c.showPage()
    c.save()
    return send_file(io.BytesIO(buf.getvalue()), mimetype='application/pdf',
                     as_attachment=True, download_name='rent-receipts.pdf')

@app.route('/api/gst-invoice', methods=['POST'])
def api_gst_invoice():
    f = request.form
    seller = str(f.get('seller','')).strip()[:100]
    buyer = str(f.get('buyer','')).strip()[:100]
    inv_no = str(f.get('invoice_no','')).strip()[:30]
    sale_type = str(f.get('sale_type','intra'))
    names = f.getlist('item_name'); hsns = f.getlist('item_hsn')
    qtys = f.getlist('item_qty'); rates = f.getlist('item_rate'); gsts = f.getlist('item_gst')
    items = []
    try:
        for i, name in enumerate(names[:8]):
            name = str(name).strip()[:80]
            if not name:
                continue
            qty = float(qtys[i]) if i < len(qtys) else 1
            rate = float(rates[i]) if i < len(rates) else 0
            gst = float(gsts[i]) if i < len(gsts) else 0
            if qty <= 0 or rate < 0 or gst not in (0, 5, 12, 18, 28):
                return jsonify({"error": "Check item quantity, rate and GST rate."}), 400
            items.append((name, str(hsns[i]).strip()[:10] if i < len(hsns) else '', qty, rate, gst))
        inv_date = datetime.strptime(str(f.get('invoice_date','')), '%Y-%m-%d').strftime('%d-%m-%Y')
    except Exception:
        return jsonify({"error": "Please fill invoice date and item numbers correctly."}), 400
    if not seller or not buyer or not inv_no or not items:
        return jsonify({"error": "Please fill seller, customer, invoice number and at least one item."}), 400
    c, buf, font, bold = _pdf_canvas()
    W, H = 595.28, 841.89
    c.setFillColorRGB(0.043, 0.231, 0.369); c.rect(0, H-52, W, 52, stroke=0, fill=1)
    c.setFillColorRGB(1, 1, 1); c.setFont(bold, 17); c.drawString(48, H-34, 'TAX INVOICE')
    c.setFont(font, 10); c.drawRightString(W-48, H-34, f'No. {inv_no}   Date: {inv_date}')
    c.setFillColorRGB(0, 0, 0); yy = H - 92
    c.setFont(bold, 12); c.drawString(48, yy, seller); yy -= 17
    c.setFont(font, 10)
    for wl in _wrap(c, str(f.get('seller_address','')).strip()[:300], font, 10, 300):
        c.drawString(48, yy, wl); yy -= 14
    if str(f.get('seller_gstin','')).strip():
        c.drawString(48, yy, 'GSTIN: ' + str(f.get('seller_gstin')).strip().upper()[:15]); yy -= 14
    yy -= 10
    c.setFont(bold, 11); c.drawString(48, yy, 'Bill to: ' + buyer); yy -= 15
    if str(f.get('buyer_gstin','')).strip():
        c.setFont(font, 10); c.drawString(48, yy, 'GSTIN: ' + str(f.get('buyer_gstin')).strip().upper()[:15]); yy -= 14
    yy -= 12
    cols = [48, 250, 310, 355, 425, 475]
    heads = ['Item', 'HSN/SAC', 'Qty', 'Rate', 'GST %', 'Amount']
    c.setFillColorRGB(0.07, 0.45, 0.61); c.rect(42, yy-6, W-84, 24, stroke=0, fill=1)
    c.setFillColorRGB(1, 1, 1); c.setFont(bold, 10)
    for x, htxt in zip(cols, heads):
        c.drawString(x, yy, htxt)
    c.setFillColorRGB(0, 0, 0); yy -= 26
    subtotal = tax_total = 0.0
    c.setFont(font, 10)
    for name, hsn, qty, rate, gst in items:
        amt = qty * rate; tax = amt * gst / 100
        subtotal += amt; tax_total += tax
        c.drawString(cols[0], yy, name[:34])
        c.drawString(cols[1], yy, hsn)
        c.drawString(cols[2], yy, f'{qty:g}')
        c.drawString(cols[3], yy, f'{rate:,.2f}')
        c.drawString(cols[4], yy, f'{gst:g}')
        c.drawRightString(W-48, yy, f'{amt:,.2f}')
        yy -= 19
    yy -= 8; c.line(42, yy+12, W-42, yy+12)
    rows = [('Subtotal', subtotal)]
    if sale_type == 'inter':
        rows.append(('IGST', tax_total))
    else:
        rows.append(('CGST', tax_total/2)); rows.append(('SGST', tax_total/2))
    total = subtotal + tax_total
    for label, val in rows:
        c.drawString(380, yy, label); c.drawRightString(W-48, yy, f'{val:,.2f}'); yy -= 18
    c.setFont(bold, 12)
    c.drawString(380, yy, 'Total'); c.drawRightString(W-48, yy, f'Rs. {total:,.2f}'); yy -= 30
    c.setFont(font, 10)
    for wl in _wrap(c, f'Amount in words: Rupees {_inr_words(total)} only', font, 10, W-96):
        c.drawString(48, yy, wl); yy -= 15
    yy -= 46
    c.line(W-238, yy, W-48, yy); c.drawRightString(W-48, yy-16, 'Authorised signature')
    c.setFont(font, 9); c.setFillColorRGB(0.4, 0.4, 0.4)
    c.drawCentredString(W/2, 42, 'Generated with LikePDF.in — verify GSTIN, HSN/SAC and rates before issuing.')
    c.showPage(); c.save()
    return send_file(io.BytesIO(buf.getvalue()), mimetype='application/pdf',
                     as_attachment=True, download_name=f'invoice-{inv_no}.pdf')

@app.route('/api/upi-qr', methods=['POST'])
def api_upi_qr():
    from urllib.parse import quote
    upi_id = str(request.form.get('upi_id','')).strip()[:80]
    name = str(request.form.get('payee_name','')).strip()[:80]
    note = str(request.form.get('note','')).strip()[:60]
    amount_raw = str(request.form.get('amount','')).strip()
    if not re.fullmatch(r'[^@\s]+@[^@\s]+', upi_id) or not name:
        return jsonify({"error": "Enter a valid UPI ID like yourname@okaxis and the payee name."}), 400
    payload = f'upi://pay?pa={quote(upi_id)}&pn={quote(name)}&cu=INR'
    amount = None
    if amount_raw:
        try:
            amount = float(amount_raw)
        except Exception:
            return jsonify({"error": "Amount must be a number."}), 400
        if amount <= 0 or amount > 100000:
            return jsonify({"error": "Amount must be between 1 and 100000."}), 400
        payload += f'&am={amount:.2f}'
    if note:
        payload += f'&tn={quote(note)}'
    try:
        import segno
        qr = segno.make(payload, error='m')
        qbuf = io.BytesIO(); qr.save(qbuf, kind='png', scale=18, border=2)
        qbuf.seek(0)
        qr_img = Image.open(qbuf).convert('RGB')
    except Exception:
        return jsonify({"error": "Could not create the QR code. Check the UPI ID and try again."}), 400
    from PIL import ImageDraw, ImageFont
    poster = Image.new('RGB', (900, 1150), (255, 255, 255))
    draw = ImageDraw.Draw(poster)
    draw.rectangle([0, 0, 900, 120], fill=(11, 59, 94))
    def font_of(size):
        path = os.path.join(app.root_path, 'static', 'fonts', 'DejaVuSans-Bold.ttf')
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            return ImageFont.load_default()
    draw.text((450, 60), 'SCAN & PAY', fill=(255, 209, 102), font=font_of(52), anchor='mm')
    qr_img = qr_img.resize((720, 720), Image.Resampling.NEAREST)
    poster.paste(qr_img, (90, 150))
    draw.text((450, 925), name[:40], fill=(11, 59, 94), font=font_of(44), anchor='mm')
    draw.text((450, 985), upi_id, fill=(60, 60, 60), font=font_of(34), anchor='mm')
    if amount:
        draw.text((450, 1050), f'Amount: Rs. {amount:,.2f}', fill=(11, 59, 94), font=font_of(40), anchor='mm')
    draw.text((450, 1115), 'Accepts GPay · PhonePe · Paytm · BHIM', fill=(120, 120, 120), font=font_of(28), anchor='mm')
    out = io.BytesIO(); poster.save(out, format='PNG')
    return send_file(io.BytesIO(out.getvalue()), mimetype='image/png',
                     as_attachment=True, download_name='upi-qr.png')

@app.route('/api/document-scan', methods=['POST'])
def api_document_scan():
    files = [f for f in request.files.getlist('files') if f and f.filename]
    if not files:
        return jsonify({"error": "Please choose at least one document photo."}), 400
    if len(files) > 20:
        return jsonify({"error": "Maximum 20 pages at a time."}), 400
    style = str(request.form.get('style', 'bw'))
    target_kb = clamp_int(request.form.get('target_kb', 0), 0, 0, 5000)
    pages = []
    try:
        for f in files:
            with _open_image(f) as img:
                img = to_rgb(img)
                if max(img.size) > 2200:
                    img.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
                arr = np.array(img)
                if style == 'bw':
                    grey = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
                    grey = cv2.medianBlur(grey, 3)
                    bw = cv2.adaptiveThreshold(grey, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                               cv2.THRESH_BINARY, 51, 18)
                    pages.append(Image.fromarray(bw).convert('RGB'))
                elif style == 'grey':
                    grey = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
                    grey = cv2.createCLAHE(clipLimit=2.0).apply(grey)
                    pages.append(Image.fromarray(grey).convert('RGB'))
                else:
                    lab = cv2.cvtColor(arr, cv2.COLOR_RGB2LAB)
                    l, a, b = cv2.split(lab)
                    l = cv2.createCLAHE(clipLimit=2.0).apply(l)
                    clean = cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2RGB)
                    clean = cv2.detailEnhance(clean, sigma_s=10, sigma_r=0.15)
                    pages.append(Image.fromarray(clean))
    except Exception:
        return jsonify({"error": "Could not read one of the images. Use JPG or PNG photos."}), 400
    def build(width_cap, quality):
        doc = fitz.open()
        for img in pages:
            im = img.copy()
            if im.width > width_cap:
                im = im.resize((width_cap, int(im.height * width_cap / im.width)),
                               Image.Resampling.LANCZOS)
            jbuf = io.BytesIO(); im.save(jbuf, format='JPEG', quality=quality, optimize=True)
            page = doc.new_page(width=595.28, height=841.89)
            # Fit inside A4 with margins, keep aspect
            scale = min(515.28 / im.width, 761.89 / im.height)
            w, h = im.width * scale, im.height * scale
            rect = fitz.Rect((595.28-w)/2, (841.89-h)/2, (595.28+w)/2, (841.89+h)/2)
            page.insert_image(rect, stream=jbuf.getvalue())
        data = doc.tobytes(garbage=4, deflate=True)
        doc.close()
        return data
    data = build(1600, 88)
    if target_kb:
        for width_cap, quality in [(1400, 80), (1200, 72), (1000, 64), (850, 56), (700, 48)]:
            if len(data) <= target_kb * 1024:
                break
            data = build(width_cap, quality)
    return send_file(io.BytesIO(data), mimetype='application/pdf',
                     as_attachment=True, download_name='scanned-document.pdf')

@app.route('/api/creator-sizes', methods=['POST'])
def api_creator_sizes():
    file, err = require_file()
    if err: return err
    sizes = [('youtube-thumbnail.jpg', 1280, 720), ('youtube-banner.jpg', 2560, 1440),
             ('profile-picture.jpg', 800, 800), ('reel-shorts-cover.jpg', 1080, 1920),
             ('instagram-post.jpg', 1080, 1350), ('instagram-square.jpg', 1080, 1080),
             ('whatsapp-status.jpg', 1080, 1920)]
    try:
        with _open_image(file) as img:
            img = to_rgb(img)
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, 'w', zipfile.ZIP_DEFLATED) as z:
                for name, tw, th in sizes:
                    scale = max(tw / img.width, th / img.height)
                    nw, nh = int(img.width*scale)+1, int(img.height*scale)+1
                    resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
                    x, y = (nw-tw)//2, (nh-th)//2
                    cropped = resized.crop((x, y, x+tw, y+th))
                    jbuf = io.BytesIO(); cropped.save(jbuf, format='JPEG', quality=90, optimize=True)
                    z.writestr(name, jbuf.getvalue())
        return send_file(io.BytesIO(zbuf.getvalue()), mimetype='application/zip',
                         as_attachment=True, download_name='creator-image-sizes.zip')
    except Exception:
        return jsonify({"error": "Could not read this image. Try JPG or PNG."}), 400


# ===========================================================================
# RESUME SECTION (Dec 2026): 12 original templates, builder PDF/DOCX,
# ATS checker (honest keyword/format checks), cover/resignation letters.
# Form details are used only to generate the file; never stored.
# ===========================================================================

RESUME_TEMPLATES = [
    {'id': 'classic-navy', 'name': 'Classic Navy', 'accent': '#0b3b5e', 'layout': 'single', 'font': 'sans'},
    {'id': 'teal-sidebar', 'name': 'Teal Sidebar', 'accent': '#0e7c86', 'layout': 'sidebar', 'font': 'sans'},
    {'id': 'amber-header', 'name': 'Amber Header', 'accent': '#b97a0a', 'layout': 'band', 'font': 'sans'},
    {'id': 'serif-formal', 'name': 'Serif Formal', 'accent': '#333333', 'layout': 'single', 'font': 'serif'},
    {'id': 'green-fresh', 'name': 'Green Fresh', 'accent': '#1e7a46', 'layout': 'sidebar', 'font': 'sans'},
    {'id': 'maroon-elegant', 'name': 'Maroon Elegant', 'accent': '#7a1f2b', 'layout': 'band', 'font': 'serif'},
    {'id': 'slate-minimal', 'name': 'Slate Minimal', 'accent': '#475569', 'layout': 'single', 'font': 'sans'},
    {'id': 'royal-blue', 'name': 'Royal Blue', 'accent': '#1d4ed8', 'layout': 'sidebar', 'font': 'sans'},
    {'id': 'copper-modern', 'name': 'Copper Modern', 'accent': '#9a5b2e', 'layout': 'band', 'font': 'sans'},
    {'id': 'forest-serif', 'name': 'Forest Serif', 'accent': '#14532d', 'layout': 'single', 'font': 'serif'},
    {'id': 'plum-creative', 'name': 'Plum Creative', 'accent': '#6d28d9', 'layout': 'sidebar', 'font': 'sans'},
    {'id': 'charcoal-bold', 'name': 'Charcoal Bold', 'accent': '#111827', 'layout': 'band', 'font': 'sans'},
]

def _resume_data():
    d = request.get_json(silent=True) or {}
    def txt(k, n=4000):
        return str(d.get(k, '') or '').strip()[:n]
    def lst(k, n=30):
        v = d.get(k) or []
        return v[:n] if isinstance(v, list) else []
    tpl = next((t for t in RESUME_TEMPLATES if t['id'] == d.get('template')),
               RESUME_TEMPLATES[0])
    return {
        'template': tpl, 'name': txt('name', 80) or 'Your Name',
        'title': txt('title', 120), 'phone': txt('phone', 40),
        'email': txt('email', 120), 'location': txt('location', 120),
        'link': txt('link', 200), 'summary': txt('summary', 2000),
        'skills': [str(x).strip()[:60] for x in lst('skills', 40) if str(x).strip()],
        'experience': [e for e in lst('experience', 12) if isinstance(e, dict)],
        'education': [e for e in lst('education', 8) if isinstance(e, dict)],
        'projects': [e for e in lst('projects', 10) if isinstance(e, dict)],
        'custom': [e for e in lst('custom', 8) if isinstance(e, dict)],
    }

def _resume_sections(d):
    """(heading, [(bold_line, sub_line, [bullets])]) in display order."""
    out = []
    if d['summary']:
        out.append(('Summary', [('', '', [d['summary']])]))
    exp = []
    for e in d['experience']:
        head = ' — '.join(x for x in [str(e.get('role', '')).strip(),
                                      str(e.get('company', '')).strip()] if x)
        pts = [p.strip() for p in str(e.get('points', '')).split('\n') if p.strip()]
        if head or pts:
            exp.append((head, str(e.get('period', '')).strip(), pts))
    if exp:
        out.append(('Experience', exp))
    edu = []
    for e in d['education']:
        head = ' — '.join(x for x in [str(e.get('degree', '')).strip(),
                                      str(e.get('school', '')).strip()] if x)
        if head:
            edu.append((head, str(e.get('period', '')).strip(),
                        [str(e.get('note', '')).strip()] if str(e.get('note', '')).strip() else []))
    if edu:
        out.append(('Education', edu))
    proj = []
    for e in d['projects']:
        if str(e.get('name', '')).strip():
            proj.append((str(e['name']).strip(), '',
                         [str(e.get('desc', '')).strip()] if str(e.get('desc', '')).strip() else []))
    if proj:
        out.append(('Projects', proj))
    for c in d['custom']:
        if str(c.get('title', '')).strip() and str(c.get('body', '')).strip():
            out.append((str(c['title']).strip()[:60],
                        [('', '', [p.strip() for p in str(c['body']).split('\n') if p.strip()])]))
    return out

@app.route('/api/resume/pdf', methods=['POST'])
def api_resume_pdf():
    d = _resume_data(); tpl = d['template']
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.platypus import Spacer, HRFlowable, KeepTogether
    from xml.sax.saxutils import escape as _esc
    accent = colors.HexColor(tpl['accent'])
    serif = tpl['font'] == 'serif'
    F = 'Times-Roman' if serif else 'Helvetica'
    FB = 'Times-Bold' if serif else 'Helvetica-Bold'
    def st(name, **kw):
        base = dict(fontName=F, fontSize=10, leading=14, textColor=colors.HexColor('#1f2937'))
        base.update(kw); return ParagraphStyle(name, **base)
    s_name = st('rn', fontName=FB, fontSize=22, leading=26, textColor=accent)
    s_title = st('rt', fontSize=12, leading=15, textColor=colors.HexColor('#475569'))
    s_contact = st('rc', fontSize=9, leading=12, textColor=colors.HexColor('#475569'))
    s_head = st('rh', fontName=FB, fontSize=12, leading=15, textColor=accent,
                spaceBefore=12, spaceAfter=4)
    s_bold = st('rb', fontName=FB, fontSize=10.5, leading=14, spaceBefore=7)
    s_sub = st('rs', fontSize=9, leading=12, textColor=colors.HexColor('#64748b'))
    s_body = st('rbody', fontSize=10, leading=14, leftIndent=12, bulletIndent=2, spaceBefore=2)
    contact = '  •  '.join(x for x in [d['location'], d['phone'], d['email'], d['link']] if x)
    def section_flow(heading, entries, in_table=False):
        rule = (Table([['']], colWidths=[112 * mm], rowHeights=[1.1])
                if in_table else
                HRFlowable(width='100%', thickness=1.1, color=accent, spaceAfter=4))
        if in_table:
            rule.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), accent),
                                      ('LEFTPADDING', (0, 0), (-1, -1), 0),
                                      ('TOPPADDING', (0, 0), (-1, -1), 0),
                                      ('BOTTOMPADDING', (0, 0), (-1, -1), 4)]))
        flow = [Paragraph(_esc(heading.upper()), s_head), rule]
        for head, sub, pts in entries:
            block = []
            if head:
                block.append(Paragraph(_esc(head), s_bold))
            if sub:
                block.append(Paragraph(_esc(sub), s_sub))
            for p in pts:
                block.append(Paragraph(_esc(p), s_body, bulletText='•'))
            flow.append(KeepTogether(block) if len(block) <= 4 and not in_table else block[0])
            if len(block) > 4 or in_table:
                flow.extend(block[1:])
        return flow
    story = []
    if tpl['layout'] == 'band':
        band = [[Paragraph('<font color="#ffffff"><b>%s</b></font>' % _esc(d['name']),
                           st('bn', fontName=FB, fontSize=22, leading=26, textColor=colors.white))],
                [Paragraph('<font color="#ffffff">%s</font>' % _esc(
                    '  •  '.join(x for x in [d['title'], contact] if x)),
                    st('bc', fontSize=9.5, leading=13, textColor=colors.white))]]
        t = Table(band, colWidths=[170 * mm])
        t.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), accent),
                               ('LEFTPADDING', (0, 0), (-1, -1), 14),
                               ('TOPPADDING', (0, 0), (0, 0), 12),
                               ('BOTTOMPADDING', (0, -1), (-1, -1), 12),
                               ('ROUNDEDCORNERS', [6, 6, 6, 6])]))
        story.append(t)
    elif tpl['layout'] == 'sidebar':
        left = [Paragraph(_esc(d['name']), s_name)]
        if d['title']:
            left.append(Paragraph(_esc(d['title']), s_title))
        left.append(Spacer(1, 8))
        for label, val in [('Contact', contact),
                           ('Skills', '\n'.join('• ' + s for s in d['skills']))]:
            if val:
                left.append(Paragraph(label.upper(), s_head))
                for line in val.split('\n'):
                    left.append(Paragraph(_esc(line), s_contact))
        right = []
        for heading, entries in _resume_sections(d):
            right.extend(section_flow(heading, entries, in_table=True))
        t = Table([[left, right]], colWidths=[52 * mm, 118 * mm])
        t.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'),
                               ('BACKGROUND', (0, 0), (0, 0), colors.HexColor('#f1f5f9')),
                               ('LEFTPADDING', (0, 0), (0, 0), 10),
                               ('LEFTPADDING', (1, 0), (1, 0), 14),
                               ('TOPPADDING', (0, 0), (-1, -1), 6)]))
        story.append(t)
    else:
        story.append(Paragraph(_esc(d['name']), s_name))
        if d['title']:
            story.append(Paragraph(_esc(d['title']), s_title))
        if contact:
            story.append(Paragraph(_esc(contact), s_contact))
        story.append(HRFlowable(width='100%', thickness=1.4, color=accent,
                                spaceBefore=8, spaceAfter=2))
    if tpl['layout'] != 'sidebar':
        for heading, entries in _resume_sections(d):
            story.extend(section_flow(heading, entries))
        if d['skills']:
            story.extend(section_flow('Skills', [('', '', [', '.join(d['skills'])])]))
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                      topMargin=15 * mm, bottomMargin=15 * mm,
                      title=d['name'] + ' Resume').build(story)
    buf.seek(0)
    return send_file(buf, mimetype='application/pdf', as_attachment=True,
                     download_name=(secure_filename(d['name']) or 'resume') + '-resume.pdf')

@app.route('/api/resume/docx', methods=['POST'])
def api_resume_docx():
    d = _resume_data(); tpl = d['template']
    from docx import Document as _Doc
    from docx.shared import Pt, RGBColor, Mm
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    doc = _Doc()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Mm(210), Mm(297)
    sec.left_margin = sec.right_margin = Mm(18)
    sec.top_margin = sec.bottom_margin = Mm(15)
    accent = RGBColor.from_string(tpl['accent'].lstrip('#'))
    font = 'Georgia' if tpl['font'] == 'serif' else 'Calibri'
    def para(text, size=10.5, bold=False, color=None, align=None, before=0, after=2):
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(before)
        p.paragraph_format.space_after = Pt(after)
        if align is not None:
            p.alignment = align
        r = p.add_run(text); r.font.name = font; r.font.size = Pt(size); r.bold = bold
        if color is not None:
            r.font.color.rgb = color
        return p
    contact = '  •  '.join(x for x in [d['location'], d['phone'], d['email'], d['link']] if x)
    para(d['name'], 22, True, accent, after=1)
    if d['title']:
        para(d['title'], 12, False, RGBColor(0x47, 0x55, 0x69), after=1)
    if contact:
        para(contact, 9.5, False, RGBColor(0x47, 0x55, 0x69), after=6)
    for heading, entries in _resume_sections(d):
        para(heading.upper(), 12, True, accent, before=12, after=4)
        for head, sub, pts in entries:
            if head:
                para(head, 10.5, True, before=6, after=1)
            if sub:
                para(sub, 9, False, RGBColor(0x64, 0x74, 0x8b), after=1)
            for pt in pts:
                p = doc.add_paragraph(style='List Bullet')
                p.paragraph_format.space_after = Pt(2)
                r = p.add_run(pt); r.font.name = font; r.font.size = Pt(10.5)
    if d['skills']:
        para('SKILLS', 12, True, accent, before=12, after=4)
        para(', '.join(d['skills']))
    buf = io.BytesIO(); doc.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=(secure_filename(d['name']) or 'resume') + '-resume.docx',
                     mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')

_ATS_STOP = set('''the and for with you your are will this that from have has our who can all any per
job work team years year experience required requirements skills ability strong good excellent
including include includes using use used within across day days role roles candidate candidates
responsibilities qualifications preferred plus etc via into over under more most other such than
then them they their what when where which while about after before between through during'''.split())

@app.route('/api/ats-check', methods=['POST'])
def api_ats_check():
    file, err = require_file()
    if err:
        return err
    jd = str(request.form.get('jd', '') or '')[:20000]
    raw = file.read()
    name = (file.filename or '').lower()
    try:
        if name.endswith('.pdf'):
            doc = fitz.open(stream=raw, filetype='pdf')
            text = '\n'.join(p.get_text() for p in doc)
        elif name.endswith('.docx'):
            from docx import Document as _Doc
            dd = _Doc(io.BytesIO(raw))
            text = '\n'.join(p.text for p in dd.paragraphs)
            for t in dd.tables:
                for row in t.rows:
                    text += '\n' + ' '.join(c.text for c in row.cells)
        else:
            text = raw.decode('utf-8', 'ignore')
    except Exception:
        return jsonify({'error': 'Could not read this resume. Upload a PDF or DOCX file.'}), 400
    if len(text.strip()) < 80:
        return jsonify({'error': 'Very little text could be read — this looks like a scanned/image '
                                 'resume. ATS systems also cannot read it. Use a text-based PDF/DOCX.'}), 400
    low = text.lower()
    words = re.findall(r"[a-z][a-z+#.]{1,30}", low)
    checks = []
    def check(label, ok, tip, weight):
        checks.append({'label': label, 'ok': bool(ok), 'tip': tip, 'weight': weight})
    check('Email found', re.search(r'[\w.+-]+@[\w-]+\.[\w.]+', text),
          'Add a professional email address near the top.', 10)
    check('Phone found', re.search(r'(\+?\d[\d\s-]{8,}\d)', text),
          'Add a mobile number with country code.', 8)
    check('Experience section', 'experience' in low or 'employment' in low,
          'Add a clear "Experience" heading.', 12)
    check('Education section', 'education' in low,
          'Add a clear "Education" heading.', 10)
    check('Skills section', 'skill' in low,
          'Add a "Skills" section with tools/keywords.', 12)
    check('Summary/objective', any(k in low for k in ('summary', 'objective', 'profile')),
          'A 2-3 line summary helps recruiters and ATS.', 6)
    check('Bullet points used', text.count('•') + text.count('- ') >= 3,
          'Use bullet points for achievements, one per line.', 8)
    check('Dates present', bool(re.search(r'(19|20)\d{2}', text)),
          'Add years for jobs and education.', 8)
    check('Length 300-1200 words', 300 <= len(words) <= 1200,
          'Aim for 1-2 pages (about 400-900 words).', 8)
    check('Numbers/results', len(re.findall(r'\d+\s*%|\d+\s*(years|months|projects|clients)', low)) >= 2,
          'Add measurable results, e.g. "improved accuracy by 15%".', 8)
    score = sum(c['weight'] for c in checks if c['ok'])
    max_score = sum(c['weight'] for c in checks)
    missing, matched = [], []
    if jd.strip():
        jd_words = [w for w in re.findall(r"[a-z][a-z+#.]{2,30}", jd.lower())
                    if w not in _ATS_STOP]
        from collections import Counter
        top = [w for w, _ in Counter(jd_words).most_common(40)]
        resume_set = set(words)
        matched = [w for w in top if w in resume_set]
        missing = [w for w in top if w not in resume_set][:15]
        kw_score = round(30 * len(matched) / max(1, len(top)))
        score = round(score * 70 / max_score) + kw_score
        max_score = 100
    else:
        score = round(score * 100 / max_score); max_score = 100
    return jsonify({'score': score, 'max': max_score, 'word_count': len(words),
                    'checks': checks, 'matched_keywords': matched[:20],
                    'missing_keywords': missing,
                    'note': 'Honest keyword + format check only. No tool can guarantee '
                            'shortlisting — every company ATS and recruiter differs.'})

def _letter_pdf(title, lines, filename):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from xml.sax.saxutils import escape as _esc
    buf = io.BytesIO()
    body = ParagraphStyle('lb', fontName='Helvetica', fontSize=11, leading=17,
                          textColor=colors.HexColor('#1f2937'), spaceAfter=10)
    head = ParagraphStyle('lh', fontName='Helvetica-Bold', fontSize=15, leading=19,
                          textColor=colors.HexColor('#0b3b5e'), spaceAfter=14)
    story = [Paragraph(_esc(title), head)] + \
            [Paragraph(_esc(l).replace('\n', '<br/>'), body) for l in lines if l.strip()]
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm,
                      topMargin=18 * mm, bottomMargin=18 * mm, title=title).build(story)
    buf.seek(0)
    return send_file(buf, mimetype='application/pdf', as_attachment=True,
                     download_name=filename)

@app.route('/api/cover-letter', methods=['POST'])
def api_cover_letter():
    f = request.form
    name = str(f.get('name', '')).strip()[:80] or 'Your Name'
    role = str(f.get('role', '')).strip()[:100] or 'the role'
    company = str(f.get('company', '')).strip()[:100] or 'your company'
    exp = str(f.get('experience', '')).strip()[:200]
    skills = str(f.get('skills', '')).strip()[:400]
    why = str(f.get('why', '')).strip()[:800]
    contact = ' • '.join(x for x in [str(f.get('phone', '')).strip(),
                                     str(f.get('email', '')).strip(),
                                     str(f.get('location', '')).strip()] if x)
    lines = [name + ('\n' + contact if contact else ''),
             'Dear Hiring Manager,',
             f'I am writing to apply for the {role} position at {company}.' +
             (f' I bring {exp} of relevant experience.' if exp else ''),
             (f'My key strengths include {skills}. ' if skills else '') +
             (why or 'I focus on accurate, on-time work and clear communication, '
                     'and I would welcome the chance to contribute to your team.'),
             'Thank you for considering my application. I would be glad to discuss '
             'how my experience fits this role in an interview.',
             'Sincerely,\n' + name]
    return _letter_pdf(f'Cover Letter — {role}', lines, 'cover-letter.pdf')

@app.route('/api/resignation-letter', methods=['POST'])
def api_resignation_letter():
    f = request.form
    name = str(f.get('name', '')).strip()[:80] or 'Your Name'
    role = str(f.get('role', '')).strip()[:100]
    company = str(f.get('company', '')).strip()[:100] or 'the company'
    manager = str(f.get('manager', '')).strip()[:80]
    last_day = str(f.get('last_day', '')).strip()[:40]
    reason = str(f.get('reason', '')).strip()[:500]
    lines = [name,
             ('Dear ' + manager + ',') if manager else 'Dear Manager,',
             f'Please accept this letter as formal notice of my resignation from '
             f'my position' + (f' as {role}' if role else '') + f' at {company}.' +
             (f' My last working day will be {last_day}, as per my notice period.'
              if last_day else ''),
             reason or 'This decision was not easy. I am grateful for the '
                       'opportunities, learning and support I received here.',
             'I will do my best to hand over my work smoothly during the notice '
             'period. Thank you again for everything.',
             'Sincerely,\n' + name]
    return _letter_pdf('Resignation Letter', lines, 'resignation-letter.pdf')

if __name__ == '__main__':
    app.run(debug=False, host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
