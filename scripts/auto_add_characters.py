#!/usr/bin/env python3
"""
ハリー・ポッター＆魔法界 キャラクター自動追加スクリプト
------------------------------------------------------
PotterDB API から未登録キャラクター候補を取得し、Gemini API（Google検索グラウンディング対応）で
既存スキーマ完全準拠の日本語データを生成・厳格バリデーションしたうえで
harry-potter-db.html の INITIAL_DATABASE へ安全に反映します。

使い方:
  # 本番実行（環境変数 GEMINI_API_KEY が必要）
  python scripts/auto_add_characters.py

  # ドライラン（API呼び出しなし・HTML書き換えなし）
  python scripts/auto_add_characters.py --dry-run

  # オフラインドライラン（ネットワーク無し環境でのローカル検証用）
  python scripts/auto_add_characters.py --dry-run --offline-sample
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

try:
    import requests
except ImportError:
    requests = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# 定数・スキーマ定義
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HTML_PATH = REPO_ROOT / "harry-potter-db.html"
DEFAULT_SUMMARY_PATH = REPO_ROOT / "added_summary.md"

POTTERDB_API_URL = "https://api.potterdb.com/v1/characters"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

REQUIRED_KEYS: tuple[str, ...] = (
    "id",
    "name",
    "fullName",
    "englishName",
    "affiliation",
    "gender",
    "species",
    "blood",
    "status",
    "birthday",
    "patronus",
    "wand",
    "family",
    "personality",
    "episodes",
    "profile",
    "bookTrivia",
    "actors",
    "movieTrivia",
    "firstAppearance",
)

# 混入を禁止する文字種（ハングル、デーヴァナーガリー、アラビア、タイ、キリル、置換文字、制御文字）
FORBIDDEN_CHARS_RE = re.compile(
    r"["
    r"\u1100-\u11FF"  # Hangul Jamo
    r"\u3130-\u318F"  # Hangul Compatibility Jamo
    r"\uAC00-\uD7AF"  # Hangul Syllables
    r"\u0900-\u097F"  # Devanagari
    r"\u0600-\u06FF"  # Arabic
    r"\u0E00-\u0E7F"  # Thai
    r"\u0400-\u04FF"  # Cyrillic
    r"\uFFFD"         # Unicode Replacement Character (文字化け)
    r"\x00-\x08\x0B\x0C\x0E-\x1F"  # Control chars
    r"]"
)

# 未特定・モブ名フィルタ（固有名詞でないキャラを除外）
GENERIC_NAME_PATTERNS = (
    re.compile(r"\bunidentified\b", re.I),
    re.compile(r"\bunnamed\b", re.I),
    re.compile(r"\bunknown\b", re.I),
    re.compile(r"\banonymous\b", re.I),
    re.compile(r"\bmystery\b", re.I),
    re.compile(r"^\d+"),
    re.compile(r"\b(wizard|witch|student|boy|girl|man|woman|guard|auror|goblin|ghost|portrait)\s*#?\d*$", re.I),
)

# 汎用テンプレート文を弾く禁止フレーズ
TEMPLATE_PHRASES = (
    "名脇役。",
    "物語に彩りを添える",
    "詳細は不明だが魅力的な",
    "作中描写なし",
)

INITIAL_DB_RE = re.compile(r"(const\s+INITIAL_DATABASE\s*=\s*)(\[.*?\])(\s*;)", re.DOTALL)
STORAGE_KEY_RE = re.compile(r"(const\s+STORAGE_KEY_DATA\s*=\s*['\"])([^'\"]+)(['\"]\s*;)")


# ---------------------------------------------------------------------------
# 文字列正規化・重複チェック
# ---------------------------------------------------------------------------
def normalize_name(text: str) -> str:
    """比較用に名前を正規化する（大小文字・敬称・括弧内注記・引用符付きあだ名・記号を吸収）。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).strip().lower()
    # 括弧内の別表記や旧姓等を除去
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"（[^）]*）", " ", s)
    # 引用符で囲まれたあだ名（例: Alastor "Mad-Eye" Moody / 'Mad-Eye'）を除去
    s = re.sub(r"[\"“”][^\"“”]+[\"“”]", " ", s)
    s = re.sub(r"(?:^|\s)['‘][^'’]+['’](?:\s|$)", " ", s)
    # 英語の敬称を除去
    s = re.sub(r"\b(mr|mrs|ms|miss|madam|madame|professor|prof|sir|lord|lady|dr|st)\.?(\s+|$)", " ", s)
    # 記号・空白を除去
    s = re.sub(r"[\s・･\-_'\".,!?/／：:]+", "", s)
    return s


def extract_first_last_norm(english_name: str) -> str:
    """ミドルネームを含む英語名（例: Harry James Potter）から 姓+名 の正規化キーも生成する。"""
    if not english_name:
        return ""
    s = unicodedata.normalize("NFKC", str(english_name)).strip().lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"[\"“”][^\"“”]+[\"“”]", " ", s)
    s = re.sub(r"(?:^|\s)['‘][^'’]+['’](?:\s|$)", " ", s)
    s = re.sub(r"\b(mr|mrs|ms|miss|madam|madame|professor|prof|sir|lord|lady|dr|st|jr|sr|junior|senior|i|ii|iii)\.?(\s+|$)", " ", s)
    tokens = [re.sub(r"[^a-z]", "", tok) for tok in s.split()]
    tokens = [t for t in tokens if len(t) >= 2]
    if len(tokens) >= 3:
        return tokens[0] + tokens[-1]
    return ""


def build_existing_index(characters: list[dict[str, Any]]) -> tuple[int, set[int], set[str]]:
    """既存データベースから最大ID・ID集合・正規化済み名前集合を構築する。"""
    max_id = 0
    id_set: set[int] = set()
    name_set: set[str] = set()

    for ch in characters:
        cid = int(ch["id"])
        id_set.add(cid)
        if cid > max_id:
            max_id = cid

        for field in ("name", "fullName", "englishName"):
            raw = str(ch.get(field, "") or "")
            if raw:
                norm = normalize_name(raw)
                if norm:
                    name_set.add(norm)
                if field == "englishName":
                    fl = extract_first_last_norm(raw)
                    if fl:
                        name_set.add(fl)
                # 括弧内に別表記がある場合も登録
                for alias in re.findall(r"[（(](?:別表記[：:]\s*)?([^）)]+)[）)]", raw):
                    anorm = normalize_name(alias)
                    if anorm and len(anorm) >= 3:
                        name_set.add(anorm)

    return max_id, id_set, name_set


# ---------------------------------------------------------------------------
# HTML 読み込み・抽出・安全置換
# ---------------------------------------------------------------------------
def load_html(html_path: Path) -> str:
    return html_path.read_text(encoding="utf-8")


def extract_initial_database(html_text: str) -> list[dict[str, Any]]:
    match = INITIAL_DB_RE.search(html_text)
    if not match:
        raise ValueError("HTML内に `const INITIAL_DATABASE = [...];` が見つかりませんでした。")
    data = json.loads(match.group(2))
    if not isinstance(data, list) or not data:
        raise ValueError("INITIAL_DATABASE が空または配列ではありません。")
    return data


def replace_initial_database_safely(
    html_text: str,
    updated_characters: list[dict[str, Any]],
    old_count: int,
) -> str:
    """
    正規表現の置換文字列エスケープ事故を防ぐため、文字位置スライスで安全に置換する。
    併せて STORAGE_KEY_DATA と表示上の人数表記も整合的に更新する。
    """
    match = INITIAL_DB_RE.search(html_text)
    if not match:
        raise ValueError("INITIAL_DATABASE の置換対象が見つかりませんでした。")

    serialized = json.dumps(updated_characters, ensure_ascii=False, separators=(",", ":"))
    # HTML の </script> タグを誤って閉じないようエスケープ
    serialized = serialized.replace("</script", "<\\/script")

    new_html = html_text[: match.start(2)] + serialized + html_text[match.end(2) :]
    new_count = len(updated_characters)

    # STORAGE_KEY_DATA を更新（既存ブラウザの localStorage キャッシュが自動更新されるように）
    sk_match = STORAGE_KEY_RE.search(new_html)
    if sk_match:
        new_key = f"hp_directory_v16_{new_count}chars"
        new_html = new_html[: sk_match.start(2)] + new_key + new_html[sk_match.end(2) :]

    # 人数表示ラベルのみを安全に更新（CSSの font-weight: 700 等には一切触れない）
    replacements = [
        (f"人物{old_count}名", f"人物{new_count}名"),
        (f"人物{old_count}・", f"人物{new_count}・"),
        (f"全{old_count}名", f"全{new_count}名"),
        (f"全 {old_count}", f"全 {new_count}"),
        (f"{old_count}名の魔法界キャラクター", f"{new_count}名の魔法界キャラクター"),
        (f"{old_count}名のデータベース", f"{new_count}名のデータベース"),
        (f"{old_count}名全員", f"{new_count}名全員"),
        (f'id="navTotalCount">{old_count}<', f'id="navTotalCount">{new_count}<'),
        (f'id="filteredCount">{old_count}<', f'id="filteredCount">{new_count}<'),
        (f'id="totalCountSpan">{old_count}<', f'id="totalCountSpan">{new_count}<'),
        (f"1→{old_count}", f"1→{new_count}"),
        (f"{old_count}→1", f"{new_count}→1"),
        (f"すべて ({old_count})", f"すべて ({new_count})"),
        (f"wizarding_world_characters_{old_count}.json", f"wizarding_world_characters_{new_count}.json"),
        (f"wizarding_world_characters_{old_count}.csv", f"wizarding_world_characters_{new_count}.csv"),
    ]
    for before, after in replacements:
        new_html = new_html.replace(before, after)

    return new_html


# ---------------------------------------------------------------------------
# PotterDB API から未登録候補を取得
# ---------------------------------------------------------------------------
def is_valid_candidate_name(name: str) -> bool:
    if not name or len(name.strip()) < 3:
        return False
    for pat in GENERIC_NAME_PATTERNS:
        if pat.search(name):
            return False
    # 括弧だらけやスラッシュ連結の曖昧エントリを除外
    if "/" in name or " or " in name.lower():
        return False
    return True


def score_candidate_richness(attrs: dict[str, Any]) -> int:
    """出典・設定が充実しているキャラクターを優先的に選ぶためのスコア計算。"""
    score = 0
    if attrs.get("wiki"):
        score += 3
    if attrs.get("house"):
        score += 3
    if attrs.get("born"):
        score += 2
    if attrs.get("blood_status"):
        score += 2
    if attrs.get("patronus"):
        score += 2
    if attrs.get("wands"):
        score += 2
    if attrs.get("jobs"):
        score += 2
    if attrs.get("family_members"):
        score += 2
    if attrs.get("species"):
        score += 1
    if attrs.get("image"):
        score += 1
    return score


def fetch_unregistered_candidates(
    existing_names: set[str],
    max_candidates: int,
    max_pages: int = 12,
    timeout: int = 20,
) -> list[dict[str, Any]]:
    """PotterDB API を巡回し、未登録かつ情報が充実したキャラクター候補を抽出する。"""
    if requests is None:
        raise RuntimeError("`requests` パッケージがインストールされていません。`pip install -r scripts/requirements.txt` を実行してください。")

    candidates: list[dict[str, Any]] = []
    seen_norms: set[str] = set()

    for page in range(1, max_pages + 1):
        resp = requests.get(
            POTTERDB_API_URL,
            params={"page[size]": 100, "page[number]": page},
            headers={"Accept": "application/json", "User-Agent": "harry-potter-db-auto-updater/1.0"},
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        rows = payload.get("data") or []
        if not rows:
            break

        for row in rows:
            attrs = row.get("attributes") or {}
            en_name = str(attrs.get("name") or "").strip()
            if not is_valid_candidate_name(en_name):
                continue

            norm = normalize_name(en_name)
            if not norm or norm in existing_names or norm in seen_norms:
                continue

            # alias_names にも既存登録済みがないかチェック
            aliases = attrs.get("alias_names") or []
            if any(normalize_name(a) in existing_names for a in aliases if a):
                continue

            richness = score_candidate_richness(attrs)
            # 最低限 Wiki URL を持ち、設定情報がある程度あるキャラに絞る
            if richness < 6 or not attrs.get("wiki"):
                continue

            seen_norms.add(norm)
            candidates.append(
                {
                    "englishName": en_name,
                    "richness": richness,
                    "attributes": attrs,
                    "wiki": str(attrs.get("wiki") or ""),
                }
            )

        # 十分な候補プールが集まったら切り上げる
        if len(candidates) >= max_candidates * 6:
            break

    # 情報の充実度が高い順にソートして上位を返す
    candidates.sort(key=lambda c: (-c["richness"], c["englishName"]))
    return candidates[:max_candidates]


# ---------------------------------------------------------------------------
# Gemini API による日本語データ生成（Google検索グラウンディング有効）
# ---------------------------------------------------------------------------
def build_gemini_prompt(candidate: dict[str, Any], next_id: int) -> str:
    attrs = candidate["attributes"]
    ref_info = {
        "name": attrs.get("name"),
        "alias_names": attrs.get("alias_names"),
        "born": attrs.get("born"),
        "died": attrs.get("died"),
        "gender": attrs.get("gender"),
        "species": attrs.get("species"),
        "blood_status": attrs.get("blood_status"),
        "house": attrs.get("house"),
        "nationality": attrs.get("nationality"),
        "patronus": attrs.get("patronus"),
        "wands": attrs.get("wands"),
        "jobs": attrs.get("jobs"),
        "titles": attrs.get("titles"),
        "family_members": attrs.get("family_members"),
        "romances": attrs.get("romances"),
        "wiki": attrs.get("wiki"),
    }

    return f"""あなたはハリー・ポッター＆魔法界（Wizarding World）の厳密な原作考証家です。
以下の未登録キャラクターについて、Google検索および参考データをもとに事実確認を行い、既存の日本語データベースと同じJSONスキーマで **1名分のJSONオブジェクトのみ** を出力してください。

【絶対遵守の考証・品質ルール】
1. 嘘・推測・捏造は一切禁止。確認できない項目（`birthday`, `patronus`, `wand`, `family`, `actors` 等）は推測で埋めず、必ず `"不明"` または `"作中描写なし"`（未登場の俳優は `"未登場"`）にしてください。
2. 原作小説（J.K.ローリング著）、映画版、舞台『呪いの子』、『ファンタスティック・ビースト』、『ホグワーツ・レガシー』、HBOドラマ版、Wizarding World公式設定を混同しないでください。映画オリジナルキャラクターの場合は `firstAppearance` や `bookTrivia` に `映画オリジナル` と明記してください。
3. `profile` と `episodes` は汎用的なテンプレート文（「名脇役」「物語に彩りを添える」など）を絶対に使わず、このキャラクター固有の具体的な事実・役割・登場経緯を日本語で書いてください。`personality` も作中の行動・立場から事実ベースで記述し、本当に性格描写が存在しない場合のみ `"作中描写なし"` としてください。
4. 日本語（漢字・ひらがな・カタカナ）と必要な英語固有名詞のみを使用し、ハングル・キリル文字・デーヴァナーガリー文字・文字化けを絶対に混入させないでください。
5. 静山社版（松岡佑子訳）および公式日本語表記に極力合わせてください。
6. 出力は JSON オブジェクト1つのみとし、以下の20キーを **すべて漏れなく** 含め、**`null` や空文字 `""` は使わず必ず文字列** にしてください（未登場の俳優は `"未登場"`、不明な項目は `"不明"` または `"作中描写なし"`）：
   `id`, `name`, `fullName`, `englishName`, `affiliation`, `gender`, `species`, `blood`, `status`, `birthday`, `patronus`, `wand`, `family`, `personality`, `episodes`, `profile`, `bookTrivia`, `actors`, `movieTrivia`, `firstAppearance`
   - `id` は整数 `{next_id}` をそのまま設定してください。
   - `gender` は `"男"`, `"女"`, `"不明"` のいずれかにしてください。

【参考データ（PotterDB）】
{json.dumps(ref_info, ensure_ascii=False, indent=2)}

それでは、検証済みのJSONオブジェクトを ```json ... ``` ブロックで出力してください。
"""


def extract_json_object(text: str) -> dict[str, Any]:
    """モデル出力から JSON オブジェクトを安全に抽出・パースする。"""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    raw = fenced.group(1) if fenced else text.strip()
    if not raw.startswith("{"):
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end != -1 and end > start:
            raw = raw[start : end + 1]
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("Gemini API の応答が JSON オブジェクトではありません。")
    return obj


def generate_character_with_gemini(
    candidate: dict[str, Any],
    next_id: int,
    api_key: str,
    model_name: str,
) -> tuple[dict[str, Any], list[str]]:
    """Gemini API（Google検索グラウンディング有効）でキャラクターデータを生成し、出典URLも返す。"""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    prompt = build_gemini_prompt(candidate, next_id)

    config_with_search = types.GenerateContentConfig(
        temperature=0.2,
        tools=[types.Tool(google_search=types.GoogleSearch())],
    )
    config_plain = types.GenerateContentConfig(
        temperature=0.2,
    )

    try:
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=config_with_search,
        )
    except Exception as exc:
        err_msg = str(exc)
        if "429" in err_msg or "RESOURCE_EXHAUSTED" in err_msg or "grounding" in err_msg.lower():
            print(f"[INFO] Google検索グラウンディング付き呼び出しがクォータ制限のため、通常生成へフォールバックします ({model_name}) ...")
            time.sleep(3)
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config_plain,
            )
        else:
            raise

    raw_text = response.text or ""
    if not raw_text.strip():
        raise ValueError("Gemini API から空のレスポンスが返りました。")

    char_obj = extract_json_object(raw_text)
    char_obj["id"] = next_id

    # Google検索グラウンディングの出典URLを抽出
    sources: list[str] = []
    if candidate.get("wiki"):
        sources.append(candidate["wiki"])

    try:
        cand0 = response.candidates[0] if response.candidates else None
        gm = getattr(cand0, "grounding_metadata", None)
        chunks = getattr(gm, "grounding_chunks", None) or []
        for ch in chunks:
            web = getattr(ch, "web", None)
            uri = getattr(web, "uri", None) if web else None
            if uri and uri not in sources:
                sources.append(uri)
    except Exception:
        pass

    return char_obj, sources


# ---------------------------------------------------------------------------
# 厳格バリデーション
# ---------------------------------------------------------------------------
def sanitize_character_defaults(char_obj: dict[str, Any]) -> dict[str, Any]:
    """モデルが null や空文字を返した任意メタ項目のみ、推測せず公式フォールバック文字列に正規化する。"""
    fallbacks = {
        "affiliation": "不明",
        "gender": "不明",
        "species": "不明",
        "blood": "不明",
        "status": "不明",
        "birthday": "不明",
        "patronus": "作中描写なし",
        "wand": "作中描写なし",
        "family": "不明",
        "personality": "作中描写なし",
        "actors": "未登場",
        "bookTrivia": "作中での詳細な補足描写なし。",
        "movieTrivia": "映画版での特筆すべき描写・登場なし。",
    }
    for key, default_val in fallbacks.items():
        if key in char_obj:
            val = char_obj[key]
            if val is None or (isinstance(val, str) and not val.strip()):
                char_obj[key] = default_val
            elif isinstance(val, list):
                joined = "、".join(str(x).strip() for x in val if str(x).strip())
                char_obj[key] = joined if joined else default_val
    return char_obj


def validate_character(
    char_obj: dict[str, Any],
    existing_ids: set[int],
    existing_names: set[str],
) -> list[str]:
    """1件のキャラクターオブジェクトを検証し、エラーメッセージのリストを返す（空なら合格）。"""
    errors: list[str] = []

    # 1. 必須キー完全一致チェック
    missing = [k for k in REQUIRED_KEYS if k not in char_obj]
    if missing:
        errors.append(f"必須キー不足: {missing}")

    extra = [k for k in char_obj.keys() if k not in REQUIRED_KEYS]
    if extra:
        # 想定外の余分キーは厳密チェックとして弾く
        errors.append(f"想定外のキーが含まれています: {extra}")

    if missing:
        return errors

    # 2. IDチェック
    cid = char_obj.get("id")
    if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0:
        errors.append(f"不正な id: {cid!r}")
    elif cid in existing_ids:
        errors.append(f"id={cid} が既存データと重複しています。")

    # 3. 文字列フィールド・文字化け・他言語混入チェック
    for key in REQUIRED_KEYS:
        if key == "id":
            continue
        val = char_obj.get(key)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"フィールド `{key}` が空または文字列ではありません。")
            continue
        if FORBIDDEN_CHARS_RE.search(val):
            errors.append(f"フィールド `{key}` に禁止文字または文字化けが検出されました。")
        if "</script" in val.lower():
            errors.append(f"フィールド `{key}` に危険な `</script` 文字列が含まれています。")

    # 4. 名前重複チェック
    for key in ("name", "fullName", "englishName"):
        norm = normalize_name(str(char_obj.get(key, "")))
        if norm and norm in existing_names:
            errors.append(f"フィールド `{key}` ({char_obj.get(key)}) が既存キャラクターと重複しています。")

    # 5. 品質・テンプレート文チェック（profile/episodes は具体記述を必須とし、personality は捏造防止のため「作中描写なし」を許容）
    for key in ("profile", "episodes"):
        val = str(char_obj.get(key, ""))
        if len(val.strip()) < 15:
            errors.append(f"フィールド `{key}` が短すぎます（{len(val.strip())}文字）。")
        for phrase in TEMPLATE_PHRASES:
            if phrase in val:
                errors.append(f"フィールド `{key}` に汎用テンプレート文言 `{phrase}` が含まれています。")

    pers = str(char_obj.get("personality", "")).strip()
    if pers != "作中描写なし" and len(pers) < 10:
        errors.append(f"フィールド `personality` が短すぎます（{len(pers)}文字）。")

    return errors


def validate_resulting_html(
    original_html: str,
    updated_html: str,
    expected_count: int,
) -> list[str]:
    """置換後HTML全体の構造・JSON再パース・JS構文を検証する。"""
    errors: list[str] = []

    # 1. <script> タグのバランス確認
    orig_open = len(re.findall(r"<script\b", original_html, re.I))
    orig_close = len(re.findall(r"</script>", original_html, re.I))
    new_open = len(re.findall(r"<script\b", updated_html, re.I))
    new_close = len(re.findall(r"</script>", updated_html, re.I))
    if (orig_open, orig_close) != (new_open, new_close):
        errors.append(f"<script>タグ数が変化しました: ({orig_open},{orig_close}) -> ({new_open},{new_close})")

    # 2. INITIAL_DATABASE の再抽出＆件数検証
    try:
        reloaded = extract_initial_database(updated_html)
        if len(reloaded) != expected_count:
            errors.append(f"再抽出件数が不一致です: expected={expected_count}, actual={len(reloaded)}")
    except Exception as exc:
        errors.append(f"置換後HTMLからの INITIAL_DATABASE 再パースに失敗: {exc}")

    # 3. Node.js が利用可能なら <script> 本体の構文チェックを実行
    node_bin = shutil.which("node")
    if node_bin:
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", updated_html, re.DOTALL | re.I)
        for idx, script_body in enumerate(scripts):
            if not script_body.strip():
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tmp:
                tmp.write(script_body)
                tmp_path = tmp.name
            try:
                proc = subprocess.run(
                    [node_bin, "--check", tmp_path],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if proc.returncode != 0:
                    errors.append(f"<script> #{idx + 1} のJS構文エラー: {proc.stderr.strip()[:400]}")
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    return errors


# ---------------------------------------------------------------------------
# PR本文用 Markdown サマリー生成
# ---------------------------------------------------------------------------
def write_added_summary(
    summary_path: Path,
    added_records: list[tuple[dict[str, Any], list[str]]],
    old_count: int,
    new_count: int,
) -> None:
    lines: list[str] = [
        "## 🪄 自動追加キャラクター一覧",
        "",
        f"キャラクターデータベースを **{old_count}名 → {new_count}名**（+{len(added_records)}名）に更新しました。",
        "",
        "| ID | 通称 | 英語名 | 所属 | 初登場 |",
        "|---:|---|---|---|---|",
    ]
    for ch, _ in added_records:
        lines.append(
            f"| {ch['id']} | {ch['name']} | {ch['englishName']} | {ch['affiliation']} | {ch['firstAppearance']} |"
        )

    lines.append("")
    lines.append("### 📖 詳細・出典メモ")
    lines.append("")

    for ch, sources in added_records:
        lines.append(f"#### No.{ch['id']} {ch['name']}（{ch['englishName']}）")
        lines.append(f"- **プロフィール**: {ch['profile']}")
        lines.append(f"- **主なエピソード**: {ch['episodes']}")
        lines.append(f"- **原作トリビア**: {ch['bookTrivia']}")
        lines.append(f"- **映画・俳優**: {ch['actors']} / {ch['movieTrivia']}")
        if sources:
            src_md = " / ".join(f"[出典{i + 1}]({url})" for i, url in enumerate(sources[:5]))
            lines.append(f"- **参照出典**: {src_md}")
        else:
            lines.append("- **参照出典**: PotterDB API / 公式設定")
        lines.append("")

    lines.append("---")
    lines.append("※ このPRは `scripts/auto_add_characters.py` と GitHub Actions によって自動生成・自動バリデーションされました。マージ前に内容をご確認ください。")

    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# メイン処理
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="未登録の魔法界キャラクターを自動検索・生成・追加するスクリプト")
    parser.add_argument("--html", type=Path, default=DEFAULT_HTML_PATH, help="対象HTMLファイルパス")
    parser.add_argument("--summary", type=Path, default=DEFAULT_SUMMARY_PATH, help="PR本文用Markdown出力先")
    parser.add_argument(
        "--max-add",
        type=int,
        default=int(os.environ.get("MAX_ADD_COUNT", "3")),
        help="1回の実行で追加する最大人数（デフォルト: 3 / 環境変数 MAX_ADD_COUNT）",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
        help="使用するGeminiモデル名（デフォルト: gemini-2.5-flash）",
    )
    parser.add_argument("--dry-run", action="store_true", help="API呼び出しとファイル書き込みをスキップして検証のみ実行")
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        help="--dry-run と併用し、ネットワーク無し環境でサンプル候補を使って検証を実行",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    max_add = max(1, min(args.max_add, 10))

    print(f"[INFO] 対象HTML読み込み: {args.html}")
    original_html = load_html(args.html)
    existing_chars = extract_initial_database(original_html)
    old_count = len(existing_chars)
    max_id, existing_ids, existing_names = build_existing_index(existing_chars)
    print(f"[INFO] 既存キャラクター数: {old_count}名 (最大ID: {max_id}, 重複判定インデックス: {len(existing_names)}語)")

    # 候補取得
    if args.dry_run and args.offline_sample:
        candidates = [
            {
                "englishName": "Ethelred the Ever-Ready",
                "richness": 8,
                "wiki": "https://harrypotter.fandom.com/wiki/Ethelred_the_Ever-Ready",
                "attributes": {"name": "Ethelred the Ever-Ready", "species": "Human", "gender": "Male"},
            }
        ]
        print(f"[DRY-RUN] オフラインサンプル候補を使用: {len(candidates)}件")
    else:
        pool_size = max_add * 3
        print(f"[INFO] PotterDB API から未登録候補を取得中（目標追加 {max_add} 名 / 候補プール最大 {pool_size} 名）...")
        candidates = fetch_unregistered_candidates(existing_names, max_candidates=pool_size)
        print(f"[INFO] 抽出された未登録候補: {len(candidates)}件")
        for c in candidates[:max_add * 2]:
            print(f"  - {c['englishName']} (richness={c['richness']}, wiki={c['wiki']})")

    if not candidates:
        print("[INFO] 追加可能な未登録キャラクター候補が0件のため、ファイルを変更せず終了します。")
        return 0

    added_records: list[tuple[dict[str, Any], list[str]]] = []
    next_id = max_id + 1

    if args.dry_run:
        # APIを呼ばずにダミー検証データでバリデーション＆HTML置換シミュレーションを実施
        print("[DRY-RUN] Gemini API 呼び出しをスキップし、バリデーションとHTML置換シミュレーションを実行します。")
        sample_cand = candidates[0]
        simulated = {
            "id": next_id,
            "name": f"テスト検証用キャラ（{sample_cand['englishName']}）",
            "fullName": f"テスト検証用キャラ（{sample_cand['englishName']}）",
            "englishName": sample_cand["englishName"],
            "affiliation": "英国魔法界",
            "gender": "不明",
            "species": "人間",
            "blood": "不明",
            "status": "不明",
            "birthday": "不明",
            "patronus": "作中描写なし",
            "wand": "作中描写なし",
            "family": "不明",
            "personality": "ドライラン検証用のサンプル性格テキストです。既存のバリデーション基準を満たす長さを持っています。",
            "episodes": "ドライラン検証用のサンプルエピソードです。ファイルへの書き込みは一切行われません。",
            "profile": "ドライラン検証用のサンプルプロフィールです。抽出・重複判定・JSON再埋め込みの安全性を確認します。",
            "bookTrivia": "ドライラン検証用の原作トリビアです。",
            "actors": "未登場",
            "movieTrivia": "ドライラン検証用の映画トリビアです。",
            "firstAppearance": "『ハリー・ポッターと賢者の石』",
        }
        errs = validate_character(simulated, existing_ids, existing_names)
        if errs:
            print(f"[ERROR] ドライラン検証でエラー: {errs}")
            return 1
        test_list = existing_chars + [simulated]
        test_html = replace_initial_database_safely(original_html, test_list, old_count)
        html_errs = validate_resulting_html(original_html, test_html, len(test_list))
        if html_errs:
            print(f"[ERROR] HTML置換シミュレーションでエラー: {html_errs}")
            return 1
        print(f"[DRY-RUN OK] 抽出・重複チェック・バリデーション・HTML置換シミュレーション（{old_count} -> {len(test_list)}名）が正常完了しました。")
        return 0

    # 本番実行: Gemini API で1件ずつ生成＆厳格検証
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[ERROR] 環境変数 GEMINI_API_KEY が設定されていません。", file=sys.stderr)
        return 1

    api_error_count = 0
    for cand in candidates:
        if len(added_records) >= max_add:
            break
        en_name = cand["englishName"]
        print(f"[INFO] Gemini API で生成中: {en_name} (id={next_id}, model={args.model}) ...")
        try:
            char_obj, sources = generate_character_with_gemini(
                candidate=cand,
                next_id=next_id,
                api_key=api_key,
                model_name=args.model,
            )
        except Exception as exc:
            api_error_count += 1
            print(f"[WARN] {en_name} の生成に失敗したためスキップします: {exc}", file=sys.stderr)
            continue

        char_obj = sanitize_character_defaults(char_obj)
        errs = validate_character(char_obj, existing_ids, existing_names)
        if errs:
            print(f"[WARN] {en_name} はバリデーション不合格のためスキップします: {errs}", file=sys.stderr)
            continue

        # 合格したレコードをインデックスへ反映
        existing_ids.add(char_obj["id"])
        for f in ("name", "fullName", "englishName"):
            norm = normalize_name(char_obj[f])
            if norm:
                existing_names.add(norm)
        added_records.append((char_obj, sources))
        print(f"[OK] 追加確定: No.{char_obj['id']} {char_obj['name']} ({char_obj['englishName']}) / 出典 {len(sources)}件")
        next_id += 1
        time.sleep(5)

    if not added_records:
        if api_error_count == len(candidates):
            print("[ERROR] すべての候補で Gemini API 呼び出しが失敗しました。APIキーやモデル名を確認してください。", file=sys.stderr)
            return 1
        print("[INFO] バリデーションを通過した追加キャラクターが0件のため、ファイルを変更せず正常終了します。")
        return 0

    updated_chars = existing_chars + [rec[0] for rec in added_records]
    updated_html = replace_initial_database_safely(original_html, updated_chars, old_count)

    html_errs = validate_resulting_html(original_html, updated_html, len(updated_chars))
    if html_errs:
        print(f"[ERROR] 置換後HTMLの最終検証に失敗したため保存を中止しました: {html_errs}", file=sys.stderr)
        return 1

    # 安全に保存（UTF-8 BOMなし）
    args.html.write_text(updated_html, encoding="utf-8")
    write_added_summary(args.summary, added_records, old_count, len(updated_chars))
    print(f"[SUCCESS] {args.html} を更新しました（{old_count}名 -> {len(updated_chars)}名）。サマリー: {args.summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
