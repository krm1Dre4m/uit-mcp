"""Read-only document orchestration, deduplication, and summaries."""

from __future__ import annotations

import asyncio
import os
import posixpath
import shutil
import subprocess
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .course_models import Course, CourseModule, CourseSection, ResourceMetadata
from .document_downloader import MoodleDocumentDownloader
from .document_storage import DocumentManifest, DocumentStorage
from .errors import AuthenticationError, DocumentError


DownloadStatus = Literal["downloaded", "skipped_unchanged", "failed", "rejected"]


@dataclass(frozen=True)
class ResourceResult:
    status: DownloadStatus
    filename: str
    local_path: str | None = None
    detail: str | None = None


@dataclass
class DownloadSummary:
    course_id: int
    results: list[ResourceResult] = field(default_factory=list)

    @property
    def downloaded(self) -> int:
        return sum(result.status == "downloaded" for result in self.results)

    @property
    def skipped_unchanged(self) -> int:
        return sum(result.status == "skipped_unchanged" for result in self.results)

    @property
    def failed(self) -> int:
        return sum(result.status == "failed" for result in self.results)

    @property
    def rejected(self) -> int:
        return sum(result.status == "rejected" for result in self.results)


class DocumentService:
    """Download file entries already discovered by the authenticated user."""

    def __init__(
        self,
        downloader: MoodleDocumentDownloader,
        storage: DocumentStorage,
        *,
        concurrency: int = 2,
    ) -> None:
        if not isinstance(concurrency, int) or isinstance(concurrency, bool) or not 1 <= concurrency <= 8:
            raise ValueError("concurrency must be between 1 and 8")
        self.downloader = downloader
        self.storage = storage
        self.concurrency = concurrency

    _MAX_READ_CHARS = 200_000
    _MAX_ARCHIVE_MEMBERS = 512
    _MAX_ARCHIVE_MEMBER_BYTES = 20 * 1024 * 1024
    _MAX_ARCHIVE_TOTAL_BYTES = 50 * 1024 * 1024
    _MAX_XML_NODES = 200_000
    _MAX_PDF_PAGES = 200

    def _bounded_text(self, path: Path, limit: int) -> tuple[str, bool]:
        # UTF-8 uses at most four bytes per code point; reading one extra byte detects truncation.
        byte_limit = limit * 4 + 1
        with path.open("rb") as handle:
            raw = handle.read(byte_limit)
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        return text[:limit], len(text) > limit or path.stat().st_size > len(raw)

    def _bounded_office_text(self, path: Path, limit: int) -> tuple[str, bool]:
        try:
            with zipfile.ZipFile(path) as archive:
                members = archive.infolist()
                if len(members) > self._MAX_ARCHIVE_MEMBERS:
                    raise DocumentError("stored office document contains too many archive members")
                if any(member.flag_bits & 1 for member in members):
                    raise DocumentError("encrypted office documents are unsupported")
                total = 0
                for member in members:
                    if member.file_size > self._MAX_ARCHIVE_MEMBER_BYTES:
                        raise DocumentError("stored office document member exceeds the processing size limit")
                    total += member.file_size
                    if total > self._MAX_ARCHIVE_TOTAL_BYTES:
                        raise DocumentError("stored office document exceeds the uncompressed processing limit")
                names = [
                    name for name in archive.namelist()
                    if name.endswith(".xml") and ("document" in name or "slide" in name)
                ]
                chunks: list[str] = []
                size = 0
                nodes = 0
                for name in names:
                    raw = archive.read(name)
                    if b"<!doctype" in raw[:4096].lower() or b"<!entity" in raw[:4096].lower():
                        raise DocumentError("stored office document contains unsupported XML declarations")
                    root = ET.fromstring(raw)
                    for item in root.iter():
                        nodes += 1
                        if nodes > self._MAX_XML_NODES:
                            raise DocumentError("stored office document exceeds the XML node processing limit")
                        if item.text:
                            chunks.append(item.text)
                            size += len(item.text) + 1
                            if size > limit:
                                return "\n".join(chunks)[:limit], True
                text = "\n".join(chunks)
                return text[:limit], len(text) > limit
        except DocumentError:
            raise
        except (zipfile.BadZipFile, zipfile.LargeZipFile, KeyError, RuntimeError, OSError, ET.ParseError):
            raise DocumentError("office document text extraction failed") from None

    @staticmethod
    def _omml_latex(node: ET.Element) -> tuple[str, list[str]]:
        """Convert supported OMML structures to LaTeX and list anything lossy."""
        ns = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
        unsupported: list[str] = []

        def text_of(el: ET.Element) -> str:
            value = "".join(x.text or "" for x in el.iter(ns + "t"))
            symbols = {
                "α": r"\alpha{}", "β": r"\beta{}", "γ": r"\gamma{}", "δ": r"\delta{}",
                "ε": r"\epsilon{}", "θ": r"\theta{}", "λ": r"\lambda{}", "μ": r"\mu{}",
                "π": r"\pi{}", "σ": r"\sigma{}", "φ": r"\phi{}", "ω": r"\omega{}",
                "Γ": r"\Gamma{}", "Δ": r"\Delta{}", "Θ": r"\Theta{}", "Λ": r"\Lambda{}",
                "Π": r"\Pi{}", "Σ": r"\Sigma{}", "Φ": r"\Phi{}", "Ω": r"\Omega{}",
                "∇": r"\nabla{}", "∞": r"\infty{}", "≤": r"\le{}", "≥": r"\ge{}",
                "≠": r"\ne{}", "×": r"\times{}", "·": r"\cdot{}",
            }
            return "".join(symbols.get(char, char) for char in value)

        def parts(el: ET.Element) -> dict[str, ET.Element]:
            return {child.tag.rsplit("}", 1)[-1]: child for child in el}

        def prop_value(el: ET.Element | None, prop: str, default: str = "") -> str:
            if el is None:
                return default
            child = next((item for item in el if item.tag == ns + prop), None)
            if child is None:
                return default
            return child.attrib.get(ns + "val", child.attrib.get("val", default))

        def required(mapping: dict[str, ET.Element], key: str) -> ET.Element:
            return mapping.get(key, ET.Element(ns + key))

        def render(el: ET.Element) -> str:
            tag = el.tag.rsplit("}", 1)[-1]
            if tag in {"oMath", "oMathPara", "e", "num", "den", "sup", "sub", "deg", "fName", "lim", "arg", "mr", "mc"}:
                return "".join(render(child) for child in el if not child.tag.endswith(("Pr", "rPr", "ctrlPr")))
            if tag == "r":
                return text_of(el)
            if tag == "tab":
                return " & "
            if tag == "f":
                child_parts = parts(el)
                return r"\frac{" + render(required(child_parts, "num")) + "}{" + render(required(child_parts, "den")) + "}"
            if tag == "sSup":
                child_parts = parts(el)
                return "{" + render(required(child_parts, "e")) + "}^{" + render(required(child_parts, "sup")) + "}"
            if tag == "sSub":
                child_parts = parts(el)
                return "{" + render(required(child_parts, "e")) + "}_{" + render(required(child_parts, "sub")) + "}"
            if tag == "sSubSup":
                child_parts = parts(el)
                return "{" + render(required(child_parts, "e")) + "}_{" + render(required(child_parts, "sub")) + "}^{" + render(required(child_parts, "sup")) + "}"
            if tag == "sPre":
                child_parts = parts(el)
                sub = render(required(child_parts, "sub"))
                sup = render(required(child_parts, "sup"))
                return "{}" + ("_{" + sub + "}" if sub else "") + ("^{" + sup + "}" if sup else "") + "{" + render(required(child_parts, "e")) + "}"
            if tag == "rad":
                child_parts = parts(el)
                degree = render(required(child_parts, "deg"))
                return r"\sqrt[" + degree + "]{" + render(required(child_parts, "e")) + "}" if degree else r"\sqrt{" + render(required(child_parts, "e")) + "}"
            if tag == "nary":
                props = next((c for c in el if c.tag == ns + "naryPr"), None)
                ch = next((c for c in props if c.tag == ns + "chr"), None) if props is not None else None
                symbol = (ch.attrib.get(ns + "val", "") if ch is not None else "")
                command = {"∫": r"\int", "∑": r"\sum", "∏": r"\prod"}.get(symbol)
                child_parts = {c.tag.rsplit("}", 1)[-1]: c for c in el if c.tag != ns + "naryPr"}
                if not command:
                    unsupported.append("nary:" + (symbol or "unknown"))
                    command = r"\operatorname{nary}"
                low, high = render(required(child_parts, "sub")), render(required(child_parts, "sup"))
                return command + ("_{" + low + "}" if low else "") + ("^{" + high + "}" if high else "") + " " + render(required(child_parts, "e"))
            if tag == "d":
                properties = next((c for c in el if c.tag == ns + "dPr"), None)
                begin = prop_value(properties, "begChr", "(")
                end = prop_value(properties, "endChr", ")")
                expression = next((c for c in el if c.tag == ns + "e"), None)
                if expression is None:
                    return ""
                array = next((c for c in expression if c.tag == ns + "eqArr"), None)
                if begin == "{" and array is not None:
                    return r"\begin{cases}" + render(array) + r"\end{cases}"
                delimiters = {"(": r"(", ")": r")", "[": r"[", "]": r"]", "{": r"\{", "}": r"\}", "|": "|", "‖": r"\|"}
                left = delimiters.get(begin, "") if begin else ""
                right = delimiters.get(end, "") if end else ""
                return r"\left" + left + render(expression) + r"\right" + right
            if tag == "m":
                rows = []
                for row in (c for c in el if c.tag == ns + "mr"):
                    rows.append(" & ".join(render(c) for c in row if c.tag == ns + "e"))
                return r"\begin{matrix}" + r" \\ ".join(rows) + r"\end{matrix}"
            if tag == "eqArr":
                rows = [render(row) for row in el if row.tag == ns + "e"]
                return r" \\ ".join(rows)
            if tag == "func":
                child_parts = parts(el)
                return render(required(child_parts, "fName")) + r"\left(" + render(required(child_parts, "e")) + r"\right)"
            if tag in {"limLow", "limUpp"}:
                child_parts = parts(el)
                return render(required(child_parts, "e")) + ("_{" if tag == "limLow" else "^{") + render(required(child_parts, "lim")) + "}"
            if tag == "bar":
                child_parts = parts(el)
                position = prop_value(child_parts.get("barPr"), "pos", "top")
                command = {"bot": r"\underline", "top": r"\overline"}.get(position)
                if command is None:
                    unsupported.append("bar:" + position)
                    return text_of(el)
                return command + "{" + render(required(child_parts, "e")) + "}"
            if tag == "acc":
                child_parts = parts(el)
                character = prop_value(child_parts.get("accPr"), "chr", "ˆ")
                command = {"ˆ": r"\hat", "^": r"\hat", "˜": r"\tilde", "~": r"\tilde", "→": r"\vec", "˙": r"\dot", "¨": r"\ddot", "¯": r"\bar", "ˇ": r"\check", "˘": r"\breve", "⃗": r"\vec"}.get(character)
                if command is None:
                    unsupported.append("acc:" + character)
                    return text_of(el)
                return command + "{" + render(required(child_parts, "e")) + "}"
            if tag == "groupChr":
                child_parts = parts(el)
                properties = child_parts.get("groupChrPr")
                character, position = prop_value(properties, "chr", "⏞"), prop_value(properties, "pos", "top")
                command = {("⏞", "top"): r"\overbrace", ("⏟", "bot"): r"\underbrace"}.get((character, position))
                if command is None:
                    unsupported.append("groupChr:" + character + ":" + position)
                    return text_of(el)
                return command + "{" + render(required(child_parts, "e")) + "}"
            if tag == "box":
                child_parts = parts(el)
                return r"\boxed{" + render(required(child_parts, "e")) + "}"
            if tag == "borderBox":
                unsupported.append("borderBox")
                return render(required(parts(el), "e"))
            if tag == "phant":
                child_parts = parts(el)
                return r"\phantom{" + render(required(child_parts, "e")) + "}"
            if tag.endswith("Pr") or tag in {"ctrlPr", "rPr"}:
                return ""
            unsupported.append(tag)
            return text_of(el) or ""
        return render(node), unsupported

    def _pptx_equations(self, path: Path, *, source_path: str) -> list[dict[str, object]]:
        math_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
        equations: list[dict[str, object]] = []
        try:
            with zipfile.ZipFile(path) as archive:
                presentation = ET.fromstring(archive.read("ppt/presentation.xml"))
                relationships = ET.fromstring(archive.read("ppt/_rels/presentation.xml.rels"))
                relationship_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
                relation_targets = {
                    relationship.attrib["Id"]: relationship.attrib["Target"]
                    for relationship in relationships
                    if relationship.attrib.get("Type", "").endswith("/slide")
                }
                presentation_ns = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
                office_rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
                slide_list = presentation.find(presentation_ns + "sldIdLst")
                if slide_list is None:
                    raise DocumentError("PPTX presentation has no slide order")
                slides: list[str] = []
                for slide_id in slide_list:
                    rel_id = slide_id.attrib.get(office_rel_ns + "id", "")
                    target = relation_targets.get(rel_id)
                    if not target:
                        raise DocumentError("PPTX slide order contains an unresolved relationship")
                    name = posixpath.normpath(posixpath.join("ppt", target.lstrip("/"))) if not target.startswith("/") else target.lstrip("/")
                    if not name.startswith("ppt/slides/") or name not in archive.namelist():
                        raise DocumentError("PPTX slide relationship points outside slide content")
                    slides.append(name)
                for slide_no, name in enumerate(slides, 1):
                    raw = archive.read(name)
                    if b"<!doctype" in raw[:4096].lower() or b"<!entity" in raw[:4096].lower(): raise DocumentError("PPTX contains unsupported XML declarations")
                    root = ET.fromstring(raw)
                    nodes = list(root.iter(math_ns + "oMath"))
                    for index, node in enumerate(nodes, 1):
                        latex, unsupported = self._omml_latex(node)
                        equations.append({"source_path": source_path, "slide_part": name, "slide": slide_no, "index": index,
                                          "omml": ET.tostring(node, encoding="unicode"), "latex": latex,
                                          "unsupported": list(dict.fromkeys(unsupported)), "supported": not unsupported})
        except DocumentError: raise
        except (OSError, zipfile.BadZipFile, ET.ParseError, KeyError, ValueError): raise DocumentError("PPTX equation extraction failed") from None
        return equations

    def convert_stored(self, relative_path: str) -> dict[str, object]:
        path = self._stored_path(relative_path)
        if path.suffix.casefold() != ".pptx": raise DocumentError("conversion supports PPTX files only")
        destination = path.with_suffix(".pdf")
        if destination.exists(): raise DocumentError("conversion destination already exists")
        binary = shutil.which("libreoffice") or shutil.which("soffice")
        if not binary: raise DocumentError("PPTX conversion requires local LibreOffice")
        try:
            with tempfile.TemporaryDirectory(prefix="uit-pptx-pdf-", dir=path.parent) as temporary:
                result = subprocess.run([binary, "--headless", "--convert-to", "pdf", "--outdir", temporary, str(path)], capture_output=True, text=True, timeout=120, check=False)
                generated = Path(temporary) / (path.stem + ".pdf")
                if result.returncode != 0 or not generated.is_file() or generated.stat().st_size == 0:
                    raise DocumentError("LibreOffice conversion failed")
                try:
                    os.link(generated, destination)
                except FileExistsError:
                    raise DocumentError("conversion destination already exists") from None
                generated.unlink()
        except DocumentError: raise
        except (OSError, subprocess.TimeoutExpired): raise DocumentError("LibreOffice conversion failed") from None
        return {"source": relative_path, "pdf": destination.relative_to(self.storage.root.resolve()).as_posix(), "size": destination.stat().st_size}

    def _stored_path(self, relative_path: str) -> Path:
        if (not isinstance(relative_path, str) or not relative_path or relative_path.startswith(("/", "\\")) or "\\" in relative_path or ":" in relative_path or any(p in {"", ".", ".."} for p in relative_path.split("/"))):
            raise DocumentError("stored resource path is invalid")
        root = self.storage.root.resolve(); path = (root / relative_path).resolve()
        try: path.relative_to(root)
        except ValueError: raise DocumentError("stored resource path escaped storage root") from None
        if not path.is_file(): raise DocumentError("stored resource was not found")
        return path

    def _bounded_pdf_text(self, path: Path, limit: int) -> tuple[str, bool]:
        try:
            from pypdf import PdfReader
        except ImportError:
            raise DocumentError("PDF text extraction requires the optional pypdf dependency") from None
        try:
            reader = PdfReader(str(path))
            total_pages = len(reader.pages)
            pages = min(total_pages, self._MAX_PDF_PAGES)
            chunks: list[str] = []
            size = 0
            for index in range(pages):
                extracted = reader.pages[index].extract_text() or ""
                chunks.append(extracted)
                size += len(extracted) + 1
                if size > limit:
                    return "\n".join(chunks)[:limit], True
            text = "\n".join(chunks)
            return text[:limit], total_pages > pages or len(text) > limit
        except Exception:
            raise DocumentError("PDF text extraction failed") from None

    def read_stored(self, relative_path: str, *, max_chars: int = 200_000) -> dict[str, object]:
        """Read bounded text from a previously stored document."""
        if (
            not isinstance(relative_path, str)
            or not relative_path
            or relative_path.startswith(("/", "\\"))
            or "\\" in relative_path
            or ":" in relative_path
            or any(part in {"", ".", ".."} for part in relative_path.split("/"))
        ):
            raise DocumentError("stored resource path is invalid")
        path = self._stored_path(relative_path)
        if not path.is_file():
            raise DocumentError("stored resource was not found")
        if path.stat().st_size > 50 * 1024 * 1024:
            raise DocumentError("stored resource exceeds the reading size limit")
        limit = max_chars if isinstance(max_chars, int) and not isinstance(max_chars, bool) and max_chars > 0 else self._MAX_READ_CHARS
        limit = min(limit, self._MAX_READ_CHARS)
        suffix = path.suffix.casefold()
        try:
            if suffix in {".txt", ".md", ".csv", ".json", ".xml", ".html", ".log"}:
                text, truncated = self._bounded_text(path, limit)
            elif suffix in {".docx", ".pptx"}:
                text, truncated = self._bounded_office_text(path, limit)
            elif suffix == ".pdf":
                text, truncated = self._bounded_pdf_text(path, limit)
            else:
                raise DocumentError(f"text extraction is unsupported for {suffix or 'this file type'}")
        except DocumentError:
            raise
        except OSError:
            raise DocumentError("stored resource could not be read") from None
        result: dict[str, object] = {"path": relative_path, "mime_type": suffix, "text": text, "truncated": truncated}
        if suffix == ".pptx": result["equations"] = self._pptx_equations(path, source_path=relative_path)
        return result

    async def download_resource(
        self,
        course: Course,
        section: CourseSection,
        module: CourseModule,
        resource: ResourceMetadata,
    ) -> ResourceResult:
        summary = await self._download_entries(course, [(section, module, resource)])
        return summary.results[0]

    async def download_module(self, course: Course, section: CourseSection, module: CourseModule) -> DownloadSummary:
        return await self._download_entries(course, [(section, module, resource) for resource in module.resources])

    async def download_course(self, course: Course) -> DownloadSummary:
        entries = [
            (section, module, resource)
            for section in course.sections
            for module in section.modules
            for resource in module.resources
        ]
        return await self._download_entries(course, entries)

    async def _download_entries(
        self,
        course: Course,
        items: list[tuple[CourseSection, CourseModule, ResourceMetadata]],
    ) -> DownloadSummary:
        summary = DownloadSummary(course_id=course.id)
        if not items:
            return summary
        manifest = self.storage.load_manifest(course.id)
        prepared: list[tuple[CourseSection, CourseModule, ResourceMetadata, Path]] = []
        reserved: set[str] = {entry.local_relative_path for entry in manifest.entries.values()}
        for section, module, resource in items:
            if resource.download_reference is None:
                summary.results.append(ResourceResult("rejected", resource.filename, detail="no validated Moodle file reference"))
                continue
            existing = manifest.entries.get(resource.source_identity)
            destination = self.storage.destination_for(course, section, module, resource, manifest)
            relative = destination.relative_to(self.storage.root).as_posix()
            if existing is None:
                # Reserve collision candidates before concurrent tasks start.
                if relative in reserved:
                    stem, suffix = destination.stem, destination.suffix
                    index = 2
                    while relative in reserved or destination.exists():
                        destination = destination.with_name(f"{stem} ({index}){suffix}")
                        relative = destination.relative_to(self.storage.root).as_posix()
                        index += 1
                reserved.add(relative)
            prepared.append((section, module, resource, destination))

        semaphore = asyncio.Semaphore(self.concurrency)
        manifest_lock = asyncio.Lock()

        async def process(section: CourseSection, module: CourseModule, resource: ResourceMetadata, destination: Path) -> ResourceResult:
            path = destination
            async with semaphore:
                previous = manifest.entries.get(resource.source_identity)
                if previous is not None and self.storage.is_unchanged(previous, resource, path):
                    return ResourceResult("skipped_unchanged", resource.filename, previous.local_relative_path)
                try:
                    downloaded = await self.downloader.download(
                        resource.download_reference,
                        path,
                        expected_size=resource.file_size,
                        replace_existing=previous is not None,
                    )
                    entry = self.storage.entry_for(
                        course, section, module, resource, path,
                        status="downloaded", sha256=downloaded.sha256,
                    )
                    async with manifest_lock:
                        manifest.entries[resource.source_identity] = entry
                        self.storage.save_manifest(manifest)
                    return ResourceResult("downloaded", resource.filename, entry.local_relative_path)
                except (DocumentError, AuthenticationError) as error:
                    entry = self.storage.entry_for(course, section, module, resource, path, status="failed")
                    async with manifest_lock:
                        manifest.entries[resource.source_identity] = entry
                        self.storage.save_manifest(manifest)
                    status: DownloadStatus = "rejected" if error.__class__.__name__ in {"InvalidFileReferenceError", "DownloadRejectedError"} else "failed"
                    return ResourceResult(status, resource.filename, detail=str(error))

        results = await asyncio.gather(*(process(*item) for item in prepared))
        summary.results.extend(results)
        return summary
