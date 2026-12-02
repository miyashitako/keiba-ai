"""
netkeiba スクレイピングモジュール
出走表：race.netkeiba.com/race/shutuba_past.html（出走前データ）
過去走：db.netkeiba.com/horse/result/{horse_id}/
"""

# バージョン識別用（お手元のファイルが最新か確認する用途）
__version__ = "2.5-age_num_field"

import requests
import datetime
from bs4 import BeautifulSoup
import re
import time
from dataclasses import dataclass, field
from typing import Optional

try:  # v1.9追加：結果ページの追加項目（年齢・後3F・調教師・馬体重など）。無くても既存機能は動く。
    from result_extras import build_col_map as _build_extras_col_map, attach_extras as _attach_extras, DEFAULT_JRA as _EXTRAS_DEFAULT
except ImportError:  # pragma: no cover
    _build_extras_col_map = None
    _attach_extras = None
    _EXTRAS_DEFAULT = {}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://race.netkeiba.com/",
}


# ──────────────────────────────────────────────
# データクラス
# ──────────────────────────────────────────────

@dataclass
class RaceInfo:
    """当日レース情報"""
    race_id: str = ""
    race_name: str = ""
    venue: str = ""
    surface: str = ""
    distance: int = 0
    direction: str = ""
    track_cond: str = ""
    weather: str = ""
    race_class: str = ""
    race_date: str = ""
    is_age_limited: bool = False    # 馬齢限定戦フラグ（v1.0追加）
    is_classic_distance: bool = False  # 秋華賞・菊花賞等の長距離フラグ（v1.0追加）
    is_female_only: bool = False    # 牝馬限定戦フラグ（v1.1追加）
    weight_type: str = ""           # "ハンデ" / "別定" / "定量" / "" （v1.5追加）


@dataclass
class PastRace:
    """過去走1レース分"""
    date: str = ""
    venue: str = ""
    race_class: str = ""
    distance: int = 0
    surface: str = ""
    condition: str = ""
    finish: int = 0
    time_sec: float = 0.0
    margin: float = 0.0      # 直前馬との着差（秒）
    winner_time_sec: float = 0.0  # 1着馬タイム（v0.8追加）
    last3f: float = 0.0
    weight_carried: float = 55.0
    jockey: str = ""
    is_local: bool = False   # 地方競馬場の走（v0.9追加）
    field_size: int = 0       # 出走頭数（v1.1追加）
    corner_pos: str = ""      # コーナー通過順位（v1.1追加）例："10-9", "3-3-4-4"
    race_day: int = 0         # 開催日次（v1.1追加）例：3東京2→2、開幕週判定用
    is_female_only: bool = False  # 牝馬限定戦フラグ（v1.1追加）


@dataclass
class Horse:
    """出走馬1頭分"""
    horse_id: str = ""
    name: str = ""
    frame: int = 0
    number: int = 0
    jockey: str = ""
    weight_carried: float = 55.0
    past_races: list = field(default_factory=list)
    sex: str = ""   # 性別：牡/牝/騸（v1.1追加）
    age_num: "int | None" = None   # 年齢（性齢の数字。NARの2歳限定戦の判定に使う。scraper_nar v3.42／scraper v2.5追加）


# ──────────────────────────────────────────────
# ユーティリティ
# ──────────────────────────────────────────────

def time_to_sec(time_str: str) -> float:
    """'1:34.5' → 94.5 / '34.5' → 34.5"""
    time_str = str(time_str).strip()
    if not time_str or time_str in ("---", ""):
        return 0.0
    try:
        if ":" in time_str:
            parts = time_str.split(":")
            return int(parts[0]) * 60 + float(parts[1])
        return float(time_str)
    except Exception:
        return 0.0


def margin_to_sec(margin_str: str) -> float:
    """
    着差文字列 → 秒（float）
    netkeibaのdb_h_race_resultsの着差欄は秒差で記録されているが、
    馬身表記（ハナ/アタマ/クビ/1/2など）が混在する。
    馬身表記は1馬身≒0.2秒として秒に変換する。
    """
    margin_str = str(margin_str).strip()
    if not margin_str or margin_str in ("---", "同", "0", ""):
        return 0.0
    # 馬身表記 → 秒換算（1馬身 ≒ 0.2秒）
    mapping = {
        "ハナ": 0.05, "アタマ": 0.1, "クビ": 0.15,
        "1/4": 0.1, "1/2": 0.2, "3/4": 0.3,
        "1": 0.2, "2": 0.4, "3": 0.6,
    }
    if margin_str in mapping:
        return mapping[margin_str]
    # 「1.1/2」のような複合表記（馬身数）
    m = re.match(r"(\d+)\.(\d+)/(\d+)", margin_str)
    if m:
        lengths = int(m.group(1)) + int(m.group(2)) / int(m.group(3))
        return round(lengths * 0.2, 3)
    # 「1/2」のような分数馬身
    m = re.match(r"^(\d+)/(\d+)$", margin_str)
    if m:
        lengths = int(m.group(1)) / int(m.group(2))
        return round(lengths * 0.2, 3)
    # 数値のみ → 秒差としてそのまま使用（例: "1.1", "0.3"）
    try:
        return float(margin_str)
    except Exception:
        return 0.0

# 後方互換エイリアス（手動入力モード用）
def margin_to_lengths(margin_str: str) -> float:
    """後方互換：margin_to_sec()のエイリアス（手動入力から呼ばれる場合用）"""
    return margin_to_sec(margin_str)


def extract_race_id(url: str) -> Optional[str]:
    m = re.search(r"race_id=(\d+)", url)
    return m.group(1) if m else None


def extract_horse_id(href: str) -> Optional[str]:
    m = re.search(r"/horse/(\d+)", href)
    return m.group(1) if m else None


# ──────────────────────────────────────────────
# ハンデ重賞の既知リスト（v1.5追加）
# RaceData02の「ハンデ」テキスト検出が難しい重賞をリスト化。
# RaceData02またはrace_nameで検出できた場合は上書きされるため、
# このリストは「検出できなかった場合の保険」として機能する。
# ※ 別定・定量重賞はこのリストに含めない（重要なのはハンデ戦のみ）
# ──────────────────────────────────────────────
KNOWN_HANDICAP_RACES: set[str] = {
    # G2
    "目黒記念",
    "函館記念",
    "小倉記念",
    "新潟記念",
    "アルゼンチン共和国杯",
    # G3
    "中山金杯",
    "京都金杯",
    "小倉大賞典",
    "中日新聞杯",
    "福島記念",
    "ターコイズS",
    "ターコイズステークス",
    "CBC賞",
    "北九州記念",
    "巴賞",
    "カシオペアS",
    "カシオペアステークス",
    "ディセンバーS",
    "ディセンバーステークス",
    "ニューイヤーS",
    "ニューイヤーステークス",
    "東京ハイジャンプ",        # 障害G2
    "中山グランドジャンプ",    # 障害G1（ハンデ）
    "阪神スプリングジャンプ",  # 障害G2
    "小倉サマージャンプ",      # 障害G3
    "新潟ジャンプS",
    "中山ジャンプS",
    "福島ジャンプS",
}


# ──────────────────────────────────────────────
# レース情報取得
# ──────────────────────────────────────────────

def _parse_race_info_from_soup(soup: "BeautifulSoup", race_id: str) -> RaceInfo:
    """
    レース情報ページ（shutuba_past.html / result.html いずれも）共通のパース処理。

    v1.6追加：JRA側にもバックテスト（事後検証）機能を追加するにあたり、
    fetch_race_info（出走前ページ用）から共通ロジックを切り出したもの。
    result.html（確定結果ページ）でも RaceData01/RaceData02/h1.RaceName の
    構造は shutuba_past.html と同じであることを前提にしている
    （NAR側のfetch_race_result_narと同じ前提。両ページとも同一テンプレート
    を使っていることをこれまでの実データ確認で把握しているが、result.html
    側で万一構造が異なる場合は個別に調整すること）。
    """
    info = RaceInfo(race_id=race_id or "")

    # ── レース名
    race_name_el = soup.find("h1", class_="RaceName")
    if race_name_el:
        info.race_name = race_name_el.get_text(strip=True)

    # ── RaceData01: 距離・芝ダ・馬場状態・天候
    data01 = soup.find("div", class_="RaceData01")
    if data01:
        text01 = data01.get_text(strip=True)

        # 芝ダ・距離（例: 芝1600m / ダ1700m）
        m = re.search(r"([芝ダ])(\d+)m", text01)
        if m:
            info.surface  = m.group(1)
            info.distance = int(m.group(2))

        # 回り（左・右）
        m = re.search(r"\(([左右])", text01)
        if m:
            info.direction = m.group(1)

        # 天候
        m = re.search(r"天候:(\S+?)(?:/|$)", text01)
        if m:
            info.weather = m.group(1).strip()

        # 馬場状態
        m = re.search(r"馬場:(\S+?)(?:/|$|\s)", text01)
        if m:
            info.track_cond = m.group(1).strip()

    # ── RaceData02: 競馬場・クラス
    data02 = soup.find("div", class_="RaceData02")
    if data02:
        text02 = data02.get_text(strip=True)

        # クラス（2勝クラス・G1 等）
        # RaceData02は全角数字で「２勝クラス」と入ることがあるため
        # 全角→半角に正規化してからマッチする
        import unicodedata
        text02_norm = unicodedata.normalize("NFKC", text02)
        # 障害クラスは平地より先に判定（"未勝利"が混在するため）
        hurdle_cls = None
        if "障" in text02_norm:
            if "JGI" in text02_norm and "JGII" not in text02_norm and "JGIII" not in text02_norm:
                hurdle_cls = "障害J・G1"
            elif "JGII" in text02_norm and "JGIII" not in text02_norm:
                hurdle_cls = "障害J・G2"
            elif "JGIII" in text02_norm:
                hurdle_cls = "障害J・G3"
            elif "未勝利" in text02_norm:
                hurdle_cls = "障害未勝利"
            else:
                hurdle_cls = "障害OP"
        if hurdle_cls:
            info.race_class = hurdle_cls
        else:
            for cls in ["G1", "G2", "G3", "Jpn1", "Jpn2", "Jpn3",
                        "OP", "オープン", "3勝クラス",
                        "2勝クラス", "1勝クラス", "未勝利", "新馬"]:
                if cls in text02_norm:
                    info.race_class = cls
                    break

    # ── title タグから競馬場・日付を取得
    title_el = soup.find("title")
    if title_el:
        title_text = title_el.get_text(strip=True)

        # 日付（例: 2025年10月12日）
        m = re.search(r"(\d{4}年\d{1,2}月\d{1,2}日)", title_text)
        if m:
            info.race_date = m.group(1)

        # 競馬場（例: 東京9R → 東京）
        venues = ["東京", "中山", "阪神", "京都", "中京", "小倉",
                  "新潟", "福島", "札幌", "函館"]
        for v in venues:
            if v in title_text:
                info.venue = v
                break

    # ── 馬齢限定戦・クラシック距離の自動判定（v1.0追加）
    AGE_LIMITED_KEYWORDS = ["2歳", "3歳", "牝馬限定", "牡馬限定"]
    CLASSIC_RACE_NAMES = {
        "オークス", "桜花賞", "皐月賞", "日本ダービー", "菊花賞", "秋華賞",
        "阪神JF", "朝日杯FS", "ホープフルS", "NHKマイルC",
        "フローラS", "スプリングS", "弥生賞", "毎日杯",
        "フィリーズレビュー", "チューリップ賞", "青葉賞", "忘れな草賞",
        "セントライト記念", "神戸新聞杯",
    }
    CLASSIC_DISTANCE_RACES = {"秋華賞", "菊花賞", "神戸新聞杯", "セントライト記念"}

    combined_text = info.race_name + info.race_class
    for kw in AGE_LIMITED_KEYWORDS:
        if kw in combined_text:
            # 「3歳以上」「2歳以上」は混合戦なので馬齢限定ではない
            if kw in ("2歳", "3歳"):
                # kw直後に「以上」が続く場合は除外
                idx = combined_text.find(kw)
                while idx != -1:
                    after = combined_text[idx + len(kw):idx + len(kw) + 2]
                    if after != "以上":
                        info.is_age_limited = True
                        break
                    idx = combined_text.find(kw, idx + 1)
            else:
                info.is_age_limited = True
            break

    # 牝馬限定戦の判定（v1.1追加）
    FEMALE_ONLY_RACE_KEYWORDS = ["牝馬限定", "牝限定"]
    FEMALE_ONLY_RACE_NAMES = {
        "桜花賞", "オークス", "秋華賞", "阪神JF", "エリザベス女王杯",
        "ヴィクトリアマイル", "フィリーズレビュー", "チューリップ賞",
        "フローラS", "忘れな草賞", "紫苑S", "クイーンS",
        "阪神ジュベナイルフィリーズ", "府中牝馬S", "愛知杯",
        "マーメイドS", "福島牝馬S", "北九州短距離S",
    }
    if any(kw in combined_text for kw in FEMALE_ONLY_RACE_KEYWORDS):
        info.is_female_only = True
    # レース名に「牝馬」が含まれる場合も牝馬限定戦とみなす
    elif "牝馬" in info.race_name:
        info.is_female_only = True
    else:
        for name in FEMALE_ONLY_RACE_NAMES:
            if name in info.race_name:
                info.is_female_only = True
                break
    for name in CLASSIC_RACE_NAMES:
        if name in info.race_name:
            info.is_age_limited = True
            break
    for name in CLASSIC_DISTANCE_RACES:
        if name in info.race_name:
            info.is_classic_distance = True
            break

    # ── 斤量方式の判定（v1.5追加）
    # 優先順位：①RaceData02テキスト → ②race_nameのキーワード → ③既知ハンデ重賞リスト
    # 判定できなかった場合は "" のまま（不明扱い）
    _wt_text = ""
    if data02:
        _wt_text = unicodedata.normalize("NFKC", data02.get_text(strip=True))
    _wt_combined = _wt_text + info.race_name

    if "ハンデ" in _wt_combined or "ハンデキャップ" in _wt_combined:
        info.weight_type = "ハンデ"
    elif "別定" in _wt_combined:
        info.weight_type = "別定"
    elif "定量" in _wt_combined or "馬齢重量" in _wt_combined:
        info.weight_type = "定量"
    else:
        # 既知ハンデ重賞リストで保険判定
        for known in KNOWN_HANDICAP_RACES:
            if known in info.race_name:
                info.weight_type = "ハンデ"
                break

    return info


def fetch_race_info(race_url: str) -> RaceInfo:
    """
    shutuba_past.html からレース情報を取得する（出走前ページ）

    取得元:
    - RaceData01: '14:30発走 /芝1600m(左 A)\n/ 天候:曇/ 馬場:良'
    - RaceData02: '4回東京4日目サラ系３歳以上２勝クラス...'
    - title: '鷹巣山特別(2勝クラス) ... 2025年10月12日 東京9R'
    - h1.RaceName: 'レース名'
    """
    race_id = extract_race_id(race_url)
    info = RaceInfo(race_id=race_id or "")

    shutuba_url = f"https://race.netkeiba.com/race/shutuba_past.html?race_id={race_id}"
    try:
        res = requests.get(shutuba_url, headers=HEADERS, timeout=15)
        res.encoding = "EUC-JP"
    except Exception:
        return info

    if res.status_code != 200:
        return info

    # race.netkeiba.comはUTF-8（v1.1修正）
    html_text = res.content.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html_text, "html.parser")

    return _parse_race_info_from_soup(soup, race_id or "")


# ──────────────────────────────────────────────
# 出走表取得
# ──────────────────────────────────────────────

def fetch_shutuba(race_url: str) -> list[Horse]:
    """
    出走表を shutuba_past.html から取得する
    着順列がないため出走前データとして正しい
    """
    race_id = extract_race_id(race_url)
    if not race_id:
        raise ValueError(f"race_id をURLから取得できませんでした: {race_url}")

    shutuba_url = f"https://race.netkeiba.com/race/shutuba_past.html?race_id={race_id}"

    try:
        res = requests.get(shutuba_url, headers=HEADERS, timeout=15)
        res.encoding = "EUC-JP"
    except Exception as e:
        raise ConnectionError(f"出走表の取得に失敗しました: {e}")

    if res.status_code != 200:
        raise ConnectionError(f"HTTPエラー: {res.status_code}")

    # race.netkeiba.comはUTF-8（v1.1修正）
    html_text = res.content.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html_text, "html.parser")
    tables = soup.find_all("table")
    if not tables:
        raise ValueError("テーブルが見つかりませんでした。")

    table = tables[0]  # Shutuba_Table
    rows = table.find_all("tr")[1:]

    horses = []
    for row in rows:
        cols = row.find_all("td")
        if len(cols) < 4:
            continue

        horse = Horse()

        # 枠番（列0）
        try:
            horse.frame = int(cols[0].get_text(strip=True))
        except Exception:
            pass

        # 馬番（列1）
        try:
            horse.number = int(cols[1].get_text(strip=True))
        except Exception:
            pass

        # 馬名・horse_id（列3のリンク）
        name_cell = cols[3]
        horse_link = name_cell.find("a", href=re.compile(r"/horse/\d+"))
        if horse_link:
            horse.horse_id = extract_horse_id(horse_link["href"]) or ""
            horse.name = horse_link.get_text(strip=True)
        else:
            horse.name = name_cell.get_text(strip=True)[:10]

        if not horse.name:
            continue

        # 騎手・斤量・性別（列4）
        # 列4の形式: "牡5鹿岩田望58.0" → 先頭1文字が性別
        jockey_cell_text = cols[4].get_text(strip=True)
        # ── 診断ログ用：列4の生テキストを記録（エラー調査用）
        _col4_raw = repr(jockey_cell_text)  # 不可視文字も見えるようにrepr
        horse._col4_raw = _col4_raw         # Horseオブジェクトに付与（後でデバッグパネルに使用）
        # 性別判定：牡/牝/セ（騸馬、netkeibaはカタカナ表記）
        if jockey_cell_text:
            if jockey_cell_text[0] in ("牡", "牝"):
                horse.sex = jockey_cell_text[0]
            elif jockey_cell_text[0] in ("セ", "騸"):
                horse.sex = "セ"
            else:
                # 先頭が性別文字でない場合：HTML構造変化の可能性
                # 空白・記号・数字などが入っていたらログに残す
                horse.sex = ""
                horse._sex_parse_warning = (
                    f"列4先頭が性別文字でない: {_col4_raw[:40]}"
                )

        # 斤量（末尾の数値）
        wc_match = re.search(r"(\d{2,3}(?:\.\d)?)\s*$", jockey_cell_text)
        if wc_match:
            try:
                val = float(wc_match.group(1))
                if 48.0 <= val <= 60.0:
                    horse.weight_carried = val
            except Exception:
                pass

        # 騎手（jockeyリンク優先）
        jockey_link = cols[4].find("a", href=re.compile(r"/jockey/"))
        if jockey_link:
            horse.jockey = jockey_link.get_text(strip=True)
        else:
            jockey_match = re.search(r"([^\d]{2,6})\d{2,3}(?:\.\d)?$", jockey_cell_text)
            if jockey_match:
                horse.jockey = jockey_match.group(1).strip()

        horses.append(horse)

    if all(h.number == 0 for h in horses):
        for i, h in enumerate(horses, 1):
            h.number = i

    return horses


# ──────────────────────────────────────────────
# 各馬過去走取得
# ──────────────────────────────────────────────

def _decode_html(content: bytes) -> str:
    """HTMLのバイト列を文字コード自動判定で文字列にする（v2.3）。
    db.netkeiba.com は以前EUC-JP、現在はUTF-8で返す。厳密なUTF-8として読めればUTF-8、
    読めなければEUC-JP（cp51932相当）にフォールバックする。"""
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("euc-jp", errors="replace")


def fetch_past_races(horse_id: str, limit: "int | None" = 5) -> list[PastRace]:
    """
    馬の過去走データを取得する（最大limit走）
    URL: https://db.netkeiba.com/horse/result/{horse_id}/
    テーブル: db_h_race_results

    v1.8：limit=None を指定すると打ち切りをせず、そのページに表示されて
    いる全走を取得する（過去日付バックテスト・バッチスクリプト用）。
    db.netkeiba.comの馬個別ページは通常その馬の生涯成績を1ページに
    まとめて表示しているため（競走馬の出走数は数十走程度に収まることが
    ほとんど）、ページネーションなしで全走を取得できる想定。極端に出走数が
    多い馬（100走超級のベテラン等）ではこの前提が崩れる可能性があり未検証。

    確定列定義:
    00:日付 01:開催 04:レース名 11:着順 12:騎手 13:斤量
    14:距離 16:馬場 18:タイム 19:着差 27:上り
    """
    url = f"https://db.netkeiba.com/horse/result/{horse_id}/"

    try:
        res = requests.get(url, headers=HEADERS, timeout=15)
    except Exception as e:
        raise ConnectionError(f"馬情報の取得に失敗しました ({horse_id}): {e}")

    # v2.2：アクセス制限（400/403/429/503等）を「過去走なし」と区別する。
    #   以前は空リストで黙らせていたため、制限中は全馬が「過去走0件」に見えていた。
    #   404（存在しない馬ID）だけは従来どおり空リスト。
    if res.status_code == 404:
        return []
    if res.status_code != 200:
        raise ConnectionError(f"HTTP {res.status_code}（アクセス制限の可能性）: {horse_id}")

    html_text = _decode_html(res.content)
    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table", class_="db_h_race_results")
    if table is None:
        # 200なのに表が無い：初出走馬の可能性もあるが、ブロック画面・構造変更の疑いもある。
        _t = soup.find("title")
        print(f"[WARN] 過去走の表が見つかりません ({horse_id}) "
              f"title={_t.get_text(strip=True)[:40] if _t else None!r} size={len(res.content)}")
        return []

    past_races = []
    rows = table.find_all("tr")[1:]

    for row in rows:
        cols = row.find_all("td")
        if len(cols) < 20:
            continue

        def get(idx, default=""):
            if 0 <= idx < len(cols):
                return cols[idx].get_text(strip=True)
            return default

        pr = PastRace()
        try:
            pr.date = get(0)

            # レース名（列4）＋グレードアイコン（spanタグ）を組み合わせてrace_classを構築
            # netkeibaはグレードを<span class="Icon_GradeType1">G1</span>等で付与している
            race_name_cell = cols[4] if len(cols) > 4 else None
            grade_text = ""
            if race_name_cell:
                for span in race_name_cell.find_all("span"):
                    cls_attr = span.get("class", [])
                    span_text = span.get_text(strip=True)
                    # Icon_GradeType系のスパンからグレードを取得
                    if any("GradeType" in c for c in cls_attr):
                        grade_text = span_text
                        break
                    # テキストがG1/G2/G3/Jpn系なら採用
                    if re.match(r"^(G[123]|Jpn[123]|OP|L)$", span_text):
                        grade_text = span_text
                        break
            # race_name_textはspanを除去したテキストを使う（v1.2修正）
            # get(4)はspanテキストが連結されるため「2歳未勝利G1」等になってしまう
            if race_name_cell:
                import copy as _copy
                _cell_copy = _copy.copy(race_name_cell)
                for _s in _cell_copy.find_all("span"):
                    _s.decompose()
                race_name_text = _cell_copy.get_text(strip=True)
            else:
                race_name_text = get(4)
            # グレードが取れた場合：「レース名(グレード)」形式で保存
            # → _detect_grade_keyがレース名からも正確なグレードを判定できる
            if grade_text:
                pr.race_class = f"{race_name_text}({grade_text})"
            else:
                # レース名からグレードを推定（"G2"等の文字が含まれる場合）
                import unicodedata as _ud
                name_norm = _ud.normalize("NFKC", race_name_text)
                grade_match = re.search(r"(G[123]|Jpn[123])", name_norm)
                if grade_match:
                    pr.race_class = grade_match.group(1)
                else:
                    pr.race_class = race_name_text

            finish_str = get(11)
            nums = re.findall(r"\d+", finish_str)
            pr.finish = int(nums[0]) if nums else 0

            # 出走頭数（列6）v1.1追加
            field_str = get(6)
            field_nums = re.findall(r"\d+", field_str)
            pr.field_size = int(field_nums[0]) if field_nums else 0

            # 牝馬限定戦フラグ（v1.1追加 / v1.2修正：漏れレース名追加）
            # キーワード方式（「牝」等の文字を含む）＋著名牝馬限定レース名セット
            rc_for_female = pr.race_class
            FEMALE_ONLY_KEYWORDS = ["牝", "フィリーズ", "オークス", "エリザベス女王杯",
                                    "ヴィクトリアマイル", "阪神ジュベナイルフィリーズ",
                                    "桜花賞", "秋華賞", "チューリップ賞"]
            # キーワードでは拾えない牝馬限定レース名を別途チェック
            FEMALE_ONLY_RACE_NAMES_PAST = {
                "エルフィンS", "アルテミスS", "フラワーC", "クイーンC", "フィリーズレビュー", "アネモネS",
                "スイートピーS", "フローラS", "忘れな草賞", "マーメイドS",
                "クイーンS", "紫苑S", "府中牝馬S", "ローズS", "愛知杯",
                "福島牝馬S", "北九州短距離S", "阪神JF",
            }
            pr.is_female_only = (
                any(kw in rc_for_female for kw in FEMALE_ONLY_KEYWORDS)
                or any(name in rc_for_female for name in FEMALE_ONLY_RACE_NAMES_PAST)
            )

            # コーナー通過順位（列25）v1.1追加
            pr.corner_pos = get(25) if len(cols) > 25 else ""

            # 開催日次（列3）v1.1追加 例："3東京2" → 列01, 列03="8"
            # 列01="3東京2"の末尾数字が開催日次
            kaisan_str = get(1)   # 例："3東京2"
            day_m = re.search(r"(\d+)$", kaisan_str)
            pr.race_day = int(day_m.group(1)) if day_m else 0

            pr.jockey = get(12)

            try:
                pr.weight_carried = float(get(13, "55"))
            except Exception:
                pr.weight_carried = 55.0

            # 距離・芝ダ（例: 芝1600 / ダ1700 / 障2750）
            course_str = get(14)
            m = re.search(r"([芝ダ障])(\d+)", course_str)
            if m:
                surf = m.group(1)
                pr.surface  = "障" if surf == "障" else surf
                pr.distance = int(m.group(2))

            # 競馬場（開催欄から抽出）・is_local判定（v0.9追加）
            venue_str = get(1)
            JRA_VENUES   = ["東京", "中山", "阪神", "京都", "中京", "小倉",
                            "新潟", "福島", "札幌", "函館"]
            LOCAL_VENUES = ["門別", "盛岡", "水沢", "金沢", "笠松", "名古屋",
                            "園田", "姫路", "高知", "佐賀", "荒尾", "川崎",
                            "船橋", "大井", "浦和", "帯広"]
            for v in JRA_VENUES:
                if v in venue_str:
                    pr.venue = v
                    pr.is_local = False
                    break
            else:
                for v in LOCAL_VENUES:
                    if v in venue_str:
                        pr.venue = v
                        pr.is_local = True
                        break

            pr.condition = get(16)
            pr.time_sec  = time_to_sec(get(18))
            pr.margin    = margin_to_sec(get(19))

            # 1着タイムの推定（v0.9修正）
            # 旧v0.8では「列20にタイム差（1着との差）が入っている場合がある」
            # という前提で列20の値を time_diff として読んでいたが、実際には
            # 列20は「タイム指数」（netkeiba独自の速度指数で、着差とは無関係の
            # 別指標）であることが判明した（中京4R・エアアルチーナの実データで
            # 発覚：着差1.6秒の走行で列20の値が「83」となっており、これが
            # そのままtime_diffとして winner_time_sec の計算に使われた結果、
            # 大差負けペナルティが「83.0秒」という桁違いの値になっていた）。
            # margin_to_sec()の返り値は馬身表記も含めて常に秒単位に変換済み
            # （コメント参照）のため、素直に time_sec - margin で1着タイムを
            # 逆算する方が信頼できる。旧フォールバック分岐の「margin×0.1」も、
            # marginが既に秒単位である前提と矛盾する二重の単位バグだったため
            # 合わせて廃止する。
            if pr.finish == 1:
                pr.winner_time_sec = pr.time_sec
            elif pr.margin > 0 and pr.time_sec > 0:
                pr.winner_time_sec = round(pr.time_sec - pr.margin, 3)

            try:
                pr.last3f = float(get(27, "0"))
            except Exception:
                pr.last3f = 0.0

        except Exception:
            pass

        # time_sec=0（タイム未取得）でも着順・頭数が取れていれば取り込む（v1.1）
        # 海外レースはタイムが取れないケースが多いが、着順・着差でペナルティ評価できる
        if pr.distance > 0 and pr.finish > 0:
            past_races.append(pr)

        if limit is not None and len(past_races) >= limit:
            break

    return past_races


def filter_past_races_before(past_races: list, cutoff_date: str) -> list:
    """
    過去走リストを「cutoff_date（"YYYY/MM/DD"形式）より前」だけに絞り込み、
    新しい順（降順）に並べ替えて返す（v1.8追加：過去日付バックテスト用）。

    netkeibaの日付表記（"2026/07/12"のようにゼロ埋め）は文字列比較が
    そのまま日付比較として機能するため、datetimeへの変換は行わない
    （他の日付フィルタ箇所と表記を合わせるため）。

    fetch_past_races(horse_id, limit=None)で取得した「生涯全走」に対して
    使うことを想定している。同日付の走（対象レースそのもの）も除外する
    （厳密な「より前」判定のため <= ではなく < を使う）。
    """
    if not cutoff_date:
        return past_races
    filtered = [pr for pr in past_races if pr.date and pr.date < cutoff_date]
    filtered.sort(key=lambda pr: pr.date, reverse=True)
    return filtered


# ──────────────────────────────────────────────
# 全出走馬の過去走をまとめて取得
# ──────────────────────────────────────────────

def _attach_shutuba_extras_safe(horses, race_url: str, system: str = "JRA") -> int:
    """出馬表（結果ページ）から年齢・調教師を各Horseに付ける（v2.4）。失敗しても予想は止めない。"""
    try:
        from extras_adjust import attach_shutuba_extras
        n = attach_shutuba_extras(horses, race_url, system)
        print(f"[INFO] 出馬表の追加項目（年齢・調教師）：{n}/{len(horses)}頭")
        return n
    except Exception as e:
        print(f"[WARN] 出馬表の追加項目の取り込みに失敗（補正なしで続行）: {e}")
        return 0


def fetch_all_horses(race_url: str, past_limit: int = 10) -> tuple[RaceInfo, list[Horse]]:
    """
    レース情報取得 → 出走表取得 → 各馬の過去走取得 をまとめて実行
    戻り値: (RaceInfo, [Horse, ...])
    """
    race_info = fetch_race_info(race_url)
    horses    = fetch_shutuba(race_url)

    fail_streak = 0
    for horse in horses:
        if horse.horse_id:
            try:
                horse.past_races = fetch_past_races(horse.horse_id, limit=past_limit)
                fail_streak = 0
            except Exception as e:
                horse.past_races = []
                fail_streak += 1
                print(f"[WARN] {horse.name} の過去走取得失敗: {e}")
                if fail_streak >= 3:   # v2.2：制限中に全馬「過去走0件」で予想が出るのを防ぐ
                    raise ConnectionError(
                        "馬の過去走を連続して取得できませんでした（netkeibaのアクセス制限の可能性）。"
                        f"時間を置いて再実行してください。最後のエラー: {e}")
            time.sleep(1.0)

    _attach_shutuba_extras_safe(horses, race_url, "JRA")   # v2.4：年齢・騎手・調教師の補正用
    return race_info, horses


# ──────────────────────────────────────────────
# 事後検証（バックテスト）用：確定結果ページから取得（v1.6追加）
# ──────────────────────────────────────────────
#
# NAR側（scraper_nar.fetch_race_result_nar / fetch_all_horses_nar_backtest）と
# 同じ設計をJRAに移植したもの。
#
# ★列構成は未検証★：NAR側で実データ確認済みだった
#   0:着順 1:枠 2:馬番 3:馬名 4:性齢 5:斤量 6:騎手 7:タイム 8:着差
#   9:人気 10:単勝オッズ 11:後3F 12:厩舎 13:馬体重(増減)
# という並びを、同じnetkeibaのテンプレート系列であることを前提に
# JRA側（race.netkeiba.com/race/result.html）にもそのまま適用している。
# JRAのresult.htmlで実際にこの並びと一致するかはまだ実データで確認できて
# いないため、初回使用時は必ず取得結果を1レース分ざっと目視確認し、
# 着順・馬番・馬名・人気などがズレていないかチェックすること。
# ズレていた場合は cols[n] のインデックスをここで調整する。

def fetch_race_result(race_id: str) -> tuple[RaceInfo, list[Horse]]:
    """
    race.netkeiba.com/race/result.html から確定結果を取得する（事後検証用）。

    レース終了後はshutuba_past.html（出走前ページ）の出走表テーブルが
    使えなくなる（もしくは内容が確定前のまま）ケースがあるため、
    「日をまたいで同じレースを検証したい」場合はこちらを使う。

    Returns
    -------
    (RaceInfo, list[Horse])
        Horseオブジェクトには実際の着順・タイム・人気を
        actual_finish / actual_time_str / actual_margin_str / actual_popularity
        として追加する（dataclassの標準フィールドではなく、setattrで動的に付与）。
    """
    result_url = f"https://race.netkeiba.com/race/result.html?race_id={race_id}"

    try:
        res = requests.get(result_url, headers=HEADERS, timeout=15)
    except Exception as e:
        raise ConnectionError(f"確定結果の取得に失敗しました: {e}")
    if res.status_code != 200:
        raise ConnectionError(f"HTTPエラー: {res.status_code}")

    html_text = res.content.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html_text, "html.parser")

    race_info = _parse_race_info_from_soup(soup, race_id)

    tables = soup.find_all("table")
    if not tables:
        raise ValueError("結果テーブルが見つかりませんでした。")
    table = tables[0]
    rows = table.find_all("tr")[1:]
    _extras_map = _build_extras_col_map(table, _EXTRAS_DEFAULT) if _build_extras_col_map else None

    horses: list[Horse] = []
    for row in rows:
        cols = row.find_all("td")
        if len(cols) < 9:
            continue

        h = Horse()
        actual_finish_text = cols[0].get_text(strip=True)
        try:
            actual_finish = int(actual_finish_text)
        except Exception:
            actual_finish = 0   # 失格・中止等（"取消""除外""中止"等の文字列）

        try:
            h.frame = int(cols[1].get_text(strip=True))
        except Exception:
            pass
        try:
            h.number = int(cols[2].get_text(strip=True))
        except Exception:
            pass

        name_cell = cols[3]
        horse_link = name_cell.find("a", href=re.compile(r"/horse/\d+"))
        if horse_link:
            h.horse_id = extract_horse_id(horse_link["href"]) or ""
            h.name = horse_link.get_text(strip=True)
        else:
            h.name = name_cell.get_text(strip=True)[:10]
        if not h.name:
            continue

        sex_age_text = cols[4].get_text(strip=True)
        if sex_age_text:
            if sex_age_text[0] in ("牡", "牝"):
                h.sex = sex_age_text[0]
            elif sex_age_text[0] in ("セ", "騸"):
                h.sex = "セ"

        try:
            val = float(cols[5].get_text(strip=True))
            if 40.0 <= val <= 65.0:
                h.weight_carried = val
        except Exception:
            pass

        jockey_link = cols[6].find("a", href=re.compile(r"/jockey/"))
        h.jockey = jockey_link.get_text(strip=True) if jockey_link else cols[6].get_text(strip=True)

        # 実績値（Horseの標準フィールドにはないため動的付与）
        h.actual_finish = actual_finish
        h.actual_time_str = cols[7].get_text(strip=True) if len(cols) > 7 else ""
        h.actual_margin_str = cols[8].get_text(strip=True) if len(cols) > 8 else ""
        h.actual_popularity = cols[9].get_text(strip=True) if len(cols) > 9 else ""
        h.actual_odds = cols[10].get_text(strip=True) if len(cols) > 10 else ""
        if _attach_extras and _extras_map is not None:
            _attach_extras(h, cols, _extras_map)   # v1.9追加：追加項目（失敗しても既存処理に影響しない）

        horses.append(h)

    return race_info, horses


def fetch_all_horses_backtest(
    race_url: str,
    past_limit: int = 5,
    horse_cache: "dict | None" = None,
    sleep_sec: float = 1.0,
    use_cache: bool = True,
    attach_extras: bool = False,   # v2.4：Trueで出馬表（結果ページ）から年齢・調教師を付ける（アプリ用）
) -> tuple[RaceInfo, list[Horse]]:
    """
    レース終了後の事後検証用：確定結果ページから出走馬情報＋実際の着順を取得し、
    各馬の過去走も取得する（NAR側fetch_all_horses_nar_backtestと同じ設計）。

    v1.8：任意の過去日付を正しく検証できるよう改修。
    以前は「同じ日付の過去走だけ除外」という設計だったため、対象レースより
    後（未来）に走ったレースが過去走に混入するデータリークがあった
    （目先の1走しか正しく検証できない制約の原因だった）。
    今回からは fetch_past_races(horse_id, limit=None) で生涯全走を取得し、
    filter_past_races_before() で「対象レースの日付より前」だけに絞り込む
    ため、何ヶ月・何年前のレースでも正しく検証できる。

    horse_cache : {horse_id: 生涯全走list[PastRace]} の辞書を渡すと、
        同じ馬について複数レースをまたいで再取得しない（batch_backtest.py
        のような一括処理で、同じ馬が何度も出走している場合の重複リクエスト
        を防ぐ）。Noneの場合は毎回取得する（単発の答え合わせモード用）。

    race_url : "https://race.netkeiba.com/race/....?race_id=XXXX"形式の
        URLでも、12桁のrace_id文字列を直接渡してもどちらでもよい
        （v1.8追加：batch_backtest.pyはfetch_jra_race_ids_for_dateで
        得た素のrace_idをそのまま渡す）。

    use_cache : v2.0追加。Trueならローカルディスクキャッシュ
        （local_cache.py）を使う。同じ期間を何度も再検証する再キャリブレー
        ションのサイクルで、netkeibaへの再アクセス（1回あたり数時間）を
        省略できる。レース結果は確定後変化しない前提で無期限キャッシュ、
        馬の過去走は「キャッシュ取得日 >= 対象レース日」の場合のみ有効
        （それより後の対象日を検証する場合は自動的に再取得される）。
        Falseにすると従来通り常にネットワークから取得する（キャッシュの
        内容に疑いがある場合や、最新データを強制的に取り直したい場合用）。

        v2.1：local_cache.pyがデプロイ環境（Streamlit Cloud等）に存在
        しない場合、ImportErrorでクラッシュせず自動的にキャッシュなし
        （従来通り毎回ネットワーク取得）にフォールバックする。答え合わせ
        モードのような単発実行では、キャッシュ用の補助ファイルが1つ
        足りないだけで機能全体が止まるのは望ましくないため。
    """
    if use_cache:
        try:
            import local_cache
        except ImportError:
            print("[WARN] local_cache.pyが見つからないため、キャッシュなしで実行します"
                  "（機能自体には影響ありません。継続的に使う場合はlocal_cache.pyを"
                  "デプロイ環境に追加してください）。")
            use_cache = False

    if re.fullmatch(r"\d{8,}", race_url.strip()):
        race_id = race_url.strip()
    else:
        race_id = extract_race_id(race_url)
    if not race_id:
        raise ValueError(f"race_id をURLから取得できませんでした: {race_url}")

    race_info = None
    horses = None
    if use_cache:
        cached = local_cache.get_race_result(race_id)
        # 馬が0頭の「空の結果」はキャッシュとして使わない（取得時の一時的な空応答が
        # 恒久的に居座り、実際には開催があったレースが「出走頭数3頭未満」として
        # 飛ばされる事象が確認されたため）。非開催のレースは毎回取り直しになるが、
        # バッチの進捗ファイルで処理済みになるので実害は小さい。
        if cached is not None and cached[1]:
            race_info, horses = cached

    if race_info is None:
        race_info, horses = fetch_race_result(race_id)
        if use_cache and horses:   # 空の結果はキャッシュに保存しない
            local_cache.set_race_result(race_id, race_info, horses)

    # race_infoのrace_date（例："2026年8月14日"）を
    # fetch_past_races側の日付表記（例："2026/08/14"）に変換してフィルタに使う
    target_date_str = None
    m = re.match(r"(\d{4})年(\d{1,2})月(\d{1,2})日", race_info.race_date or "")
    if m:
        target_date_str = f"{int(m.group(1))}/{int(m.group(2)):02d}/{int(m.group(3)):02d}"

    for horse in horses:
        if not horse.horse_id:
            continue
        try:
            if horse_cache is not None and horse.horse_id in horse_cache:
                full_history = horse_cache[horse.horse_id]
            else:
                full_history = None
                if use_cache:
                    full_history = local_cache.get_horse_past_races(
                        horse.horse_id, min_valid_date=target_date_str
                    )
                # v2.3：キャッシュが空リストなら取りこぼしの疑いがあるので取り直す
                if not full_history:
                    full_history = None
                if full_history is None:
                    full_history = fetch_past_races(horse.horse_id, limit=None)
                    if use_cache and full_history:   # v2.2：空の履歴はキャッシュしない
                        local_cache.set_horse_past_races(horse.horse_id, full_history)
                    time.sleep(sleep_sec)   # 新規リクエスト時のみレート制限
                if horse_cache is not None:
                    horse_cache[horse.horse_id] = full_history

            if target_date_str:
                horse.past_races = filter_past_races_before(full_history, target_date_str)[:past_limit]
            else:
                horse.past_races = full_history[:past_limit]
        except Exception as e:
            horse.past_races = []
            print(f"[WARN] {horse.name} の過去走取得失敗: {e}")

    if attach_extras:
        _attach_shutuba_extras_safe(horses, race_url, "JRA")
    return race_info, horses


# ──────────────────────────────────────────────
# 開催日程の列挙（v1.8追加：日付範囲バッチ処理用）
# ──────────────────────────────────────────────

def fetch_jra_race_ids_for_date(date, debug: bool = True, max_retries: int = 3) -> list[str]:
    """
    指定日にJRAで開催された全レースのrace_idを取得する。
    db.netkeiba.com/race/list/YYYYMMDD/ を利用（v1.9修正）。

    JRAのrace_idは「年+競馬場コード+開催回+開催日次+レース番号」という
    構成で、開催回・開催日次は事前に分からないと機械的に組み立てられない
    （NARのように日付から直接計算できない）。そのため、この関数で
    まず当日の開催スケジュールページからrace_idを丸ごと抽出する。

    v1.9：当初はrace.netkeiba.com/top/race_list.html?kaisai_date=...を
    使っていたが、本番実行で「土日を含む10日連続で開催なし」という
    明らかにおかしい結果が出て調査した結果、このページは「本日の開催」
    をタブ切り替えで見せるためのJSウィジェットで、実際のレース一覧は
    ページ読み込み後にAjaxで取得される作りだったことが判明した
    （静的HTMLの中には`var ary_race_id = [];`という空配列の宣言と
    `onLoadTab()`というAjax呼び出し用の関数定義しか含まれておらず、
    `requests.get()`による静的取得ではデータ本体が一切取れない）。
    本ファイルの他の関数（fetch_past_races等）が既に問題なく使えている
    db.netkeiba.com（Ajax不要の静的ページ）側の日付別レース一覧
    （db.netkeiba.com/race/list/YYYYMMDD/）に切り替えた。このページは
    レースへのリンクがpath形式（/race/(12桁race_id)/）で埋め込まれている
    想定のため、抽出パターンもpath形式に変更している。

    v2.0：8ヶ月分の一括実行で、ある日付以降すべてステータス400が返る
    という症状が発生した（原因はbatch_backtest.py側の日付ループに
    sleepが無く、開催が無い平日が連続する期間で間隔なしの連続リクエスト
    になっていたことによるレート制限・ブロックの可能性が高い。
    batch_backtest.py側は修正済み）。ここでは万一まだブロックが残って
    いても自動で回復できるよう、200以外のステータスコードに対して
    指数バックオフ付きの再試行を追加した（max_retries回、2秒→4秒→8秒
    と間隔を広げる）。全て失敗した場合のみ空リストを返す（＝「開催
    なし」と区別がつかない状態で終わる点は変わらないため、再試行後も
    失敗した日は目視確認を推奨）。

    ★このサンドボックス環境からはnetkeibaへネットワーク到達できないため、
    実際のページ構造は未検証。db.netkeiba.com/race/list/の実際のHTML構造が
    想定と違う場合に備え、path形式（/race/(\\d{12})/）に加えて、念のため
    従来のquery形式（race_id=(\\d{12})）でも抽出を試みるフォールバックを
    残している。初回使用時は必ず件数（1日あたり多くても36レース程度）が
    妥当か目視確認すること。
    """
    if isinstance(date, datetime.date):
        date_str = f"{date.year:04d}{date.month:02d}{date.day:02d}"
    else:
        date_str = str(date).replace("-", "").replace("/", "")

    url = f"https://db.netkeiba.com/race/list/{date_str}/"
    res = None
    for attempt in range(max_retries + 1):
        try:
            res = requests.get(url, headers=HEADERS, timeout=15)
        except Exception as e:
            if attempt < max_retries:
                wait = 2 ** (attempt + 1)
                if debug:
                    print(f"    [DEBUG {date_str}] リクエスト例外（{e}）。"
                          f"{wait}秒後に再試行します（{attempt + 1}/{max_retries}）")
                time.sleep(wait)
                continue
            raise ConnectionError(f"開催日程の取得に失敗しました（{date_str}）: {e}")

        if res.status_code == 200:
            break
        if attempt < max_retries:
            wait = 2 ** (attempt + 1)
            if debug:
                print(f"    [DEBUG {date_str}] ステータス={res.status_code}。"
                      f"{wait}秒後に再試行します（{attempt + 1}/{max_retries}）")
            time.sleep(wait)

    if debug:
        print(f"    [DEBUG {date_str}] リクエストURL={url} / 最終到達URL={res.url} / "
              f"ステータス={res.status_code}")

    if res.status_code != 200:
        if debug:
            print(f"    [DEBUG {date_str}] ステータスコード={res.status_code}"
                  f"（{max_retries}回再試行しても200にならず。ブロック・"
                  f"リダイレクト・URL間違いの可能性）")
        return []

    # db.netkeiba.comはEUC-JP（fetch_past_races関数と同じ、このドメイン共通の規約）。
    # 従来utf-8決め打ちにしていたためデバッグ表示のtitleが文字化けしていた
    # （データ抽出自体はrace_id等が半角英数字のため実害はなかったが、
    # 目視確認しやすいよう修正）。
    html_text = _decode_html(res.content)

    if debug:
        title_m = re.search(r"<title>(.*?)</title>", html_text, re.DOTALL)
        title = title_m.group(1).strip() if title_m else "(titleタグ見つからず)"
        print(f"    [DEBUG {date_str}] 本文長={len(html_text)}文字 / <title>={title}")

    race_ids = sorted(set(re.findall(r"/race/(\d{12})/", html_text)))
    if not race_ids:
        # フォールバック：念のため従来のquery形式でも試す
        race_ids = sorted(set(re.findall(r"race_id=(\d{12})", html_text)))

    if debug and not race_ids:
        if "race_id" not in html_text and "/race/" not in html_text:
            print(f"    [DEBUG {date_str}] 本文中に'race_id'・'/race/'という文字列が"
                  f"一切見つからない。開催がない日である可能性、またはページ構造が"
                  f"別物である可能性。")
        else:
            m = re.search(r".{60}(race_id|/race/).{60}", html_text, re.DOTALL)
            sample = m.group(0) if m else "(前後抽出失敗)"
            sample = sample.replace("\n", "\\n").replace("\t", "\\t")
            print(f"    [DEBUG {date_str}] 本文中に'race_id'または'/race/'という文字列は"
                  f"見つかったが、想定パターンにはマッチしなかった。"
                  f"実際のリンク形式が想定と違う可能性が高い。周辺の実例：\n"
                  f"      ...{sample}...")

    return race_ids
