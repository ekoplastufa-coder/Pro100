"""PNG validation and a minimal, lossless PDF page builder (58x40 mm)."""
import struct
import zlib

PNG_SIG = b"\x89PNG\r\n\x1a\n"
PAGE_W_MM, PAGE_H_MM = 58.0, 40.0
PT_PER_MM = 72.0 / 25.4
ASPECT_TOLERANCE = 0.005  # 0.5 %: beyond this we refuse to build a PDF (no distortion)


class PngError(ValueError):
    pass


def parse_png(data: bytes) -> dict:
    """Validate structure + CRCs; return dimensions and the raw IDAT stream."""
    if not data.startswith(PNG_SIG):
        raise PngError("not_png")
    pos, ihdr, idat, plte, seen_iend = len(PNG_SIG), None, [], None, False
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        end = pos + 8 + length + 4
        if end > len(data):
            raise PngError("truncated")
        body = data[pos + 8:pos + 8 + length]
        (crc,) = struct.unpack(">I", data[end - 4:end])
        if zlib.crc32(ctype + body) & 0xFFFFFFFF != crc:
            raise PngError("bad_crc")
        if ctype == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", body)
        elif ctype == b"PLTE":
            plte = body
        elif ctype == b"IDAT":
            idat.append(body)
        elif ctype == b"IEND":
            seen_iend = True
            break
        pos = end
    if ihdr is None or not idat or not seen_iend:
        raise PngError("incomplete")
    w, h, depth, ctype_, _comp, _filt, interlace = ihdr
    if w == 0 or h == 0 or w > 20000 or h > 20000:
        raise PngError("bad_dimensions")
    return {"width": w, "height": h, "bit_depth": depth, "color_type": ctype_,
            "interlace": interlace, "idat": b"".join(idat), "plte": plte}


def aspect_matches(width: int, height: int) -> bool:
    want = PAGE_W_MM / PAGE_H_MM
    return abs((width / height) - want) / want <= ASPECT_TOLERANCE


def build_pdf_58x40(pngs: list) -> bytes:
    """One 58x40 mm page per PNG; the PNG's compressed data is embedded untouched.

    Raises PngError if any image is unsupported or not 58:40, so we never stretch.
    """
    infos = []
    for raw in pngs:
        info = parse_png(raw)
        if info["bit_depth"] != 8 or info["interlace"] != 0 or info["color_type"] not in (0, 2, 3):
            raise PngError("unsupported_png_format")
        if info["color_type"] == 3 and not info["plte"]:
            raise PngError("missing_palette")
        if not aspect_matches(info["width"], info["height"]):
            raise PngError("aspect_mismatch")
        infos.append(info)
    if not infos:
        raise PngError("no_images")

    pw, ph = PAGE_W_MM * PT_PER_MM, PAGE_H_MM * PT_PER_MM
    objs = {}  # number -> bytes
    n_pages = len(infos)
    kids = []
    for i, info in enumerate(infos):
        page, content, image = 3 + i * 3, 4 + i * 3, 5 + i * 3
        kids.append(f"{page} 0 R")
        ct = info["color_type"]
        colors = 3 if ct == 2 else 1
        if ct == 0:
            cs = b"/DeviceGray"
        elif ct == 2:
            cs = b"/DeviceRGB"
        else:
            cs = b"[/Indexed /DeviceRGB %d <%s>]" % (len(info["plte"]) // 3, info["plte"].hex().encode())
        head = (b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace %s "
                b"/BitsPerComponent 8 /Filter /FlateDecode "
                b"/DecodeParms << /Predictor 15 /Colors %d /BitsPerComponent 8 /Columns %d >> /Length %d >>\nstream\n"
                % (info["width"], info["height"], cs, colors, info["width"], len(info["idat"])))
        objs[image] = head + info["idat"] + b"\nendstream"
        stream = f"q {pw:.4f} 0 0 {ph:.4f} 0 0 cm /Im0 Do Q".encode()
        objs[content] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)
        objs[page] = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {pw:.4f} {ph:.4f}] "
                      f"/Resources << /XObject << /Im0 {image} 0 R >> >> /Contents {content} 0 R >>").encode()
    objs[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[2] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {n_pages} >>".encode()

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += f"{num} 0 obj\n".encode() + objs[num] + b"\nendobj\n"
    xref = len(out)
    total = max(objs) + 1
    out += f"xref\n0 {total}\n".encode() + b"0000000000 65535 f \n"
    for num in range(1, total):
        out += f"{offsets[num]:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {total} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)
