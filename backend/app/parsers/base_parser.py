"""
Base parser interface for dependency extraction.
"""

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


class Dependency:
    """Represents a single dependency."""

    def __init__(
        self,
        name: str,
        version: str | None = None,
        dev: bool = False,
        source: str | None = None,
    ):
        self.name = name
        self.version = version
        self.dev = dev
        self.source = source  # File where dependency was found

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "dev": self.dev,
            "source": self.source,
        }


class BaseParser(ABC):
    """Base class for language-specific parsers."""

    @abstractmethod
    def parse_manifest(self, file_path: Path) -> list[Dependency]:
        """Parse a manifest file and extract dependencies."""

    @abstractmethod
    def parse_imports(self, file_path: Path) -> list[str]:
        """Parse source file and extract import statements."""

    @abstractmethod
    def get_manifest_files(self) -> list[str]:
        """Return list of manifest filenames this parser handles."""

    @abstractmethod
    def get_file_extensions(self) -> list[str]:
        """Return list of file extensions this parser handles."""
