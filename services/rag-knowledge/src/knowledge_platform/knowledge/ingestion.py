"""Only adaptation of report-local IDs into stable platform evidence identities."""
from dataclasses import replace
from functools import lru_cache
import hashlib
from importlib import import_module
from pathlib import Path

from ..token_counting import count_tokens

parsing = import_module("app.modules.1_documentIngestionAndParsing")
chunking = import_module("app.modules.2_documentChunking")
retrieval = import_module("app.modules.4_retrievalAndFusion")


@lru_cache(maxsize=8)
def _cached_file_sha256(path_str: str, mtime_ns: int, size: int) -> str:
    return hashlib.sha256(Path(path_str).read_bytes()).hexdigest()


def tokenizer_revision(settings):
    target = Path(settings.knowledge_tokenizer_path)
    stat = target.stat()
    return _cached_file_sha256(str(target), stat.st_mtime_ns, stat.st_size)


def parse_and_chunk(task, settings):
    raw = bytes(task["content"])
    format = "txt" if task["action"] in {"create", "revise"} else Path(task["original_filename"]).suffix.lower().lstrip(".")
    options = {}
    if format == "pdf":
        options["ocr_mode"] = settings.knowledge_pdf_ocr
        options["ocr_language"] = settings.knowledge_pdf_ocr_language
    report = parsing.convert_bytes(raw, format=format, source=f"upload:{task['upload_id']}",
                                   business_id=task["document_id"], version=task["document_version"], **options)
    if len(report.documents) != 1 or not report.documents[0].body.strip():
        raise ValueError("empty_or_invalid_txt")
    original = report.documents[0]
    document = replace(original, id=task["document_id"])
    result = chunking.chunk_document(document, config=chunking.ChunkingConfig(
        size=480, count_mode="tokens", token_counter=lambda text: count_tokens(settings, text), strategy="fixed"))
    if not result.chunks or len(result.chunks) > settings.knowledge_max_chunks:
        raise ValueError("chunk_budget_exceeded")
    catalog = [{"id": source.id, "kind": source.kind, "locator": source.locator} for source in document.sources]
    records = []
    for chunk in result.chunks:
        if count_tokens(settings, chunk.text) > 512:
            raise ValueError("token_budget_exceeded")
        record = retrieval.ContentRecord.from_chunk(chunk, knowledge_base_id=task["kb_id"],
                 document_version=task["document_version"], chunk_version=task["chunk_revision"])
        records.append(replace(record, source={**record.source, "catalog": catalog},
                               metadata={**record.metadata, "category": task["category"]}))
    return {"body": document.body, "parse_report": report.to_dict(), "source_catalog": catalog,
            "id_map": {"documents": {original.id: document.id}, "document_version": task["document_version"]},
            "chunk_manifest": [{"identity": record.identity.key, "text": record.text, "source": record.source,
                                "metadata": record.metadata} for record in records]}


def records_from_manifest(manifest):
    return [retrieval.ContentRecord(retrieval.EvidenceIdentity.from_key(row["identity"]), row["text"],
                                    row["source"], row["metadata"]) for row in manifest]
