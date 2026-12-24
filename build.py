#!/usr/bin/env python3
"""Builds the APT repo into _site/. Uses only the Python standard library.

    python3 build.py                      # local preview build
    REPO_URL=https://x.io/repo build.py   # what GitHub Actions does
"""
import bz2
import functools
import gzip
import hashlib
import html
import io
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from email.utils import formatdate
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "_site"
ARCH_LABELS = {
    "iphoneos-arm": "Rootful",
    "iphoneos-arm64": "Rootless",
    "iphoneos-arm64e": "RootHide",
    "all": "All",
}
IMAGE_TYPES = {".png", ".jpg", ".jpeg"}


def fail(message):
    # "::error::" makes the message show up on the GitHub Actions summary page
    prefix = "::error::" if os.environ.get("GITHUB_ACTIONS") else "ERROR: "
    sys.exit(prefix + message)


def load_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        fail(f"{path.relative_to(ROOT)} is not valid JSON (line {e.lineno}): {e.msg}")


# ---------------------------------------------------------------- .deb parsing

def read_control(path):
    """Return the control file of a .deb as an ordered {field: raw value} dict."""
    data = path.read_bytes()
    if not data.startswith(b"!<arch>\n"):
        fail(f"{path.name} is not a valid .deb file")
    pos = 8
    while pos + 60 <= len(data):
        name = data[pos:pos + 16].decode("ascii", "replace").strip().rstrip("/")
        size = int(data[pos + 48:pos + 58])
        body = data[pos + 60:pos + 60 + size]
        pos += 60 + size + (size % 2)
        if not name.startswith("control.tar"):
            continue
        if name.endswith(".zst"):
            if not shutil.which("zstd"):
                fail(f"{path.name} uses zstd compression; install the 'zstd' tool")
            body = subprocess.run(["zstd", "-dc"], input=body,
                                  stdout=subprocess.PIPE, check=True).stdout
        elif name.endswith((".xz", ".lzma")):
            body = lzma.decompress(body)
        with tarfile.open(fileobj=io.BytesIO(body)) as tar:
            for member in tar:
                if member.isfile() and member.name.lstrip("./") == "control":
                    text = tar.extractfile(member).read().decode("utf-8", "replace")
                    return parse_control(text, path.name)
    fail(f"{path.name} has no control file")


def parse_control(text, filename):
    fields, last = {}, None
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            continue
        if line[0] in " \t" and last:
            fields[last] += "\n" + line
        elif ":" in line:
            last, value = line.split(":", 1)
            last = last.strip()
            fields[last] = value.strip()
    for required in ("Package", "Version", "Architecture"):
        if not fields.get(required):
            fail(f"{filename}: control file is missing '{required}'")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+.\-]*", fields["Package"]):
        fail(f"{filename}: invalid package ID '{fields['Package']}'")
    if not re.fullmatch(r"[A-Za-z0-9.+~:\-]+", fields["Version"]):
        fail(f"{filename}: invalid version '{fields['Version']}'")
    if not re.fullmatch(r"[a-z0-9\-]+", fields["Architecture"]):
        fail(f"{filename}: invalid architecture '{fields['Architecture']}'")
    return fields


def compare_versions(a, b):
    """Debian version comparison (1.10 > 1.9, 1.0~beta1 < 1.0)."""
    def split(v):
        epoch, _, rest = v.rpartition(":")
        upstream, dash, revision = rest.rpartition("-")
        return int(epoch or 0), upstream if dash else rest, revision if dash else "0"

    def order(c):
        return -1 if c == "~" else ord(c) if c.isalpha() else ord(c) + 256

    def part(x, y):
        while x or y:
            tx, ty = re.match(r"\D*", x).group(), re.match(r"\D*", y).group()
            x, y = x[len(tx):], y[len(ty):]
            for i in range(max(len(tx), len(ty))):
                ox = order(tx[i]) if i < len(tx) else 0
                oy = order(ty[i]) if i < len(ty) else 0
                if ox != oy:
                    return ox - oy
            dx, dy = re.match(r"\d*", x).group(), re.match(r"\d*", y).group()
            x, y = x[len(dx):], y[len(dy):]
            if int(dx or 0) != int(dy or 0):
                return int(dx or 0) - int(dy or 0)
        return 0

    (ea, ua, ra), (eb, ub, rb) = split(a), split(b)
    return (ea - eb) or part(ua, ub) or part(ra, rb)


# ------------------------------------------------------------------- rendering

def esc(value):
    return html.escape(str(value), quote=True)


def markdown_to_html(text):
    """Small Markdown subset: headings, bullet lists, bold, italic, code, links."""
    def inline(s):
        s = esc(s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"\*(.+?)\*", r"<em>\1</em>", s)
        return re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', s)

    out, paragraph, items = [], [], []

    def flush():
        if paragraph:
            out.append("<p>" + inline(" ".join(paragraph)) + "</p>")
            paragraph.clear()
        if items:
            out.append("<ul>" + "".join(f"<li>{inline(i)}</li>" for i in items) + "</ul>")
            items.clear()

    for line in text.splitlines():
        line = line.strip()
        heading = re.match(r"#{1,6}\s+(.*)", line)
        bullet = re.match(r"[-*]\s+(.*)", line)
        if not line:
            flush()
        elif heading:
            flush()
            out.append(f"<h3>{inline(heading.group(1))}</h3>")
        elif bullet:
            if paragraph:
                flush()
            items.append(bullet.group(1))
        else:
            if items:
                flush()
            paragraph.append(line)
    flush()
    return "\n".join(out)


def page(title, body, root, config, description=""):
    template = (ROOT / "assets" / "page.html").read_text(encoding="utf-8")
    values = {"title": esc(title), "description": esc(description), "root": root,
              "tint": config["tint_color"], "body": body}
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], template)


def add_buttons(url):
    links = [
        ("Add to Sileo", f"sileo://source/{url}/"),
        ("Add to Zebra", f"zbra://sources/add/{url}/"),
        ("Add to Cydia", f"cydia://url/https://cydia.saurik.com/api/share#?source={url}/"),
    ]
    return '<div class="buttons">' + "".join(
        f'<a class="button" href="{esc(href)}">{label}</a>' for label, href in links) + "</div>"


def changelog_markdown(info):
    return "\n\n".join(
        f"### {entry['version']}\n" + "\n".join(f"- {c}" for c in entry.get("changes", []))
        for entry in info.get("changelog", []))


def native_depiction(p, config):
    rows = [("Version", p["version"]), ("Author", p["author"]), ("Type", p["types"]),
            ("Compatibility", p["info"].get("compatibility")), ("Section", p["section"])]
    details = []
    if p["screenshots"]:
        details.append({
            "class": "DepictionScreenshotsView", "itemCornerRadius": 8,
            "itemSize": "{160, 346}",
            "screenshots": [{"url": u, "accessibilityText": f"Screenshot {i}"}
                            for i, u in enumerate(p["screenshots"], 1)]})
    details += [{"class": "DepictionMarkdownView", "markdown": p["description"]},
                {"class": "DepictionSeparatorView"}]
    details += [{"class": "DepictionTableTextView", "title": t, "text": v} for t, v in rows if v]
    details += [{"class": "DepictionTableButtonView", "title": t, "action": u}
                for t, u in p["links"]]
    tabs = [{"tabname": "Details", "class": "DepictionStackView", "views": details}]
    changelog = changelog_markdown(p["info"])
    if changelog:
        tabs.append({"tabname": "Changelog", "class": "DepictionStackView",
                     "views": [{"class": "DepictionMarkdownView", "markdown": changelog}]})
    result = {"class": "DepictionTabView", "minVersion": "0.1",
              "tintColor": config["tint_color"], "tabs": tabs}
    if p["banner"]:
        result["headerImage"] = p["banner"]
    return result


def web_depiction(p, config):
    rows = [("Version", p["version"]), ("Author", p["author"]), ("Type", p["types"]),
            ("Compatibility", p["info"].get("compatibility")), ("Section", p["section"]),
            ("Package ID", p["id"])]
    parts = [f'<a class="back" href="../">{esc(config["name"])}</a>',
             f'<header class="package-head"><img src="{esc(p["icon"])}" alt="" width="64" height="64">'
             f'<div><h1>{esc(p["name"])}</h1><p>{esc(p["tagline"])}</p></div></header>']
    if p["screenshots"]:
        parts.append('<div class="shots">' + "".join(
            f'<img src="{esc(u)}" alt="{esc(p["name"])} screenshot {i}" loading="lazy">'
            for i, u in enumerate(p["screenshots"], 1)) + "</div>")
    parts.append(markdown_to_html(p["description"]))
    parts.append("<dl>" + "".join(
        f"<div><dt>{t}</dt><dd>{esc(v)}</dd></div>" for t, v in rows if v) + "</dl>")
    changelog = changelog_markdown(p["info"])
    if changelog:
        parts.append("<h2>Changelog</h2>" + markdown_to_html(changelog))
    if p["links"]:
        parts.append('<p class="links">' + " ".join(
            f'<a href="{esc(u)}">{t}</a>' for t, u in p["links"]) + "</p>")
    return page(f'{p["name"]} - {config["name"]}', "\n".join(parts), "../", config, p["tagline"])


def home_page(packages, config, url):
    if packages:
        listing = '<ul class="packages">' + "".join(
            f'<li><a href="depictions/{quote(p["id"])}.html">'
            f'<img src="{esc(p["icon"])}" alt="" width="48" height="48">'
            f'<span><strong>{esc(p["name"])}</strong><small>{esc(p["tagline"])}</small></span>'
            f'<span class="version">{esc(p["version"])}</span></a></li>' for p in packages) + "</ul>"
    else:
        listing = "<p>No packages yet. Check back soon.</p>"
    body = f'''<header class="repo-head"><img src="CydiaIcon.png" alt="" width="80" height="80">
<h1>{esc(config["name"])}</h1><p>{esc(config["description"])}</p></header>
{add_buttons(url)}
<p class="source">Or add this source manually: <code>{esc(url)}/</code></p>
<h2>Packages</h2>
{listing}'''
    return page(config["name"], body, "", config, config["description"])


# ------------------------------------------------------------- GitHub Releases

def github_get(url, accept):
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "tweak-repo"})
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        # Unredirected: the token is never passed on to the download host
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def fetch_releases(sources, folder):
    """Download every .deb attached to the published releases of the source repos."""
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    found = []
    for source in sources:
        source = re.sub(r"^https://github\.com/|(\.git)?/?$", "", source.strip())
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", source):
            fail(f"config.json: '{source}' in github_sources must look like username/repository")
        try:
            releases = json.loads(github_get(f"{api}/repos/{source}/releases?per_page=100",
                                             "application/vnd.github+json"))
            count = 0
            for release in releases:
                if release["draft"] or release["prerelease"]:
                    continue
                for asset in release["assets"]:
                    if asset["name"].lower().endswith(".deb"):
                        path = folder / f"{asset['id']}_{Path(asset['name']).name}"
                        path.write_bytes(github_get(asset["url"], "application/octet-stream"))
                        found.append(path)
                        count += 1
        except urllib.error.HTTPError as e:
            hint = " (wrong name, or a private repository?)" if e.code == 404 else ""
            fail(f"Could not read releases of {source}: HTTP {e.code}{hint}")
        except urllib.error.URLError as e:
            fail(f"Could not reach GitHub for {source}: {e.reason}")
        print(f"{source}: {count} .deb file(s) in releases")
    return found


# ----------------------------------------------------------------------- build

def images_in(folder):
    if not folder.is_dir():
        return []
    return sorted(f for f in folder.iterdir() if f.suffix.lower() in IMAGE_TYPES)


def describe(package_id, newest, archs, config, url):
    """Merge control-file data with the optional tweaks/<package id>/ folder."""
    folder = ROOT / "tweaks" / package_id
    info = load_json(folder / "info.json") if (folder / "info.json").exists() else {}
    assets = OUT / "tweaks" / package_id

    def publish(path):
        target = assets / path.relative_to(folder)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        return f"{url}/tweaks/{quote(package_id)}/{quote(path.relative_to(folder).as_posix())}"

    icon, banner = folder / "icon.png", folder / "banner.png"
    control_text = newest.get("Description", "")
    tagline = control_text.split("\n")[0].strip()
    long_text = "\n".join("" if l.strip() == "." else l.strip() for l in control_text.split("\n"))
    author = newest.get("Author") or newest.get("Maintainer") or config["author"]
    links = [("Source Code", info.get("source_code")),
             ("Report a Bug", info.get("support") or config.get("support_url")),
             ("Donate", info.get("donate") or config.get("donate_url"))]
    return {
        "id": package_id,
        "name": newest.get("Name", package_id),
        "version": newest["Version"],
        "author": re.sub(r"\s*<[^>]*>", "", author),
        "section": newest.get("Section", "Tweaks"),
        "types": ", ".join(ARCH_LABELS.get(a, a) for a in sorted(archs)),
        "tagline": tagline,
        "description": info.get("description") or long_text or "No description.",
        "icon": publish(icon) if icon.exists() else f"{url}/CydiaIcon.png",
        "banner": publish(banner) if banner.exists() else None,
        "screenshots": [publish(f) for f in images_in(folder / "screenshots")],
        "links": [(t, u) for t, u in links if u],
        "info": info,
    }


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")


def main():
    config = load_json(ROOT / "config.json")
    for key in ("name", "description", "author", "tint_color"):
        if not config.get(key):
            fail(f"config.json is missing '{key}'")
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", config["tint_color"]):
        fail("config.json: tint_color must look like #0A84FF")
    url = (os.environ.get("REPO_URL") or "http://localhost:8000").rstrip("/")

    shutil.rmtree(OUT, ignore_errors=True)
    for folder in ("debs", "depictions"):
        (OUT / folder).mkdir(parents=True)
    shutil.copyfile(ROOT / "assets" / "CydiaIcon.png", OUT / "CydiaIcon.png")
    shutil.copyfile(ROOT / "assets" / "style.css", OUT / "style.css")

    # Collect every .deb
    entries, seen = [], {}
    for deb in sorted((ROOT / "debs").rglob("*.deb")):
        control = read_control(deb)
        key = (control["Package"], control["Version"], control["Architecture"])
        if key in seen:
            fail(f"{deb.name} and {seen[key]} have the same package ID, version and "
                 "architecture. Raise the Version or delete one of them.")
        seen[key] = deb.name
        entries.append((control, deb.read_bytes()))

    # Then the ones from GitHub Releases; files in debs/ win over identical versions
    with tempfile.TemporaryDirectory() as temp:
        for deb in fetch_releases(config.get("github_sources", []), Path(temp)):
            control = read_control(deb)
            key = (control["Package"], control["Version"], control["Architecture"])
            if key in seen:
                print(f"Skipped {deb.name}: already have {' '.join(key)}")
                continue
            seen[key] = deb.name
            entries.append((control, deb.read_bytes()))

    grouped = {}
    for control, _ in entries:
        grouped.setdefault(control["Package"], []).append(control)

    packages = []
    for package_id, versions in grouped.items():
        newest = max(versions, key=functools.cmp_to_key(
            lambda a, b: compare_versions(a["Version"], b["Version"])))
        archs = {v["Architecture"] for v in versions if v["Version"] == newest["Version"]}
        packages.append(describe(package_id, newest, archs, config, url))
    packages.sort(key=lambda p: p["name"].lower())
    by_id = {p["id"]: p for p in packages}

    # Package index
    stanzas = []
    for control, data in entries:
        p = by_id[control["Package"]]
        version = control["Version"].replace(":", ".")
        filename = f"{control['Package']}_{version}_{control['Architecture']}.deb"
        (OUT / "debs" / filename).write_bytes(data)
        fields = {k: v for k, v in control.items()
                  if k.lower() not in ("depiction", "sileodepiction", "icon")}
        fields.setdefault("Name", control["Package"])
        fields.update({
            "Filename": f"debs/{filename}",
            "Size": len(data),
            "MD5sum": hashlib.md5(data).hexdigest(),
            "SHA1": hashlib.sha1(data).hexdigest(),
            "SHA256": hashlib.sha256(data).hexdigest(),
            "Icon": p["icon"],
            "Depiction": f"{url}/depictions/{quote(p['id'])}.html",
            "SileoDepiction": f"{url}/depictions/{quote(p['id'])}.json",
        })
        stanzas.append("\n".join(f"{k}: {v}" for k, v in fields.items()) + "\n")
    index = "\n".join(stanzas).encode("utf-8")
    files = {"Packages": index, "Packages.gz": gzip.compress(index),
             "Packages.bz2": bz2.compress(index), "Packages.xz": lzma.compress(index)}
    for name, data in files.items():
        (OUT / name).write_bytes(data)

    # Release
    archs = sorted({"iphoneos-arm", "iphoneos-arm64", "iphoneos-arm64e"}
                   | {c["Architecture"] for c, _ in entries} - {"all"})
    one_line = " ".join(config["description"].split())
    release = [f"Origin: {config['name']}", f"Label: {config['name']}", "Suite: stable",
               "Version: 1.0", "Codename: ios", f"Architectures: {' '.join(archs)}",
               "Components: main", f"Description: {one_line}",
               f"Date: {formatdate(usegmt=True).replace('GMT', 'UTC')}"]
    for title, algorithm in (("MD5Sum", "md5"), ("SHA1", "sha1"), ("SHA256", "sha256")):
        release.append(f"{title}:")
        release += [f" {hashlib.new(algorithm, d).hexdigest()} {len(d)} {n}"
                    for n, d in files.items()]
    (OUT / "Release").write_text("\n".join(release) + "\n", encoding="utf-8")

    # Pages, depictions and the Sileo featured banners
    (OUT / "index.html").write_text(home_page(packages, config, url), encoding="utf-8")
    for p in packages:
        write_json(OUT / "depictions" / f"{p['id']}.json", native_depiction(p, config))
        (OUT / "depictions" / f"{p['id']}.html").write_text(web_depiction(p, config), encoding="utf-8")
    banners = [{"url": p["banner"], "title": p["name"], "package": p["id"], "hideShadow": False}
               for p in packages if p["banner"]]
    if banners:
        write_json(OUT / "sileo-featured.json", {
            "class": "FeaturedBannersView", "itemSize": "{263, 148}",
            "itemCornerRadius": 10, "banners": banners})

    print(f"Built {url}/ with {len(packages)} package(s), {len(entries)} .deb file(s)")
    for p in packages:
        print(f"  {p['id']} {p['version']} ({p['types']})")


if __name__ == "__main__":
    main()
