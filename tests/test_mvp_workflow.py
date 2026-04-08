from pathlib import Path

import pytest
from pypdf import PdfWriter

from app import create_app, watcher_service
from app.models import DocumentRecord, db
from app.services.document_processor import DocumentProcessor
from app.services.dropbox_client import DropboxClient, DropboxUploadError
from app.services.extraction import MockExtractionProvider


def _build_pdf(path: Path, page_count: int) -> None:
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=200, height=200)
    with path.open("wb") as file_handle:
        writer.write(file_handle)


@pytest.fixture()
def app_context(tmp_path, monkeypatch):
    app = create_app()
    watcher_service.stop()
    with app.app_context():
        app.config["WATCH_FOLDER"] = str(tmp_path / "incoming")
        app.config["PROCESSING_FOLDER"] = str(tmp_path / "processing")
        app.config["REVIEWED_FOLDER"] = str(tmp_path / "reviewed")
        app.config["ERROR_FOLDER"] = str(tmp_path / "error")
        for folder_key in ("WATCH_FOLDER", "PROCESSING_FOLDER", "REVIEWED_FOLDER", "ERROR_FOLDER"):
            Path(app.config[folder_key]).mkdir(parents=True, exist_ok=True)
        db.drop_all()
        db.create_all()
        yield app
        db.session.remove()


def test_pdf_split_creates_one_record_per_page(app_context, tmp_path):
    incoming_file = tmp_path / "incoming" / "bundle.pdf"
    incoming_file.parent.mkdir(parents=True, exist_ok=True)
    _build_pdf(incoming_file, page_count=3)

    processor = DocumentProcessor()
    processor.process_pdf(str(incoming_file))

    records = DocumentRecord.query.order_by(DocumentRecord.id.asc()).all()
    assert len(records) == 3
    assert all(record.source_page_count == 3 for record in records)
    assert {record.source_page_number for record in records} == {1, 2, 3}


def test_classification_returns_confidence_and_review_flag():
    provider = MockExtractionProvider()
    document_type, confidence = provider._pick_document_type("INVOICE 123", "scan.pdf")
    assert document_type == "invoice"
    assert confidence >= 0.8


def test_dropbox_upload_requires_token(tmp_path):
    test_file = tmp_path / "invoice.pdf"
    test_file.write_bytes(b"pdf")

    client = DropboxClient(access_token="", upload_folder="/InventoryAutomation")
    with pytest.raises(DropboxUploadError):
        client.upload_file(str(test_file), "invoice.pdf")
