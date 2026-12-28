#!/usr/bin/env python3
"""
ハリー・ポッター＆魔法界 魔法・建物・アイテム自動追加スクリプト
---------------------------------------------------------------
PotterDB API（/v1/spells, /v1/potions）および Harry Potter Wiki MediaWiki API から
未登録の魔法・呪文、建物・場所、アイテム・魔法薬の候補を取得し、
Gemini API で既存スキーマ完全準拠の日本語データを生成・厳格バリデーションのうえ
harry-potter-db.html に安全に反映します。

使い方:
  python scripts/auto_add_compendium.py --max-per-kind 2
  python scripts/auto_add_compendium.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HTML_PATH = REPO_ROOT / "harry-potter-db.html"
DEFAULT_SUMMARY_PATH = REPO_ROOT / "added_summary.md"

POTTERDB_SPELLS_URL = "https://api.potterdb.com/v1/spells"
POTTERDB_POTIONS_URL = "https://api.potterdb.com/v1/potions"
FANDOM_API_URL = "https://harrypotter.fandom.com/api.php"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

FORBIDDEN_CHARS_RE = re.compile(
    r"[\u1100-\u11FF\u3130-\u318F\uAC00-\uD7AF\u0900-\u097F\u0600-\u06FF\u0E00-\u0E7F\u0400-\u04FF\uFFFD\x00-\x08\x0B\x0C\x0E-\x1F]"
)

GENERIC_TITLE_PATTERNS = (
    re.compile(r"\bunidentified\b", re.I),
    re.compile(r"\bunnamed\b", re.I),
    re.compile(r"\bunknown\b", re.I),
    re.compile(r"^Category:", re.I),
    re.compile(r"^List of\b", re.I),
    re.compile(r"\b(disambiguation|stub)\b", re.I),
)

KIND_CONFIG: dict[str, dict[str, Any]] = {
    "spells": {
        "var_name": "SPELLS_DATABASE",
        "label": "魔法・呪文",
        "icon": "✨",
        "unit": "種",
        "keys": (
            "id",
            "name",
            "incantation",
            "englishName",
            "category",
            "light",
            "effect",
            "episodes",
            "relatedChars",
            "trivia",
            "firstAppearance",
        ),
        "categories": (
            "許されざる呪文",
            "攻撃・決闘・防衛",
            "呪文学（日常・補助）",
            "変身術・召喚",
            "治癒・回復",
            "闇の魔術・呪い",
            "特殊魔法・術",
        ),
        "main_field": "effect",
        "count_patterns": (
            ("魔法{old}種", "魔法{new}種"),
            ("魔法{old}・", "魔法{new}・"),
            ('id="navSpellsCount">{old}<', 'id="navSpellsCount">{new}<'),
        ),
    },
    "locations": {
        "var_name": "LOCATIONS_DATABASE",
        "label": "建物・場所",
        "icon": "🏰",
        "unit": "件",
        "keys": (
            "id",
            "name",
            "englishName",
            "category",
            "region",
            "description",
            "episodes",
            "relatedChars",
            "trivia",
            "firstAppearance",
        ),
        "categories": (
            "ホグワーツ城・敷地内",
            "ホグズミード村",
            "ロンドン・ダイアゴン横丁",
            "邸宅・住居・施設",
            "世界の魔法学校・海外",
        ),
        "main_field": "description",
        "count_patterns": (
            ("建物{old}件", "建物{new}件"),
            ("建物{old}・", "建物{new}・"),
            ('id="navLocationsCount">{old}<', 'id="navLocationsCount">{new}<'),
        ),
    },
    "items": {
        "var_name": "ITEMS_DATABASE",
        "label": "アイテム・魔法道具",
        "icon": "🗝️",
        "unit": "種",
        "keys": (
            "id",
            "name",
            "englishName",
            "category",
            "owner",
            "effect",
            "episodes",
            "relatedChars",
            "trivia",
            "firstAppearance",
        ),
        "categories": (
            "死の秘宝・分霊箱",
            "重要魔法道具",
            "箒・乗り物・クィディッチ",
            "いたずら・書籍・お菓子",
            "魔法薬・魔法植物",
        ),
        "main_field": "effect",
        "count_patterns": (
            ("アイテム{old}種", "アイテム{new}種"),
            ("アイテム{old})", "アイテム{new})"),
            ('id="navItemsCount">{old}<', 'id="navItemsCount">{new}<'),
        ),
    },
}


def normalize_key(text: str) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).strip().lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"（[^）]*）", " ", s)
    s = re.sub(r"\b(the|a|an)\s+", " ", s)
    s = re.sub(r"[\s・･\-_'\".,!?/／：:]+", "", s)
    return s


def extract_db(html_text: str, var_name: str) -> list[dict[str, Any]]:
    pat = re.compile(rf"(const\s+{re.escape(var_name)}\s*=\s*)(\[.*?\])(\s*;)", re.DOTALL)
    m = pat.search(html_text)
    if not m:
        raise ValueError(f"`const {var_name} = [...];` が見つかりませんでした。")
    data = json.loads(m.group(2))
    if not isinstance(data, list):
        raise ValueError(f"{var_name} が配列ではありません。")
    return data


def replace_db_safely(
    html_text: str,
    kind: str,
    updated_list: list[dict[str, Any]],
    old_count: int,
) -> str:
    cfg = KIND_CONFIG[kind]
    var_name = cfg["var_name"]
    pat = re.compile(rf"(const\s+{re.escape(var_name)}\s*=\s*)(\[.*?\])(\s*;)", re.DOTALL)
    m = pat.search(html_text)
    if not m:
        raise ValueError(f"{var_name} の置換対象が見つかりません。")

    serialized = json.dumps(updated_list, ensure_ascii=False, separators=(",", ":")).replace("</script", "<\\/script")
    new_html = html_text[: m.start(2)] + serialized + html_text[m.end(2) :]

    new_count = len(updated_list)
    for before_tpl, after_tpl in cfg["count_patterns"]:
        new_html = new_html.replace(before_tpl.format(old=old_count), after_tpl.format(new=new_count))
    return new_html


def build_existing_index(records: list[dict[str, Any]]) -> tuple[int, set[int], set[str]]:
    max_id = 0
    id_set: set[int] = set()
    name_set: set[str] = set()
    for r in records:
        rid = int(r["id"])
        id_set.add(rid)
        if rid > max_id:
            max_id = rid
        for f in ("name", "englishName", "incantation"):
            raw = str(r.get(f, "") or "")
            if raw:
                n = normalize_key(raw)
                if n:
                    name_set.add(n)
                for part in re.split(r"[/／・（(）)]", raw):
                    pn = normalize_key(part)
                    if pn and len(pn) >= 4:
                        name_set.add(pn)
    return max_id, id_set, name_set


def is_clean_title(title: str) -> bool:
    if not title or len(title.strip()) < 3:
        return False
    for p in GENERIC_TITLE_PATTERNS:
        if p.search(title):
            return False
    return True


def fetch_potterdb_spells(existing_names: set[str], limit: int) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, 5):
        resp = requests.get(
            POTTERDB_SPELLS_URL,
            params={"page[size]": 100, "page[number]": page},
            headers={"Accept": "application/json", "User-Agent": "harry-potter-db-auto-updater/1.0"},
            timeout=20,
        )
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        if not rows:
            break
        for row in rows:
            attrs = row.get("attributes") or {}
            name = str(attrs.get("name") or "").strip()
            inc = str(attrs.get("incantation") or "").strip()
            if not is_clean_title(name):
                continue
            n_name = normalize_key(name)
            n_inc = normalize_key(inc)
            if n_name in existing_names or n_name in seen or (n_inc and n_inc in existing_names):
                continue
            if not attrs.get("effect") or not attrs.get("wiki"):
                continue
            richness = (3 if inc else 0) + (2 if attrs.get("light") else 0) + (2 if attrs.get("category") else 0) + 3
            seen.add(n_name)
            candidates.append(
                {
                    "englishName": name,
                    "richness": richness,
                    "wiki": str(attrs.get("wiki") or ""),
                    "ref": {
                        "name": name,
                        "incantation": inc or None,
                        "category": attrs.get("category"),
                        "effect": attrs.get("effect"),
                        "light": attrs.get("light"),
                        "creator": attrs.get("creator"),
                        "wiki": attrs.get("wiki"),
                    },
                }
            )
    candidates.sort(key=lambda x: (-x["richness"], x["englishName"]))
    return candidates[:limit]


def fetch_fandom_category(category_title: str, existing_names: set[str], limit: int) -> list[dict[str, Any]]:
    """Harry Potter Wiki MediaWiki API から指定カテゴリの記事タイトルと冒頭要約を取得する。"""
    resp = requests.get(
        FANDOM_API_URL,
        params={
            "action": "query",
            "list": "categorymembers",
            "cmtitle": category_title,
            "cmtype": "page",
            "cmlimit": 120,
            "format": "json",
        },
        headers={"User-Agent": "harry-potter-db-auto-updater/1.0"},
        timeout=20,
    )
    resp.raise_for_status()
    members = (resp.json().get("query") or {}).get("categorymembers") or []
    filtered_titles: list[str] = []
    seen: set[str] = set()
    for m in members:
        title = str(m.get("title") or "").strip()
        if not is_clean_title(title):
            continue
        nk = normalize_key(title)
        if not nk or nk in existing_names or nk in seen:
            continue
        seen.add(nk)
        filtered_titles.append(title)
        if len(filtered_titles) >= limit * 3:
            break

    if not filtered_titles:
        return []

    # 抜粋テキストをまとめて取得（最大20件ずつ）
    candidates: list[dict[str, Any]] = []
    batch = filtered_titles[:20]
    ext_resp = requests.get(
        FANDOM_API_URL,
        params={
            "action": "query",
            "prop": "extracts",
            "exintro": True,
            "explaintext": True,
            "exchars": 600,
            "titles": "|".join(batch),
            "format": "json",
        },
        headers={"User-Agent": "harry-potter-db-auto-updater/1.0"},
        timeout=20,
    )
    ext_resp.raise_for_status()
    pages = (ext_resp.json().get("query") or {}).get("pages") or {}
    for p in pages.values():
        title = str(p.get("title") or "").strip()
        extract = str(p.get("extract") or "").strip()
        if not title or len(extract) < 80:
            continue
        wiki_url = f"https://harrypotter.fandom.com/wiki/{title.replace(' ', '_')}"
        candidates.append(
            {
                "englishName": title,
                "richness": min(20, len(extract) // 30),
                "wiki": wiki_url,
                "ref": {"name": title, "summary": extract, "wiki": wiki_url},
            }
        )
    candidates.sort(key=lambda x: (-x["richness"], x["englishName"]))
    return candidates[:limit]


def fetch_items_candidates(existing_names: set[str], limit: int) -> list[dict[str, Any]]:
    """アイテム候補として PotterDB の魔法薬 + Harry Potter Wiki の魔法道具をバランス良く取得する。"""
    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    # 1. PotterDB Potions
    try:
        resp = requests.get(
            POTTERDB_POTIONS_URL,
            params={"page[size]": 100, "page[number]": 1},
            headers={"Accept": "application/json", "User-Agent": "harry-potter-db-auto-updater/1.0"},
            timeout=20,
        )
        resp.raise_for_status()
        for row in resp.json().get("data") or []:
            attrs = row.get("attributes") or {}
            name = str(attrs.get("name") or "").strip()
            if not is_clean_title(name) or not attrs.get("effect") or not attrs.get("wiki"):
                continue
            nk = normalize_key(name)
            if nk in existing_names or nk in seen:
                continue
            seen.add(nk)
            results.append(
                {
                    "englishName": name,
                    "richness": 12 + (2 if attrs.get("ingredients") else 0),
                    "wiki": str(attrs.get("wiki") or ""),
                    "ref": {
                        "name": name,
                        "type": "Potion",
                        "effect": attrs.get("effect"),
                        "characteristics": attrs.get("characteristics"),
                        "ingredients": attrs.get("ingredients"),
                        "inventors": attrs.get("inventors"),
                        "wiki": attrs.get("wiki"),
                    },
                }
            )
    except Exception as exc:
        print(f"[WARN] PotterDB potions 取得失敗: {exc}", file=sys.stderr)

    # 2. Harry Potter Wiki Magical Objects
    try:
        wiki_items = fetch_fandom_category("Category:Magical_objects", existing_names | seen, limit=limit)
        results.extend(wiki_items)
    except Exception as exc:
        print(f"[WARN] Fandom Magical_objects 取得失敗: {exc}", file=sys.stderr)

    results.sort(key=lambda x: (-x["richness"], x["englishName"]))
    return results[:limit]


def extract_json_object(text: str) -> dict[str, Any]:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    raw = fenced.group(1) if fenced else text.strip()
    if not raw.startswith("{"):
        s, e = raw.find("{"), raw.rfind("}")
        if s != -1 and e != -1 and e > s:
            raw = raw[s : e + 1]
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("JSONオブジェクトではありません。")
    return obj


def generate_entry_with_gemini(
    kind: str,
    candidate: dict[str, Any],
    next_id: int,
    api_key: str,
    model_name: str,
) -> tuple[dict[str, Any], list[str]]:
    from google import genai
    from google.genai import types

    cfg = KIND_CONFIG[kind]
    keys_str = ", ".join(f"`{k}`" for k in cfg["keys"])
    cats_str = " / ".join(f'"{c}"' for c in cfg["categories"])

    prompt = f"""あなたはハリー・ポッター＆魔法界（Wizarding World）の厳密な原作考証家です。
以下の未登録の「{cfg['label']}」について、参考データをもとに事実確認を行い、既存データベースと完全一致するJSONスキーマで **1件分のJSONオブジェクトのみ** を日本語で出力してください。

【厳守ルール】
1. 嘘・推測・捏造は一切禁止。確認できない項目（詠唱名・光の色・所在地・所有者・関連人物など）は必ず `"作中描写なし"` または `"不明"` にしてください。
2. 原作小説・映画・ゲーム（ホグワーツ・レガシー等）・公式設定の違いを混同せず、映画オリジナルやゲーム初出の場合は `trivia` や `firstAppearance` に明記してください。
3. 日本語と必要な英語固有名詞のみを使用し、ハングル・キリル文字・デーヴァナーガリー文字・文字化けを絶対に混入させないでください。
4. 出力は以下の全キーを漏れなく含め、**`null` や空文字 `""` は使わず必ず文字列** にしてください（`id` のみ整数 `{next_id}`）：
   {keys_str}
5. `category` は必ず次のいずれか1つを選んでください：
   {cats_str}

【参考データ】
{json.dumps(candidate["ref"], ensure_ascii=False, indent=2)}

検証済みのJSONオブジェクトを ```json ... ``` ブロックで出力してください。
"""

    client = genai.Client(api_key=api_key)
    try:
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.2,
                tools=[types.Tool(google_search=types.GoogleSearch())],
            ),
        )
    except Exception as exc:
        msg = str(exc)
        if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "grounding" in msg.lower():
            print(f"[INFO] グラウンディング制限のため通常生成へフォールバックします ({model_name}) ...")
            time.sleep(3)
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.2),
            )
        else:
            raise

    obj = extract_json_object(response.text or "")
    obj["id"] = next_id

    # 任意フィールドの空/null正規化
    for k in cfg["keys"]:
        if k == "id":
            continue
        v = obj.get(k)
        if v is None or (isinstance(v, str) and not v.strip()):
            obj[k] = "作中描写なし" if k in ("incantation", "light", "relatedChars") else "不明"
        elif isinstance(v, list):
            obj[k] = "、".join(str(x).strip() for x in v if str(x).strip()) or "不明"

    sources: list[str] = []
    if candidate.get("wiki"):
        sources.append(candidate["wiki"])
    return obj, sources


def validate_entry(
    kind: str,
    obj: dict[str, Any],
    existing_ids: set[int],
    existing_names: set[str],
) -> list[str]:
    cfg = KIND_CONFIG[kind]
    errors: list[str] = []

    missing = [k for k in cfg["keys"] if k not in obj]
    extra = [k for k in obj.keys() if k not in cfg["keys"]]
    if missing:
        errors.append(f"必須キー不足: {missing}")
        return errors
    if extra:
        errors.append(f"想定外キー: {extra}")

    cid = obj.get("id")
    if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0 or cid in existing_ids:
        errors.append(f"不正または重複 id: {cid!r}")

    if obj.get("category") not in cfg["categories"]:
        errors.append(f"想定外 category: {obj.get('category')!r}")

    for k in cfg["keys"]:
        if k == "id":
            continue
        v = obj.get(k)
        if not isinstance(v, str) or not v.strip():
            errors.append(f"`{k}` が空です。")
            continue
        if FORBIDDEN_CHARS_RE.search(v):
            errors.append(f"`{k}` に禁止文字/文字化けが含まれます。")
        if "</script" in v.lower():
            errors.append(f"`{k}` に `</script` が含まれます。")

    for k in ("name", "englishName"):
        nk = normalize_key(str(obj.get(k, "")))
        if nk and nk in existing_names:
            errors.append(f"`{k}` ({obj.get(k)}) が既存項目と重複しています。")

    main_field = cfg["main_field"]
    if len(str(obj.get(main_field, "")).strip()) < 15:
        errors.append(f"`{main_field}` が短すぎます。")
    if len(str(obj.get("episodes", "")).strip()) < 12:
        errors.append("`episodes` が短すぎます。")

    return errors


def verify_html_js(original_html: str, updated_html: str) -> list[str]:
    errors: list[str] = []
    if (
        len(re.findall(r"<script\b", original_html, re.I)),
        len(re.findall(r"</script>", original_html, re.I)),
    ) != (
        len(re.findall(r"<script\b", updated_html, re.I)),
        len(re.findall(r"</script>", updated_html, re.I)),
    ):
        errors.append("<script> タグ数が変化しました。")

    node_bin = shutil.which("node")
    if node_bin:
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", updated_html, re.DOTALL | re.I)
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


def append_summary(summary_path: Path, results_by_kind: dict[str, tuple[int, int, list[tuple[dict[str, Any], list[str]]]]]) -> None:
    lines: list[str] = []
    if summary_path.exists():
        lines.append(summary_path.read_text(encoding="utf-8").rstrip())
        lines.append("")

    for kind, (old_cnt, new_cnt, recs) in results_by_kind.items():
        if not recs:
            continue
        cfg = KIND_CONFIG[kind]
        lines.append(f"## {cfg['icon']} 自動追加：{cfg['label']}（{old_cnt}{cfg['unit']} → {new_cnt}{cfg['unit']} / +{len(recs)}{cfg['unit']}）")
        lines.append("")
        lines.append("| ID | 名称 | 英語名 | 分類 | 初登場 |")
        lines.append("|---:|---|---|---|---|")
        for item, _ in recs:
            lines.append(f"| {item['id']} | {item['name']} | {item['englishName']} | {item['category']} | {item['firstAppearance']} |")
        lines.append("")
        for item, srcs in recs:
            main_val = item[cfg["main_field"]]
            src_md = " / ".join(f"[出典{i + 1}]({u})" for i, u in enumerate(srcs[:3])) if srcs else "PotterDB / Wiki"
            lines.append(f"- **{item['name']}**（{item['englishName']}）: {main_val}（{src_md}）")
        lines.append("")

    summary_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="未登録の魔法・建物・アイテムを自動追加するスクリプト")
    parser.add_argument("--html", type=Path, default=DEFAULT_HTML_PATH)
    parser.add_argument("--summary", type=Path, default=DEFAULT_SUMMARY_PATH)
    parser.add_argument("--max-per-kind", type=int, default=int(os.environ.get("MAX_COMPENDIUM_ADD", "2")))
    parser.add_argument("--kinds", type=str, default=os.environ.get("COMPENDIUM_KINDS", "spells,locations,items"))
    parser.add_argument("--model", type=str, default=os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    max_per_kind = max(0, min(args.max_per_kind, 5))
    if max_per_kind == 0:
        print("[INFO] MAX_COMPENDIUM_ADD=0 のためスキップします。")
        return 0

    kinds = [k.strip() for k in args.kinds.split(",") if k.strip() in KIND_CONFIG]
    original_html = args.html.read_text(encoding="utf-8")
    working_html = original_html

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not args.dry_run and not api_key:
        print("[ERROR] GEMINI_API_KEY が未設定です。", file=sys.stderr)
        return 1

    results_by_kind: dict[str, tuple[int, int, list[tuple[dict[str, Any], list[str]]]]] = {}
    total_added = 0

    for kind in kinds:
        cfg = KIND_CONFIG[kind]
        existing = extract_db(working_html, cfg["var_name"])
        old_cnt = len(existing)
        max_id, existing_ids, existing_names = build_existing_index(existing)
        print(f"[INFO] [{cfg['label']}] 既存: {old_cnt}{cfg['unit']} (最大ID: {max_id})")

        pool_limit = max_per_kind * 3
        try:
            if kind == "spells":
                candidates = fetch_potterdb_spells(existing_names, pool_limit)
            elif kind == "locations":
                candidates = fetch_fandom_category("Category:Locations", existing_names, pool_limit)
            else:
                candidates = fetch_items_candidates(existing_names, pool_limit)
        except Exception as exc:
            print(f"[WARN] [{cfg['label']}] 候補取得に失敗したためスキップします: {exc}", file=sys.stderr)
            continue

        print(f"[INFO] [{cfg['label']}] 未登録候補: {len(candidates)}件")
        for c in candidates[: max_per_kind * 2]:
            print(f"  - {c['englishName']} ({c['wiki']})")

        if args.dry_run or not candidates:
            continue

        added: list[tuple[dict[str, Any], list[str]]] = []
        next_id = max_id + 1
        for cand in candidates:
            if len(added) >= max_per_kind:
                break
            try:
                obj, srcs = generate_entry_with_gemini(kind, cand, next_id, api_key, args.model)
            except Exception as exc:
                print(f"[WARN] [{cfg['label']}] {cand['englishName']} 生成失敗: {exc}", file=sys.stderr)
                continue

            errs = validate_entry(kind, obj, existing_ids, existing_names)
            if errs:
                print(f"[WARN] [{cfg['label']}] {cand['englishName']} バリデーション不合格: {errs}", file=sys.stderr)
                continue

            existing_ids.add(obj["id"])
            for f in ("name", "englishName"):
                nk = normalize_key(obj[f])
                if nk:
                    existing_names.add(nk)
            added.append((obj, srcs))
            print(f"[OK] [{cfg['label']}] 追加確定: #{obj['id']} {obj['name']} ({obj['englishName']})")
            next_id += 1
            time.sleep(5)

        if added:
            updated_list = existing + [r[0] for r in added]
            working_html = replace_db_safely(working_html, kind, updated_list, old_cnt)
            results_by_kind[kind] = (old_cnt, len(updated_list), added)
            total_added += len(added)

    if args.dry_run:
        print("[DRY-RUN OK] 魔法・建物・アイテムの抽出・重複判定チェックが正常完了しました。")
        return 0

    if total_added == 0:
        print("[INFO] 魔法・建物・アイテムの新規追加は0件でした。")
        return 0

    html_errs = verify_html_js(original_html, working_html)
    if html_errs:
        print(f"[ERROR] 最終HTML検証に失敗したため保存を中止しました: {html_errs}", file=sys.stderr)
        return 1

    args.html.write_text(working_html, encoding="utf-8")
    append_summary(args.summary, results_by_kind)
    print(f"[SUCCESS] {args.html} へ魔法・建物・アイテム計 {total_added} 件を追加しました。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
