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
import shlex
from functools import lru_cache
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
    """Size the Java heap while leaving room for aapt2 and the OS."""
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


# squircle/circle masks for the preview sheet. They only depend on the fixed size S, so build them
# lazily and cache them instead of recomputing the 1440-point squircle polygon on every conversion.
def _build_preview_mask(kind: str, S: int):
    from PIL import Image, ImageDraw
    import math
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


@lru_cache(maxsize=4)
def _preview_masks(S: int):
    return (_build_preview_mask("circle", S), _build_preview_mask("squircle", S))


def xml_attr(v: str) -> str:
    """Normalise a value pulled from an XML attribute (may contain entities or a raw '>') and re-escape it."""
    import html
    from xml.sax.saxutils import escape
    return escape(html.unescape(v), {'"': "&quot;"})


class ConvError(Exception):
    pass


def run(cmd, log: Callable[[str], None], timeout: int, cwd=None, prefix=()) -> subprocess.CompletedProcess:
    log("$ " + " ".join(str(c) for c in cmd[:6]) + (" …" if len(cmd) > 6 else ""))
    p = subprocess.run([*prefix, *cmd], cwd=cwd, capture_output=True, text=True, timeout=timeout)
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
        # Limit apktool's parallel tasks and the JVM's idea of available processors.
        # On Linux taskset additionally confines the tools and their native children.
        try:
            limit = int(os.environ.get("MOTO_CPU_LIMIT", "4"))
            jobs_setting = os.environ.get("MOTO_APKTOOL_JOBS", "").strip()
            jobs = int(jobs_setting) if jobs_setting else limit
        except ValueError as e:
            raise ConvError("MOTO_CPU_LIMIT and MOTO_APKTOOL_JOBS must be integers from 1 to 4") from e
        if not 1 <= limit <= 4 or not 1 <= jobs <= limit:
            raise ConvError("MOTO_CPU_LIMIT must be 1 to 4; MOTO_APKTOOL_JOBS must be between 1 and MOTO_CPU_LIMIT")
        affinity = None
        try:
            affinity = sorted(os.sched_getaffinity(0))
        except (AttributeError, OSError):
            pass
        available = len(affinity) if affinity else (os.cpu_count() or 1)
        self.cpu_limit = min(limit, available)
        self.jobs_count = min(jobs, self.cpu_limit)
        self.apktool_jobs = ["-j", str(self.jobs_count)]
        self.tool_prefix = []
        self.affinity_cpus = []
        taskset = shutil.which("taskset") if affinity else None
        if taskset:
            # Pick from the allowed CPUs, respecting any enclosing container/cpuset.
            self.affinity_cpus = affinity[-self.cpu_limit:]
            self.tool_prefix += [taskset, "-c", ",".join(map(str, self.affinity_cpus))]
        nice = shutil.which("nice") if os.name == "posix" else None
        if nice:
            self.tool_prefix += [nice, "-n", "5"]
        self.priority_lowered = bool(nice)
        self.lines: list[str] = []
        self.stage = "queued"
        self.stage_weight = {"queued": 0, "decoding": 5, "analyzing": 20, "generating": 25,
                             "building": 30, "signing": 90, "preview": 95, "done": 100}
        self.stage_started = time.monotonic()
        self.timings: dict[str, float] = {}
        self.summary: dict = {}
        self.result_apk: Path | None = None
        self.preview_png: bytes | None = None

    # ---- helpers -------------------------------------------------------------
    def log(self, msg: str) -> None:
        self.lines.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        del self.lines[:-400]

    def set_stage(self, stage: str) -> None:
        now = time.monotonic()
        if self.stage != "queued":
            self.timings[self.stage] = round(now - self.stage_started, 2)
            self.log(f"{self.stage} completed in {self.timings[self.stage]:.2f}s")
        self.stage, self.stage_started = stage, now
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

        self.log(f"parallelism: apktool jobs={self.jobs_count}, JVM processors={self.cpu_limit}; "
                 + (f"CPU affinity={','.join(map(str, self.affinity_cpus))}" if self.affinity_cpus else "CPU affinity unavailable")
                 + ("; lower priority" if self.priority_lowered else "; normal priority"))
        self.set_stage("decoding")
        run([JAVA, *shlex.split(JAVA_OPTS), f"-XX:ActiveProcessorCount={self.cpu_limit}", "-jar", str(self.apktool), "d", "-f", "-s", *self.apktool_jobs, str(self.apk), "-o", str(dec)],
            self.log, timeout=1800, prefix=self.tool_prefix)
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
        run([JAVA, *shlex.split(JAVA_OPTS), f"-XX:ActiveProcessorCount={self.cpu_limit}", "-jar", str(self.apktool), "b", *self.apktool_jobs, str(dec), "-o", str(unsigned)],
            self.log, timeout=5400, prefix=self.tool_prefix)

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
        if not (self.sign and self.signer and self.signer.exists()):
            gen["warnings"].append("Output is unsigned and cannot be installed until signed.")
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
            "cpu_limit": self.cpu_limit,
            "apktool_jobs": self.jobs_count,
            "cpu_affinity": self.affinity_cpus,
        }
        self.set_stage("done")
        self.summary["stage_seconds"] = dict(self.timings)
        return self.summary

    # ---- analysis ------------------------------------------------------------
    def analyze(self, dec: Path) -> dict:
        manifest = (dec / "AndroidManifest.xml").read_text(encoding="utf-8", errors="replace")
        m = re.search(r'\bpackage="([^"]+)"', manifest)
        pkg = m.group(1) if m else "unknown"

        # every drawable resource name -> list of files (os.scandir is much faster than
        # Path.iterdir() + is_file() when there are hundreds of thousands of icon files)
        drawables: dict[str, list[Path]] = collections.defaultdict(list)
        for d in dec.glob("res/drawable*"):
            if not d.is_dir():
                continue
            for entry in os.scandir(d):
                if entry.is_file():
                    drawables[Path(entry.name).stem].append(Path(entry.path))

        adaptive: set[str] = set()
        for d in dec.glob("res/drawable-anydpi*"):
            for f in d.glob("*.xml"):
                try:
                    if b"<adaptive-icon" in f.read_bytes():
                        adaptive.add(f.stem)
                except OSError:
                    pass

        # config source: whichever candidate maps the most apps (an existing Moto config, then
        # assets/appfilter.xml, then res/xml/appfilter.xml). Empty placeholder files lose.
        cands = [dec / "res/xml/icon_config.xml", dec / "assets/appfilter.xml", dec / "res/xml/appfilter.xml"]
        best, best_n, text = None, -1, ""
        for cand in cands:
            if cand.exists() and cand.stat().st_size > 0:
                try:
                    t = cand.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                n = len(TAG_RE.findall(t))
                if n > best_n:
                    best, best_n, text = cand, n, t
        if best is None:
            raise ConvError("no appfilter.xml / icon_config.xml found in the pack - cannot map apps to icons")
        src = best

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
        # The static calendar fallback also needs a wrapper if it is not adaptive.
        wrap_refs = refs | ({"calendar"} if calendars and "calendar" in drawables else set())
        to_wrap = {r for r in wrap_refs if r in drawables and r not in adaptive and NAME_OK.match(r)}
        # Never overwrite an existing drawable when adding wrappers.
        while any(r + self.suffix in drawables for r in to_wrap):
            self.suffix += "_moto"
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
        sample = [n for n in sorted(info["to_wrap"]) if any(f.suffix.lower() in (".png", ".webp") for f in info["drawables"][n])]
        if not sample:
            return "#1c1c1e", "no bitmap icons to sample (vector pack) - dark glass"
        step = max(1, len(sample) // 150)
        sample = sample[::step][:150]
        translucency, bgs = [], collections.Counter()
        for n in sample:
            f = next(f for f in info["drawables"][n] if f.suffix.lower() in (".png", ".webp"))
            try:
                with Image.open(f) as src_im:
                    im = src_im.convert("RGBA")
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
                px = im.load()
                cols = [px[x, y][:3] for (x, y) in pts if px[x, y][3] > 200]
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
                t2 = re.sub(r'<xml\s+name="icon_config"[^>]*(?:/>|>.*?</xml\s*>)', "", t, flags=re.S)
                if t2 != t:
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
        cmd = [JAVA, f"-XX:ActiveProcessorCount={self.cpu_limit}", "-jar", str(self.signer), "--apks", str(unsigned), "--out", str(out)]
        if self.keystore:
            cmd += ["--ks", str(self.keystore), "--ksAlias", self.ks_alias, "--ksPass", self.ks_pass, "--ksKeyPass", self.ks_pass]
        res = run(cmd, self.log, timeout=1800, prefix=self.tool_prefix)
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
        from PIL import Image
        names = [n for n in sorted(info["to_wrap"]) if any(f.suffix.lower() in (".png", ".webp") for f in info["drawables"][n])]
        if not names:
            return None
        step = max(1, len(names) // 10)
        names = names[::step][:10]
        rgb = tuple(int(plate[i:i + 2], 16) for i in (1, 3, 5))
        C, S, pad = 324, int(324 * 0.667), 10
        # masks are built once per size (see _preview_masks)
        mc, ms = _preview_masks(S)

        def render(vis, m):
            outim = Image.new("RGBA", (S, S), (0, 0, 0, 0))
            outim.paste(vis, (0, 0), m)
            return outim
        bg = (58, 64, 96)
        W = pad + len(names) * (S + pad) + pad
        H = 2 * (S + pad) + pad
        sheet = Image.new("RGB", (W, H), bg)
        for c, n in enumerate(names):
            f = next(f for f in info["drawables"][n] if f.suffix.lower() in (".png", ".webp"))
            with Image.open(f) as im:
                ic = im.convert("RGBA")
            canvas = Image.new("RGBA", (C, C), rgb + (255,))
            inner = int(C * (1 - 2 * self.inset / 100))
            canvas.alpha_composite(ic.resize((inner, inner), Image.LANCZOS), ((C - inner) // 2, (C - inner) // 2))
            o = (C - S) // 2
            vis = canvas.crop((o, o, o + S, o + S))
            for r_i, m in enumerate((mc, ms)):
                tile = Image.new("RGBA", (S, S), bg + (255,))
                tile.alpha_composite(render(vis, m))
                sheet.paste(tile.convert("RGB"), (pad + c * (S + pad), pad + r_i * (S + pad)))
        bio = io.BytesIO()
        sheet.save(bio, "PNG", compress_level=3)
        return bio.getvalue()


def validate_apk(path: Path) -> str:
    """Raises ConvError unless the file looks like an APK; returns the internal package-less name."""
    if not zipfile.is_zipfile(path):
        raise ConvError("not a ZIP/APK file")
    try:
        with zipfile.ZipFile(path) as z:
            if "AndroidManifest.xml" not in z.namelist():
                raise ConvError("ZIP has no AndroidManifest.xml - not an APK")
    except (zipfile.BadZipFile, OSError) as e:
        raise ConvError(f"invalid ZIP/APK file: {e}") from e
    return path.name
