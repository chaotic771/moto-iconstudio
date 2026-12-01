# Moto Pack Studio

A small web app (installable as a PWA) that converts **any Android icon pack APK** into one that
**Motorola's stock launcher** (`com.motorola.launcher3`, Android 12L → 15+) will actually use.

You drop an `.apk` in, pick a background plate, and download `<pack>_Moto_Port.apk`.

> **Why a server?** The conversion needs `aapt2` (to compile the new resources) and an APK signer —
> neither can run in a browser. The PWA is the front-end; a tiny Python service (this repo) does the work.
> Install the PWA for a home-screen app with an instant shell, but the service must be reachable when you convert.

---

## What it does to a pack

Moto's launcher ignores icon packs unless *all three* of these are true — which is why a normal
"replace appfilter with icon_config.xml" tweak never works:

| Step | What the tool does |
|---|---|
| **Be discoverable** | Adds an intent-filter with `com.motorola.launcher.ACTION_ICON_PACK` (+ `ICON_PACK_CHANGED`) to the launcher activity, so the pack appears in *Personalize → Icon Packs* |
| **Speak Moto's config format** | Writes `res/xml/icon_config.xml` (Moto's name for appfilter.xml), every `drawable=` remapped to the new icons. LG-Homes `theme_resources.xml` leftovers are removed so the launcher can't pick the wrong file |
| **Adaptive icons only** | Moto discards anything that isn't an `AdaptiveIconDrawable`. Every referenced icon (PNG/WebP/vector) is wrapped in `<adaptive-icon>`: a solid **plate** colour as background + the original artwork inset as foreground. Icons that are already adaptive are used as-is |

Then it rebuilds with apktool/aapt2, zipaligns and signs, and hands back the APK. The original
PNGs and `appfilter.xml` are left untouched, so Nova / Lawnchair / etc. keep working.

### The transparent-background rule

Moto fills the layer canvas with **black** before drawing adaptive-icon layers, so any transparency
turns black and translucent artwork turns into dark glass. That's why every icon gets a solid plate.
*Auto-detect* samples the pack's icons: translucent artwork → dark-glass plate `#1C1C1E` (keeps white
glyphs legible); opaque artwork → the icons' own background colour.

---

## Deploy it online

GitHub only serves static pages, so the conversion service needs somewhere to run. Three ways, easiest first.

![Converted icons: Liquid Glass on the auto-detected dark-glass plate, as the launcher's circle and squircle masks will show them](docs/preview.png)

### A. No host at all — your PC + a free HTTPS tunnel

Run it locally (next section) and expose it. The PC just has to be on while you convert.

```bash
cloudflared tunnel --url http://localhost:8000      # prints a https://….trycloudflare.com address
```

Open that address on the phone, *Add to Home screen*, done. (Tailscale's `tailscale serve` does the same
thing but keeps it private to your devices.)

### B. Render — free tier, one Blueprint

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/chaotic771/moto-iconstudio)

Click the button (or: Render → **New +** → **Blueprint** → pick this repo → **Apply**). Render reads
`render.yaml` — Docker runtime, free plan, Singapore region; edit that file first if you want another region.
If the repo doesn't appear in Render's list: GitHub → *Settings → Applications → Render* → add it.
About five minutes later you have `https://<name>.onrender.com` — open it on the phone → *Add to Home screen*.

Then, on Render: *Environment* → add `MOTO_KEYSTORE_B64` = base64 of your `ports.p12` (see `signing/README.md`)
→ Save. It redeploys with your key, so new builds install over your existing ports.

The free instance (512 MB RAM, 0.1 CPU) handles small and medium packs fine and is slow — or runs out
of memory — on 100 MB+ ones; it sleeps after 15 min idle (the first request then takes about a minute to
wake it).

### C. Docker on any host (Fly.io, Railway, Koyeb, a VPS …)

```bash
docker build -t moto-pack-studio .
docker run --rm -p 8000:8000 \
  -e MOTO_KEYSTORE_B64="$(base64 -w0 signing/ports.p12)" \
  -v moto-jobs:/data moto-pack-studio
```

Pick an instance with **≥ 2 GB RAM** for big packs (apktool's `aapt2` link step is the memory-hungry part).
The service has no login — anyone with the URL can upload — so keep the URL to yourself or put it behind
your host's access control.

---

## Running it

### Requirements
- **Java 11+** (`java` on PATH) — runs apktool and the signer
- **Python 3.9+**
- ~2 GB RAM free for big packs (a 31 000-icon pack needs ~1.5 GB during the aapt2 link step)
- Disk: ~4× the APK size per conversion (deleted afterwards)

`tools/apktool.jar` (3.0.3) and `tools/uber-apk-signer.jar` (1.3.0) ship in the folder.

### Local (PC / Mac / Linux)

```bash
pip install -r requirements.txt
python server.py            # → http://localhost:8000
```

Put your signing key at `signing/ports.p12` first (see *Signing* below) — optional, the debug key is used otherwise.

Open the URL, "Add to Home screen / Install app", done. From your phone (same Wi-Fi) use `http://<pc-ip>:8000`.

### Docker

```bash
docker build -t moto-pack-studio .
docker run --rm -p 8000:8000 -v moto-jobs:/data moto-pack-studio
```

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8000` | Listen port (`python server.py`) |
| `MOTO_TOOLS_DIR` | `./tools` | Where `apktool.jar` / `uber-apk-signer.jar` live |
| `MOTO_KEYSTORE` | `./signing/ports.p12` | PKCS#12 key used to sign outputs |
| `MOTO_KS_ALIAS` / `MOTO_KS_PASS` | `liquidglass` / `liquidglass` | Keystore alias & password |
| `MOTO_MAX_MB` | `600` | Upload limit |
| `MOTO_JOB_TTL_MIN` | `120` | Finished jobs are deleted after this long, measured from completion |
| `MOTO_CPU_LIMIT` | `4` | Maximum logical CPUs for conversion tools, 1–4; lowered automatically if fewer are available |
| `MOTO_APKTOOL_JOBS` | same as CPU limit | apktool parallel job count, 1 up to `MOTO_CPU_LIMIT` (also capped to available CPUs) |
| `JAVA_OPTS` | auto-sized | Optional JVM arguments, e.g. `-Xmx1500m -XX:+UseSerialGC` |

**Signing:** outputs are re-signed with a PKCS#12 key you provide — a file at `signing/ports.p12` locally, or
the `MOTO_KEYSTORE_B64` env var (base64 of that file) on a host. The key is deliberately **not** in the repo;
`signing/README.md` explains how to supply one or make your own. Without a key the signer falls back to the
Android debug key, which is fine for testing. Whichever key you use, keep using the *same* one — Android only
lets a new build install over an old one when both are signed with the same key.

---

## Performance and troubleshooting

Conversions are queued one at a time. Within a conversion, apktool is instructed to use
up to four parallel jobs during decode and build, and Java is told to size its internal
pools for at most four processors. Some steps, including parts of aapt2 linking, cannot
be split by this app; speedup depends on the pack, host, and tool implementation. The
Python analysis and generation steps remain single-threaded. Logical CPUs are not
necessarily physical cores.

On Linux, when `taskset` is installed, apktool, the signer, and their child processes
are confined to at most four CPUs from the server's allowed CPU set. On other systems or
without `taskset`, apktool's job setting and Java's processor hint still apply, but native
children are **not** hard-confined to four CPUs. On POSIX systems with `nice`, conversion
subprocesses run at lower CPU scheduling priority. These measures can improve
responsiveness but do not guarantee a lag-free system or cap memory, disk, or network use.
The server's Python process is not affinity-limited. The Linux Docker image includes
`taskset`; a host can also apply its own cgroup or container CPU limits.

For a more conservative setting, start with `MOTO_CPU_LIMIT=2 python server.py` (on
Windows PowerShell: `$env:MOTO_CPU_LIMIT="2"; python server.py`). Set
`MOTO_APKTOOL_JOBS` to a smaller number than the CPU limit if desired. The Render free
plan example sets the limit to one because its 0.1 CPU quota is far smaller than a full
core. More jobs can be slower and use more memory, especially under a CPU quota.

The log and `summary.stage_seconds` in the job API report elapsed time by stage; preview
time includes removal of temporary decoded files. Benchmark representative packs at one,
two and four jobs before deciding which is fastest. The native aapt2 link step can
dominate large jobs and does not use the Java heap, so a larger `-Xmx` alone will not
necessarily speed it up. Leave room for aapt2 and the OS. Storage speed, pack size,
network upload time, and cold starts also affect elapsed time. Finished jobs retain their
output, but uploaded APKs and temporary decode/build files are removed after success or
failure.

The preview generator reuses masks, resizes each image once, and uses faster PNG
compression (a somewhat larger preview). On a local synthetic ten-icon benchmark the
median warmed preview time decreased from 0.190 s to 0.064 s over five runs; this is
**not** an end-to-end conversion speedup and results vary by hardware and pack.

To run the regression tests (includes a small offline build, decode and signing test using
the bundled Java tools):

```bash
pip install -r requirements.txt httpx
python -m unittest discover -s tests -v
```

---

## Applying the result on the phone

1. **Uninstall the original pack** first — the port is signed with a different key, Android refuses to install over it.
2. Install `<pack>_Moto_Port.apk`.
3. Open *Personalize → Icon Packs*. The menu is hidden outside China; launch it with Activity Launcher /
   Shortcut Maker → `com.motorola.personalize` → `IconPacksActivity` (same way other Moto ports are applied).
4. *Personalize → Styles → Icon shape* — pick whatever you like. Squircle / rounded square hugs most artwork best;
   a circle works too (the converter's default 24 % inset keeps squircle artwork inside it).

---

## Options in the UI

- **Background plate** — `Auto-detect`, dark glass `#1C1C1E`, black, graphite, or a custom colour.
- **Inset** — how far the artwork is shrunk inside the adaptive-icon canvas.
  `24 %` keeps a squircle-shaped icon fully inside even a circular mask (thin plate ring);
  `16–18 %` lets the artwork fill the mask (the launcher's shape clips its corners).

---

## Known limits (launcher, not tool)

- No true translucency: transparent → black, translucent → glass over the plate.
- Calendar icons are static (the tool maps calendar apps to the pack's `calendar` icon when it has one).
- The dashboard app inside the pack may complain about licensing after re-signing; the launcher doesn't care.
- `appfilter.xml` entries that reference icons the pack doesn't actually contain are copied as-is — those apps stay unthemed, exactly as on any other launcher.

## Security note

The service has no authentication and runs subprocesses on whatever you upload. Keep it on localhost /
your own network, or put it behind your own auth if you host it publicly. Jobs (uploads + outputs) live in
`jobs/` and are cleaned up automatically.

## Layout

```
server.py          FastAPI service: static front-end + job queue API
converter.py       the pipeline: decode → analyse → generate → build → sign → preview
static/            PWA: index.html, manifest.webmanifest, sw.js, icons
tools/             apktool.jar, uber-apk-signer.jar
signing/           README + your ports.p12 (the key itself is git-ignored)
docs/preview.png   sample output used in this README
render.yaml        Render Blueprint (one-click deploy)
.github/workflows/ CI: syntax checks
jobs/              per-job work dirs (created at runtime, auto-cleaned)
```
