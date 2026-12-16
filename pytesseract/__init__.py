# flake8: noqa: F401
from __future__ import annotations

from . import pytesseract
from .pytesseract import ALTONotSupported
from .pytesseract import get_languages
from .pytesseract import get_tesseract_version
from .pytesseract import image_to_alto_xml
from .pytesseract import image_to_boxes
from .pytesseract import image_to_data
from .pytesseract import image_to_osd
from .pytesseract import image_to_pdf_or_hocr
from .pytesseract import image_to_string
from .pytesseract import Output
from .pytesseract import run_and_get_multiple_output
from .pytesseract import run_and_get_output
from .pytesseract import TesseractError
from .pytesseract import TesseractNotFoundError
from .pytesseract import TSVNotSupported


__version__ = '0.3.14'
__all__ = [
    'ALTONotSupported',
    'Output',
    'TSVNotSupported',
    'TesseractError',
    'TesseractNotFoundError',
    '__version__',
    'get_languages',
    'get_tesseract_version',
    'image_to_alto_xml',
    'image_to_boxes',
    'image_to_data',
    'image_to_osd',
    'image_to_pdf_or_hocr',
    'image_to_string',
    'pytesseract',
    'run_and_get_multiple_output',
    'run_and_get_output',
]
