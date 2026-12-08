"""Create the small, single-sheet XLSX used for grade reports."""

from io import BytesIO
from xml.etree.ElementTree import Element, SubElement, tostring
from zipfile import ZIP_DEFLATED, ZipFile

SHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"


def workbook(rows):
    worksheet = Element("worksheet", xmlns=SHEET)
    data = SubElement(worksheet, "sheetData")
    for values in rows:
        row = SubElement(data, "row")
        for value in values:
            if type(value) in (float, int):
                SubElement(SubElement(row, "c"), "v").text = str(value)
            else:
                cell = SubElement(row, "c", t="inlineStr")
                text = SubElement(SubElement(cell, "is"), "t", {"xml:space": "preserve"})
                text.text = str(value) if value is not None else ""

    book = Element("workbook", {"xmlns": SHEET, "xmlns:r": REL})
    SubElement(SubElement(book, "sheets"), "sheet", {"name": "Notlar", "sheetId": "1", "r:id": "rId1"})
    content = Element("Types", xmlns=TYPES)
    SubElement(content, "Default", Extension="rels", ContentType=PACKAGE + "+xml")
    SubElement(content, "Default", Extension="xml", ContentType="application/xml")
    for part, content_type in (("/xl/workbook.xml", "spreadsheetml.sheet.main"),
                               ("/xl/worksheets/sheet1.xml", "spreadsheetml.worksheet")):
        SubElement(content, "Override", PartName=part,
                   ContentType="application/vnd.openxmlformats-officedocument." + content_type + "+xml")
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for path, kind, target in (("_rels/.rels", "officeDocument", "xl/workbook.xml"),
                                   ("xl/_rels/workbook.xml.rels", "worksheet", "worksheets/sheet1.xml")):
            relationships = Element("Relationships", xmlns=PACKAGE)
            SubElement(relationships, "Relationship", Id="rId1", Type=REL + "/" + kind, Target=target)
            archive.writestr(path, tostring(relationships, encoding="utf-8"))
        archive.writestr("[Content_Types].xml", tostring(content, encoding="utf-8"))
        archive.writestr("xl/workbook.xml", tostring(book, encoding="utf-8"))
        archive.writestr("xl/worksheets/sheet1.xml", tostring(worksheet, encoding="utf-8"))
    output.seek(0)
    return output
