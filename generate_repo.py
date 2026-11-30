#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kodi Repository Generator for Adel Repository (repository.adel)
Run this script after adding or updating any add-on inside ./repo/ (and bumping its version in addon.xml).
"""

import hashlib
import os
import re
import shutil
import xml.etree.ElementTree as ET
import zipfile

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.join(ROOT_DIR, "repo")
ZIPS_DIR = os.path.join(REPO_DIR, "zips")
REPO_ADDON_ID = "repository.adel"
EXCLUDE_DIRS = {"__pycache__", ".git", ".github", ".vscode"}
EXCLUDE_EXTS = (".pyc", ".pyo", ".DS_Store")


def get_addon_info(addon_xml_path: str):
    tree = ET.parse(addon_xml_path)
    root = tree.getroot()
    assets = []
    for elem in root.findall(".//assets/*"):
        if elem.text and elem.text.strip():
            assets.append(elem.text.strip().replace("\\", "/"))
    return root.attrib["id"], root.attrib["version"], assets


def build_zip(addon_dir: str, addon_id: str, version: str, assets: list, out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    zip_name = f"{addon_id}-{version}.zip"
    zip_path = os.path.join(out_dir, zip_name)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for cur_root, dirnames, filenames in os.walk(addon_dir):
            dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
            for fn in sorted(filenames):
                if fn.endswith(EXCLUDE_EXTS):
                    continue
                abs_p = os.path.join(cur_root, fn)
                rel_p = os.path.relpath(abs_p, REPO_DIR)
                zf.write(abs_p, rel_p)

    # Copy metadata & artwork (including nested <assets> paths like resources/media/icon.png)
    to_copy = set(["addon.xml", "icon.png", "fanart.jpg", "changelog.txt"] + assets)
    for rel_asset in sorted(to_copy):
        src = os.path.join(addon_dir, *rel_asset.split("/"))
        if os.path.isfile(src):
            dst = os.path.join(out_dir, *rel_asset.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)

    return zip_path


def write_index_html(repo_zip_filename: str):
    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Adel Kodi Repository</title>
</head>
<body>
<h1>Adel Kodi Repository</h1>
<ul>
  <li><a href="{repo_zip_filename}">{repo_zip_filename}</a></li>
</ul>
</body>
</html>
"""
    with open(os.path.join(ROOT_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(html_content)


def main():
    os.makedirs(ZIPS_DIR, exist_ok=True)
    addons_xml_entries = []
    latest_repo_zip_name = None

    for entry in sorted(os.listdir(REPO_DIR)):
        if entry == "zips" or entry.startswith("."):
            continue
        addon_dir = os.path.join(REPO_DIR, entry)
        addon_xml_path = os.path.join(addon_dir, "addon.xml")
        if not os.path.isdir(addon_dir) or not os.path.exists(addon_xml_path):
            continue

        addon_id, version, assets = get_addon_info(addon_xml_path)
        out_dir = os.path.join(ZIPS_DIR, addon_id)
        zip_path = build_zip(addon_dir, addon_id, version, assets, out_dir)
        print(f"[OK] Built {os.path.basename(zip_path)}")

        if addon_id == REPO_ADDON_ID:
            latest_repo_zip_name = os.path.basename(zip_path)
            for old in os.listdir(ROOT_DIR):
                if old.startswith(REPO_ADDON_ID + "-") and old.endswith(".zip"):
                    os.remove(os.path.join(ROOT_DIR, old))
            shutil.copy2(zip_path, os.path.join(ROOT_DIR, latest_repo_zip_name))

        with open(addon_xml_path, "r", encoding="utf-8") as f:
            xml_text = f.read().strip()
        xml_text = re.sub(r"<\?xml[^>]*\?>", "", xml_text).strip()
        addons_xml_entries.append(xml_text)

    addons_xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<addons>\n'
    addons_xml += "\n".join(addons_xml_entries)
    addons_xml += "\n</addons>\n"

    addons_xml_path = os.path.join(ZIPS_DIR, "addons.xml")
    with open(addons_xml_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(addons_xml)

    md5_hex = hashlib.md5(addons_xml.encode("utf-8")).hexdigest()
    md5_path = os.path.join(ZIPS_DIR, "addons.xml.md5")
    with open(md5_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(md5_hex)

    if latest_repo_zip_name:
        write_index_html(latest_repo_zip_name)

    print(f"[OK] Generated addons.xml (MD5: {md5_hex})")
    if latest_repo_zip_name:
        print(f"[OK] Updated index.html -> {latest_repo_zip_name}")


if __name__ == "__main__":
    main()
