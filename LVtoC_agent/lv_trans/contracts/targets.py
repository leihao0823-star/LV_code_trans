"""Conversion target identity, also exported by the historical bridge API."""
from enum import Enum


class TargetLanguage(str, Enum):
    PYTHON = "python"
    C = "c"
