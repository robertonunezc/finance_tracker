"""Generate small, non-sensitive PDFs without adding a test-only PDF library."""

from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject


def write_pdf(path, pages, *, password=None):
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=612, height=792)
        if not text:
            continue
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Courier"),
        })
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
        })
        commands = ["BT /F1 8 Tf 35 750 Td 12 TL"]
        for line in text.splitlines():
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            commands.append(f"({escaped}) Tj T*")
        commands.append("ET")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(commands).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    if password:
        writer.encrypt(password)
    writer.write(path)


def add_raster_image(path, *, box=(35, 70, 540, 650), wrap_in_form=False):
    writer = PdfWriter()
    writer.append_pages_from_reader(PdfReader(path))
    page = writer.pages[0]
    image = DecodedStreamObject()
    image.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                  NameObject("/Width"): NumberObject(100), NameObject("/Height"): NumberObject(100),
                  NameObject("/ColorSpace"): NameObject("/DeviceRGB"), NameObject("/BitsPerComponent"): NumberObject(8)})
    image.set_data(b"\xff" * 30000)
    image_ref = writer._add_object(image)
    x, y, width, height = box
    command = f"q {width} 0 0 {height} {x} {y} cm /Scan Do Q\n".encode()
    resources = page["/Resources"]
    if wrap_in_form:
        form = DecodedStreamObject()
        form.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Form"),
                     NameObject("/BBox"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(612), NumberObject(792)]),
                     NameObject("/Resources"): DictionaryObject({NameObject("/XObject"): DictionaryObject({NameObject("/Scan"): image_ref})})})
        form.set_data(command)
        resources[NameObject("/XObject")] = DictionaryObject({NameObject("/ScanForm"): writer._add_object(form)})
        command = b"q /ScanForm Do Q\n"
    else:
        resources[NameObject("/XObject")] = DictionaryObject({NameObject("/Scan"): image_ref})
    stream = DecodedStreamObject()
    stream.set_data(command + page.get_contents().get_data())
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(path)

