"""Real local OCR and text-layer PDFs through upload, embedding and publication."""
from io import BytesIO
from uuid import uuid4

import pytest
from pypdf import PdfReader

from knowledge_platform.db import connect
from knowledge_platform.knowledge.worker import ImportWorker
from test_knowledge_http import admin, settings

TEXT_GOLDEN = "Refund applications must arrive within seven days."
SCAN_GOLDEN = "Customs clearance requires a commercial invoice."
HEADER_GOLDEN = "POLICY"


def pdf_bytes(kind):
    import fitz

    with fitz.open() as document:
        if kind in {"text", "mixed"}:
            page = document.new_page(width=720, height=240)
            page.insert_text((40, 100), TEXT_GOLDEN, fontsize=22)
        if kind in {"scan", "mixed", "header_scan"}:
            with fitz.open() as original:
                page = original.new_page(width=720, height=240)
                page.insert_text((40, 100), SCAN_GOLDEN, fontsize=22)
                image = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                page = document.new_page(width=720, height=240)
                page.insert_image(page.rect, stream=image.tobytes("png"))
                if kind == "header_scan":
                    page.insert_text((40, 30), HEADER_GOLDEN, fontsize=14)
        return document.tobytes(deflate=True)


@pytest.mark.parametrize("kind", ["text", "scan", "mixed", "header_scan"])
def test_real_pdf_golden_text_is_embedded_published_and_keeps_page_sources(admin, settings, kind):
    settings.knowledge_pdf_ocr = "local"
    payload = pdf_bytes(kind)
    pages = list(PdfReader(BytesIO(payload)).pages)
    expected_sources = []
    expected_text = []
    if kind in {"text", "mixed"}:
        assert pages[0].extract_text().strip() == TEXT_GOLDEN
        expected_sources.append((1, "text_layer"))
        expected_text.append(TEXT_GOLDEN)
    if kind in {"scan", "mixed", "header_scan"}:
        if kind == "header_scan":
            assert pages[-1].extract_text().strip() == HEADER_GOLDEN
            expected_text.append(HEADER_GOLDEN + "\n" + SCAN_GOLDEN)
        else:
            assert not pages[-1].extract_text().strip()
            expected_text.append(SCAN_GOLDEN)
        assert pages[-1].images
        expected_sources.append((len(pages), "local_ocr"))
    response = admin.post("/api/documents/import", files={
        "files": (f"golden-{kind}.pdf", payload, "application/pdf")},
        headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 202, response.text
    task = response.json()["items"][0]
    assert task["status"] == "queued", task
    assert ImportWorker(settings).run_once(task_id=task["id"])
    done = admin.get(f"/api/tasks/{task['id']}")
    assert done.json()["status"] == "ready", done.text
    row = next(row for row in admin.get("/api/documents?view=manage").json()["items"]
               if row["id"] == task["document_id"])
    granted = admin.put(f"/api/documents/{task['document_id']}/acl",
                        json={"revision": row["revision"], "global": True})
    assert granted.status_code == 200, granted.text
    content = admin.get(f"/api/documents/{task['document_id']}")
    assert content.status_code == 200, content.text
    assert content.json()["published_version"]
    assert content.json()["content"] == "\n\n".join(expected_text) + "\n"
    with connect(settings) as db:
        version = db.execute(
            "SELECT chunk_manifest,source_catalog FROM knowledge_document_versions WHERE document_id=%s",
            (task["document_id"],)).fetchone()
        receipts = db.execute("SELECT receipt FROM knowledge_model_receipts WHERE task_id=%s",
                              (task["id"],)).fetchall()
    assert receipts and all(row["receipt"]["outcome"] == "succeeded" for row in receipts)
    assert [(source["locator"]["pdf_page_number"], source["locator"]["extraction_method"])
            for source in version["source_catalog"] if source["kind"] == "pdf_page"] == expected_sources
    assert " ".join("".join(chunk["text"] for chunk in version["chunk_manifest"]).split()) == " ".join(" ".join(expected_text).split())
    chunks = admin.get(f"/api/documents/{task['document_id']}/chunks")
    assert chunks.status_code == 200 and chunks.json()["items"]
    assert admin.get(f"/api/documents/{task['document_id']}/download").content == payload
