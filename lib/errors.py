"""User-facing redaction errors and messages, shared by the redaction modules."""


class RedactionError(Exception):
    """A file that cannot be redacted. Reported as an error, never as a skip."""


# Shown to the user in the results list; technical details go to the server log
MSG_PROTECTED = "This PDF is password-protected. Remove the password and try again."
MSG_UNREADABLE_PDF = "This file couldn't be opened. It may be damaged or not a real PDF."
MSG_UNREADABLE_IMAGE = "This image couldn't be opened. It may be damaged."
MSG_NEEDS_TESSERACT = "Reading text in scanned pages and images needs Tesseract. Install it with: brew install tesseract"
MSG_OCR_TIMEOUT = "Reading the text in this file took too long, so it was stopped."
MSG_CRASHED = "This file couldn't be processed. It may be damaged."
MSG_OVERLAP = (
    "Page {page}: a selected term sits too close to neighboring text to remove without "
    "damaging it, so nothing was saved for this file. Any earlier output was left as it was."
)
MSG_UNEXPECTED = "Something went wrong with this file. Details are in the server log."
