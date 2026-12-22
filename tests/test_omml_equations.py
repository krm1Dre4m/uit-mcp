from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from unittest.mock import patch
from pathlib import Path
from zipfile import ZipFile
from xml.etree import ElementTree as ET

from uit_mcp.document_service import DocumentService
from uit_mcp.document_storage import DocumentStorage

MATH = "http://schemas.openxmlformats.org/officeDocument/2006/math"


def _fixture(tmp_path: Path) -> Path:
    generator = Path(__file__).parents[1] / "tools" / "generate_omml_fixture.py"
    target = tmp_path / "omml-equations-fixture.pptx"
    subprocess.run([sys.executable, str(generator), "--output", str(target)], check=True)
    return target


def test_fixture_contains_native_omml_and_reader_reports_in_slide_order(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    math = {"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"}
    with ZipFile(fixture) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
    assert len(slide.findall(".//m:oMath", math)) == 6
    # Office displays editable OMML; other converters receive readable text.
    markup = {"mc": "http://schemas.openxmlformats.org/markup-compatibility/2006"}
    alternatives = slide.findall(".//mc:AlternateContent", markup)
    assert len(alternatives) == 6
    assert all(item.find(".//m:oMath", math) is not None for item in alternatives)
    assert all(any((node.text or "").strip() for node in item.findall(".//a:t", {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"})) for item in alternatives)

    digest = hashlib.sha256(fixture.read_bytes()).hexdigest()
    service = DocumentService(None, DocumentStorage(tmp_path / "store"))  # type: ignore[arg-type]
    (service.storage.root / fixture.name).write_bytes(fixture.read_bytes())
    result = service.read_stored(fixture.name)
    equations = result["equations"]
    assert len(equations) == 6
    assert [item["index"] for item in equations] == list(range(1, 7))
    assert "\\frac{1}{x}" in equations[0]["latex"]
    assert "\\int" in equations[1]["latex"]
    assert "\\sum" in equations[2]["latex"]
    assert "\\begin{matrix}" in equations[3]["latex"]
    assert r"\alpha{}" in equations[3]["latex"]
    assert equations[4]["supported"] is True
    assert equations[4]["unsupported"] == []
    assert r"\begin{cases}" in equations[4]["latex"]
    assert "<ns0:oMath" in equations[4]["omml"] or "oMath" in equations[4]["omml"]
    assert r"\nabla{}" in equations[5]["latex"]
    assert r"\pi{}" in equations[5]["latex"]
    assert r"\sum_{t=1}^{T}" in equations[5]["latex"]
    assert r"\frac{1}{N}" in equations[5]["latex"]
    assert hashlib.sha256(fixture.read_bytes()).hexdigest() == digest


def test_conversion_rejects_destination_collision_without_touching_source(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    source_hash = hashlib.sha256(fixture.read_bytes()).hexdigest()
    collision = fixture.with_suffix(".pdf")
    collision.write_bytes(b"existing")
    service = DocumentService(None, DocumentStorage(tmp_path / "store"))  # type: ignore[arg-type]
    # Store the fixture in the service's root to exercise its guarded path.
    (service.storage.root / fixture.name).write_bytes(fixture.read_bytes())
    (service.storage.root / collision.name).write_bytes(b"existing")
    try:
        service.convert_stored(fixture.name)
    except Exception as error:
        assert "already exists" in str(error)
    else:
        raise AssertionError("conversion should reject an existing PDF")
    assert (service.storage.root / collision.name).read_bytes() == b"existing"
    assert hashlib.sha256(fixture.read_bytes()).hexdigest() == source_hash


def test_conversion_reports_missing_dependency_without_modifying_source(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    service = DocumentService(None, DocumentStorage(tmp_path / "store"))  # type: ignore[arg-type]
    source = service.storage.root / fixture.name
    source.write_bytes(fixture.read_bytes())
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    with patch("uit_mcp.document_service.shutil.which", return_value=None):
        try:
            service.convert_stored(fixture.name)
        except Exception as error:
            assert "requires local LibreOffice" in str(error)
        else:
            raise AssertionError("missing LibreOffice should be reported")
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
    assert not source.with_suffix(".pdf").exists()


def test_conversion_failure_does_not_create_pdf_or_modify_source(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    service = DocumentService(None, DocumentStorage(tmp_path / "store"))  # type: ignore[arg-type]
    source = service.storage.root / fixture.name
    source.write_bytes(fixture.read_bytes())
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    failed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="conversion error")
    with patch("uit_mcp.document_service.shutil.which", return_value="/usr/bin/libreoffice"), patch(
        "uit_mcp.document_service.subprocess.run", return_value=failed
    ):
        try:
            service.convert_stored(fixture.name)
        except Exception as error:
            assert "conversion failed" in str(error)
        else:
            raise AssertionError("failed LibreOffice conversion should be reported")
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
    assert not source.with_suffix(".pdf").exists()


def test_omml_eqarr_preserves_multiline_and_piecewise_structure() -> None:
    xml = f'''<m:oMath xmlns:m="{MATH}">
      <m:d><m:dPr><m:begChr m:val="{{"/><m:endChr m:val=""/></m:dPr>
        <m:e><m:eqArr>
          <m:e><m:r><m:t>x^2</m:t></m:r><m:tab/><m:r><m:t>x ≥ 0</m:t></m:r></m:e>
          <m:e><m:r><m:t>−x</m:t></m:r><m:tab/><m:r><m:t>x &lt; 0</m:t></m:r></m:e>
        </m:eqArr></m:e>
      </m:d>
    </m:oMath>'''
    latex, unsupported = DocumentService._omml_latex(ET.fromstring(xml))
    assert latex == r"\begin{cases}x^2 & x \ge{} 0 \\ −x & x < 0\end{cases}"
    assert unsupported == []


def test_omml_supported_enclosures_accents_pre_scripts_and_roots() -> None:
    xml = f'''<m:oMath xmlns:m="{MATH}">
      <m:bar><m:barPr><m:pos m:val="top"/></m:barPr><m:e><m:r><m:t>x</m:t></m:r></m:e></m:bar>
      <m:acc><m:accPr><m:chr m:val="ˆ"/></m:accPr><m:e><m:r><m:t>y</m:t></m:r></m:e></m:acc>
      <m:groupChr><m:groupChrPr><m:chr m:val="⏟"/><m:pos m:val="bot"/></m:groupChrPr><m:e><m:r><m:t>a+b</m:t></m:r></m:e></m:groupChr>
      <m:box><m:e><m:r><m:t>z</m:t></m:r></m:e></m:box>
      <m:sPre><m:sub><m:r><m:t>i</m:t></m:r></m:sub><m:sup><m:r><m:t>2</m:t></m:r></m:sup><m:e><m:r><m:t>x</m:t></m:r></m:e></m:sPre>
      <m:sSubSup><m:e><m:r><m:t>q</m:t></m:r></m:e><m:sub><m:r><m:t>i</m:t></m:r></m:sub><m:sup><m:r><m:t>n</m:t></m:r></m:sup></m:sSubSup>
      <m:rad><m:radPr/><m:deg><m:r><m:t>3</m:t></m:r></m:deg><m:e><m:r><m:t>8</m:t></m:r></m:e></m:rad>
      <m:phant><m:phantPr/><m:e><m:r><m:t>0</m:t></m:r></m:e></m:phant>
    </m:oMath>'''
    latex, unsupported = DocumentService._omml_latex(ET.fromstring(xml))
    assert r"\overline{x}" in latex
    assert r"\hat{y}" in latex
    assert r"\underbrace{a+b}" in latex
    assert r"\boxed{z}" in latex
    assert r"{}_{i}^{2}{x}" in latex
    assert r"{q}_{i}^{n}" in latex
    assert r"\sqrt[3]{8}" in latex
    assert r"\phantom{0}" in latex
    assert unsupported == []


def test_unknown_omml_variants_are_reported_and_raw_xml_is_retained(tmp_path: Path) -> None:
    xml = f'''<m:oMath xmlns:m="{MATH}">
      <m:bar><m:barPr><m:pos m:val="side"/></m:barPr><m:e><m:r><m:t>x</m:t></m:r></m:e></m:bar>
      <m:borderBox><m:borderBoxPr/><m:e><m:r><m:t>y</m:t></m:r></m:e></m:borderBox>
    </m:oMath>'''
    latex, unsupported = DocumentService._omml_latex(ET.fromstring(xml))
    assert "bar:side" in unsupported
    assert "borderBox" in unsupported
    assert "x" in latex and "y" in latex


def test_local_libreoffice_semantic_extraction_when_explicitly_enabled(tmp_path: Path) -> None:
    if os.environ.get("UIT_MCP_RUN_LIBREOFFICE_TESTS") != "1":
        import pytest
        pytest.skip("set UIT_MCP_RUN_LIBREOFFICE_TESTS=1 to run local renderer integration")
    binary = shutil.which("libreoffice") or shutil.which("soffice")
    if not binary:
        import pytest
        pytest.skip("LibreOffice is not installed")
    from pypdf import PdfReader
    fixture = _fixture(tmp_path)
    output_dir = tmp_path / "pdf"
    output_dir.mkdir()
    completed = subprocess.run([binary, "--headless", "--convert-to", "pdf", "--outdir", str(output_dir), str(fixture)], capture_output=True, text=True, timeout=90)
    assert completed.returncode == 0, completed.stderr
    reader = PdfReader(str(output_dir / fixture.with_suffix(".pdf").name))
    assert len(reader.pages) == 1
    text = reader.pages[0].extract_text() or ""
    assert "1/x + x^2" in text
    assert "integral from 0 to 1" in text
    assert "matrix [1 2; 3 4]" in text
    assert "piecewise" not in text.lower()  # fixture contains the actual readable piecewise fallback
    assert "x^2 when x >= 0" in text


def test_equation_records_include_source_path_and_presentation_slide_order(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    reordered = tmp_path / "reordered.pptx"
    with ZipFile(fixture) as source, ZipFile(reordered, "w") as target:
        entries = {item.filename: source.read(item.filename) for item in source.infolist()}
        slide2 = entries["ppt/slides/slide1.xml"].replace(b"Editable native equations", b"Second slide equations")
        entries["ppt/slides/slide2.xml"] = slide2
        entries["ppt/slides/_rels/slide2.xml.rels"] = entries["ppt/slides/_rels/slide1.xml.rels"]
        entries["[Content_Types].xml"] = entries["[Content_Types].xml"].replace(
            b"</Types>", b'<Override PartName="/ppt/slides/slide2.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/></Types>'
        )
        entries["ppt/presentation.xml"] = entries["ppt/presentation.xml"].replace(
            b'<p:sldId id="256" r:id="rId1"/>',
            b'<p:sldId id="257" r:id="rId2"/><p:sldId id="256" r:id="rId1"/>'
        )
        entries["ppt/_rels/presentation.xml.rels"] = entries["ppt/_rels/presentation.xml.rels"].replace(
            b"</Relationships>", b'<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/></Relationships>'
        )
        for name, content in entries.items(): target.writestr(name, content)
    storage = DocumentStorage(tmp_path / "ordered-storage")
    (storage.root / reordered.name).write_bytes(reordered.read_bytes())
    result = DocumentService(None, storage).read_stored(reordered.name)
    equations = result["equations"]
    assert equations[0]["slide"] == 1 and equations[0]["slide_part"] == "ppt/slides/slide2.xml"
    assert equations[6]["slide"] == 2 and equations[6]["slide_part"] == "ppt/slides/slide1.xml"
    assert equations[0]["source_path"] == reordered.name
