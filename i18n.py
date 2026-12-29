"""Original i18n layer for likepdf.in (23 languages).
WSGI middleware: /<lang>/ and /<lang>/<tool> serve the existing page with
html lang/dir, canonical + hreflang, an original language selector, and
genuine UI/tool-name translations applied to matching text nodes.
No reference site design/content copied.
"""
import json, re

# code: (native name, hreflang, dir)
LANGS = {
 'en':('English','en','ltr'),'hi':('हिन्दी','hi','ltr'),
 'pt-br':('Português (Brasil)','pt-BR','ltr'),'pt':('Português (Portugal)','pt-PT','ltr'),
 'es':('Español','es','ltr'),'fr':('Français','fr','ltr'),'de':('Deutsch','de','ltr'),
 'it':('Italiano','it','ltr'),'nl':('Nederlands','nl','ltr'),'ru':('Русский','ru','ltr'),
 'tr':('Türkçe','tr','ltr'),'pl':('Polski','pl','ltr'),'sl':('Slovenščina','sl','ltr'),
 'zh':('中文（简体）','zh-Hans','ltr'),'zh-tw':('中文（繁體）','zh-Hant','ltr'),
 'ja':('日本語','ja','ltr'),'ko':('한국어','ko','ltr'),'ar':('العربية','ar','rtl'),
 'kk':('Қазақша','kk','ltr'),'fa':('فارسی','fa','rtl'),
 'id':('Bahasa Indonesia','id','ltr'),'ms':('Bahasa Melayu','ms','ltr'),
 'vi':('Tiếng Việt','vi','ltr'),'th':('ไทย','th','ltr'),
}
KEYS = ["PDF Tools","Image Tools","Video Tools","Resume","Blog","About","Live Editor",
"No sign-up","No watermark","Free online","Drop your file here","Choose file",
"Merge PDF","Compress PDF","Split PDF","Edit PDF","JPG to PDF","PDF to Word",
"Passport Photo","Home","Download","Upload","Convert","Language","Free PDF Tools Online"]
# genuine translations, aligned with KEYS
T = {
'hi':["PDF टूल्स","इमेज टूल्स","वीडियो टूल्स","रिज़्यूमे","ब्लॉग","हमारे बारे में","लाइव एडिटर","साइन-अप नहीं","वॉटरमार्क नहीं","मुफ़्त ऑनलाइन","अपनी फ़ाइल यहाँ डालें","फ़ाइल चुनें","PDF जोड़ें","PDF छोटा करें","PDF बाँटें","PDF एडिट करें","JPG से PDF","PDF से Word","पासपोर्ट फोटो","होम","डाउनलोड","अपलोड","बदलें","भाषा","मुफ़्त PDF टूल्स ऑनलाइन"],
'pt-br':["Ferramentas PDF","Ferramentas de imagem","Ferramentas de vídeo","Currículo","Blog","Sobre","Editor ao vivo","Sem cadastro","Sem marca d'água","Grátis online","Solte seu arquivo aqui","Escolher arquivo","Juntar PDF","Comprimir PDF","Dividir PDF","Editar PDF","JPG para PDF","PDF para Word","Foto de passaporte","Início","Baixar","Enviar","Converter","Idioma","Ferramentas PDF grátis online"],
'pt':["Ferramentas PDF","Ferramentas de imagem","Ferramentas de vídeo","Currículo","Blog","Sobre","Editor ao vivo","Sem registo","Sem marca de água","Grátis online","Largue o seu ficheiro aqui","Escolher ficheiro","Juntar PDF","Comprimir PDF","Dividir PDF","Editar PDF","JPG para PDF","PDF para Word","Fotografia de passaporte","Início","Transferir","Carregar","Converter","Idioma","Ferramentas PDF grátis online"],
'es':["Herramientas PDF","Herramientas de imagen","Herramientas de video","Currículum","Blog","Acerca de","Editor en vivo","Sin registro","Sin marca de agua","Gratis en línea","Suelta tu archivo aquí","Elegir archivo","Unir PDF","Comprimir PDF","Dividir PDF","Editar PDF","JPG a PDF","PDF a Word","Foto de pasaporte","Inicio","Descargar","Subir","Convertir","Idioma","Herramientas PDF gratis en línea"],
'fr':["Outils PDF","Outils image","Outils vidéo","CV","Blog","À propos","Éditeur en direct","Sans inscription","Sans filigrane","Gratuit en ligne","Déposez votre fichier ici","Choisir un fichier","Fusionner PDF","Compresser PDF","Diviser PDF","Modifier PDF","JPG en PDF","PDF en Word","Photo de passeport","Accueil","Télécharger","Envoyer","Convertir","Langue","Outils PDF gratuits en ligne"],
'de':["PDF-Werkzeuge","Bildwerkzeuge","Videowerkzeuge","Lebenslauf","Blog","Über uns","Live-Editor","Keine Anmeldung","Kein Wasserzeichen","Kostenlos online","Datei hier ablegen","Datei auswählen","PDF zusammenführen","PDF komprimieren","PDF teilen","PDF bearbeiten","JPG zu PDF","PDF zu Word","Passfoto","Startseite","Herunterladen","Hochladen","Umwandeln","Sprache","Kostenlose PDF-Werkzeuge online"],
'it':["Strumenti PDF","Strumenti immagine","Strumenti video","Curriculum","Blog","Chi siamo","Editor live","Nessuna registrazione","Nessuna filigrana","Gratis online","Trascina qui il file","Scegli file","Unisci PDF","Comprimi PDF","Dividi PDF","Modifica PDF","JPG in PDF","PDF in Word","Foto tessera","Home","Scarica","Carica","Converti","Lingua","Strumenti PDF gratuiti online"],
'nl':["PDF-tools","Afbeeldingstools","Videotools","Cv","Blog","Over ons","Live-editor","Geen aanmelding","Geen watermerk","Gratis online","Sleep je bestand hierheen","Kies bestand","PDF samenvoegen","PDF comprimeren","PDF splitsen","PDF bewerken","JPG naar PDF","PDF naar Word","Pasfoto","Home","Downloaden","Uploaden","Converteren","Taal","Gratis PDF-tools online"],
'ru':["Инструменты PDF","Инструменты изображений","Видеоинструменты","Резюме","Блог","О нас","Онлайн-редактор","Без регистрации","Без водяных знаков","Бесплатно онлайн","Перетащите файл сюда","Выбрать файл","Объединить PDF","Сжать PDF","Разделить PDF","Редактировать PDF","JPG в PDF","PDF в Word","Фото на паспорт","Главная","Скачать","Загрузить","Преобразовать","Язык","Бесплатные инструменты PDF онлайн"],
'tr':["PDF Araçları","Görsel Araçları","Video Araçları","Özgeçmiş","Blog","Hakkımızda","Canlı Düzenleyici","Kayıt yok","Filigran yok","Ücretsiz çevrimiçi","Dosyanızı buraya bırakın","Dosya seç","PDF Birleştir","PDF Sıkıştır","PDF Böl","PDF Düzenle","JPG'den PDF'ye","PDF'den Word'e","Vesikalık Fotoğraf","Ana sayfa","İndir","Yükle","Dönüştür","Dil","Ücretsiz PDF Araçları Çevrimiçi"],
'pl':["Narzędzia PDF","Narzędzia obrazów","Narzędzia wideo","CV","Blog","O nas","Edytor na żywo","Bez rejestracji","Bez znaku wodnego","Za darmo online","Upuść plik tutaj","Wybierz plik","Połącz PDF","Kompresuj PDF","Podziel PDF","Edytuj PDF","JPG do PDF","PDF do Word","Zdjęcie paszportowe","Strona główna","Pobierz","Prześlij","Konwertuj","Język","Darmowe narzędzia PDF online"],
'sl':["Orodja PDF","Orodja za slike","Video orodja","Življenjepis","Blog","O nas","Urejevalnik v živo","Brez prijave","Brez vodnega žiga","Brezplačno na spletu","Spustite datoteko sem","Izberi datoteko","Združi PDF","Stisni PDF","Razdelni PDF","Uredi PDF","JPG v PDF","PDF v Word","Fotografija za potni list","Domov","Prenesi","Naloži","Pretvori","Jezik","Brezplačna orodja PDF na spletu"],
'zh':["PDF 工具","图片工具","视频工具","简历","博客","关于我们","在线编辑器","无需注册","无水印","免费在线","将文件拖到这里","选择文件","合并 PDF","压缩 PDF","拆分 PDF","编辑 PDF","JPG 转 PDF","PDF 转 Word","护照照片","首页","下载","上传","转换","语言","免费在线 PDF 工具"],
'zh-tw':["PDF 工具","圖片工具","影片工具","履歷","部落格","關於我們","線上編輯器","免註冊","無浮水印","免費線上","將檔案拖到這裡","選擇檔案","合併 PDF","壓縮 PDF","拆分 PDF","編輯 PDF","JPG 轉 PDF","PDF 轉 Word","護照照片","首頁","下載","上傳","轉換","語言","免費線上 PDF 工具"],
'ja':["PDFツール","画像ツール","動画ツール","履歴書","ブログ","私たちについて","ライブエディター","登録不要","透かしなし","無料オンライン","ここにファイルをドロップ","ファイルを選択","PDFを結合","PDFを圧縮","PDFを分割","PDFを編集","JPGからPDF","PDFからWord","パスポート写真","ホーム","ダウンロード","アップロード","変換","言語","無料オンラインPDFツール"],
'ko':["PDF 도구","이미지 도구","동영상 도구","이력서","블로그","소개","라이브 편집기","가입 불필요","워터마크 없음","무료 온라인","여기에 파일을 놓으세요","파일 선택","PDF 병합","PDF 압축","PDF 분할","PDF 편집","JPG를 PDF로","PDF를 Word로","여권 사진","홈","다운로드","업로드","변환","언어","무료 온라인 PDF 도구"],
'ar':["أدوات PDF","أدوات الصور","أدوات الفيديو","السيرة الذاتية","المدونة","من نحن","المحرر المباشر","بدون تسجيل","بدون علامة مائية","مجاني عبر الإنترنت","أسقط ملفك هنا","اختر ملفًا","دمج PDF","ضغط PDF","تقسيم PDF","تحرير PDF","JPG إلى PDF","PDF إلى Word","صورة جواز السفر","الرئيسية","تنزيل","رفع","تحويل","اللغة","أدوات PDF مجانية عبر الإنترنت"],
'kk':["PDF құралдары","Сурет құралдары","Бейне құралдары","Түйіндеме","Блог","Біз туралы","Тікелей редактор","Тіркеусіз","Су белгісінсіз","Тегін онлайн","Файлды осында тастаңыз","Файлды таңдау","PDF біріктіру","PDF қысу","PDF бөлу","PDF өңдеу","JPG-ден PDF-ге","PDF-ден Word-ке","Паспорт фотосы","Басты бет","Жүктеп алу","Жүктеу","Түрлендіру","Тіл","Тегін онлайн PDF құралдары"],
'fa':["ابزارهای PDF","ابزارهای تصویر","ابزارهای ویدیو","رزومه","وبلاگ","درباره ما","ویرایشگر زنده","بدون ثبت‌نام","بدون واترمارک","رایگان آنلاین","فایل را اینجا رها کنید","انتخاب فایل","ادغام PDF","فشرده‌سازی PDF","تقسیم PDF","ویرایش PDF","JPG به PDF","PDF به Word","عکس گذرنامه","خانه","دانلود","بارگذاری","تبدیل","زبان","ابزارهای رایگان PDF آنلاین"],
'id':["Alat PDF","Alat Gambar","Alat Video","Resume","Blog","Tentang","Editor Langsung","Tanpa daftar","Tanpa watermark","Gratis online","Letakkan file Anda di sini","Pilih file","Gabung PDF","Kompres PDF","Pisah PDF","Edit PDF","JPG ke PDF","PDF ke Word","Foto Paspor","Beranda","Unduh","Unggah","Konversi","Bahasa","Alat PDF Gratis Online"],
'ms':["Alat PDF","Alat Imej","Alat Video","Resume","Blog","Tentang Kami","Editor Langsung","Tanpa daftar","Tanpa tera air","Percuma dalam talian","Letakkan fail anda di sini","Pilih fail","Gabung PDF","Mampatkan PDF","Pisah PDF","Edit PDF","JPG ke PDF","PDF ke Word","Foto Pasport","Laman Utama","Muat Turun","Muat Naik","Tukar","Bahasa","Alat PDF Percuma Dalam Talian"],
'vi':["Công cụ PDF","Công cụ hình ảnh","Công cụ video","Hồ sơ","Blog","Giới thiệu","Trình chỉnh sửa trực tiếp","Không cần đăng ký","Không dấu nước","Miễn phí trực tuyến","Thả tệp của bạn vào đây","Chọn tệp","Ghép PDF","Nén PDF","Tách PDF","Chỉnh sửa PDF","JPG sang PDF","PDF sang Word","Ảnh hộ chiếu","Trang chủ","Tải xuống","Tải lên","Chuyển đổi","Ngôn ngữ","Công cụ PDF miễn phí trực tuyến"],
'th':["เครื่องมือ PDF","เครื่องมือรูปภาพ","เครื่องมือวิดีโอ","เรซูเม่","บล็อก","เกี่ยวกับเรา","ตัวแก้ไขสด","ไม่ต้องสมัคร","ไม่มีลายน้ำ","ฟรีออนไลน์","วางไฟล์ของคุณที่นี่","เลือกไฟล์","รวม PDF","บีบอัด PDF","แยก PDF","แก้ไข PDF","JPG เป็น PDF","PDF เป็น Word","รูปหนังสือเดินทาง","หน้าแรก","ดาวน์โหลด","อัปโหลด","แปลง","ภาษา","เครื่องมือ PDF ฟรีออนไลน์"],
}
assert all(len(v)==len(KEYS) for v in T.values())

def selector_html(lang, path):
    items = "".join(
        f'<a href="/{c}{path}" hreflang="{h}"{" aria-current=true" if c==lang else ""}>{n}</a>'
        for c,(n,h,d) in LANGS.items())
    return (f'<div id="lp-lang"><button aria-haspopup="true">🌐 {LANGS[lang][0]}</button>'
            f'<nav>{items}</nav></div><style>#lp-lang{{position:fixed;right:14px;bottom:14px;z-index:9999;'
            'font-family:system-ui}#lp-lang button{background:#0369a1;color:#fff;border:0;border-radius:999px;'
            'padding:10px 16px;font-weight:700;cursor:pointer;box-shadow:0 4px 14px rgba(0,0,0,.25)}'
            '#lp-lang nav{display:none;position:absolute;right:0;bottom:48px;background:#fff;border:1px solid #e2e8f0;'
            'border-radius:14px;padding:8px;max-height:60vh;overflow:auto;width:230px;box-shadow:0 10px 30px rgba(0,0,0,.2)}'
            '#lp-lang:hover nav,#lp-lang:focus-within nav{display:block}#lp-lang a{display:block;padding:7px 10px;'
            'color:#0f172a;text-decoration:none;border-radius:8px}#lp-lang a:hover{background:#f0f9ff}</style>')

def inject(html, lang, path):
    name,hreflang,direction = LANGS[lang]
    html = re.sub(r'<html[^>]*>', f'<html lang="{hreflang}" dir="{direction}">', html, count=1)
    base = f"https://www.likepdf.in{path}" if lang == "en" else f"https://www.likepdf.in/{lang}{path}"
    links = f'<link rel="canonical" href="{base}">'
    links += "".join(f'<link rel="alternate" hreflang="{h}" href="https://www.likepdf.in{path if c == "en" else "/" + c + path}">'
                      for c,(n,h,d) in LANGS.items())
    links += f'<link rel="alternate" hreflang="x-default" href="https://www.likepdf.in{path}">'
    html = re.sub(r'<link rel="canonical"[^>]*>', '', html)
    html = html.replace('https://likepdf.in', 'https://www.likepdf.in')
    html = html.replace('</head>', links + '</head>', 1)
    if lang in T:
        mapping = dict(zip(KEYS, T[lang]))
        script = ('<script>const M=' + json.dumps(mapping, ensure_ascii=False) + ';'
                  'document.querySelectorAll("a,h1,h2,h3,button,span,p,li,label").forEach(e=>{'
                  'const t=e.textContent.trim();if(M[t]&&e.children.length===0)e.textContent=M[t]});'
                  f'document.title=M["Free PDF Tools Online"]+" | LikePDF";</script>')
    else:
        script = ''
    return html.replace('</body>', selector_html(lang, path) + script + '</body>', 1)

class I18nMiddleware:
    def __init__(self, app): self.app = app
    def __call__(self, environ, start_response):
        path = environ.get('PATH_INFO','/')
        # Never buffer uploads/downloads/API/static: Render memory is tight.
        if environ.get('REQUEST_METHOD','GET') != 'GET' or path.startswith(('/static/','/api/','/download','/uploads/','/outputs/')) or '.' in path.rsplit('/',1)[-1]:
            return self.app(environ, start_response)
        m = re.match(r'^/(%s)(/.*)?$' % '|'.join(sorted(LANGS, key=len, reverse=True)), path)
        if not m:
            # still add selector (English) on HTML pages
            return self._serve(environ, start_response, 'en', path, rewrite=False)
        lang, rest = m.group(1), m.group(2) or '/'
        environ['PATH_INFO'] = rest
        return self._serve(environ, start_response, lang, rest, rewrite=True)
    def _serve(self, environ, start_response, lang, path, rewrite):
        status, headers, body = [], [], []
        def sr(s, h, exc=None):
            status.append(s); headers.extend(h)
        chunks = self.app(environ, sr)
        data = b''.join(chunks)
        ctype = dict(headers).get('Content-Type','')
        if 'text/html' in ctype and status and status[0].startswith('200'):
            try:
                data = inject(data.decode('utf-8'), lang, path).encode('utf-8')
            except Exception:
                pass
        headers = [(k,v) for k,v in headers if k.lower() != 'content-length']
        headers.append(('Content-Length', str(len(data))))
        start_response(status[0], headers)
        return [data]

def sitemap_lang_urls(paths):
    out = []
    for p in paths:
        for c,(n,h,d) in LANGS.items():
            alts = "".join(f'<xhtml:link rel="alternate" hreflang="{hh}" href="https://www.likepdf.in/{cc}{p}"/>'
                           for cc,(nn,hh,dd) in LANGS.items())
            out.append(f"<url><loc>https://www.likepdf.in/{c}{p}</loc>{alts}</url>")
    return ''.join(out)
