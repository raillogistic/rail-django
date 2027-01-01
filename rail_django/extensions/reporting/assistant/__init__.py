"""
Report assistant: a question in plain language becomes a report the user reviews and saves.

The AI only fills in a form of catalogue names; ``spec.py`` checks it and ``runner.py``
runs it with the rights of the person who asks. See ``docs/extensions/report-assistant.md``.
"""

from .sources import FORBIDDEN_FIELD_NAMES, ReportSource, SourceField, register_source, unlisted_model_fields

__all__ = ["FORBIDDEN_FIELD_NAMES", "ReportSource", "SourceField", "register_source", "unlisted_model_fields"]
