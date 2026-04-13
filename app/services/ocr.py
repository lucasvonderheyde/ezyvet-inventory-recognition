import asyncio
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from PIL import ImageFilter, ImageOps
from winrt.windows.graphics.imaging import BitmapDecoder
from winrt.windows.media.ocr import OcrEngine
from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream


class WindowsOcrService:
    def extract_text_from_pdf(self, pdf_path: str, max_pages: int = 5) -> str:
        return asyncio.run(self._extract_text_from_pdf_async(pdf_path, max_pages=max_pages))

    async def _extract_text_from_pdf_async(self, pdf_path: str, max_pages: int = 5) -> str:
        document = pdfium.PdfDocument(str(Path(pdf_path)))
        engine = OcrEngine.try_create_from_user_profile_languages()
        page_text_blocks = []

        page_count = len(document) if max_pages <= 0 else min(len(document), max_pages)
        for page_index in range(page_count):
            page = document[page_index]
            page_text = await self._extract_page_text(engine, page)
            if page_text:
                page_text_blocks.append(page_text)

        return "\n\n".join(page_text_blocks)

    async def _extract_page_text(self, engine: OcrEngine, page) -> str:
        best_lines: list[str] = []
        best_score = 0
        render_scales = (2.4, 3.0, 3.6)

        for scale in render_scales:
            rendered = page.render(scale=scale)
            pil_image = rendered.to_pil()
            variants = self._build_image_variants(pil_image)

            for variant in variants:
                recognized = await self._recognize_lines(engine, variant)
                if not recognized:
                    continue
                score = sum(len(line) for line in recognized)
                if score > best_score:
                    best_score = score
                    best_lines = recognized

        return "\n".join(best_lines)

    async def _recognize_lines(self, engine: OcrEngine, pil_image) -> list[str]:
        image_buffer = BytesIO()
        pil_image.save(image_buffer, format="PNG")

        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream)
        writer.write_bytes(image_buffer.getvalue())
        await writer.store_async()
        writer.detach_stream()
        stream.seek(0)

        decoder = await BitmapDecoder.create_async(stream)
        software_bitmap = await decoder.get_software_bitmap_async()
        result = await engine.recognize_async(software_bitmap)
        return [line.text.strip() for line in result.lines if line.text and line.text.strip()]

    def _build_image_variants(self, pil_image) -> list:
        grayscale = ImageOps.grayscale(pil_image)
        high_contrast = ImageOps.autocontrast(grayscale)
        sharpened = high_contrast.filter(ImageFilter.SHARPEN)
        thresholded = high_contrast.point(lambda pixel: 255 if pixel > 170 else 0)
        denoised = thresholded.filter(ImageFilter.MedianFilter(size=3))
        return [pil_image, high_contrast, sharpened, thresholded, denoised]
