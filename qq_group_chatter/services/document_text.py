"""Read text only. Run as a separate, time-bounded process without extracting files."""
from io import BytesIO
import re
import sys
from zipfile import ZipFile

from defusedxml import ElementTree


def office(data):
    with ZipFile(BytesIO(data) if isinstance(data, bytes) else data) as z:
        if sum(i.file_size for i in z.infolist()) > 64 * 1024**2:
            raise ValueError("expanded_size")
        def parse(name):
            return ElementTree.fromstring(z.read(name), forbid_dtd=True)

        def parts(prefix):
            return sorted((name for name in z.namelist() if re.fullmatch(prefix + r"\d+\.xml", name)),
                          key=lambda name: int(re.search(r"\d+", name)[0]))

        if "word/document.xml" in z.namelist():
            yield from ("".join(p.itertext()) for p in parse("word/document.xml").findall(".//{*}p"))
            return
        for name in parts("ppt/slides/slide"):
            yield name
            yield from (p.text or "" for p in parse(name).findall(".//{*}t"))
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            shared = ["".join(s.itertext()) for s in parse("xl/sharedStrings.xml")]
        for name in parts("xl/worksheets/sheet"):
            yield name
            for row in parse(name).findall(".//{*}row"):
                cells = []
                for cell in row.findall("{*}c"):
                    value = cell.findtext("{*}v") or ""
                    if cell.get("t") == "s":
                        value = shared[int(value)]
                    elif cell.get("t") == "inlineStr":
                        value = "".join(cell.itertext())
                    cells.append(cell.get("r", "") + "=" + value)
                yield "\t".join(cells)


def extract(data):
    if data.startswith(b"%PDF-"):
        from pypdf import PdfReader
        return "\n".join(page.extract_text() for page in PdfReader(BytesIO(data)).pages)
    if data.startswith(b"PK"):
        return "\n".join(office(data))
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if b"\x00" in data:
        raise ValueError("binary")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030")


def stream_document(source):
    import codecs
    prefix = source.read(8)
    source.seek(0)
    if prefix.startswith(b"%PDF-"):
        from pypdf import PdfReader
        for page in PdfReader(source).pages:
            yield page.extract_text() + "\n"
    elif prefix.startswith(b"PK"):
        for paragraph in office(source):
            yield paragraph + "\n"
    else:
        encodings = ("utf-16",) if prefix.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
        for encoding in encodings:
            decoder = codecs.getincrementaldecoder(encoding)()
            try:
                while chunk := source.read(65536):
                    text = decoder.decode(chunk)
                    if "\x00" in text:
                        raise ValueError("binary")
                    yield text
                yield decoder.decode(b"", final=True)
                return
            except UnicodeDecodeError:
                if encoding == encodings[-1]:
                    raise
                source.seek(0)
                sys.stdout.buffer.seek(0)
                sys.stdout.buffer.truncate()


if __name__ == "__main__":
    try:
        if "--stream" in sys.argv:
            for part in stream_document(sys.stdin.buffer):
                if sys.stdout.buffer.tell() + 4 * len(part) > 512 * 1024**2:
                    sys.exit(2)
                sys.stdout.buffer.write(part.encode("utf-32-le"))
        else:
            text = extract(sys.stdin.buffer.read())
            sys.stdout.buffer.write(text.encode("utf-8") if text.strip() else b"")
    except Exception:
        sys.exit(1)
