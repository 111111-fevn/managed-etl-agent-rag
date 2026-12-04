"""Local CPU OCR adapter for scanned PDF pages."""


def extract_local_ocr(data: bytes, source, page_numbers: list[int], language: str = "ch"):
    import fitz
    from rapidocr_onnxruntime import RapidOCR
    from .models import ContentSource, ConversionResult

    engine = RapidOCR()
    markdown = ""
    sources = []
    with fitz.open(stream=data, filetype="pdf") as reader:
        for index, number in enumerate(page_numbers):
            page = reader.load_page(index)
            pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            result, _ = engine(pixmap.tobytes("png"))
            text = "\n".join(item[1] for item in (result or []) if item[1].strip()).strip()
            if not text:
                return ConversionResult(None, source, sources, error=f"No usable local OCR body for PDF page {number}")
            if markdown:
                markdown += "\n"
            start = len(markdown)
            markdown += text + "\n"
            sources.append(ContentSource(start, len(markdown), number, "local_ocr"))
    return ConversionResult(markdown, source, sources, warnings=[
        f"PDF OCR used local CPU engine ({language}); no document bytes were sent to a hosted service"
    ])
