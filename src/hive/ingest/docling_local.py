"""One conversion with the Docling installed beside this package, in a process of its own.

    python -P -m hive.ingest.docling_local <source> <result.json>

It needs the `local-docling` extra. The options match what docling-serve does for the same
request: Office files and HTML through Docling's own backends, and the standard pipeline with
OCR for PDF and pictures, with the pictures kept and classified. No remote service is called.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def convert(source: Path) -> dict[str, object]:
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import ConvertPipelineOptions, PdfPipelineOptions
    from docling.document_converter import (
        DocumentConverter,
        HTMLFormatOption,
        ImageFormatOption,
        PdfFormatOption,
        PowerpointFormatOption,
        WordFormatOption,
    )

    office = ConvertPipelineOptions(do_picture_classification=True)
    pdf = PdfPipelineOptions(
        generate_picture_images=True, images_scale=2.0, do_picture_classification=True)
    image = pdf.model_copy(deep=True)
    # A picture file is read by OCR as a whole.
    image.ocr_options.force_full_page_ocr = True
    converter = DocumentConverter(format_options={
        InputFormat.PDF: PdfFormatOption(pipeline_options=pdf),
        InputFormat.IMAGE: ImageFormatOption(pipeline_options=image),
        InputFormat.DOCX: WordFormatOption(pipeline_options=office),
        InputFormat.PPTX: PowerpointFormatOption(pipeline_options=office),
        InputFormat.HTML: HTMLFormatOption(pipeline_options=office),
    })
    result = converter.convert(source, raises_on_error=False)
    return {
        "status": result.status.value,
        "errors": [error.error_message for error in result.errors],
        "document": result.document.export_to_dict(),
    }


def main(argv: list[str] | None = None) -> int:
    source, target = (Path(p) for p in (sys.argv[1:] if argv is None else argv))
    target.write_text(json.dumps(convert(source)), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
