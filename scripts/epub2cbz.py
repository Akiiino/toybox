#! /usr/bin/env nix-shell
#! nix-shell -i python3 -p python3 efficient-compression-tool
"""Convert image-based (fixed-layout) manga EPUBs into KOReader-friendly CBZs.

Pages are copied byte-for-byte from the EPUB (already JPEGs), renamed in reading
order, losslessly shrunk with ECT, and zipped with a ComicInfo.xml.

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program. If not, see <https://www.gnu.org/licenses/>.
"""

import argparse
import posixpath
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

OPF_NS = "http://www.idpf.org/2007/opf"
XLINK_NS = "http://www.w3.org/1999/xlink"

# MARC relator codes -> ComicInfo.xml credit fields.
ROLE_TO_FIELD: dict[str, str] = {
    "aut": "Writer",
    "art": "Penciller",
    "ill": "Penciller",
    "trl": "Translator",
    "edt": "Editor",
    "ltr": "Letterer",
    "clr": "Colorist",
    "ink": "Inker",
}


@dataclass
class Meta:
    title: str | None = None
    language: str | None = None
    publisher: str | None = None
    identifier: str | None = None
    description: str | None = None
    date: str | None = None
    creators: list[tuple[str, str | None]] = field(default_factory=list)
    ppd: str = ""


def require(el: ET.Element | None, what: str) -> ET.Element:
    if el is None:
        raise ValueError(f"missing {what}")
    return el


def first_text(elem: ET.Element, *tags: str) -> str | None:
    """Stripped text of the first matching child (namespace-agnostic)."""
    for tag in tags:
        found = elem.find(f"{{*}}{tag}")
        if found is not None and found.text:
            return found.text.strip()
    return None


def resolve(base_dir: str, href: str) -> str:
    """Normalize an href against a directory (both relative to the zip root)."""
    return posixpath.normpath(posixpath.join(base_dir, href))


def page_src(page: ET.Element) -> str | None:
    """The single image referenced by a fixed-layout XHTML page."""
    img = page.find(".//{*}img")
    if img is not None and img.get("src"):
        return img.get("src")
    svg_img = page.find(".//{*}image")  # SVG <image xlink:href=...>
    if svg_img is not None:
        return svg_img.get(f"{{{XLINK_NS}}}href") or svg_img.get("href")
    return None


def parse_opf(zf: zipfile.ZipFile) -> tuple[Meta, list[str]]:
    """Parse the OPF; return metadata and image hrefs in reading order."""
    container = ET.fromstring(zf.read("META-INF/container.xml"))
    opf_path = (
        require(container.find(".//{*}rootfile"), "rootfile").get("full-path") or ""
    )
    opf_dir = posixpath.dirname(opf_path)

    opf = ET.fromstring(zf.read(opf_path))
    meta_el = require(opf.find("{*}metadata"), "metadata")
    manifest = require(opf.find("{*}manifest"), "manifest")
    spine = require(opf.find("{*}spine"), "spine")

    items = {
        item.get("id"): (item.get("href") or "", item.get("media-type") or "")
        for item in manifest.findall("{*}item")
    }

    md = Meta(
        title=first_text(meta_el, "title"),
        language=first_text(meta_el, "language"),
        publisher=first_text(meta_el, "publisher"),
        identifier=first_text(meta_el, "identifier"),
        description=first_text(meta_el, "description"),
        date=first_text(meta_el, "date"),
        ppd=spine.get("page-progression-direction", ""),  # rtl is the manga default
    )

    # dcterms:modified lives in a <meta property=...> element; fall back to it.
    if not md.date:
        for m in meta_el.findall("{*}meta"):
            if m.get("property") == "dcterms:modified" and m.text:
                md.date = m.text.strip()
                break

    # Creators, with refines-based role lookup (EPUB3) keyed by element id.
    for c in meta_el.findall("{*}creator"):
        name = (c.text or "").strip()
        if not name:
            continue
        role = c.get(f"{{{OPF_NS}}}role")  # EPUB2 opf:role attr
        cid = c.get("id")
        if cid:
            for m in meta_el.findall("{*}meta"):
                if m.get("refines") == f"#{cid}" and m.get("property") == "role":
                    role = (m.text or "").strip()
        md.creators.append((name, role))

    # Page images, in spine order, deduped.
    images: list[str] = []
    seen: set[str] = set()

    def add(full: str) -> None:
        if full not in seen:
            seen.add(full)
            images.append(full)

    for ref in spine.findall("{*}itemref"):
        href, mime = items.get(ref.get("idref") or "", ("", ""))
        if not href:
            continue
        full = resolve(opf_dir, href)
        if mime.startswith("image/"):
            add(full)
            continue
        # Fixed-layout comic page: an XHTML wrapper around a single image.
        try:
            page = ET.fromstring(zf.read(full))
        except (KeyError, ET.ParseError):
            continue
        src = page_src(page)
        if src:
            add(resolve(posixpath.dirname(full), src))

    return md, images


def split_series_number(title: str | None) -> tuple[str | None, str | None]:
    """'My Cool Manga, volume 1' -> ('My Cool Manga', '1')."""
    if not title:
        return title, None
    m = re.match(r"^(.*\S)[\s,]+(?:vol\.?|volume|#)?\s*(\d+)$", title, re.I)
    if m:
        return m.group(1).strip(), m.group(2)
    return title, None


def build_comicinfo(md: Meta, page_count: int) -> bytes:
    root = ET.Element("ComicInfo")
    root.set("xmlns:xsi", "http://www.w3.org/2001/XMLSchema-instance")
    root.set("xmlns:xsd", "http://www.w3.org/2001/XMLSchema")

    def add(tag: str, value: object) -> None:
        if value not in (None, ""):
            ET.SubElement(root, tag).text = str(value)

    series, number = split_series_number(md.title)
    add("Title", md.title)
    add("Series", series)
    add("Number", number)

    # Collapse multiple people in the same credit field with commas.
    by_field: dict[str, list[str]] = {}
    for name, role in md.creators:
        by_field.setdefault(
            ROLE_TO_FIELD.get((role or "").lower(), "Writer"), []
        ).append(name)
    for fld, names in by_field.items():
        add(fld, ", ".join(names))

    add("Publisher", md.publisher)
    add("Summary", md.description)

    m = re.match(r"(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", md.date or "")
    if m:
        add("Year", m.group(1))
        add("Month", m.group(2) and int(m.group(2)))
        add("Day", m.group(3) and int(m.group(3)))

    digits = re.sub(r"\D", "", md.identifier or "")  # ISBN -> GTIN
    if len(digits) in (10, 13):
        add("GTIN", digits)

    if md.language:
        add("LanguageISO", md.language.split("-")[0])

    add("PageCount", page_count)
    add("Manga", "YesAndRightToLeft" if md.ppd == "rtl" else "Yes")

    ET.indent(root)
    body = cast(bytes, ET.tostring(root, encoding="utf-8"))
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + body


def page_name(idx: int, pad: int, href: str) -> str:
    ext = posixpath.splitext(href)[1].lower() or ".jpg"
    return f"{idx:0{pad}d}{'.jpg' if ext == '.jpeg' else ext}"


def dir_size(d: Path) -> int:
    return sum(f.stat().st_size for f in d.iterdir())


def convert(epub_path: Path, out_dir: Path | None) -> Path | None:
    with zipfile.ZipFile(epub_path) as zf:
        names = set(zf.namelist())
        md, images = parse_opf(zf)
        images = [i for i in images if i in names]
        if not images:
            print("  ! no page images found, skipping", file=sys.stderr)
            return None

        pad = max(3, len(str(len(images) - 1)))
        out_path = (out_dir or epub_path.parent) / f"{epub_path.stem}.cbz"

        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            page_names = [page_name(idx, pad, href) for idx, href in enumerate(images)]
            for name, href in zip(page_names, images):
                _ = (tmpdir / name).write_bytes(zf.read(href))

            # ECT: lossless, metadata-preserving (no -strip). JPEG/PNG only;
            # anything else is left byte-identical. Output stays Huffman-coded.
            before = dir_size(tmpdir)
            _ = subprocess.run(
                [
                    "ect",
                    "-9",
                    "-progressive",
                    "-recurse",
                    "--mt-file",
                    "-quiet",
                    str(tmpdir),
                ],
                check=True,
            )
            saved = before - dir_size(tmpdir)

            with zipfile.ZipFile(out_path, "w") as out:
                out.writestr(
                    "ComicInfo.xml",
                    build_comicinfo(md, len(images)),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
                for name in page_names:  # JPEG is already compressed -> store
                    out.write(
                        tmpdir / name, arcname=name, compress_type=zipfile.ZIP_STORED
                    )

    series, number = split_series_number(md.title)
    saved_str = f", -{saved * 100.0 / before:.1f}%" if before else ""
    direction = "RTL" if md.ppd == "rtl" else "LTR"
    num_str = f", #{number}" if number else ""
    print(
        f"  -> {out_path.name}  ({len(images)} pages, {direction}, series={series!r}{num_str}{saved_str})"
    )
    return out_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Convert image-based manga EPUBs to CBZ.")
    _ = ap.add_argument("epubs", nargs="+", help="EPUB files to convert")
    _ = ap.add_argument(
        "-o",
        "--out-dir",
        type=Path,
        help="output directory (default: alongside each EPUB)",
    )
    args = ap.parse_args()
    epubs = cast(list[str], args.epubs)
    out_dir = cast("Path | None", args.out_dir)

    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)

    rc = 0
    for epub in epubs:
        print(epub)
        try:
            if convert(Path(epub), out_dir) is None:
                rc = 1
        except Exception as e:
            print(f"  ! failed: {e}", file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
