#!/usr/bin/env python3
"""
harry-potter-db.html の全4データベース（人物・魔法・建物・アイテム）を
harry-potter-db-app.html と manifest.json へ安全に同期するスクリプト。

PRが main にマージされた直後の GitHub Actions から自動実行されます。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_HTML = REPO_ROOT / "harry-potter-db.html"
TARGET_APP_HTML = REPO_ROOT / "harry-potter-db-app.html"
MANIFEST_PATH = REPO_ROOT / "manifest.json"


def extract_json_var(html_text: str, var_name: str) -> list[dict[str, Any]]:
    pat = re.compile(rf"(const\s+{re.escape(var_name)}\s*=\s*)(\[.*?\])(\s*;)", re.DOTALL)
    m = pat.search(html_text)
    if not m:
        raise ValueError(f"`const {var_name} = [...];` が見つかりませんでした。")
    data = json.loads(m.group(2))
    if not isinstance(data, list):
        raise ValueError(f"{var_name} が配列ではありません。")
    return data


def replace_json_var(html_text: str, var_name: str, data: list[dict[str, Any]]) -> str:
    pat = re.compile(rf"(const\s+{re.escape(var_name)}\s*=\s*)(\[.*?\])(\s*;)", re.DOTALL)
    m = pat.search(html_text)
    if not m:
        raise ValueError(f"置換対象 `const {var_name} = [...];` が見つかりませんでした。")
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</script", "<\\/script")
    return html_text[: m.start(2)] + serialized + html_text[m.end(2) :]


def verify_app_html(orig_html: str, new_html: str, expected_counts: dict[str, int]) -> list[str]:
    errors: list[str] = []
    if (
        len(re.findall(r"<script\b", orig_html, re.I)),
        len(re.findall(r"</script>", orig_html, re.I)),
    ) != (
        len(re.findall(r"<script\b", new_html, re.I)),
        len(re.findall(r"</script>", new_html, re.I)),
    ):
        errors.append("<script> タグ数が変化しました。")

    for var_name, exp_cnt in expected_counts.items():
        try:
            reloaded = extract_json_var(new_html, var_name)
            if len(reloaded) != exp_cnt:
                errors.append(f"{var_name} 件数不一致: expected={exp_cnt}, actual={len(reloaded)}")
        except Exception as exc:
            errors.append(f"{var_name} の再パース失敗: {exc}")

    node_bin = shutil.which("node")
    if node_bin:
        scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", new_html, re.DOTALL | re.I)
        for idx, body in enumerate(scripts):
            if not body.strip():
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tmp:
                tmp.write(body)
                tmp_path = tmp.name
            try:
                proc = subprocess.run([node_bin, "--check", tmp_path], capture_output=True, text=True, timeout=30)
                if proc.returncode != 0:
                    errors.append(f"<script> #{idx + 1} JS構文エラー: {proc.stderr.strip()[:300]}")
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    return errors


def main() -> int:
    src_html = SOURCE_HTML.read_text(encoding="utf-8")
    chars = extract_json_var(src_html, "INITIAL_DATABASE")
    spells = extract_json_var(src_html, "SPELLS_DATABASE")
    locs = extract_json_var(src_html, "LOCATIONS_DATABASE")
    items = extract_json_var(src_html, "ITEMS_DATABASE")

    n_chars, n_spells, n_locs, n_items = len(chars), len(spells), len(locs), len(items)
    print(f"[INFO] 同期元 ({SOURCE_HTML.name}): 人物={n_chars}, 魔法={n_spells}, 建物={n_locs}, アイテム={n_items}")

    orig_app = TARGET_APP_HTML.read_text(encoding="utf-8")
    new_app = orig_app

    # 4つの配列データを同期
    new_app = replace_json_var(new_app, "INITIAL_DATA", chars)
    new_app = replace_json_var(new_app, "SPELLS_DATABASE", spells)
    new_app = replace_json_var(new_app, "LOCATIONS_DATABASE", locs)
    new_app = replace_json_var(new_app, "ITEMS_DATABASE", items)

    # STORAGE_KEY_DATA を最新人数に合わせて更新
    new_app = re.sub(
        r"(const\s+STORAGE_KEY_DATA\s*=\s*['\"])([^'\"]+)(['\"]\s*;)",
        rf"\g<1>hp_directory_v9_{n_chars}chars\g<3>",
        new_app,
        count=1,
    )

    # 表示上の件数ラベルを更新
    new_app = re.sub(
        r"人物\d+・魔法\d+・建物\d+・アイテム\d+",
        f"人物{n_chars}・魔法{n_spells}・建物{n_locs}・アイテム{n_items}",
        new_app,
    )
    new_app = re.sub(
        r"人物\d+名・魔法\d+種・建物\d+件・アイテム\d+種",
        f"人物{n_chars}名・魔法{n_spells}種・建物{n_locs}件・アイテム{n_items}種",
        new_app,
    )
    new_app = re.sub(r'(id="tabCountBadge"[^>]*>)\d+(<)', rf"\g<1>{n_chars}\g<2>", new_app)
    new_app = re.sub(r'(id="tabSpellsBadge"[^>]*>)\d+(<)', rf"\g<1>{n_spells}\g<2>", new_app)
    new_app = re.sub(r'(id="tabLocationsBadge"[^>]*>)\d+(<)', rf"\g<1>{n_locs}\g<2>", new_app)
    new_app = re.sub(r'(id="tabItemsBadge"[^>]*>)\d+(<)', rf"\g<1>{n_items}\g<2>", new_app)
    new_app = re.sub(r'(id="spellsTotalCount"[^>]*>)\d+(<)', rf"\g<1>{n_spells}\g<2>", new_app)
    new_app = re.sub(r'(id="locationsTotalCount"[^>]*>)\d+(<)', rf"\g<1>{n_locs}\g<2>", new_app)
    new_app = re.sub(r'(id="itemsTotalCount"[^>]*>)\d+(<)', rf"\g<1>{n_items}\g<2>", new_app)

    errs = verify_app_html(
        orig_app,
        new_app,
        {
            "INITIAL_DATA": n_chars,
            "SPELLS_DATABASE": n_spells,
            "LOCATIONS_DATABASE": n_locs,
            "ITEMS_DATABASE": n_items,
        },
    )
    if errs:
        print(f"[ERROR] {TARGET_APP_HTML.name} の検証に失敗したため同期を中止しました: {errs}", file=sys.stderr)
        return 1

    changed = False
    if new_app != orig_app:
        TARGET_APP_HTML.write_text(new_app, encoding="utf-8")
        print(f"[OK] {TARGET_APP_HTML.name} を同期しました。")
        changed = True

    # manifest.json の件数説明も同期
    if MANIFEST_PATH.exists():
        orig_man = MANIFEST_PATH.read_text(encoding="utf-8")
        new_man = re.sub(
            r"キャラクター\d+名・魔法\d+種・建物\d+件・アイテム\d+種",
            f"キャラクター{n_chars}名・魔法{n_spells}種・建物{n_locs}件・アイテム{n_items}種",
            orig_man,
        )
        if new_man != orig_man:
            MANIFEST_PATH.write_text(new_man, encoding="utf-8")
            print(f"[OK] {MANIFEST_PATH.name} を同期しました。")
            changed = True

    if not changed:
        print("[INFO] すでに最新と同期済みのため変更はありません。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
