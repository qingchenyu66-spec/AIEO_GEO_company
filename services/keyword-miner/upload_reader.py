"""Local document extraction and Chinese/English OCR for uploaded business materials."""
import base64
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import zipfile
from html.parser import HTMLParser

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 200_000
MAX_PAGES = 30
FORMATS = {".txt", ".md", ".csv", ".json", ".html", ".htm", ".pdf",
           ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".rtf",
           ".jpg", ".jpeg", ".png"}
_UPLOAD_SLOT = threading.BoundedSemaphore(1)


def read_upload(filename, encoded):
    suffix = Path(str(filename or "")).suffix.lower()
    if suffix not in FORMATS:
        raise ValueError("不支持该文件格式，请选择页面列出的格式。")
    if not isinstance(encoded, str) or len(encoded) > (MAX_FILE_BYTES * 4 // 3 + 8):
        raise ValueError("文件超过10MB，请压缩或拆分后上传。")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        raise ValueError("文件数据无效，请重新选择文件。") from None
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("文件为空或超过10MB。")
    if not _UPLOAD_SLOT.acquire(blocking=False):
        raise ValueError("正在解析其他资料，请稍后重试。")
    try:
        with tempfile.TemporaryDirectory(prefix="geo-upload-") as directory:
            source = Path(directory) / ("input" + suffix)
            source.write_bytes(data)
            output = Path(directory) / "result.txt"
            process = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), str(source), str(output)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                env={**os.environ, "OMP_THREAD_LIMIT": "1"},
            )
            try:
                code = process.wait(timeout=240)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise ValueError("资料解析超时，请减少页数或拆分文件。") from None
            if code != 0:
                error = output.with_suffix(".error")
                message = error.read_text(encoding="utf-8") if error.exists() else "文件解析失败，请确认文件可打开、未加密且未损坏。"
                raise ValueError(message)
            text = output.read_text(encoding="utf-8").strip()
            if not text:
                raise ValueError("未识别到可用文字，请上传更清晰的文件。")
            if len(text) > MAX_TEXT_CHARS:
                raise ValueError("资料文字超过20万字，请拆分上传。")
            return text
    finally:
        _UPLOAD_SLOT.release()


def _decode(data):
    encodings = ("utf-16",) if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except UnicodeError:
            continue
    raise ValueError("无法识别文本编码")


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"p", "div", "br", "tr", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _ocr(data):
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 40_000_000:
            raise ValueError("图片尺寸过大")
        image = ImageOps.exif_transpose(image).convert("RGB")
        image.thumbnail((4000, 4000))
        buf = io.BytesIO()
        image.save(buf, format="PNG")
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", "chi_sim+eng", "--psm", "3"],
        input=buf.getvalue(), capture_output=True, check=True, timeout=45,
    )
    return result.stdout.decode("utf-8").strip()


def _pdf(path):
    import pymupdf
    parts = []
    with pymupdf.open(path) as document:
        if document.needs_pass or len(document) > MAX_PAGES:
            raise ValueError("PDF加密或超过30页")
        for index, page in enumerate(document):
            text = page.get_text("text", sort=True).strip()
            # OCR scans and mixed pages so embedded screenshots are also extracted.
            ocr = ""
            if not text or page.get_images():
                scale = min(2.5, 4000 / max(page.rect.width, page.rect.height))
                pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                ocr = _ocr(pix.tobytes("png"))
            lines = list(dict.fromkeys(line.strip() for line in (text + "\n" + ocr).splitlines() if line.strip()))
            parts.append(f"【第{index + 1}页】\n" + "\n".join(lines))
    return "\n\n".join(parts) if any(part.split("\n", 1)[-1] for part in parts) else ""


def _office_pdf(path):
    out = path.parent / "converted"
    out.mkdir()
    profile = path.parent / "office-profile"
    subprocess.run(
        ["libreoffice", "-env:UserInstallation=" + profile.as_uri(), "--headless",
         "--convert-to", "pdf", "--outdir", str(out), str(path)],
        capture_output=True, timeout=90, check=True,
    )
    pdf = out / (path.stem + ".pdf")
    if not pdf.exists():
        raise ValueError("文档转换失败")
    return _pdf(pdf)


def _spreadsheet(path):
    parts = []
    if path.suffix == ".xls":
        import xlrd
        book = xlrd.open_workbook(path)
        for sheet in book.sheets():
            parts.append("【工作表 " + sheet.name + "】")
            for row in sheet.get_rows():
                parts.append("\t".join(str(cell.value) for cell in row if cell.value != ""))
    else:
        import openpyxl
        book = openpyxl.load_workbook(path, read_only=True, data_only=False, keep_links=False)
        try:
            for sheet in book:
                parts.append("【工作表 " + sheet.title + "】")
                for row in sheet.iter_rows(values_only=True):
                    if any(value is not None for value in row):
                        parts.append("\t".join("" if value is None else str(value) for value in row))
        finally:
            book.close()
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if name.startswith("xl/media/") and Path(name).suffix.lower() in {".png", ".jpg", ".jpeg"}:
                    parts.append(_ocr(archive.read(name)))
    if path.suffix == ".xls":
        parts.append(_office_pdf(path))
    return "\n".join(parts)


def extract(path):
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md", ".csv", ".json"}:
        return _decode(path.read_bytes())
    if suffix in {".html", ".htm"}:
        parser = _HTMLText()
        parser.feed(_decode(path.read_bytes()))
        return "".join(parser.parts)
    if suffix in {".jpg", ".jpeg", ".png"}:
        return _ocr(path.read_bytes())
    if suffix == ".pdf":
        return _pdf(path)
    if suffix in {".xls", ".xlsx"}:
        return _spreadsheet(path)
    if suffix in {".doc", ".docx", ".ppt", ".pptx", ".rtf"}:
        return _office_pdf(path)
    raise ValueError("不支持的文件格式")


if __name__ == "__main__":
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (180, 180))
    source, target = map(Path, sys.argv[1:])
    try:
        # Check ZIP expansion before Office parsers load embedded files.
        if zipfile.is_zipfile(source):
            with zipfile.ZipFile(source) as archive:
                if sum(entry.file_size for entry in archive.infolist()) > 100 * 1024**2:
                    raise ValueError("文档解压体积超过100MB，请拆分上传。")
        content = extract(source)
        if len(content) > MAX_TEXT_CHARS:
            raise ValueError("资料文字超过20万字，请拆分上传。")
        target.write_text(content, encoding="utf-8")
    except Exception as exc:
        message = str(exc) if isinstance(exc, ValueError) else "文件解析失败，请确认文件可打开、未加密且未损坏。"
        target.with_suffix(".error").write_text(message, encoding="utf-8")
        sys.exit(1)
