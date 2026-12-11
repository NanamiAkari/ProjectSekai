"""Composer / P-master (Vocaloid producer) alias database, normalization, and online lookup.

Provides:
1. Credit string splitting (handling collaborations like 'Giga & Mitchie M', '八王子P / Giga',
   '和田たけあき(くらげP)', '加賀（ネギシャワーＰ）', etc.).
2. Curated built-in Chinese translations and community aliases for PJSK / Vocaloid P-masters.
3. Automatic online lookup (VocaDB + Wikipedia ja/zh + Wikidata) for newly added P-masters,
   persisted to `data/cache/composer_aliases_auto.json`.
4. User overrides via `data/composer_aliases.json`.
"""
from __future__ import annotations

import json
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import unquote

import requests

from .config import CACHE_DIR, DATA_DIR

AUTO_CACHE_FILENAME = "composer_aliases_auto.json"
USER_ALIASES_FILENAME = "composer_aliases.json"
AUTO_CACHE_VERSION = 1
EMPTY_RETRY_DAYS = 30

API_HEADERS = {
    "User-Agent": "ProjectSekaiAutoCatalog/1.0 (https://github.com/ProjectSekai)",
    "Accept": "application/json",
}

# Curated Chinese translations, community nicknames, and well-known aliases for
# Project Sekai / Vocaloid / rhythm-game P-masters.
# Keys are normalized via normalize_creator_key() at lookup time.
BUILTIN_COMPOSER_ALIASES: Dict[str, List[str]] = {
    # Iconic / high-frequency PJSK producers
    "deco*27": ["deco", "deco27", "二七", "27"],
    "じん": ["jin", "自然之敌p", "自然之敌", "阳炎p", "自然の敵p"],
    "40mp": ["40米", "40米p", "40mp", "イナメトオル"],
    "ピノキオピー": ["匹诺曹p", "匹诺曹", "pinocchiop", "pinocchio-p", "pinocchio"],
    "cosmo@暴走p": ["暴走p", "暴走", "cosmo", "cosmo@暴走p", "cosmobousoup"],
    "cosmo": ["暴走p", "暴走", "cosmo@暴走p"],
    "sasakure.uk": ["小佐", "佐佐仓", "sasakure", "sasakureuk", "ささくれp"],
    "sasakure": ["小佐", "佐佐仓", "sasakure.uk"],
    "かいりきベア": ["怪力熊", "kairiki bear", "kairikibear"],
    "orangestar": ["橘星", "橙星", "蜜柑星", "蜜柑星p", "orangestar"],
    "みきとp": ["mikito", "mikitop", "mikito-p", "米奇托", "美纪斗p"],
    "halyosy": ["森晴义", "halyosy"],
    "syudou": ["首藤", "syudou"],
    "ナユタン星人": ["那由他星人", "外星人", "nayutalien", "nayutan"],
    "ぬゆり": ["nuyuri", "nulut", "lanndo", "ぬゆり"],
    "eve": ["夏娃", "eve", "いぶ"],
    "mothy": ["恶之p", "恶ノp", "悪ノp", "akunop", "mothy"],
    "椎名もた": ["椎名茂田", "椎名mota", "ぽわぽわp", "powapowap", "siinamota", "沟口辽"],
    "いよわ": ["伊予和", "iyowa"],
    "バルーン": ["气球", "须田景凪", "balloon", "suda keina"],
    "neru": ["押入p", "neru", "押入れp"],
    "oster project": ["oster", "ふわふわシナモン", "软绵绵肉桂"],
    "ryo": ["supercell", "ryo"],
    "kanaria": ["金丝雀", "kanaria"],
    "*luna": ["露娜", "luna", "星露娜"],
    "zun": ["神主", "上海爱丽丝", "上海爱丽丝幻乐团", "东方", "zun"],
    "mitchie m": ["调教神", "mitchiem", "米奇m"],
    "junky": ["junky", "强奇"],
    "すりぃ": ["three", "3p", "surii", "三"],
    "八王子p": ["八王子", "hachiojip", "8#prince"],
    "wowaka": ["现实逃避p", "现实逃避", "hitorie", "wowaka"],
    "kemu": ["堀江晶太", "kemu", "kemu voxx"],
    "堀江晶太": ["kemu", "堀江晶太"],
    "aqu3ra": ["aqu3ra", "阿库拉"],
    "ユリイ・カノン": ["百合卡农", "yurrycanon", "月咏み", "月咏"],
    "蝶々p": ["蝴蝶p", "papiyon", "chouchoup", "一之濑悠"],
    "れるりり": ["rerulili", "厨病p", "当社比p"],
    "ハチ": ["八爷", "hachi", "米津玄师", "米津玄師"],
    "米津玄師": ["八爷", "hachi", "米津玄师", "ハチ"],
    "maretu": ["极恶p", "maretu", "马雷图"],
    "r-906": ["r906", "r-906"],
    "kz": ["livetune", "kz"],
    "カンザキイオリ": ["神崎伊织", "神绮一织", "kanzaki iori", "黑柿"],
    "giga": ["吉加", "ギガ", "gigap", "giga"],
    "ギガ": ["吉加", "giga", "gigap"],
    "nyanyannya": ["大天才p", "nyanyannya"],
    "はるまきごはん": ["春卷饭", "harumaki gohan", "harumakigohan"],
    "n-buna": ["拿不拿", "nbuna", "ナブナ", "ヨルシカ", "夜鹿", "yorushika"],
    "じーざす": ["耶稣p", "jesus", "jesusp", "wonderful opportunity", "ワンオポ"],
    "doriko": ["多利子", "doriko", "きりたんp"],
    "キノシタ": ["木下", "kinoshita"],
    "emon(tes.)": ["emon", "tes"],
    "mimi": ["mimi", "咪咪"],
    "tokotoko": ["西沢さんp", "西泽p", "西泽先生p", "tokotoko"],
    "ゆうゆ": ["悠悠", "yuuyu", "篠螺悠那"],
    "wotaku": ["wotaku", "我太酷"],
    "獅子志司": ["狮子志司", "shishi shishi"],
    "香椎モイミ": ["香椎莫伊米", "kashii moimi", "moimi"],
    "煮ル果実": ["煮果实", "煮水果", "nilfruits", "nirukajitsu"],
    "ツミキ": ["积木", "tsumiki", "nomelon nolemon"],
    "柊キライ": ["柊嫌", "hiiragi kirai"],
    "柊マグネタイト": ["柊磁铁", "磁铁", "hiiragi magnetite"],
    "稲葉曇": ["稻叶昙", "inabakumori"],
    "黒うさ": ["黑兔p", "黑兔", "kurousa", "kurousap"],
    "黒うさp": ["黑兔p", "黑兔", "kurousa", "kurousap"],
    "ayase": ["yoasobi", "ayase", "绫濑"],
    "黒魔": ["黑魔", "chroma", "kuroma"],
    "かめりあ": ["山茶花", "茶花", "camellia"],
    "t+pazolite": ["tpz", "老t", "tpazolite"],
    "sakuzyo": ["削除", "sakuzyo"],
    "削除": ["sakuzyo", "削除"],
    "leaf": ["叶子", "leaf"],
    "capchii": ["卡普奇", "capchii"],
    "大漠波新": ["大漠波新", "大漠", "daibakuhashin"],
    "サツキ": ["五月", "satsuki", "32ki"],
    "原口沙輔": ["原口沙辅", "sasuke", "sasuke haraguchi"],
    "jon-yakitory": ["烤鸡", "jonyakitory"],
    "なきそ": ["nakiso", "泣诉"],
    "ゆこぴ": ["yukopi", "由子皮"],
    "吉田夜世": ["yoshida yasei", "吉田夜世"],
    "steaka": ["steaka", "牛排"],
    "タケノコ少年": ["竹笋少年", "takenoko", "takenoko shounen"],
    "omoi": ["omoi", "思念"],
    "r sound design": ["rsd", "r sound design"],
    "まふまふ": ["mafumafu", "麻呼麻呼", "马夫", "after the rain"],
    "とあ": ["toa", "托亚"],
    "和田たけあき": ["水母p", "くらげp", "kuragep", "和田武明", "wada takeaki"],
    "くらげp": ["水母p", "和田たけあき", "和田武明", "kuragep"],
    "ジミーサムp": ["jimmythumbp", "吉他p", "jimmythumb", "oneroom"],
    "divela": ["divela"],
    "ポリスピカデリー": ["警皮", "警察皮卡迪利", "police piccadilly"],
    "てにをは": ["teniwoha", "助词"],
    "chinozo": ["chinozo", "奇诺佐"],
    "雄之助": ["yunosuke", "雄之助"],
    "twinfield": ["twinfield"],
    "circusp": ["马戏团p", "circusp", "circus-p"],
    "岩見陸": ["nanawo akari", "ナナホシ管弦楽団", "七星管弦乐团", "岩见陆"],
    "ナナホシ管弦楽団": ["七星管弦乐团", "岩见陆", "岩見陸", "nanahoshi"],
    "遼遼": ["辽辽", "haruka ryo", "ryoryo"],
    "ponchi♪": ["ponchi"],
    "ひとしずく×やま△": ["一滴", "山△", "一滴p", "hitoshizuku", "yama"],
    "ひとしずく": ["一滴p", "一滴", "hitoshizuku"],
    "やま△": ["山△", "yama"],
    "水野あつ": ["水野敦", "mizuno atsu"],
    "guiano": ["guiano", "古亚诺"],
    "heavenz": ["heavenz", "天堂p"],
    "めろくる": ["melokuru", "美洛库鲁"],
    "のぼる↑": ["noboru", "上升p"],
    "azari": ["azari"],
    "トーマ": ["托马", "tohma", "toma"],
    "easypop": ["easypop", "betti"],
    "dixie flatline": ["dixie", "dixie flatline"],
    "さつき が てんこもり": ["satsuki ga tenkomori", "五月满载"],
    "ナノウ": ["nanou", "ほえほえp", "hoehoep"],
    "ササノマリイ": ["sasanomaly", "ねこぼーろ", "nekobolo", "猫球"],
    "夏代孝明": ["夏代孝明", "夏代", "natsushiro takaaki"],
    "koyori": ["电波p", "電ポルp", "denpolp", "koyori"],
    "ゆよゆっぺ": ["yuyoyuppe", "郁p", "dj'tekina//something"],
    "まらしぃ": ["触手猴", "marasy", "触手"],
    "梅とら": ["梅虎", "umetora"],
    "yasuhiro": ["康宽", "康寛", "yasuhiro"],
    "ユジー": ["yugica", "yuzy"],
    "有機酸": ["有机酸", "神山羊", "yoh kamiyama", "yukisan"],
    "いるかアイス": ["海豚冰", "irucaice"],
    "164": ["164", "203soundworks"],
    "キタニタツヤ": ["木谷龙也", "木谷达也", "tatsuya kitani", "こんにちは谷田さん", "谷田桑"],
    "ピコン": ["picon", "皮康"],
    "藤原基央": ["bump of chicken", "藤原基央"],
    "加賀": ["葱花p", "ネギシャワーp", "negishowerp", "加贺"],
    "ネギシャワーp": ["葱花p", "加贺", "加賀", "negishowerp"],
    "針原翼": ["harryp", "はりーp", "针原翼"],
    "はりーp": ["harryp", "针原翼", "針原翼"],
    "烏屋茶房": ["乌屋茶房", "乌鸦茶房", "karasuyasabou"],
    "misumi": ["misumi", "dustcell"],
    "せきこみごはん": ["咳米饭", "sekikomi gohan"],
    "カルロス袴田": ["卡洛斯袴田", "サイゼp", "萨莉亚p", "carlos hakamada"],
    "サイゼp": ["萨莉亚p", "卡洛斯袴田", "カルロス袴田"],
    "くじら": ["鲸鱼", "whaledontsleep", "kujira"],
    "ぷす": ["pusu", "涂油", "梅雨", "ツユ", "tuyu"],
    "一二三": ["hifumi", "一二三"],
    "きくお": ["kikuo", "菊男", "奇酷欧"],
    "reol": ["れをる", "reol", "雷欧露"],
    "れをる": ["reol", "雷欧露"],
    "teddyloid": ["teddyloid", "泰迪"],
    "ラマーズp": ["拉玛泽p", "lamazep", "大葱p"],
    "トラボルタ": ["travolta", "特拉沃尔塔"],
    "buzzg": ["buzzg"],
    "last note.": ["last note", "终音"],
    "keeno": ["keeno"],
    "ika": ["ika", "乌贼", "鹤田加茂"],
    "悪ノp": ["恶之p", "mothy", "akunop"],
    "ビートまりお": ["beatmario", "马里奥", "cool&create"],
    "湊貴大": ["流星p", "minato", "凑贵大"],
    "流星p": ["凑贵大", "湊貴大", "minato"],
    "niki": ["niki"],
    "john": ["tooboe", "john"],
    "しーくん": ["seeeeecun", "c君"],
    "笠村トータ": ["伞村托塔", "kasamura tota"],
    "傘村トータ": ["伞村托塔", "kasamura tota"],
    "すりぃ": ["three", "3p", "surii"],
    "春野": ["haruno", "春野"],
    "かねこちはる": ["金子千春", "kaneko chiharu"],
    "目黒将司": ["目黑将司", "meguro shoji", "女神异闻录"],
    "kira": ["kira"],
    "sawtowne": ["sawtowne"],
    "小林オニキス": ["小林onyx", "kobayashi onyx"],
    "すこっぷ": ["scop", "铲子p"],
    "samfree": ["samfree"],
    "papiyon": ["蝴蝶p", "蝶々p"],
    "黒田亜津": ["黑田亚津", "kuroda azin"],
    "伊東歌詞太郎": ["伊东歌词太郎", "ito kashitaro"],
    "煮ル果実": ["煮果实", "煮水果", "nilfruits"],
    "wotaku": ["wotaku"],
    "てにをは": ["teniwoha"],
    "syudou": ["首藤", "syudou"],
    "三木": ["mikito"],
    "煮ル果実": ["煮果实", "煮水果", "nilfruits"],
    "yama": ["yama"],
    "sasakure.uk": ["小佐", "佐佐仓", "sasakure", "sasakureuk"],
    "nakiso": ["なきそ", "泣诉"],
    "なとり": ["natori", "名取"],
    "いよわ": ["伊予和", "iyowa"],
    "ツユ": ["涂油", "梅雨", "tuyu", "pusu"],
    "ゆめこ": ["yumeko"],
    "r Sound Design": ["rsd", "r sound design"],
    "ポリスピカデリー": ["警皮", "警察皮卡迪利", "police piccadilly"],
    "稲葉曇": ["稻叶昙", "inabakumori"],
    "大漠波新": ["大漠波新", "大漠", "daibakuhashin"],
    "原口沙輔": ["原口沙辅", "sasuke", "sasuke haraguchi"],
    "柊マグネタイト": ["柊磁铁", "磁铁", "hiiragi magnetite"],
    "柊キライ": ["柊嫌", "hiiragi kirai"],
    "ツミキ": ["积木", "tsumiki"],
    "一二三": ["hifumi", "一二三"],
    "アゴアニキ": ["下巴兄贵", "agoaniki"],
    "マチゲリータ": ["machigerita"],
    "鬱p": ["郁p", "utsup", "utsu-p"],
    "梨本うい": ["梨本ui", "nashimoto ui"],
    "日向電工": ["日向电工", "hinata electric works"],
    "黒髪ストロングp": ["黑发p"],
    "暴走p": ["cosmo", "cosmo@暴走p"],
    "kurousa": ["黑兔p", "黒うさp"],
    "m.s.s project": ["mssp"],
    "sasakure.uk": ["小佐", "佐佐仓", "sasakure", "sasakureuk", "ささくれp"],
    "cosmo@暴走p": ["暴走p", "暴走", "cosmo", "cosmobousoup"],
    "hachi": ["八爷", "米津玄师", "ハチ"],
    "minato": ["流星p", "湊貴大", "凑贵大"],
    "doriko": ["多利子", "doriko"],
    "yurrycanon": ["百合卡农", "ユリイ・カノン"],
    "kairiki bear": ["怪力熊", "かいりきベア"],
    "inabakumori": ["稻叶昙", "稲葉曇"],
    "nilfruits": ["煮果实", "煮水果", "煮ル果実"],
    "pinocchiop": ["匹诺曹p", "匹诺曹", "ピノキオピー"],
    "nayutalien": ["那由他星人", "外星人", "ナユタン星人"],
    "camellia": ["山茶花", "茶花", "かめりあ"],
    "marasy": ["触手猴", "まらしぃ"],
    "harumaki gohan": ["春卷饭", "はるまきごはん"],
    "kanzaki iori": ["神崎伊织", "神绮一织", "カンザキイオリ"],
    "siinamota": ["椎名茂田", "椎名mota", "ぽわぽわp", "椎名もた"],
    "chouchoup": ["蝴蝶p", "蝶々p"],
    "rerulili": ["れるりり", "厨病p"],
    "hachiojip": ["八王子p", "八王子"],
    "mafumafu": ["まふまふ", "麻呼麻呼", "马夫"],
    "imetora": ["梅虎", "梅とら"],
    "umetora": ["梅虎", "梅とら"],
}

# Delimiters between multiple creators in a single credit field.
# Note: '+' and 'x' require surrounding whitespace so 't+pazolite' and 'Dixie' are not split.
_COLLAB_SPLIT_RE = re.compile(r"\s*(?:[、,/／&＆×]|(?<=\s)[+xX](?=\s))\s*")
_PAREN_RE = re.compile(r"[（(]([^()（）]+)[)）]")
_DISAMBIG_SUFFIX_RE = re.compile(r"\s*[（(][^()（）]*(?:音乐|音樂|作曲|歌手|乐队|樂隊|ボカロ|vocaloid|producer|musician|composer|artist|p主)[^()（）]*[)）]\s*$", re.IGNORECASE)
_HANGUL_RE = re.compile(r"[\uAC00-\uD7A3\u1100-\u11FF\u3130-\u318F]")
_CJK_RE = re.compile(r"[\u4E00-\u9FFF]")

# Keywords indicating a Wikidata entity is a musician / producer / music group
_MUSIC_DESC_KEYWORDS = (
    "music", "composer", "producer", "vocaloid", "songwriter", "singer",
    "band", "musician", "dj", "lyricist", "arranger", "artist", "utaite",
    "作曲", "音楽", "音乐", "ボカロ", "歌手", "ミュージシャン", "乐队", "樂隊",
    "编曲", "編曲", "作词", "作詞", "词曲", "詞曲", "制作人", "製作人", "p主",
)


def _kata_to_hira(text: str) -> str:
    out: List[str] = []
    for ch in text:
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:
            out.append(chr(code - 0x60))
        else:
            out.append(ch)
    return "".join(out)


def normalize_creator_key(name: str) -> str:
    """Canonical key for creator dictionary lookup (NFKC, lowercase, katakana->hiragana, collapsed spaces)."""
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", name).strip().lower()
    s = re.sub(r"\s+", " ", s)
    s = _kata_to_hira(s)
    return s


def split_creator_names(raw: str) -> List[str]:
    """Extract individual producer/creator tokens from a raw PJSK credit string.

    Examples:
        'Giga & Mitchie M' -> ['Giga', 'Mitchie M']
        '和田たけあき(くらげP)' -> ['和田たけあき(くらげP)', '和田たけあき', 'くらげP']
        '加賀（ネギシャワーＰ）' -> ['加賀（ネギシャワーＰ）', '加賀', 'ネギシャワーＰ']
        '堀江 晶太(kemu)' -> ['堀江 晶太(kemu)', '堀江 晶太', '堀江晶太', 'kemu']
        't+pazolite' -> ['t+pazolite']
        'ひとしずく×やま△' -> ['ひとしずく×やま△', 'ひとしずく', 'やま△']
    """
    raw = (raw or "").strip()
    if not raw or raw in ("-", "—", "―", "不明", "Unknown"):
        return []

    tokens: List[str] = []
    seen: Set[str] = set()

    def _add(item: str) -> None:
        item = item.strip()
        if not item or item in ("-", "—", "―"):
            return
        k = normalize_creator_key(item)
        if k and k not in seen:
            seen.add(k)
            tokens.append(item)

    # Keep the full string first when it looks like a single unit (e.g. 'ひとしずく×やま△')
    _add(raw)

    parts = _COLLAB_SPLIT_RE.split(raw)
    for part in parts:
        part = part.strip()
        if not part:
            continue
        _add(part)

        # Extract parenthetical aliases and base name
        parens = _PAREN_RE.findall(part)
        if parens:
            base = _PAREN_RE.sub("", part).strip()
            if base:
                _add(base)
                # Also collapse internal CJK spaces (e.g. '堀江 晶太' -> '堀江晶太', '岩見 陸' -> '岩見陸')
                if " " in base and _CJK_RE.search(base):
                    _add(base.replace(" ", ""))
            for inner in parens:
                inner = inner.strip()
                # Strip leading 'from ' / 'from' (e.g. 'fromツユ' -> 'ツユ')
                inner_clean = re.sub(r"^from\s*", "", inner, flags=re.IGNORECASE).strip()
                if inner_clean:
                    _add(inner_clean)
        elif " " in part and _CJK_RE.search(part):
            # Collapse CJK spaces like '藤原 基央' -> '藤原基央'
            _add(part.replace(" ", ""))

    return tokens


def primary_lookup_names(raw: str) -> List[str]:
    """Return the clean individual producer names suitable for online API lookup."""
    raw = (raw or "").strip()
    if not raw or raw in ("-", "—", "―", "不明", "Unknown"):
        return []

    out: List[str] = []
    seen: Set[str] = set()

    def _add(item: str) -> None:
        item = unicodedata.normalize("NFKC", item).strip()
        if not item or len(item) < 2 or item in ("-", "—", "―"):
            return
        k = normalize_creator_key(item)
        if k and k not in seen:
            seen.add(k)
            out.append(item)

    parts = _COLLAB_SPLIT_RE.split(raw)
    for part in parts:
        part = part.strip()
        if not part:
            continue
        parens = _PAREN_RE.findall(part)
        if parens:
            base = _PAREN_RE.sub("", part).strip()
            if base:
                if " " in base and _CJK_RE.search(base):
                    base = base.replace(" ", "")
                _add(base)
            for inner in parens:
                inner_clean = re.sub(r"^from\s*", "", inner.strip(), flags=re.IGNORECASE).strip()
                if inner_clean and inner_clean.upper() not in ("OTOIRO", "IOSYS"):
                    _add(inner_clean)
        else:
            clean = part.replace(" ", "") if (" " in part and _CJK_RE.search(part)) else part
            _add(clean)
    return out


def _clean_alias_candidate(text: str, self_key: str) -> Optional[str]:
    if not text:
        return None
    s = re.sub(r"[\u200b-\u200f\ufeff]", "", text)
    s = unicodedata.normalize("NFKC", s).strip()
    s = _DISAMBIG_SUFFIX_RE.sub("", s).strip()
    s = s.replace("_", " ").strip()
    if not s or len(s) > 40:
        return None
    # Skip Korean-only strings to keep Chinese/Japanese/English fuzzy search clean
    if _HANGUL_RE.search(s):
        return None
    if normalize_creator_key(s) == self_key:
        return None
    return s


def _dedup_aliases(candidates: Iterable[str], self_key: str) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for c in candidates:
        cleaned = _clean_alias_candidate(c, self_key)
        if not cleaned:
            continue
        k = normalize_creator_key(cleaned)
        if k and k not in seen:
            seen.add(k)
            out.append(cleaned)
    return out


def _lookup_vocadb(
    name: str,
    session: requests.Session,
    timeout: float = 8.0,
) -> Tuple[List[str], Optional[str], Optional[str]]:
    """Query VocaDB public API for exact artist match.
    Returns (aliases, ja_wiki_title, zh_wiki_title).
    """
    aliases: List[str] = []
    ja_wiki: Optional[str] = None
    zh_wiki: Optional[str] = None
    self_key = normalize_creator_key(name)

    try:
        resp = session.get(
            "https://vocadb.net/api/artists",
            params={
                "query": name,
                "nameMatchMode": "Exact",
                "fields": "Names,WebLinks",
                "sort": "SongCount",
                "maxResults": 5,
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            return aliases, ja_wiki, zh_wiki
        items = resp.json().get("items") or []
    except Exception:
        return aliases, ja_wiki, zh_wiki

    if not items:
        return aliases, ja_wiki, zh_wiki

    # Prefer Producer / Circle / Band / Vocalist with exact normalized name match
    preferred_types = {"Producer", "Circle", "Band", "Vocalist", "OtherGroup", "OtherIndividual"}
    chosen = None
    for it in items:
        it_names = [it.get("name", ""), it.get("defaultName", "")] + [
            n.get("value", "") for n in (it.get("names") or [])
        ]
        if any(normalize_creator_key(x) == self_key for x in it_names if x):
            if it.get("artistType") in preferred_types:
                chosen = it
                break
            if chosen is None:
                chosen = it
    if chosen is None:
        chosen = items[0]

    for n in chosen.get("names") or []:
        val = (n.get("value") or "").strip()
        if val:
            aliases.append(val)

    for wl in chosen.get("webLinks") or []:
        url = (wl.get("url") or "").strip()
        if not url:
            continue
        if "moegirl.org.cn/" in url:
            title = unquote(url.split("moegirl.org.cn/", 1)[1]).split("#", 1)[0].split("?", 1)[0]
            if title and not title.startswith(("index.php", "Category:", "Template:")):
                aliases.append(title)
        elif "zh.wikipedia.org/wiki/" in url:
            title = unquote(url.split("zh.wikipedia.org/wiki/", 1)[1]).split("#", 1)[0].split("?", 1)[0]
            if title:
                zh_wiki = title
                aliases.append(title)
        elif "ja.wikipedia.org/wiki/" in url:
            title = unquote(url.split("ja.wikipedia.org/wiki/", 1)[1]).split("#", 1)[0].split("?", 1)[0]
            if title:
                ja_wiki = title

    return aliases, ja_wiki, zh_wiki


def _lookup_zhwiki_from_jawiki(
    ja_title: str,
    session: requests.Session,
    timeout: float = 8.0,
) -> Optional[str]:
    """Resolve a Japanese Wikipedia title to its Chinese Wikipedia title via langlinks."""
    try:
        resp = session.get(
            "https://ja.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "titles": ja_title,
                "prop": "langlinks",
                "lllang": "zh",
                "format": "json",
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        pages = (resp.json().get("query") or {}).get("pages") or {}
        for page in pages.values():
            lls = page.get("langlinks") or []
            if lls:
                return lls[0].get("*") or lls[0].get("title")
    except Exception:
        pass
    return None


def _lookup_zhwiki_variants_and_redirects(
    zh_title: str,
    session: requests.Session,
    timeout: float = 8.0,
) -> List[str]:
    """Fetch Simplified Chinese title (zh-cn) and redirect aliases for a Chinese Wikipedia page."""
    out: List[str] = []
    try:
        resp = session.get(
            "https://zh.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "titles": zh_title,
                "prop": "redirects",
                "rdlimit": 12,
                "variant": "zh-cn",
                "format": "json",
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            return out
        data = resp.json()
        query = data.get("query") or {}
        for conv in query.get("converted") or []:
            if conv.get("to"):
                out.append(conv["to"])
        pages = query.get("pages") or {}
        for page in pages.values():
            if page.get("title"):
                out.append(page["title"])
            for rd in page.get("redirects") or []:
                t = rd.get("title", "")
                if t and len(t) <= 30:
                    out.append(t)
    except Exception:
        pass
    return out


def _lookup_wikidata(
    name: str,
    session: requests.Session,
    timeout: float = 8.0,
) -> Tuple[List[str], Optional[str]]:
    """Search Wikidata for a music creator entity and extract zh/ja/en labels & aliases."""
    aliases: List[str] = []
    zh_wiki: Optional[str] = None
    self_key = normalize_creator_key(name)

    try:
        resp = session.get(
            "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbsearchentities",
                "search": name,
                "language": "ja",
                "format": "json",
                "limit": 5,
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            return aliases, zh_wiki
        hits = resp.json().get("search") or []
    except Exception:
        return aliases, zh_wiki

    if not hits:
        return aliases, zh_wiki

    # Strictly filter to music-related entities whose label/match matches our query
    qid: Optional[str] = None
    for h in hits:
        desc = (h.get("description") or "").lower()
        match_txt = (h.get("match", {}).get("text") or h.get("label") or "")
        if normalize_creator_key(match_txt) != self_key:
            continue
        if any(kw in desc for kw in _MUSIC_DESC_KEYWORDS):
            qid = h.get("id")
            break
    if not qid:
        return aliases, zh_wiki

    try:
        ent_resp = session.get(
            "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbgetentities",
                "ids": qid,
                "props": "labels|aliases|sitelinks",
                "languages": "zh|zh-cn|zh-hans|zh-tw|ja|en",
                "format": "json",
            },
            timeout=timeout,
        )
        if ent_resp.status_code != 200:
            return aliases, zh_wiki
        ent = (ent_resp.json().get("entities") or {}).get(qid) or {}
    except Exception:
        return aliases, zh_wiki

    for lang in ("zh-cn", "zh-hans", "zh", "zh-tw", "en", "ja"):
        lbl = (ent.get("labels") or {}).get(lang, {}).get("value")
        if lbl:
            aliases.append(lbl)
        for al in (ent.get("aliases") or {}).get(lang) or []:
            val = al.get("value")
            if val:
                aliases.append(val)

    sitelinks = ent.get("sitelinks") or {}
    if "zhwiki" in sitelinks:
        zh_wiki = sitelinks["zhwiki"].get("title")
        if zh_wiki:
            aliases.append(zh_wiki)

    return aliases, zh_wiki


def lookup_composer_online(
    name: str,
    session: Optional[requests.Session] = None,
    timeout: float = 8.0,
) -> Tuple[List[str], List[str]]:
    """Look up a P-master / composer's Chinese translation and aliases online.

    Queries:
    1. VocaDB API (exact artist match -> names, Moegirl/Wikipedia links)
    2. Japanese Wikipedia -> Chinese Wikipedia langlinks + zh-cn title & redirects
    3. Wikidata API (music-filtered entity -> zh/zh-cn/en/ja labels & aliases)

    Returns:
        (deduped_aliases, sources_used)
    """
    clean_name = unicodedata.normalize("NFKC", (name or "").strip())
    if not clean_name or len(clean_name) < 2:
        return [], []

    sess = session
    owned = False
    if sess is None:
        sess = requests.Session()
        sess.headers.update(API_HEADERS)
        owned = True

    try:
        self_key = normalize_creator_key(clean_name)
        raw_aliases: List[str] = []
        sources: List[str] = []

        # 1. VocaDB
        vdb_aliases, ja_wiki, zh_wiki = _lookup_vocadb(clean_name, sess, timeout=timeout)
        if vdb_aliases or ja_wiki or zh_wiki:
            raw_aliases.extend(vdb_aliases)
            sources.append("vocadb")

        # 2. Wikidata (especially helpful for Chinese translations when VocaDB lacks zh)
        wd_aliases, wd_zh_wiki = _lookup_wikidata(clean_name, sess, timeout=timeout)
        if wd_aliases or wd_zh_wiki:
            raw_aliases.extend(wd_aliases)
            sources.append("wikidata")
            if not zh_wiki and wd_zh_wiki:
                zh_wiki = wd_zh_wiki

        # 3. Ja Wikipedia -> Zh Wikipedia langlink
        if not zh_wiki and ja_wiki:
            zh_wiki = _lookup_zhwiki_from_jawiki(ja_wiki, sess, timeout=timeout)

        # 4. Zh Wikipedia zh-cn conversion & redirects
        if zh_wiki:
            zh_vars = _lookup_zhwiki_variants_and_redirects(zh_wiki, sess, timeout=timeout)
            if zh_vars:
                raw_aliases.extend(zh_vars)
                sources.append("zhwiki")

        return _dedup_aliases(raw_aliases, self_key), sources
    finally:
        if owned:
            sess.close()


class ComposerAliasStore:
    """Manages built-in, user-defined, and auto-fetched P-master aliases."""

    def __init__(
        self,
        cache_dir: Path = CACHE_DIR,
        data_dir: Path = DATA_DIR,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.cache_dir = cache_dir
        self.data_dir = data_dir
        self.auto_cache_path = cache_dir / AUTO_CACHE_FILENAME
        self.user_aliases_path = data_dir / USER_ALIASES_FILENAME
        self._session = session or requests.Session()
        self._session.headers.update(API_HEADERS)

        # Normalized key -> list of aliases
        self._builtin_map: Dict[str, List[str]] = {}
        for k, vals in BUILTIN_COMPOSER_ALIASES.items():
            nk = normalize_creator_key(k)
            if nk:
                bucket = self._builtin_map.setdefault(nk, [])
                for v in vals:
                    if v and v not in bucket:
                        bucket.append(v)

        self._user_map: Dict[str, List[str]] = {}
        self._auto_entries: Dict[str, Dict[str, object]] = {}
        self._auto_by_key: Dict[str, List[str]] = {}
        self.reload()

    def reload(self) -> None:
        self._user_map = self._load_user_aliases()
        self._auto_entries, self._auto_by_key = self._load_auto_cache()

    def _load_user_aliases(self) -> Dict[str, List[str]]:
        if not self.user_aliases_path.exists():
            return {}
        try:
            raw = json.loads(self.user_aliases_path.read_text(encoding="utf-8"))
            out: Dict[str, List[str]] = {}
            if isinstance(raw, dict):
                for k, v in raw.items():
                    nk = normalize_creator_key(str(k))
                    if not nk or not isinstance(v, list):
                        continue
                    out[nk] = [str(x).strip() for x in v if str(x).strip()]
            return out
        except Exception:
            return {}

    def _load_auto_cache(self) -> Tuple[Dict[str, Dict[str, object]], Dict[str, List[str]]]:
        if not self.auto_cache_path.exists():
            return {}, {}
        try:
            raw = json.loads(self.auto_cache_path.read_text(encoding="utf-8"))
            entries = raw.get("entries", {}) if isinstance(raw, dict) else {}
            if not isinstance(entries, dict):
                return {}, {}
            by_key: Dict[str, List[str]] = {}
            for name, meta in entries.items():
                if not isinstance(meta, dict):
                    continue
                nk = normalize_creator_key(name)
                als = meta.get("aliases")
                if nk and isinstance(als, list):
                    by_key[nk] = [str(x).strip() for x in als if str(x).strip()]
            return entries, by_key
        except Exception:
            return {}, {}

    def save_auto_cache(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": AUTO_CACHE_VERSION,
            "entries": self._auto_entries,
        }
        tmp = self.auto_cache_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.auto_cache_path)

    def is_known(self, name: str) -> bool:
        """Return True if this producer name is already covered by builtin, user, or auto cache."""
        nk = normalize_creator_key(name)
        if not nk:
            return True
        if nk in self._builtin_map or nk in self._user_map:
            return True
        if nk in self._auto_by_key:
            # Retry empty entries only after EMPTY_RETRY_DAYS
            if self._auto_by_key[nk]:
                return True
            for orig_name, meta in self._auto_entries.items():
                if normalize_creator_key(orig_name) == nk:
                    updated = float(meta.get("updated_at", 0) or 0)
                    if time.time() - updated < EMPTY_RETRY_DAYS * 86400:
                        return True
        return False

    def get_aliases_for_credit(self, *raw_credits: str) -> List[str]:
        """Resolve all known aliases for one or more raw credit fields (composer, lyricist, arranger)."""
        out: List[str] = []
        seen: Set[str] = set()

        def _add(val: str) -> None:
            k = normalize_creator_key(val)
            if k and k not in seen:
                seen.add(k)
                out.append(val)

        for raw in raw_credits:
            if not raw:
                continue
            tokens = split_creator_names(raw)
            for tok in tokens:
                nk = normalize_creator_key(tok)
                if not nk:
                    continue
                for src_map in (self._builtin_map, self._auto_by_key, self._user_map):
                    if nk in src_map:
                        for al in src_map[nk]:
                            _add(al)
                # Also add normalized/parenthetical sub-tokens themselves as searchable aliases
                # (e.g. 'くらげP', 'ネギシャワーＰ', '堀江晶太' extracted from compound credits)
                if tok != raw.strip():
                    _add(tok)

        return out

    def find_unknown_creators(self, raw_credits: Iterable[str]) -> List[str]:
        """Return deduplicated list of individual P-master names not yet known in any store."""
        unknown: List[str] = []
        seen: Set[str] = set()
        for raw in raw_credits:
            for name in primary_lookup_names(raw):
                nk = normalize_creator_key(name)
                if not nk or nk in seen:
                    continue
                seen.add(nk)
                if not self.is_known(name):
                    unknown.append(name)
        return unknown

    def fetch_and_cache_unknown(
        self,
        raw_credits: Iterable[str],
        max_workers: int = 4,
        timeout: float = 8.0,
        progress_cb: Optional[Callable[[int, int, str, List[str]], None]] = None,
    ) -> Dict[str, List[str]]:
        """Look up any unknown P-masters online and persist results to auto cache.

        Returns a dict of {producer_name: aliases} for all newly queried P-masters.
        """
        unknown = self.find_unknown_creators(raw_credits)
        if not unknown:
            return {}

        results: Dict[str, List[str]] = {}
        total = len(unknown)
        now = int(time.time())

        def _worker(name: str) -> Tuple[str, List[str], List[str]]:
            als, srcs = lookup_composer_online(name, session=None, timeout=timeout)
            return name, als, srcs

        workers = max(1, min(max_workers, total))
        done_count = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_worker, n) for n in unknown]
            for fut in as_completed(futs):
                try:
                    name, als, srcs = fut.result()
                except Exception:
                    continue
                done_count += 1
                nk = normalize_creator_key(name)
                self._auto_entries[name] = {
                    "aliases": als,
                    "sources": srcs,
                    "updated_at": now,
                }
                self._auto_by_key[nk] = als
                results[name] = als
                if progress_cb is not None:
                    try:
                        progress_cb(done_count, total, name, als)
                    except Exception:
                        pass

        if results:
            self.save_auto_cache()
        return results
