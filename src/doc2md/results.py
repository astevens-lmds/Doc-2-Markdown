"""Typed conversion results."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal, Optional

PageStatus = Literal["ok", "blank", "failed"]


@dataclass(frozen=True)
class PageReport:
    number: int           # 1-based
    status: PageStatus    # ok | blank | failed


@dataclass(frozen=True)
class SourceInfo:
    path: str
    name: str
    format: str            # extension without the dot: pdf, docx, ...
    size_bytes: int
    sha256: str
    page_count: Optional[int] = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    estimated: bool = False
    cost_usd: float = 0.0
    provider: Optional[str] = None
    model: Optional[str] = None


@dataclass(frozen=True)
class ConversionResult:
    markdown: str
    source: SourceInfo
    pages: tuple = ()      # tuple[PageReport, ...]; empty for unpaginated formats
    warnings: tuple = ()   # tuple[str, ...]
    method: str = ""
    usage: Usage = field(default_factory=Usage)
    elapsed_s: float = 0.0

    @property
    def status(self) -> str:
        """``partial`` when any page failed, otherwise ``ok``."""
        return "partial" if self.failed_pages else "ok"

    @property
    def failed_pages(self) -> list:
        return [p.number for p in self.pages if p.status == "failed"]

    @property
    def blank_pages(self) -> list:
        return [p.number for p in self.pages if p.status == "blank"]

    def to_dict(self, include_markdown: bool = True) -> dict:
        data = asdict(self)
        data["status"] = self.status
        data["pages"] = [asdict(p) for p in self.pages]
        data["warnings"] = list(self.warnings)
        if not include_markdown:
            data.pop("markdown")
            data["markdown_chars"] = len(self.markdown)
        return data


@dataclass(frozen=True)
class PageInfo:
    number: int
    chars: int
    images: int
    kind: str              # text | scan | faint | blank, as the converter classifies it


@dataclass(frozen=True)
class InspectReport:
    source: SourceInfo
    supported: bool
    encrypted: bool = False
    pages: tuple = ()      # tuple[PageInfo, ...]
    metadata: dict = field(default_factory=dict)
    warnings: tuple = ()

    @property
    def scanned_pages(self) -> list:
        return [p.number for p in self.pages if p.kind == "scan"]

    def to_dict(self) -> dict:
        data = asdict(self)
        data["pages"] = [asdict(p) for p in self.pages]
        data["warnings"] = list(self.warnings)
        data["scanned_pages"] = self.scanned_pages
        return data
