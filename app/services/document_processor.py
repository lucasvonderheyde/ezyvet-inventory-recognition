import shutil
import time
from datetime import datetime
from pathlib import Path

from flask import current_app
from pypdf import PdfReader, PdfWriter

from ..models import DocumentRecord, LineItem, db
from .extraction import dump_raw_payload, provider_from_name


class DocumentProcessor:
    def process_incoming_folder(self) -> int:
        watch_dir = Path(current_app.config["WATCH_FOLDER"])
        processed_count = 0
        for pdf_path in sorted(watch_dir.glob("*.pdf")):
            record = self.process_pdf(str(pdf_path))
            if record:
                processed_count += 1
        return processed_count

    def recover_processing_folder(self) -> int:
        processing_dir = Path(current_app.config["PROCESSING_FOLDER"])
        recovered_count = 0
        for pdf_path in sorted(processing_dir.glob("*.pdf")):
            existing_record = DocumentRecord.query.filter_by(current_file_path=str(pdf_path)).first()
            if existing_record:
                continue
            record = self.process_existing_processing_pdf(str(pdf_path))
            if record:
                recovered_count += 1
        return recovered_count

    def wait_for_stable_file(self, file_path: str) -> bool:
        path = Path(file_path)
        interval = current_app.config["FILE_STABILITY_CHECK_INTERVAL"]
        required_passes = current_app.config["FILE_STABILITY_REQUIRED_PASSES"]
        stable_passes = 0
        previous_size = -1

        while stable_passes < required_passes:
            if not path.exists():
                return False

            current_size = path.stat().st_size
            if current_size == previous_size and current_size > 0:
                stable_passes += 1
            else:
                stable_passes = 0

            previous_size = current_size
            time.sleep(interval)

        return True

    def process_pdf(self, source_path: str) -> DocumentRecord | None:
        path = Path(source_path)
        if not path.exists():
            current_app.logger.warning("Skipping missing file %s", source_path)
            return None

        if not self.wait_for_stable_file(str(path)):
            current_app.logger.warning("File never became stable: %s", source_path)
            return None

        processing_path = self._move_file(path, current_app.config["PROCESSING_FOLDER"])
        split_paths = self._split_pdf_into_pages(processing_path)

        created_records: list[DocumentRecord] = []
        page_count = len(split_paths)
        for page_index, page_path in enumerate(split_paths, start=1):
            created_records.append(
                self._create_record_and_extract(
                    page_path,
                    original_filename=path.name,
                    source_scan_filename=processing_path.name,
                    source_page_number=page_index,
                    source_page_count=page_count,
                )
            )
        return created_records[0] if created_records else None

    def process_existing_processing_pdf(self, processing_path: str) -> DocumentRecord | None:
        path = Path(processing_path)
        if not path.exists():
            current_app.logger.warning("Missing processing file %s", processing_path)
            return None
        return self._create_record_and_extract(path, original_filename=path.name)

    def _create_record_and_extract(
        self,
        processing_path: Path,
        original_filename: str,
        source_scan_filename: str | None = None,
        source_page_number: int | None = None,
        source_page_count: int | None = None,
    ) -> DocumentRecord:
        record = DocumentRecord(
            original_filename=original_filename,
            stored_filename=processing_path.name,
            current_file_path=str(processing_path),
            status="processing",
            extraction_provider=current_app.config["EXTRACTION_PROVIDER"],
            source_scan_filename=source_scan_filename or processing_path.name,
            source_page_number=source_page_number,
            source_page_count=source_page_count,
        )
        db.session.add(record)
        db.session.commit()

        try:
            payload = provider_from_name(record.extraction_provider).extract(str(processing_path))
            self.apply_extraction_result(record, payload)
            db.session.commit()
            current_app.logger.info("Processed %s into record %s", processing_path.name, record.id)
            return record
        except Exception as exc:
            current_app.logger.exception("Processing failed for %s", processing_path)
            record.status = "error"
            record.extraction_error = str(exc)
            db.session.commit()
            self.move_record_file_for_status(record, "error")
            return record

    def reprocess_record(self, record: DocumentRecord) -> DocumentRecord:
        payload = provider_from_name(record.extraction_provider).extract(record.current_file_path)
        self.apply_extraction_result(record, payload)
        db.session.commit()
        current_app.logger.info("Reprocessed record %s from %s", record.id, record.current_file_path)
        return record

    def apply_extraction_result(self, record: DocumentRecord, payload: dict) -> None:
        record.vendor_name = payload.get("vendor_name")
        record.document_type = payload.get("document_type")
        record.document_number = payload.get("document_number")
        record.document_date = payload.get("document_date")
        record.extraction_confidence = self.parse_optional_float(payload.get("extraction_confidence"))
        record.requires_review = bool(payload.get("requires_review", False))
        record.raw_extraction_json = dump_raw_payload(payload)
        record.status = "pending_review"

        LineItem.query.filter_by(document_id=record.id).delete()

        for index, line_data in enumerate(payload.get("line_items", []), start=1):
            quantity = self.parse_optional_float(line_data.get("qty_shipped", line_data.get("quantity")))
            qty_received = self.parse_optional_float(line_data.get("qty_received", line_data.get("quantity")))
            units_per_package = self.parse_optional_float(line_data.get("units_per_package"))
            package_price = self.parse_optional_float(line_data.get("package_price", line_data.get("unit_price")))
            extended_price = self.parse_optional_float(line_data.get("extended_price", line_data.get("line_total")))
            total_units_received = self.parse_optional_float(line_data.get("total_units_received"))
            line = LineItem(
                document_id=record.id,
                line_number=index,
                description=line_data.get("description", f"Line {index}"),
                qty_shipped=quantity,
                qty_received=qty_received,
                units_per_package=units_per_package,
                pack_type=line_data.get("pack_type"),
                total_units_received=total_units_received,
                package_price=package_price,
                extended_price=extended_price,
                extracted_quantity=quantity,
                extracted_unit_price=package_price,
                extracted_line_total=extended_price,
                actual_quantity_received=qty_received,
            )
            db.session.add(line)

    def move_record_file_for_status(self, record: DocumentRecord, status: str) -> None:
        destination_root = {
            "ready_for_ezyvet_entry": current_app.config["REVIEWED_FOLDER"],
            "needs_manager_review": current_app.config["REVIEWED_FOLDER"],
            "incomplete": current_app.config["REVIEWED_FOLDER"],
            "error": current_app.config["ERROR_FOLDER"],
        }.get(status)

        if not destination_root:
            return

        current_path = Path(record.current_file_path)
        if not current_path.exists():
            return

        destination_path = self._move_file(current_path, destination_root)
        record.current_file_path = str(destination_path)
        record.stored_filename = destination_path.name
        if status in {"ready_for_ezyvet_entry", "needs_manager_review"} and not record.approved_at:
            record.approved_at = datetime.utcnow()
        db.session.commit()

    def generate_renamed_filename(self, record: DocumentRecord) -> str:
        date_part = record.document_date or datetime.utcnow().strftime("%Y-%m-%d")
        vendor_part = (record.vendor_name or "unknown-vendor").strip().replace(" ", "_").lower()
        type_part = (record.document_type or "unknown").strip().replace(" ", "_").lower()
        number_part = (record.document_number or f"record-{record.id}").strip().replace(" ", "_")
        return f"{date_part}_{vendor_part}_{type_part}_{number_part}.pdf"

    def apply_approval_rename(self, record: DocumentRecord) -> None:
        current_path = Path(record.current_file_path)
        if not current_path.exists():
            return

        new_name = self.generate_renamed_filename(record)
        destination_path = current_path.with_name(new_name)
        counter = 1
        while destination_path.exists():
            destination_path = current_path.with_name(f"{destination_path.stem}_{counter}{destination_path.suffix}")
            counter += 1

        current_path.rename(destination_path)
        record.rename_filename = destination_path.name
        record.current_file_path = str(destination_path)
        record.stored_filename = destination_path.name
        db.session.commit()

    def _move_file(self, source_path: Path, destination_root: str) -> Path:
        destination_dir = Path(destination_root)
        destination_dir.mkdir(parents=True, exist_ok=True)

        destination_path = destination_dir / source_path.name
        counter = 1
        while destination_path.exists():
            destination_path = destination_dir / f"{source_path.stem}_{counter}{source_path.suffix}"
            counter += 1

        shutil.move(str(source_path), str(destination_path))
        return destination_path

    def parse_optional_float(self, value) -> float | None:
        if value in (None, ""):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _split_pdf_into_pages(self, processing_path: Path) -> list[Path]:
        try:
            reader = PdfReader(str(processing_path))
        except Exception:
            current_app.logger.warning("Unable to read PDF for splitting: %s", processing_path)
            return [processing_path]

        if len(reader.pages) <= 1:
            return [processing_path]

        split_paths: list[Path] = []
        for index, page in enumerate(reader.pages, start=1):
            writer = PdfWriter()
            writer.add_page(page)
            split_path = processing_path.with_name(f"{processing_path.stem}_page_{index}.pdf")
            with split_path.open("wb") as handle:
                writer.write(handle)
            split_paths.append(split_path)

        processing_path.unlink(missing_ok=True)
        current_app.logger.info("Split %s into %s pages", processing_path.name, len(split_paths))
        return split_paths
