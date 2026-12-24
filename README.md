# Tweak Repo

An APT repository for iOS jailbreak tweaks, hosted for free on GitHub Pages. It works with Sileo, Zebra and Cydia. Every push rebuilds the package index, the website and the tweak pages.

## Setup

1. Edit `config.json` (repo name, description, author, color).
2. Replace `assets/CydiaIcon.png` with your own square PNG icon.
3. Push everything to the `main` branch of a **public** GitHub repository.
4. In **Settings > Pages**, set **Source** to **GitHub Actions**.
5. In **Actions > Build and deploy repo**, press **Run workflow**.

Your source URL is `https://<username>.github.io/<repository>/`.

## Adding a tweak

Put the `.deb` in `debs/` and push. Name, version, author and description come from the tweak's `control` file.

If you ship rootful and rootless builds, add both files. Each package manager offers the one that matches the device:

| Jailbreak type | `Architecture` in control |
| --- | --- |
| Rootful | `iphoneos-arm` |
| Rootless | `iphoneos-arm64` |
| RootHide | `iphoneos-arm64e` |

## Updating a tweak

Raise `Version` in the `control` file, build again, and add the new `.deb` to `debs/`. You can keep the old one so that users can downgrade.

## Tweak page (optional)

Copy `tweaks/_example` to `tweaks/<package id>`, for example `tweaks/com.yourname.mytweak`. Everything in it is optional:

| File | Purpose |
| --- | --- |
| `info.json` | Long description, compatibility, links, changelog |
| `icon.png` | Tweak icon |
| `banner.png` | Header image, also shown in Sileo's Featured tab (about 526 x 296) |
| `screenshots/` | PNG or JPG files, shown in alphabetical order |

## Local preview

```sh
python3 build.py
python3 -m http.server 8000 --directory _site
```

Then open http://localhost:8000.

## Limits

GitHub rejects files over 100 MB, and the web uploader rejects files over 25 MB. Use `git push` for anything larger than 25 MB.
