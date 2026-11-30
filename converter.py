"""
Moto Pack Studio - conversion pipeline.
Turns a normal Android icon pack APK into one Motorola's stock launcher
(com.motorola.launcher3) will accept:

  1. manifest  : intent-filter with com.motorola.launcher.ACTION_ICON_PACK
  2. config    : res/xml/icon_config.xml (appfilter remapped to adaptive drawables)
  3. icons     : <adaptive-icon> wrappers (solid plate + original artwork inset as foreground)
                 for every referenced icon that is not already an adaptive icon

Everything is done with apktool (decode/rebuild) + uber-apk-signer (zipalign/sign).
"""
from __future__ import annotations

import collections
import io
import os
import re
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Callable

JAVA = os.environ.get("JAVA", "java")


def _mem_limit_bytes():
    """Memory the JVM may assume it has: the cgroup limit if we're in a container, else physical RAM."""
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(p) as fh:
                s = fh.read().strip()
        except OSError:
            continue
        if s.isdigit() and int(s) < (1 << 50):     # cgroup v1 reports a huge number when unlimited
            return int(s)
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        return None


def _default_java_opts():
    """Size the Java heap for the machine we're on (~55 % of available memory, 256 MB … 2 GB)."""
    if os.environ.get("JAVA_OPTS"):
        return os.environ["JAVA_OPTS"]
    lim = _mem_limit_bytes()
    if not lim:
        return "-Xmx1100m"
    mb = max(256, min(2048, int(lim * 0.55) // (1 << 20)))
    return f"-Xmx{mb}m"


JAVA_OPTS = _default_java_opts()
MOTO_ACTIONS = ("com.motorola.launcher.ACTION_ICON_PACK", "com.motorola.launcher3.ICON_PACK_CHANGED")
ATTR_RE = re.compile(r"""([\w:]+)\s*=\s*["']([^"']*)["']""")
# quote-aware tag matcher: a '>' inside a quoted attribute value does not end the tag
TAG_RE = re.compile(r"""<(item|calendar|iconback|iconmask|iconupon|scale)\b(?:[^>"']|"[^"]*"|'[^']*')*/?>""", re.S)
NAME_OK = re.compile(r"^[a-z0-9_]+$")


def xml_attr(v: str) -> str:
    """Normalise a value pulled from an XML attribute (may contain entities or a raw '>') and re-escape it."""
    import html
    from xml.sax.saxutils import escape
    return escape(html.unescape(v), {'"': "&quot;"})


class ConvError(Exception):
    pass


def run(cmd, log: Callable[[str], None], timeout: int, cwd=None) -> subprocess.CompletedProcess:
    log("$ " + " ".join(str(c) for c in cmd[:6]) + (" …" if len(cmd) > 6 else ""))
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if p.stdout.strip():
        for ln in p.stdout.strip().splitlines()[-15:]:
            log("  " + ln)
    if p.returncode != 0:
        tail = "\n".join((p.stderr or p.stdout).strip().splitlines()[-25:])
        raise ConvError(f"command failed (exit {p.returncode}):\n{tail}")
    return p


class Pipeline:
    def __init__(self, job_dir: Path, apk: Path, apktool: Path, signer: Path | None,
                 keystore: Path | None, ks_alias: str, ks_pass: str, options: dict):
        self.job = job_dir
        self.apk = apk
        self.apktool = apktool
        self.signer = signer
        self.keystore = keystore if (keystore and keystore.exists()) else None
        self.ks_alias, self.ks_pass = ks_alias, ks_pass
        self.inset = max(5, min(45, int(options.get("inset", 24))))
        self.plate_opt = (options.get("plate") or "auto").strip()
        self.suffix = options.get("suffix") or "_moto"
        self.color_name = "mpstudio_plate"
        self.sign = options.get("sign", True)
        self.lines: list[str] = []
        self.stage = "queued"
        self.stage_weight = {"queued": 0, "decoding": 5, "analyzing": 20, "generating": 25,
                             "building": 30, "signing": 90, "preview": 95, "done": 100}
        self.summary: dict = {}
        self.result_apk: Path | None = None
        self.preview_png: bytes | None = None

    # ---- helpers -------------------------------------------------------------
    def log(self, msg: str) -> None:
        self.lines.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        del self.lines[:-400]

    def set_stage(self, stage: str) -> None:
        self.stage = stage
        self.log(f"== {stage} ==")

    @property
    def progress(self) -> int:
        return self.stage_weight.get(self.stage, 0)

    # ---- pipeline ------------------------------------------------------------
    def run(self) -> dict:
        work = self.job / "work"
        out = self.job / "out"
        work.mkdir(exist_ok=True)
        out.mkdir(exist_ok=True)
        dec = work / "dec"

        self.set_stage("decoding")
        run([JAVA, JAVA_OPTS, "-jar", str(self.apktool), "d", "-f", "-s", str(self.apk), "-o", str(dec)],
            self.log, timeout=1800)
        if not (dec / "AndroidManifest.xml").exists():
            raise ConvError("apktool produced no manifest - is this an APK?")

        self.set_stage("analyzing")
        info = self.analyze(dec)
        self.log(f"package {info['package']}  icons: {len(info['to_wrap'])} to wrap, "
                 f"{len(info['adaptive'])} already adaptive, {len(info['missing_refs'])} appfilter refs without artwork")
        plate, reason = self.pick_plate(dec, info)
        self.log(f"plate colour {plate} ({reason})")

        self.set_stage("generating")
        gen = self.generate(dec, info, plate)

        self.set_stage("building")
        unsigned = work / "port-unsigned.apk"
        run([JAVA, JAVA_OPTS, "-jar", str(self.apktool), "b", str(dec), "-o", str(unsigned)],
            self.log, timeout=5400)

        if self.sign and self.signer and self.signer.exists():
            self.set_stage("signing")
            final = self.sign_apk(unsigned, out)
        else:
            final = out / "port-unsigned.apk"
            shutil.move(str(unsigned), str(final))
            self.log("signing skipped (no signer configured)")
        self.result_apk = final

        self.set_stage("preview")
        try:
            self.preview_png = self.make_preview(dec, info, plate)
        except Exception as e:  # preview is best-effort
            self.log(f"preview skipped: {e}")

        shutil.rmtree(work, ignore_errors=True)
        self.summary = {
            "package": info["package"],
            "icons_total": len(info["to_wrap"]) + len(info["adaptive"]),
            "icons_wrapped": gen["wrapped"],
            "already_adaptive": len(info["adaptive"]),
            "config_items": gen["items"],
            "mapped": gen["mapped"],
            "missing_refs": len(info["missing_refs"]),
            "plate": plate,
            "plate_reason": reason,
            "inset": self.inset,
            "output_name": final.name,
            "output_size": final.stat().st_size,
            "warnings": gen["warnings"],
            "manifest_changed": gen["manifest_changed"],
        }
        self.set_stage("done")
        return self.summary

    # ---- analysis ------------------------------------------------------------
    def analyze(self, dec: Path) -> dict:
        manifest = (dec / "AndroidManifest.xml").read_text(encoding="utf-8", errors="replace")
        m = re.search(r'\bpackage="([^"]+)"', manifest)
        pkg = m.group(1) if m else "unknown"

        # every drawable resource name -> list of files
        drawables: dict[str, list[Path]] = collections.defaultdict(list)
        for d in dec.glob("res/drawable*"):
            if not d.is_dir():
                continue
            for f in d.iterdir():
                if f.is_file():
                    drawables[f.stem].append(f)

        adaptive: set[str] = set()
        for d in dec.glob("res/drawable-anydpi*"):
            for f in d.glob("*.xml"):
                try:
                    if "<adaptive-icon" in f.read_text(encoding="utf-8", errors="replace"):
                        adaptive.add(f.stem)
                except OSError:
                    pass

        # config source: whichever candidate maps the most apps (an existing Moto config, then
        # assets/appfilter.xml, then res/xml/appfilter.xml). Empty placeholder files lose.
        cands = [dec / "res/xml/icon_config.xml", dec / "assets/appfilter.xml", dec / "res/xml/appfilter.xml"]
        best, best_n = None, -1
        for cand in cands:
            if cand.exists() and cand.stat().st_size > 0:
                try:
                    t = cand.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                n = len(TAG_RE.findall(t))
                if n > best_n:
                    best, best_n = cand, n
        if best is None:
            raise ConvError("no appfilter.xml / icon_config.xml found in the pack - cannot map apps to icons")
        src = best

        text = src.read_text(encoding="utf-8", errors="replace")
        items, calendars, extras, refs = [], [], [], set()
        for mobj in TAG_RE.finditer(text):
            tag = mobj.group(0)
            name = mobj.group(1)
            attrs = dict(ATTR_RE.findall(tag))
            if name == "item" and "drawable" in attrs:
                items.append(attrs)
                refs.add(attrs["drawable"])
            elif name == "calendar":
                calendars.append(attrs)
            else:
                attrs_out = " ".join(f'{k}="{xml_attr(v)}"' for k, v in attrs.items())
                extras.append(f"<{name} {attrs_out} />")
        self.log(f"config source: {src.relative_to(dec)} ({len(items)} items)")

        known = set(drawables) | adaptive
        to_wrap = {r for r in refs if r in drawables and r not in adaptive and NAME_OK.match(r)}
        missing = sorted(r for r in refs if r not in known)
        return {
            "package": pkg, "drawables": drawables, "adaptive": adaptive, "src": src,
            "items": items, "calendars": calendars, "extras": extras, "refs": refs,
            "to_wrap": to_wrap, "missing_refs": missing, "manifest_text": manifest,
        }

    def pick_plate(self, dec: Path, info: dict) -> tuple[str, str]:
        if self.plate_opt.lower() not in ("", "auto"):
            return self.plate_opt if self.plate_opt.startswith("#") else "#" + self.plate_opt, "user chosen"
        from PIL import Image
        sample = [n for n in info["to_wrap"] if any(f.suffix.lower() == ".png" for f in info["drawables"][n])]
        if not sample:
            return "#1c1c1e", "no bitmap icons to sample (vector pack) - dark glass"
        step = max(1, len(sample) // 150)
        sample = sample[::step][:150]
        translucency, bgs = [], collections.Counter()
        for n in sample:
            f = next(f for f in info["drawables"][n] if f.suffix.lower() == ".png")
            try:
                im = Image.open(f).convert("RGBA")
            except Exception:
                continue
            w, h = im.size
            hist = im.split()[3].histogram()
            tot = max(1, w * h)
            nonopaque = (tot - hist[255]) / tot
            translucency.append(nonopaque)
            if nonopaque < 0.35:
                pts = [(w // 2, int(h * .07)), (w // 2, int(h * .93)), (int(w * .07), h // 2), (int(w * .93), h // 2),
                       (int(w * .2), int(h * .2)), (int(w * .8), int(h * .2)), (int(w * .2), int(h * .8)), (int(w * .8), int(h * .8))]
                cols = [im.getpixel(p)[:3] for p in pts if im.getpixel(p)[3] > 200]
                if cols:
                    bgs[collections.Counter((c[0] // 4 * 4, c[1] // 4 * 4, c[2] // 4 * 4) for c in cols).most_common(1)[0][0]] += 1
        translucency.sort()
        median = translucency[len(translucency) // 2] if translucency else 0
        if median > 0.35:
            return "#1c1c1e", f"icons are translucent ({int(median*100)}% non-opaque) - dark glass keeps glyphs legible"
        if bgs:
            c = bgs.most_common(1)[0][0]
            return "#%02x%02x%02x" % c, "matches the icons' own background"
        return "#1c1c1e", "fallback"

    # ---- generation ----------------------------------------------------------
    def _map(self, name: str, info: dict) -> str:
        if name in info["adaptive"]:
            return name
        if name in info["to_wrap"]:
            return name + self.suffix
        return name

    def generate(self, dec: Path, info: dict, plate: str) -> dict:
        wrap_dir = dec / "res/drawable-anydpi-v26"
        wrap_dir.mkdir(exist_ok=True)
        wrapper = ('<?xml version="1.0" encoding="utf-8"?>\n'
                   '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
                   f'    <background android:drawable="@color/{self.color_name}" />\n'
                   '    <foreground>\n'
                   f'        <inset android:drawable="@drawable/{{n}}" android:inset="{self.inset}%" />\n'
                   '    </foreground>\n'
                   '</adaptive-icon>\n')
        for n in info["to_wrap"]:
            (wrap_dir / f"{n}{self.suffix}.xml").write_text(wrapper.format(n=n), encoding="utf-8")
        self.log(f"wrote {len(info['to_wrap'])} adaptive-icon wrappers (inset {self.inset}%)")

        out = ['<?xml version="1.0" encoding="utf-8"?>', "<resources>", "    <version>1</version>"]
        mapped = 0
        for a in info["items"]:
            d = a["drawable"]
            md = self._map(d, info)
            if d in info["adaptive"] or d in info["to_wrap"]:
                mapped += 1
            comp = xml_attr(a.get("component", ""))
            md = xml_attr(md)
            out.append(f'    <item component="{comp}" drawable="{md}" />')
        calendar_icon = self._map("calendar", info)
        have_calendar = "calendar" in info["drawables"] or "calendar" in info["adaptive"]
        for a in info["calendars"]:
            out.append(f'    <calendar component="{xml_attr(a.get("component", ""))}" prefix="{xml_attr(a.get("prefix", ""))}" />')
            if have_calendar and a.get("component"):
                out.append(f'    <item component="{xml_attr(a["component"])}" drawable="{calendar_icon}" />')
        for tag in info["extras"]:
            out.append("    " + tag)
        out.append("</resources>")
        (dec / "res/xml").mkdir(exist_ok=True)
        (dec / "res/xml/icon_config.xml").write_text("\n".join(out) + "\n", encoding="utf-8")
        self.log(f"icon_config.xml: {len(info['items'])} items, {mapped} remapped")

        warnings = []
        # plate colour
        colors = dec / "res/values/colors.xml"
        colors.parent.mkdir(exist_ok=True)
        txt = colors.read_text(encoding="utf-8") if colors.exists() else '<?xml version="1.0" encoding="utf-8"?>\n<resources>\n</resources>\n'
        if f'name="{self.color_name}"' not in txt:
            txt = txt.replace("</resources>", f'    <color name="{self.color_name}">{plate}</color>\n</resources>')
        else:
            txt = re.sub(rf'(<color name="{self.color_name}">)[^<]*(</color>)', rf'\g<1>{plate}\g<2>', txt)
        colors.write_text(txt, encoding="utf-8")

        # drop the LG-Homes theme template - the Moto loader also reads that file name
        tr = dec / "res/xml/theme_resources.xml"
        if tr.exists():
            referenced = any("xml/theme_resources" in p.read_text(encoding="utf-8", errors="replace")
                             for p in dec.glob("res/values/*.xml") if p.name != "public.xml")
            if not referenced:
                tr.unlink()
                self._drop_public(dec, "xml", "theme_resources")
                self.log("removed res/xml/theme_resources.xml (LG template)")

        # drop a values-level alias <xml name="icon_config">@xml/appfilter</xml> if the dev added one
        for vf in dec.glob("res/values/*.xml"):
            t = vf.read_text(encoding="utf-8", errors="replace")
            if re.search(r'<xml\s+name="icon_config"', t):
                t2 = re.sub(r'^\s*<xml\s+name="icon_config"[^>]*/>\s*$', "", t, flags=re.M)
                if not re.search(r"<(string|color|drawable|xml|item|bool|integer|style|array|string-array|plurals|dimen)\b", t2):
                    vf.unlink()
                else:
                    vf.write_text(t2, encoding="utf-8")
                self.log(f"removed values alias xml/icon_config in {vf.name}")

        # manifest
        manifest_changed = False
        mp = dec / "AndroidManifest.xml"
        mt = mp.read_text(encoding="utf-8", errors="replace")
        if MOTO_ACTIONS[0] not in mt:
            moto = ('\n            <intent-filter>\n'
                    f'                <action android:name="{MOTO_ACTIONS[0]}"/>\n'
                    f'                <action android:name="{MOTO_ACTIONS[1]}"/>\n'
                    '                <category android:name="android.intent.category.DEFAULT"/>\n'
                    '            </intent-filter>')
            m = re.search(r'<intent-filter>\s*<action\s+android:name="android\.intent\.action\.MAIN"\s*/>\s*'
                          r'<category\s+android:name="android\.intent\.category\.LAUNCHER"\s*/>\s*</intent-filter>', mt, re.S)
            if m:
                mt = mt[:m.end()] + moto + mt[m.end():]
            else:
                m = re.search(r"<activity\b[^>]*>", mt)
                if not m:
                    raise ConvError("manifest has no <activity> to attach the Moto intent-filter to")
                mt = mt[:m.end()] + moto + mt[m.end():]
                warnings.append("no MAIN/LAUNCHER activity found - Moto filter attached to the first activity")
            mp.write_text(mt, encoding="utf-8")
            manifest_changed = True
            self.log("manifest: Motorola intent-filter added")
        else:
            self.log("manifest: Motorola intent-filter already present")
        if info["missing_refs"]:
            warnings.append(f"{len(info['missing_refs'])} appfilter entries point at icons that don't exist in the pack "
                            "(left as-is; those apps stay unthemed like on any launcher)")
        return {"wrapped": len(info["to_wrap"]), "items": len(info["items"]), "mapped": mapped,
                "warnings": warnings, "manifest_changed": manifest_changed}

    def _drop_public(self, dec: Path, rtype: str, name: str) -> None:
        pub = dec / "res/values/public.xml"
        if pub.exists():
            t = pub.read_text(encoding="utf-8", errors="replace")
            t2 = re.sub(rf'^\s*<public\s+type="{rtype}"\s+name="{re.escape(name)}"[^>]*/>\s*$', "", t, flags=re.M)
            if t2 != t:
                pub.write_text(t2, encoding="utf-8")

    # ---- sign ----------------------------------------------------------------
    def sign_apk(self, unsigned: Path, out: Path) -> Path:
        cmd = [JAVA, "-jar", str(self.signer), "--apks", str(unsigned), "--out", str(out)]
        if self.keystore:
            cmd += ["--ks", str(self.keystore), "--ksAlias", self.ks_alias, "--ksPass", self.ks_pass, "--ksKeyPass", self.ks_pass]
        res = run(cmd, self.log, timeout=1800)
        # uber-apk-signer names its output <name>-aligned-signed.apk with a key, or
        # <name>-aligned-debugSigned.apk without one - accept either, then anything new in `out`
        stem = unsigned.stem
        cands = list(out.glob(f"{stem}-aligned-*.apk")) or [p for p in out.glob("*.apk") if p.resolve() != unsigned.resolve()]
        if not cands:
            tail = "\n".join((res.stdout or res.stderr or "").strip().splitlines()[-15:])
            raise ConvError("signer produced no output" + (f":\n{tail}" if tail else ""))
        return max(cands, key=lambda p: p.stat().st_mtime)

    # ---- preview -------------------------------------------------------------
    def make_preview(self, dec: Path, info: dict, plate: str) -> bytes | None:
        from PIL import Image, ImageDraw
        names = [n for n in info["to_wrap"] if any(f.suffix.lower() in (".png", ".webp") for f in info["drawables"][n])]
        if not names:
            return None
        step = max(1, len(names) // 10)
        names = names[::step][:10]
        rgb = tuple(int(plate[i:i + 2], 16) for i in (1, 3, 5))
        C, S, pad = 324, int(324 * 0.667), 10
        import math

        def mask(kind):
            m = Image.new("L", (S * 4, S * 4), 0)
            d = ImageDraw.Draw(m)
            r = S * 4
            if kind == "circle":
                d.ellipse((0, 0, r - 1, r - 1), fill=255)
            else:
                pts = []
                for i in range(1440):
                    t = 2 * math.pi * i / 1440
                    ct, st = math.cos(t), math.sin(t)
                    pts.append((((abs(ct) ** (2 / 5)) * (1 if ct >= 0 else -1) + 1) / 2 * r,
                                ((abs(st) ** (2 / 5)) * (1 if st >= 0 else -1) + 1) / 2 * r))
                d.polygon(pts, fill=255)
            return m.resize((S, S), Image.LANCZOS)
        mc, ms = mask("circle"), mask("squircle")

        def render(ic, m):
            canvas = Image.new("RGBA", (C, C), rgb + (255,))
            inner = int(C * (1 - 2 * self.inset / 100))
            canvas.alpha_composite(ic.resize((inner, inner), Image.LANCZOS), ((C - inner) // 2, (C - inner) // 2))
            o = (C - S) // 2
            vis = canvas.crop((o, o, o + S, o + S))
            outim = Image.new("RGBA", (S, S), (0, 0, 0, 0))
            outim.paste(vis, (0, 0), m)
            return outim
        bg = (58, 64, 96)
        W = pad + len(names) * (S + pad) + pad
        H = 2 * (S + pad) + pad
        sheet = Image.new("RGB", (W, H), bg)
        for c, n in enumerate(names):
            f = next(f for f in info["drawables"][n] if f.suffix.lower() in (".png", ".webp"))
            ic = Image.open(f).convert("RGBA")
            for r_i, m in enumerate((mc, ms)):
                tile = Image.new("RGBA", (S, S), bg + (255,))
                tile.alpha_composite(render(ic, m))
                sheet.paste(tile.convert("RGB"), (pad + c * (S + pad), pad + r_i * (S + pad)))
        bio = io.BytesIO()
        sheet.save(bio, "PNG", optimize=True)
        return bio.getvalue()


def validate_apk(path: Path) -> str:
    """Raises ConvError unless the file looks like an APK; returns the internal package-less name."""
    if not zipfile.is_zipfile(path):
        raise ConvError("not a ZIP/APK file")
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        if "AndroidManifest.xml" not in names:
            raise ConvError("ZIP has no AndroidManifest.xml - not an APK")
    return path.name
