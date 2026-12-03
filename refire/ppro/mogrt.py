"""The caption MOGRT: lint it before every apply, bake one copy per caption (decision R5).

A Premiere-made MOGRT is a zip: definition.json (controls, fps, fonts) + project.prgraphic
(a zip holding a gzipped .prproj). The text sits in the `Source Text` param as a base64
blob: u64 payload length, magic 44 33 22 11, then a FlatBuffer whose strings are u32
length + utf-8 + NUL. Premiere won't take a new blob through setValue (spike S3b), so we
write the text into a copy of the file and import that.
"""
from __future__ import annotations

import base64
import copy
import dataclasses
import gzip
import hashlib
import io
import json
import os
import re
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path

LINT_FAIL = "Caption MOGRT contains animation/effects — remove the Transform from the graphic and re-export."
TICKS = 254_016_000_000


class LintError(ValueError):
    pass


@dataclass
class Template:
    path: Path
    files: dict                 # outer zip name -> bytes
    definition: dict
    prproj_name: str
    xml: str
    control: int                # index of the text control in clientControls
    default_text: str

    @property
    def fps(self) -> float:
        tpf = self.definition["sourceInfoLocalized"]["en_US"]["framerate"]["ticksperframe"]
        return TICKS / tpf

    @property
    def fonts(self) -> list[str]:
        return self.definition.get("usedFontsLocalized", {}).get("en_US", [])


def load(path, text_param: str = "TextLayer") -> Template:
    path = Path(path)
    with zipfile.ZipFile(path) as z:
        files = {i.filename: z.read(i.filename) for i in z.infolist()}
    d = json.loads(files["definition.json"])
    with zipfile.ZipFile(io.BytesIO(files["project.prgraphic"])) as inner:
        (name,) = [n for n in inner.namelist() if n.endswith(".prproj")]
        xml = gzip.decompress(inner.read(name)).decode("utf-8")
    for i, c in enumerate(d.get("clientControls", [])):
        if any(s.get("str") == text_param for s in c.get("uiName", {}).get("strDB", [])):
            return Template(path, files, d, name, xml, i, c["value"]["strDB"][0]["str"])
    raise LintError(f"{path.name}: no text control named {text_param!r}")


def font_names(data: bytes) -> tuple[str, str] | None:
    """(postscript name, family) from an OpenType/TrueType file's name table (ids 6 and 1)."""
    if len(data) < 12 or data[:4] not in (b"OTTO", b"\x00\x01\x00\x00", b"true"):
        return None
    got: dict[int, str] = {}
    for k in range(struct.unpack_from(">H", data, 4)[0]):
        tag, _, off, _ = struct.unpack_from(">4sIII", data, 12 + 16 * k)
        if tag != b"name":
            continue
        n, strs = struct.unpack_from(">H", data, off + 2)[0], off + struct.unpack_from(">H", data, off + 4)[0]
        for r in range(n):
            plat, _, lang, nid, ln, so = struct.unpack_from(">6H", data, off + 6 + 12 * r)
            if nid in (1, 6) and nid not in got and (plat, lang) in ((3, 0x409), (1, 0)):
                got[nid] = data[strs + so:strs + so + ln].decode("utf-16-be" if plat == 3 else "latin-1", "replace")
    return (got[6], got[1]) if 6 in got and 1 in got else None


_FONTS: dict[str, str] | None = None


def installed_fonts() -> dict[str, str]:
    """postscript name -> family of every font Windows has, machine-wide and per-user."""
    global _FONTS
    if _FONTS is None:
        _FONTS = {}
        for d in (Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts",
                  Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Fonts"):
            for f in (d.iterdir() if d.is_dir() else []):
                if f.suffix.lower() in (".otf", ".ttf"):
                    try:
                        got = font_names(f.read_bytes())
                    except (OSError, struct.error):
                        got = None
                    if got:
                        _FONTS[got[0]] = got[1]
    return _FONTS


def _font_installed(name: str) -> bool:
    """a postscript name (what Premiere matches, e.g. CoolveticaRg-Regular) or a family (Coolvetica)."""
    fonts = installed_fonts()
    return name in fonts or name in fonts.values()


def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def resolve_font(ps_name: str, fonts: dict[str, str] | None = None) -> str | None:
    """the installed postscript name for `ps_name`: itself, else the same style of a family naming the
    same face (Typodermic ships Coolvetica Regular as CoolveticaRg-Regular in one release and
    Coolvetica-Regular in another: Nguy's caption MOGRT vs this pc's font, Dec 1)."""
    fonts = installed_fonts() if fonts is None else fonts
    if ps_name in fonts:
        return ps_name
    fam, _, style = ps_name.partition("-")
    best = []
    for ps, family in fonts.items():
        f2, _, s2 = ps.partition("-")
        hit = max((len(_key(x)) for x in (f2, family) if len(_key(x)) >= 5 and _key(fam).startswith(_key(x))), default=0)
        if hit and _key(s2) == _key(style):
            best.append((hit, ps))
    return max(best)[1] if best else None


def use_installed_fonts(t: Template, log=print) -> Template:
    """the template pointed at the installed release of each font it names but Windows lacks
    (Premiere matches the exact postscript name and flags anything else missing)."""
    xml, fonts = t.xml, list(t.fonts)
    for i, f in enumerate(fonts):
        new = resolve_font(f)
        if not new or new == f:
            continue
        raw = struct.pack("<I", len(f.encode("utf-8"))) + f.encode("utf-8")

        def swap(m, f=f, new=new, raw=raw):
            blob = base64.b64decode(m.group(2).strip())
            return m.group(1) + base64.b64encode(patch_blob(blob, f, new)).decode() + m.group(3) if raw in blob else m.group(0)
        xml = re.sub(r'(<StartKeyframeValue Encoding="base64"[^>]*>)([^<]+)(<)', swap, xml)
        fonts[i] = new
        log(f"[mogrt] {t.path.name}: font {f} isn't installed, using {new}")
    if fonts == t.fonts:
        return t
    d = copy.deepcopy(t.definition)
    d.setdefault("usedFontsLocalized", {})["en_US"] = fonts
    return dataclasses.replace(t, xml=xml, definition=d)


def lint(t: Template, seq_fps: float | None = None) -> list[str]:
    """raise LintError on baked animation/effects; return warnings (fps, fonts)."""
    if re.search(r"<IsTimeVarying>\s*true\s*</IsTimeVarying>", t.xml) or \
            any(m != "AE.ADBE Text" for m in re.findall(r"<MatchName>([^<]+)</MatchName>", t.xml)):
        raise LintError(LINT_FAIL)
    warn = []
    if seq_fps and abs(t.fps - seq_fps) > 0.01:
        warn.append(f"caption MOGRT is {t.fps:g} fps, the sequence {seq_fps:g} fps")
    warn += [f"font {f} not installed" for f in t.fonts if not _font_installed(f)]
    return warn


# --------------------------------------------------------------------------- bake

def patch_blob(blob: bytes, old: str, new: str) -> bytes:
    """swap FlatBuffer string `old` for `new`: append it and repoint the one uoffset that
    targeted the old one (offsets only point forward, so nothing else moves)."""
    raw = old.encode("utf-8")
    s = blob.find(struct.pack("<I", len(raw)) + raw)
    if s < 0:
        raise LintError(f"text {old!r} not found in the Source Text blob")
    refs = [u for u in range(12, s, 4) if u + struct.unpack_from("<I", blob, u)[0] == s]
    if len(refs) != 1:
        raise LintError(f"Source Text blob layout not understood ({len(refs)} refs to the text)")
    out = bytearray(blob)
    out += b"\0" * ((-len(out)) % 4)
    pos = len(out)
    enc = new.encode("utf-8")
    out += struct.pack("<I", len(enc)) + enc + b"\0"
    out += b"\0" * ((-len(out)) % 4)
    struct.pack_into("<I", out, refs[0], pos - refs[0])
    struct.pack_into("<Q", out, 0, len(out) - 12)
    return bytes(out)


def _with_text(t: Template, text: str) -> bytes:
    xml = t.xml
    for m in re.finditer(r'(<StartKeyframeValue Encoding="base64"[^>]*>)([^<]+)(<)', xml):
        blob = base64.b64decode(m.group(2).strip())
        if t.default_text.encode("utf-8") in blob:
            xml = xml[:m.start(2)] + base64.b64encode(patch_blob(blob, t.default_text, text)).decode() + xml[m.end(2):]
            break
    else:
        raise LintError(f"no Source Text blob holds the template text {t.default_text!r}")
    with zipfile.ZipFile(io.BytesIO(t.files["project.prgraphic"])) as inner:
        info = copy.copy(inner.getinfo(t.prproj_name))
    ib = io.BytesIO()
    with zipfile.ZipFile(ib, "w", zipfile.ZIP_DEFLATED) as zi:
        zi.writestr(info, gzip.compress(xml.encode("utf-8"), mtime=0))
    d = json.loads(json.dumps(t.definition))
    d["clientControls"][t.control]["value"]["strDB"][0]["str"] = text
    ob = io.BytesIO()
    with zipfile.ZipFile(t.path) as src, zipfile.ZipFile(ob, "w") as zo:
        for info in src.infolist():
            data = {"project.prgraphic": ib.getvalue(),
                    "definition.json": json.dumps(d).encode("utf-8")}.get(info.filename, t.files[info.filename])
            zo.writestr(copy.copy(info), data)
    return ob.getvalue()


def bake(t: Template, text: str, out_dir) -> Path:
    """<out_dir>/<hash>.mogrt holding `text` (reused when the same text comes back)."""
    key = hashlib.sha1(f"{t.path.name}\0{len(t.files['project.prgraphic'])}\0{text}\0{','.join(t.fonts)}".encode("utf-8")).hexdigest()[:12]
    out = Path(out_dir) / f"{key}.mogrt"
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(_with_text(t, text))
    return out

