#!/usr/bin/env python3
"""Build a single-file, offline copy of the published dashboard.

    tools/offline_dashboard.py                       # latest 30 runs in detail -> dashboard-offline.html
    tools/offline_dashboard.py --runs 0 -o all.html  # every run in detail (large: ~8 MB)
    tools/offline_dashboard.py --run 40463993208     # make sure this run is included
    tools/offline_dashboard.py --site site-kvm       # a local site (KVM lab, lab/kvm/run.sh)

The file opens from disk (file://) with no network, so it can be attached to
Slack messages and Jira tickets. It reads the site from a gh-pages ref
(default origin/gh-pages; run `git fetch origin gh-pages` first). The style
sheet, app.js and the data are inlined; JSON is gzipped and base64-encoded,
and the browser unpacks it with DecompressionStream. The overview always
covers every run in the index; the run details are included for the latest
--runs runs plus any --run.

The site is already redacted; the output is checked again with publish.leaks.
"""
import argparse
import base64
import datetime
import gzip
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from publish import leaks  # noqa: E402

# Replaces fetch() for data/*.json with the embedded copies. Runs before app.js.
SHIM = """
const OFFLINE = __DATA__;
const OFFLINE_META = __META__;
// A snapshot: "last 7 days" and "12 min ago" count from the build, not from when the file is opened.
Date.now = () => OFFLINE_META.built_ms;
const realFetch = window.fetch;
window.fetch = async (path, opts) => {
  const b64 = OFFLINE[String(path)];
  if (b64 === undefined) {
    if (String(path).startsWith("data/runs/")) {
      offlineNote("This run's details are not in this offline copy. Open the online dashboard for it.");
    }
    return new Response("not in offline copy", { status: 404 });
  }
  const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  return new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip")),
    { headers: { "Content-Type": "application/json" } });
};
function offlineNote(text) {
  const n = document.getElementById("offline-note");
  n.textContent = text;
  n.hidden = false;
}
document.querySelector("header.top > div").append(Object.assign(document.createElement("p"), {
  className: "muted",
  textContent: `Offline copy, built ${OFFLINE_META.built} from ${OFFLINE_META.ref}. ` +
    `Overview: all ${OFFLINE_META.total} runs. Run details: ${OFFLINE_META.detailed} runs.`,
}));
document.querySelector("header.top > div").append(Object.assign(document.createElement("p"), {
  id: "offline-note", className: "muted", hidden: true,
}));
// Mark the runs without details in the run picker once app.js has filled it.
new MutationObserver((_, obs) => {
  const opts = document.querySelectorAll("#run-select option");
  if (!opts.length) return;
  obs.disconnect();
  for (const o of opts) {
    if (!(`data/runs/${o.value}.json` in OFFLINE)) { o.disabled = true; o.textContent += " (not in offline copy)"; }
  }
}).observe(document.getElementById("run-select"), { childList: true });
"""


def git_show(ref, path):
    return subprocess.run(["git", "show", f"{ref}:{path}"], check=True, capture_output=True).stdout


def pack(raw):
    return base64.b64encode(gzip.compress(raw, 9, mtime=0)).decode()


def build(read, ref_label, keep_runs=30, extra_runs=(), now=None):
    """Return the offline HTML. `read(path)` returns the bytes of a site file."""
    index_raw = read("data/index.json")
    runs = [r["run_id"] for r in json.loads(index_raw)["runs"]]
    chosen = runs if keep_runs <= 0 else runs[-keep_runs:]
    chosen = list(dict.fromkeys([*chosen, *extra_runs]))
    unknown = [r for r in extra_runs if r not in runs]
    if unknown:
        raise SystemExit(f"not in the index: {', '.join(unknown)}")

    files = {"data/index.json": index_raw}
    try:
        files["data/findings.json"] = read("data/findings.json")
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    for rid in chosen:
        files[f"data/runs/{rid}.json"] = read(f"data/runs/{rid}.json")

    html = read("index.html").decode()
    css = read("style.css").decode()
    js = read("app.js").decode()
    texts = [html, css, js, *(v.decode() for v in files.values())]
    found = sorted({x for t in texts for x in leaks(t)})
    if found:
        raise SystemExit(f"refusing to build: {len(found)} lab identifier(s) found in the site data")

    now = now or datetime.datetime.now(datetime.timezone.utc)
    meta = {"built": now.strftime("%Y-%m-%d %H:%M UTC"), "built_ms": int(now.timestamp() * 1000), "ref": ref_label,
            "total": len(runs), "detailed": len(chosen)}
    shim = (SHIM.replace("__DATA__", json.dumps({k: pack(v) for k, v in files.items()}))
            .replace("__META__", json.dumps(meta)))
    for name, text in (("style.css", css), ("app.js", js)):
        if "</script" in text.lower() or "</style" in text.lower():
            raise SystemExit(f"{name} contains a closing tag; cannot inline it")
    link, script = '<link rel="stylesheet" href="style.css">', '<script src="app.js"></script>'
    if html.count(link) != 1 or html.count(script) != 1:
        raise SystemExit("index.html changed shape: could not inline style.css/app.js")
    html = html.replace(link, f"<style>\n{css}\n</style>")
    html = html.replace(script, f"<script>{shim}</script>\n<script>\n{js}\n</script>")
    return html, meta


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--ref", default="origin/gh-pages", help="gh-pages ref to read (default: %(default)s)")
    p.add_argument("--site", help="read a local site directory instead (publish.py output, e.g. the KVM lab's)")
    p.add_argument("--runs", type=int, default=30, help="latest runs to include in detail; 0 = all (default: %(default)s)")
    p.add_argument("--run", action="append", default=[], help="also include this run id (repeatable)")
    p.add_argument("-o", "--output", default="dashboard-offline.html", help="output file (default: %(default)s)")
    a = p.parse_args(argv)
    if a.site:
        site = Path(a.site)
        html, meta = build(lambda path: (site / path).read_bytes(), f"local {site.name}", a.runs, a.run)
    else:
        sha = subprocess.run(["git", "rev-parse", "--short", a.ref], check=True, capture_output=True,
                             text=True).stdout.strip()
        html, meta = build(lambda path: git_show(a.ref, path), f"gh-pages {sha}", a.runs, a.run)
    Path(a.output).write_text(html, encoding="utf-8", newline="\n")
    size = Path(a.output).stat().st_size / 1e6
    print(f"{a.output}: {size:.1f} MB, {meta['total']} runs in the overview, {meta['detailed']} in detail")


if __name__ == "__main__":
    main()
