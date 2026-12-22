"""Generate a tiny PPTX whose editable equations are native OMML nodes."""
from __future__ import annotations

from pathlib import Path
from html import escape
from zipfile import ZIP_DEFLATED, ZipFile
import argparse

OUT = Path(__file__).resolve().parents[1] / "artifacts" / "omml-equations-fixture.pptx"
M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A14 = "http://schemas.microsoft.com/office/drawing/2010/main"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def run(s: str) -> str:
    return f'<m:r><m:t>{escape(s)}</m:t></m:r>'


def eq(inner: str) -> str:
    return f'<m:oMath>{inner}</m:oMath>'


equations = [
    eq(f'<m:f><m:num>{run("1")}</m:num><m:den>{run("x")}</m:den></m:f><m:r><m:t> + </m:t></m:r><m:sSup><m:e>{run("x")}</m:e><m:sup>{run("2")}</m:sup></m:sSup>'),
    eq(f'<m:nary><m:naryPr><m:chr m:val="∫"/></m:naryPr><m:sub>{run("0")}</m:sub><m:sup>{run("1")}</m:sup><m:e>{run("f(x) dx")}</m:e></m:nary>'),
    eq(f'<m:nary><m:naryPr><m:chr m:val="∑"/></m:naryPr><m:sub>{run("i=1")}</m:sub><m:sup>{run("n")}</m:sup><m:e>{run("x_i")}</m:e></m:nary>'),
    eq(f'<m:r><m:t>α + β = γ; </m:t></m:r><m:m><m:mr><m:e>{run("1")}</m:e><m:e>{run("2")}</m:e></m:mr><m:mr><m:e>{run("3")}</m:e><m:e>{run("4")}</m:e></m:mr></m:m>'),
    # OMML equation arrays retain row/case structure. The compact converter flags eqArr as unsupported.
    eq(f'<m:d><m:dPr><m:begChr m:val="&#123;"/><m:endChr m:val="}}"/></m:dPr><m:e><m:eqArr><m:e>{run("x^2, x ≥ 0")}</m:e><m:e>{run("−x, x < 0")}</m:e></m:eqArr></m:e></m:d>'),
    eq(f'<m:r><m:t>∇θ J(θ) = </m:t></m:r><m:f><m:num>{run("1")}</m:num><m:den>{run("N")}</m:den></m:f><m:r><m:t> </m:t></m:r><m:nary><m:naryPr><m:chr m:val="∑"/></m:naryPr><m:sub>{run("t=1")}</m:sub><m:sup>{run("T")}</m:sup><m:e><m:sSup><m:e>{run("∇θ log πθ(a_t|s_t)")}</m:e><m:sup>{run("A_t")}</m:sup></m:sSup></m:e></m:nary>'),
]
fallbacks = [
    "1/x + x^2",
    "integral from 0 to 1 of f(x) dx",
    "sum from i=1 to n of x_i",
    "alpha + beta = gamma; matrix [1 2; 3 4]",
    "f(x) = {x^2 when x >= 0; -x when x < 0}",
    "grad theta J(theta) = (1/N) sum from t=1 to T of grad theta log pi theta(a_t|s_t) times A_t",
]

def slide_xml(math: list[str]) -> str:
    math_paragraphs = "".join(
        f'''<a:p><mc:AlternateContent>
<mc:Choice Requires="a14"><a14:m><m:oMathPara>{item}<m:oMathParaPr/></m:oMathPara></a14:m></mc:Choice>
<mc:Fallback><a:r><a:rPr lang="en-US"/><a:t>{escape(fallback)}</a:t></a:r></mc:Fallback>
</mc:AlternateContent><a:endParaRPr lang="en-US"/></a:p>'''
        for item, fallback in zip(math, fallbacks, strict=True)
    )
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:p="{P}" xmlns:a="{A}" xmlns:m="{M}" xmlns:a14="{A14}" xmlns:mc="{MC}"><p:cSld><p:spTree>
<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>
<p:sp><p:nvSpPr><p:cNvPr id="2" name="Native OMML equations"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off x="914400" y="400000"/><a:ext cx="8000000" cy="4800000"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/></p:spPr><p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:rPr lang="en-US"/><a:t>Editable native equations (text fallbacks for converters):</a:t></a:r><a:endParaRPr lang="en-US"/></a:p>{math_paragraphs}</p:txBody></p:sp></p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>'''


def main(output: Path = OUT) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, "w", ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", f'''<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/><Override PartName="/ppt/slides/slide1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/><Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/><Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/></Types>''')
        z.writestr("_rels/.rels", '''<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/></Relationships>''')
        z.writestr("ppt/presentation.xml", f'''<?xml version="1.0"?><p:presentation xmlns:p="{P}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId2"/></p:sldMasterIdLst><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst><p:sldSz cx="9144000" cy="5143500" type="wide"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>''')
        z.writestr("ppt/_rels/presentation.xml.rels", '''<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/></Relationships>''')
        z.writestr("ppt/slides/slide1.xml", slide_xml(equations))
        z.writestr("ppt/slides/_rels/slide1.xml.rels", '''<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/></Relationships>''')
        z.writestr("ppt/slideLayouts/slideLayout1.xml", f'''<?xml version="1.0"?><p:sldLayout xmlns:p="{P}" xmlns:a="{A}" type="blank"><p:cSld name="Blank"><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>''')
        z.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels", '''<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/></Relationships>''')
        z.writestr("ppt/slideMasters/slideMaster1.xml", f'''<?xml version="1.0"?><p:sldMaster xmlns:p="{P}" xmlns:a="{A}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld><p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/><p:sldLayoutIdLst><p:sldLayoutId id="1" r:id="rId1"/></p:sldLayoutIdLst><p:txStyles/></p:sldMaster>''')
        z.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", '''<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/></Relationships>''')
    print(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUT)
    main(parser.parse_args().output)
