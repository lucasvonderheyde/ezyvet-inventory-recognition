import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from pathlib import Path

from pypdf import PdfReader

from .ocr import WindowsOcrService


class ExtractionProvider(ABC):
    @abstractmethod
    def extract(self, pdf_path: str) -> dict:
        raise NotImplementedError


class MockExtractionProvider(ExtractionProvider):
    def extract(self, pdf_path: str) -> dict:
        path = Path(pdf_path)
        embedded_text = self._normalize_text(self._extract_text(path))
        ocr_text = self._normalize_text(WindowsOcrService().extract_text_from_pdf(str(path)))
        text = self._merge_text_sources(embedded_text, ocr_text)
        ocr_used = bool(ocr_text)
        filename = path.stem.lower()
        if not text:
            return {
                "vendor_name": None,
                "document_type": "unknown",
                "document_number": None,
                "document_date": None,
                "line_items": [],
                "source_text_preview": "",
                "mock_mode": True,
                "warnings": [
                    "No readable text was found in the PDF.",
                    "Try rescanning at 300 DPI or higher and ensure pages are flat and high contrast.",
                ],
                "ocr_used": False,
            }

        vendor = self._pick_vendor(text, filename)
        document_type, type_confidence = self._pick_document_type(text, filename)
        document_number = self._pick_document_number(text, path.stem)
        document_date = self._pick_date(text)
        batch_number = self._pick_batch_number(text)
        line_items = self._build_line_items(text)
        extraction_confidence = self._compute_extraction_confidence(
            type_confidence=type_confidence,
            vendor_name=vendor,
            document_number=document_number,
            document_date=document_date,
            line_items=line_items,
        )
        requires_review = extraction_confidence < 0.7 or self._count_missing_critical_fields(
            vendor_name=vendor, document_number=document_number, document_date=document_date
        ) > 0

        return {
            "vendor_name": vendor,
            "document_type": document_type,
            "document_number": document_number,
            "document_date": document_date,
            "batch_number": batch_number,
            "line_items": line_items,
            "source_text_preview": text[:2000],
            "mock_mode": True,
            "warnings": [],
            "ocr_used": ocr_used,
            "extraction_confidence": extraction_confidence,
            "requires_review": requires_review,
        }

    def _extract_text(self, path: Path) -> str:
        try:
            reader = PdfReader(str(path))
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception:
            return ""

    def _normalize_text(self, text: str) -> str:
        lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
        return "\n".join(line for line in lines if line)

    def _merge_text_sources(self, embedded_text: str, ocr_text: str) -> str:
        if not embedded_text and not ocr_text:
            return ""
        if not embedded_text:
            return ocr_text
        if not ocr_text:
            return embedded_text

        merged_lines: list[str] = []
        seen: set[str] = set()
        for source_text in (embedded_text, ocr_text):
            for line in source_text.splitlines():
                normalized = re.sub(r"[^a-z0-9]+", "", line.lower())
                if not normalized or normalized in seen:
                    continue
                seen.add(normalized)
                merged_lines.append(line)

        return "\n".join(merged_lines)

    def _pick_vendor(self, text: str, filename: str) -> str:
        candidates = [
            "Covetrus",
            "MWI Animal Health",
            "Patterson Veterinary",
            "Midmark",
            "VetSource",
        ]
        haystack = f"{text} {filename}".lower()
        for candidate in candidates:
            if candidate.lower() in haystack:
                return candidate

        for line in text.splitlines()[:8]:
            if len(line) > 4 and not re.search(r"\d", line) and "invoice" not in line.lower():
                return line[:120]
        return "Unknown Vendor"

    def _pick_document_type(self, text: str, filename: str) -> tuple[str, float]:
        haystack = f"{text}\n{filename}".lower()
        if "packing slip" in haystack:
            return "packing_slip", 0.95
        if "invoice" in haystack:
            return "invoice", 0.9
        if "receipt" in haystack:
            return "receipt", 0.8
        if "packing" in haystack:
            return "packing_slip", 0.6
        return "unknown", 0.2

    def _pick_document_number(self, text: str, fallback: str) -> str:
        patterns = [
            r"(?:invoice|invoice no|invoice #|inv #|inv no)\s*[:#]?\s*([A-Z0-9-]{4,})",
            r"(?:packing slip|packing slip no|packing slip #)\s*[:#]?\s*([A-Z0-9-]{4,})",
            r"(?:receipt|receipt #|receipt no)\s*[:#]?\s*([A-Z0-9-]{4,})",
            r"(?:document|order|po|po #|po no)\s*[:#]?\s*([A-Z0-9-]{4,})",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                candidate = match.group(1)
                if candidate.lower() not in {"page", "invoice", "date"}:
                    return candidate

        invoice_lines = text.splitlines()
        for index, line in enumerate(invoice_lines):
            if "invoice" in line.lower():
                for candidate in invoice_lines[index : index + 4]:
                    match = re.search(r"\b(\d{5,}|[A-Z0-9-]{6,})\b", candidate)
                    if match and match.group(1).lower() not in {"invoice", "page", "date"}:
                        return match.group(1)

        for line in text.splitlines()[:10]:
            token_match = re.search(r"\b([A-Z]{2,}-?\d{3,}|[A-Z0-9-]{6,})\b", line)
            if token_match:
                return token_match.group(1)

        digest = hashlib.md5(fallback.encode("utf-8")).hexdigest()[:8].upper()
        return f"UNREAD-{digest}"

    def _pick_date(self, text: str) -> str | None:
        match = re.search(r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})", text)
        if match:
            return self._normalize_date(match.group(1))

        for line in text.splitlines()[:12]:
            if "date" in line.lower():
                match = re.search(r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})", line)
                if match:
                    return self._normalize_date(match.group(1))
        return None

    def _normalize_date(self, value: str) -> str:
        if "/" in value:
            month, day, year = value.split("/")
            if len(year) == 2:
                year = f"20{year}"
            return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
        return value

    def _build_line_items(self, text: str) -> list[dict]:
        text_lines = [line.strip() for line in text.splitlines() if line.strip()]
        extracted = []
        for raw_line in text_lines:
            if self._looks_like_header_or_total(raw_line):
                continue

            line_item = self._parse_line_item(raw_line)
            if line_item:
                extracted.append(line_item)

        if extracted:
            return extracted

        return self._fallback_description_lines(text_lines)

    def _looks_like_header_or_total(self, raw_line: str) -> bool:
        normalized = raw_line.lower()
        blocked_terms = [
            "description",
            "item",
            "sku",
            "subtotal",
            "total",
            "tax",
            "balance",
            "ship to",
            "bill to",
        ]
        return any(term in normalized for term in blocked_terms)

    def _parse_line_item(self, raw_line: str) -> dict | None:
        if self._looks_like_bad_description(raw_line):
            return None

        money_values = re.findall(r"\$?\d+(?:,\d{3})*(?:\.\d{2})?", raw_line)
        if len(money_values) < 2:
            return None

        qty_match = re.search(r"\b(\d+(?:\.\d+)?)\b", raw_line)
        if not qty_match:
            return None

        numeric_tail = [self._to_float(value) for value in money_values[-3:]]
        numeric_tail = [value for value in numeric_tail if value is not None]
        if len(numeric_tail) < 2:
            return None

        quantity = self._to_float(qty_match.group(1))
        if quantity is None:
            return None

        unit_price = numeric_tail[-2] if len(numeric_tail) >= 2 else None
        line_total = numeric_tail[-1]
        if unit_price is None:
            return None

        description = raw_line[: qty_match.start()].strip(" -:")
        if len(description) < 3:
            return None

        return {
            "description": description,
            "quantity": quantity,
            "unit_price": unit_price,
            "line_total": line_total,
        }

    def _fallback_description_lines(self, text_lines: list[str]) -> list[dict]:
        collected = []
        item_section = False
        for raw_line in text_lines:
            lower = raw_line.lower()
            if "item number" in lower:
                item_section = True
                continue
            if "invoice total" in lower or "sub-total" in lower or "tax" in lower:
                break
            if not item_section:
                continue
            if self._looks_like_bad_description(raw_line):
                continue
            if sum(char.isalpha() for char in raw_line) < 8:
                continue

            collected.append(
                {
                    "description": raw_line.strip(),
                    "quantity": None,
                    "unit_price": None,
                    "line_total": None,
                }
            )

        return collected[:12]

    def _pick_batch_number(self, text: str) -> str | None:
        patterns = [
            r"(?:batch|lot)\s*(?:#|no|number)?\s*[:\-]?\s*([A-Z0-9\-]{2,})",
            r"\b([A-Z]{1,3}\d{2,6})\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).upper()
        return None

    def _looks_like_bad_description(self, raw_line: str) -> bool:
        normalized = raw_line.lower()
        if re.search(r"\b(pa|llc|vmd|tel|fax|p\.o\.|box|invoice|terms|date|ship|cust|dea)\b", normalized):
            return True
        if re.fullmatch(r"[A-Z0-9\-./]+", raw_line):
            return True
        if "," in raw_line and re.search(r"\d", raw_line):
            return True
        if "(" in raw_line and ")" in raw_line:
            return True
        return False

    def _to_float(self, value: str) -> float | None:
        cleaned = value.replace("$", "").replace(",", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return None

    def _count_missing_critical_fields(self, vendor_name: str | None, document_number: str | None, document_date: str | None) -> int:
        missing = 0
        if not vendor_name or vendor_name == "Unknown Vendor":
            missing += 1
        if not document_number or document_number.startswith("UNREAD-"):
            missing += 1
        if not document_date:
            missing += 1
        return missing

    def _compute_extraction_confidence(
        self,
        type_confidence: float,
        vendor_name: str | None,
        document_number: str | None,
        document_date: str | None,
        line_items: list[dict],
    ) -> float:
        score = 0.0
        score += max(0.0, min(type_confidence, 1.0)) * 0.35
        if vendor_name and vendor_name != "Unknown Vendor":
            score += 0.2
        if document_number and not document_number.startswith("UNREAD-"):
            score += 0.2
        if document_date:
            score += 0.15
        if line_items:
            score += 0.1
        return round(min(score, 1.0), 3)


class OpenAIExtractionProvider(ExtractionProvider):
    def __init__(self, model: str = "gpt-4o-mini"):
        self.model = model
        self.fallback = MockExtractionProvider()

    def extract(self, pdf_path: str) -> dict:
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        if not api_key:
            payload = self.fallback.extract(pdf_path)
            payload["warnings"] = payload.get("warnings", []) + [
                "OPENAI_API_KEY is not configured, fallback extraction used."
            ]
            return payload

        path = Path(pdf_path)
        embedded_text = self.fallback._normalize_text(self.fallback._extract_text(path))
        ocr_text = self.fallback._normalize_text(WindowsOcrService().extract_text_from_pdf(pdf_path))
        text = self.fallback._merge_text_sources(embedded_text, ocr_text)
        ocr_used = bool(ocr_text)
        if not text:
            return self.fallback.extract(pdf_path)

        input_prompt = (
            "Extract structured JSON from this document text. "
            "The text may contain both machine printed and handwritten values from the same page. "
            "Use both sources, and prefer field-level confidence over guessing. "
            "Classify document_type as invoice, packing_slip, receipt, or unknown. "
            "Return only JSON keys: vendor_name, document_type, document_number, document_date, batch_number, "
            "line_items, extraction_confidence, requires_review, warnings. "
            "line_items must contain objects with description, quantity, unit_price, line_total.\n\n"
            "document_date must be ISO format YYYY-MM-DD when present.\n"
            "If data is uncertain, leave value as null and add a warning.\n\n"
            f"Document text:\n{text[:12000]}"
        )
        request_body = json.dumps({"model": self.model, "input": input_prompt}).encode("utf-8")
        request = urllib.request.Request(
            "https://api.openai.com/v1/responses",
            data=request_body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                response_payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            fallback_payload = self.fallback.extract(pdf_path)
            fallback_payload["warnings"] = fallback_payload.get("warnings", []) + [
                "AI extraction failed, fallback extraction used."
            ]
            return fallback_payload

        response_text = self._extract_response_text(response_payload)
        try:
            structured = json.loads(self._strip_code_fences(response_text))
        except json.JSONDecodeError:
            fallback_payload = self.fallback.extract(pdf_path)
            fallback_payload["warnings"] = fallback_payload.get("warnings", []) + [
                "AI response was not valid JSON, fallback extraction used."
            ]
            return fallback_payload

        structured = self._coerce_payload(structured)
        structured["mock_mode"] = False
        structured["ocr_used"] = ocr_used
        structured["source_text_preview"] = text[:2000]
        return structured

    def _extract_response_text(self, payload: dict) -> str:
        for item in payload.get("output", []):
            if item.get("type") != "message":
                continue
            for content in item.get("content", []):
                if content.get("type") == "output_text":
                    return content.get("text", "")
        return ""

    def _strip_code_fences(self, response_text: str) -> str:
        cleaned = response_text.strip()
        if not cleaned.startswith("```"):
            return cleaned

        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()

    def _coerce_payload(self, payload: dict) -> dict:
        warnings = payload.get("warnings")
        if not isinstance(warnings, list):
            warnings = []
        line_items = payload.get("line_items")
        if not isinstance(line_items, list):
            line_items = []

        confidence = payload.get("extraction_confidence", 0.5)
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            confidence = 0.5

        payload["warnings"] = [str(item) for item in warnings]
        payload["line_items"] = [item for item in line_items if isinstance(item, dict)]
        payload["extraction_confidence"] = max(0.0, min(1.0, confidence))
        payload["requires_review"] = bool(payload.get("requires_review", True))
        return payload

def provider_from_name(name: str) -> ExtractionProvider:
    providers = {
        "mock": MockExtractionProvider(),
        "openai": OpenAIExtractionProvider(),
    }
    return providers.get(name, MockExtractionProvider())


def dump_raw_payload(payload: dict) -> str:
    return json.dumps(payload, indent=2, sort_keys=True)
