"""Public Project Sekai (JP) song catalog & SUS chart fetcher with local caching,
Chinese/English translations, community aliases, composer aliases, and fuzzy search."""
from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import requests

from .composer_aliases import BUILTIN_COMPOSER_ALIASES, ComposerAliasStore
from .config import CACHE_DIR, CHARTS_DIR, DATA_DIR

MASTER_DB_SOURCES = [
    "https://sekai-world.github.io/sekai-master-db-diff",
    "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/main",
]

I18N_SOURCES = [
    "https://raw.githubusercontent.com/Sekai-World/sekai-i18n/main",
]

EN_MASTER_DB_SOURCES = [
    "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-en-diff/main",
]

CHART_ASSET_BASE = "https://storage.sekai.best/sekai-jp-assets/music/music_score"

# Ordered list of public JP SUS chart mirrors.
# assets.unipjsk.com works reliably both directly and via proxy; storage.sekai.best serves as fallback.
CHART_ASSET_TEMPLATES = [
    "https://assets.unipjsk.com/startapp/music/music_score/{music_id:04d}_01/{diff}",
    "https://storage.sekai.best/sekai-jp-assets/music/music_score/{music_id:04d}_01/{diff}.txt",
]

DIFFICULTY_ORDER = ["easy", "normal", "hard", "expert", "master", "append"]

UNIT_ORDER = [
    "vocaloid",
    "light_music_club",
    "idol",
    "street",
    "theme_park",
    "school_refusal",
    "other",
]

UNIT_META = [
    {"id": "vocaloid", "label": "VIRTUAL SINGER", "short": "VS"},
    {"id": "light_music_club", "label": "Leo/need", "short": "L/n"},
    {"id": "idol", "label": "MORE MORE JUMP!", "short": "MMJ"},
    {"id": "street", "label": "Vivid BAD SQUAD", "short": "VBS"},
    {"id": "theme_park", "label": "Wonderlands×Showtime", "short": "WxS"},
    {"id": "school_refusal", "label": "25時、ナイトコードで。", "short": "25时"},
    {"id": "other", "label": "其他", "short": "其他"},
]

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/plain,application/json,*/*;q=0.8",
}

# Common Japanese Shinjitai / Traditional Chinese -> Simplified Chinese character table
# so users typing Simplified Chinese seamlessly match Japanese/Traditional titles & composers.
_CJK_SIMP_MAP = str.maketrans(
    "獣楽夢桜悪壊終変戦撃鳴聴見愛優鬱華蒼紅黒竜剣響時間開闢話東京最終鬼畜稲葉曇輔劇園団樂團強風熱異常化花駆気球歳物語恋涙添希望奇跡魔法世界線永遠約束僕君誰何嘘罪罰光闇星月太陽空海雨雪花鳥風月鉄銀金銅蒼翠藍紫黄白赤青緑橙桃灰黒銀鉄鋼銃弾砲爆壊滅絶望記憶未来過去現在瞬間永遠運命奇跡魔法少女少年天使悪魔神様王様姫様王子様騎士勇者怪物怪獣"
    "萬與醜專業叢東絲丟兩嚴喪個豐臨為麗舉麼義烏樂喬習鄉書買亂爭於虧雲亙亞產畝親褻嚲億僅從侖倉儀們價眾優夥會傴傘偉傳傷倀倫傖偽佇體餘傭僉俠侶僥偵側僑儈儕儂俁儔儼倆儷儉債傾傯僂僨償儲兒兌兗黨蘭關興茲養獸囅內岡冊寫軍農冢馮衝決況凍淨淒涼凌減湊凜幾鳳鳧憑凱擊函鑿芻劃劉則剛創刪別剄刮剮制刷券剎刺刻劊劌劐劑剮劍剝劇勸辦務勱動勵勁勞勢勳勻匭匯匱區醫華協單賣盧衛卻卺廠廳歷厲壓厭厙廁廂厴廈廚廄廝縣參叄雙發變敘疊葉號嘆嘰吁後嚇呂嗎吣噸聽啟吳嗩嘔嚦唄員咼嗆嗚詠咔嚨嚀嘶嘸噝嘛嚳嗾嘀嘁嘈嘉嘍嘎嘔嘖嘗噓嘜嘩嘮嘯嘰嘲嘴嘶嘸嘹嘻嘿噅噝噥噦噯噲噴噸噹嚀嚇嚌嚐嚕嚙嚥嚦嚨嚮嚲嚳嚴嚶嚼囁囂囅囈囉囌囑囓"
    "國圖圓聖圇圍園圓圖團壙場壞塊堅壇壢壩塢墳墜墮壈墾壁壅壇壓壘壙壚壞壟壢壯壺壽夠夢夥夾奪奮獎奧妝婦媽嫵嫗媯嫻嬋嬌嬡嬤嬪嬰嬸孌孫學孿寧寶實寵審憲宮寬賓寢對尋導壽將爾塵堯尷屍盡層屭屬屢屨嶼歲豈嶇崗峴嵐島嶺岳崠崳崵崶崷崸崹崺崻崼崽崾崿嵀嵁嵂嵃嵄嵅嵆嵇嵈嵉嵊嵋嵌嵍嵎嵏嵐嵑嵒嵓嵔嵕嵖嵗嵘嵙嵚嵛嵜嵝嵞嵟嵠嵡嵢嵣嵤嵥嵦嵧嵨嵩嵪嵫嵬嵭嵮嵯嵰嵱嵲嵳嵴嵵嵶嵷嵸嵹嵺嵻嵼嵽嵾嵿嶀嶁嶂嶃嶄嶅嶆嶇嶈嶉嶊嶋嶌嶍嶎嶏嶐嶑嶒嶓嶔嶕嶖嶗嶘嶙嶚嶛嶜嶝嶞嶟嶠嶡嶢嶣嶤嶥嶦嶧嶨嶩嶪嶫嶬嶭嶮嶯嶰嶱嶲嶳嶴嶵嶶嶷嶸嶹嶺嶻嶼嶽嶾嶿"
    "師帳帶幀幫幬幭幮幯幰幱干幾廣庫廁廂廈廄廚廝廟廠廡廢廣廥廦廧廨廩繪廳張彌彎彈彊彞彙彚彛彜彝彞彟彠形彥彩彫彬彭彰影役彼往征徑待後徐徒得從徠御復循微徵德徹徽心憶應懲懶懷懸懺懼懾戀戈戲戰戶房所扁扇手才扎打托扣執擴掃揚擾撫拋摶摳掄搶護報擔擬攏揀擁攔擰撥擇掛摯攣擣撞撤撥撫播撮撰撲撳撻撼擂擅操擎擒擔擘據擠擦擬擯擰擱擲擴擷擺擻擼擾攀攄攆攏攔攖攙攛攜攝攢攣攤攪攬"
    "敵數斂斃斷無時晝顯晉曉暈暉暫暮曆曠書會朧東機殺雜權條來楊傑極構槍楓櫃檸查柵標棧櫛櫳棟樹棲樣欒檔橋樺檜檢檣檮檯檳檸檻櫃櫓櫛櫝櫞櫟櫥櫧櫨櫪櫫櫬櫭櫮櫯櫰櫱櫲櫳櫴櫵櫶櫸櫹櫺櫻櫼櫽櫾櫿欀欁欂欃欄欅欆欇欈欉權欋欌欍欎欏欐欑欒欓欔欕欖欗欘欙欚欛欜欝欞欟"
    "歡歐殲殘殤殫殮殯殲殺殼毀毆氣氫氬氮氯氧匯漢汗汙汚江池湯溝沒瀝淪滄沨滬沫淺法洩沽沾況泄洶洲活洽派流淺漿澆濁測澮濟瀏渾滸濃潯澠澤澦澨澩澪澫澬澭澮澯澰澱澲澳澴澵澶澷澸澹澺澻澼澽澾澿激濁濂濃濄濅濆濇濈濉濊濋濌濍濎濏濐濑濒濓濔濕濖濗濘濙濚濛濜濝濞濟濠濡濢濣濤濥濦濧濨濩濪濫濬濭濮濯濰濱濲濳濴濵濶濷濸濹濺濻濼濽濾濿瀀瀁瀂瀃瀄瀅瀆瀇瀈瀉瀊瀋瀌瀍瀎瀏瀐瀑瀒瀓瀔瀕瀖瀗瀘瀙瀚瀛瀜瀝瀟瀠瀡瀢瀣瀤瀥瀦瀧瀨瀩瀪瀫瀬瀭瀮瀯瀰瀱瀲瀳瀴瀵瀶瀷瀸瀹瀺瀻瀼瀽瀾瀿灀灁灂灃灄灅灆灇灈灉灊灋灌灍灎灏灐灑灒灓灔灕灖灗灘灙灚灛灜灝灞灟灠灡灢灣灤灥灦灧灨灩灪"
    "織綺溝遼賀針烏龍達亜瀬澤沢実広辺邉斎齊齋寛貴陸獅傘暁綾紗絵蔵鈴鏡鶴鷹魚鯨兎馬蛍螢",
    "兽乐梦樱恶坏终变战击鸣听见爱优郁华苍红黑龙剑响时间开辟话东京最终鬼畜稻叶昙辅剧园团乐团强风热异常化花驱气球岁物语恋泪添希望奇迹魔法世界线永远约束仆君谁何嘘罪罚光暗星月太阳空海雨雪花鸟风月铁银金铜苍翠蓝紫黄白赤青绿橙桃灰黑银铁钢枪弹炮爆坏灭绝望记忆未来过去现在瞬间永远命运奇迹魔法少女少年天使恶魔神样王样姬样王子样骑士勇者怪物怪兽"
    "万与丑专业丛东丝丢两严丧个丰临为丽举么义乌乐乔习乡书买乱争于亏云亘亚产亩亲亵亸亿仅从仑仓仪们价众优伙会伛伞伟传伤伥伦伧伪伫体余佣佥侠侣侥侦侧侨侩侪侬俣俦俨俩俪俭债倾偬偻偾偿储儿兑兖党兰关兴兹养兽冁内冈册写军农冢冯冲决况冻净凄凉凌减凑凛几凤凫凭凯击函凿刍划刘则刚创删别刭刮剐制刷券刹刺刻刽刿劐剂剐剑剥剧劝办务劢动励劲劳势勋匀匦汇匮区医华协单卖卢卫却卺厂厅历厉压厌厍厕厢厣厦厨厩厮县参叁双发变叙叠叶号叹叽吁后吓吕吗吣吨听启吴唢呕呖呗员呙呛呜咏咔咙咛嘶呒咝嘛喾嗾嘀嘁嘈嘉喽嘎呕啧尝嘘唛哗唠啸叽嘲嘴嘶呒嘹嘻嘿噅咝哝哕嗳哙喷吨当咛吓哜尝噜啮咽呖咙向亸喾严嘤嚼嗫嚣冁呓啰苏嘱啮"
    "国图圆圣囵围园圆图团圹场坏块坚坛坜坝坞坟坠堕垲垦壁壅坛压垒圹垆坏垄坜壮壶寿够梦伙夹夺奋奖奥妆妇妈妩妪妫娴婵娇嫒嬷嫔婴婶娈孙学孪宁宝实宠审宪宫宽宾寝对寻导寿将尔尘尧尴尸尽层屃属屡屦屿岁岂岖岗岘岚岛岭岳岽嵛崵崶崷崸崹崺崻崼崽崾崿嵀嵁嵂嵃嵄嵅嵆嵇嵈嵉嵊嵋嵌嵍嵎嵏岚嵑嵒嵓嵔嵕嵖嵗嵘嵙嵚嵛嵜嵝嵞嵟嵠嵡嵢嵣嵤嵥嵦嵧嵨嵩嵪嵫嵬嵭嵮嵯嵰嵱嵲嵳嵴嵵嵶嵷嵸嵹嵺嵻嵼嵽嵾嵿嶀嶁嶂嶃崭嶅嶆岖嶈嶉嶊嶋嶌嶍嶎嶏嶐嶑嶒嶓嶔嶕嶖嶗嶘嶙嶚嶛嶜嶝嶞嶟峤嶡峣嶣嶤嶥嶦峄嶨嶩嶪嶫嶬嶭嶮嶯嶰嶱嶲嶳嶴嶵嶶嶷嵘嶹岭嶻屿岳嶾嶿"
    "师帐带帧帮帱帻幮幯幰幱干几广库厕厢厦厩厨厮庙厂庑废广廥廦廧廨廪绘厅张弥弯弹强彝汇彚彛彜彝彝彟彠形彦彩雕彬彭彰影役彼往征径待后徐徒得从徕御复循微征德彻徽心忆应惩懒怀悬忏惧慑恋戈戏战户房所扁扇手才扎打托扣执扩扫扬扰抚抛抟抠抡抢护报担拟拢拣拥拦拧拨择挂挚挛捣撞撤拨抚播撮撰扑揿挞撼擂擅操擎擒担擘据挤擦拟摈拧搁掷扩撷摆擞撸扰攀摅撵拢拦撄搀撺携摄攒挛摊搅揽"
    "敌数敛毙断无时昼显晋晓晕晖暂暮历旷书会胧东机杀杂权条来杨杰极构枪枫柜柠查栅标栈栉栊栋树栖样栾档桥桦桧检樯梼台槟柠槛柜橹栉椟橼栎橱槠栌枥橥榇櫭櫮櫯櫰蘖櫲栊櫴櫵櫶榉櫹棂樱櫼櫽櫾櫿欀欁欂欃栏榉欆欇欈丛权欋欌欍欝椤欐欑栾欓欔欕榄欗欘欙欚欛欜郁棂欟"
    "欢欧歼残殇殚殓殡歼杀壳毁殴气氢氩氮氯氧汇汉汗污污江池汤沟没沥沦沧沨沪沫浅法泄沽沾况泄汹洲活洽派流浅浆浇浊测浍济浏浑浒浓浔渑泽滪澨澩澪澫澬澭浍澯澰淀澲澳澴澵澶澷澸澹澺澻澼澽澾澿激浊濂浓濄濅濆濇濈濉濊濋濌濍濎濏濐濑濒濓濔湿濖濗泞濙濚蒙濜濝濞济濠濡濢濣涛濥濦濧濨濩濪滥浚濭濮濯潍滨濲濳濴滨濶濷濸濹溅濻濼濽滤濿瀀瀁瀂瀃瀄滢渎瀇瀈泻瀊沈瀌瀍瀎浏瀐瀑瀒瀓瀔濒瀖瀗泸瀙瀚瀛瀜沥潇瀠瀡瀢瀣瀤瀥潴泷濑瀩瀪瀫濑瀭瀮瀯弥瀱潋瀳瀴瀵瀶瀷瀸瀹瀺瀻瀼瀽澜瀿灀灁灂沣灄灅灆灇灈灉灊灋灌灍灎灏灐洒灒灓灔灕灖灗滩灙灚灛灜灏灞灟灠灡灢湾滦灥灦灧灨灩灪"
    "织绮沟辽贺针乌龙达亚濑泽泽实广边边斋齐斋宽贵陆狮伞晓绫纱绘藏铃镜鹤鹰鱼鲸兔马萤萤",
)

# Curated community aliases (Chinese nicknames, abbreviations, romaji) for iconic PJSK tracks.
# Users can also extend or override via data/music_aliases.json (format: {"671": ["大怪兽", ...]}).
BUILTIN_MUSIC_ALIASES: Dict[int, List[str]] = {
    1: ["tyw", "tell your world", "告诉你的世界"],
    2: ["roki", "洛基"],
    19: ["查尔斯", "charles"],
    22: ["命嫌", "被生命所厌恶", "生命厌恶"],
    26: ["劣等上等", "bring it on"],
    49: ["消失", "初音消失", "初音未来的消失", "disappearance"],
    110: ["千本樱", "senbonzakura"],
    129: ["机娘", "mgpd", "机关枪", "机关枪诗歌玩偶", "machinegun poem doll"],
    131: ["激唱", "初音激唱", "初音未来的激唱", "intense voice"],
    135: ["六兆年", "六兆年和一夜物语", "6tn", "six trillion"],
    139: ["夜驱", "奔向夜晚", "向夜晚奔去", "yoru ni kakeru"],
    162: ["终焉", "终点", "endmark", "em", "在终点添上希望与泪水"],
    163: ["皇帝", "大帝", "emp", "emperror", "the emperror"],
    164: ["dftm", "别和音乐作对", "不要对抗音乐", "don't fight the music"],
    186: ["神话", "天地", "初音天地", "开辟神话", "初音天地开辟神话"],
    248: ["bug", "巴格", "虫子"],
    250: ["外道", "腐烂外道", "腐烂外道与巧克力"],
    277: ["phony", "伪物", "虚假"],
    315: ["wup", "whatsuppop", "爆米花", "什么流行"],
    329: ["暗锅", "暗黑火锅", "火锅", "yaminabe"],
    361: ["晕晕乎乎", "kyu-kurarin", "kyukurarin"],
    370: ["人生", "jinsei"],
    385: ["像神一样", "神一般", "god-ish", "godish"],
    388: ["激唱", "初音激唱"],
    396: ["东京泰迪熊", "泰迪熊", "ttb", "tokyo teddy bear"],
    432: ["强风", "强风大背头", "大背头"],
    449: ["弹珠蓝", "蓝弹珠", "marbleblue", "mb"],
    451: ["热异常", "热异", "heat abnormal"],
    469: ["拉格列车", "延迟列车", "lagtrain"],
    487: ["大丈夫", "are you ok", "没事吗", "还好吗", "daijobu"],
    499: ["混沌", "混沌布吉", "混沌舞", "konton", "konton boogie"],
    503: ["超最终", "鬼畜妹", "超最终鬼畜妹", "芙兰", "芙兰朵露", "flandre"],
    521: ["超驰", "override"],
    531: ["催眠术", "mesmerizer"],
    549: ["化之花", "化けの花", "bake no hana"],
    555: ["融合", "fusion"],
    627: ["俄罗斯方块", "tetoris", "tetris"],
    628: ["监控", "监视", "monitoring"],
    647: ["san值", "san值直葬", "理智直葬"],
    668: ["马戏团", "暗黑马戏团", "忧郁马戏团", "阴沉马戏团"],
    671: ["大怪兽", "怪兽", "想成为怪兽", "想变成怪兽", "kaiju", "kaijuu"],
    697: ["ijj", "网瘾", "网络垃圾", "internet junk junkie"],
    709: ["消失剧场版", "剧场版消失"],
    745: ["阿尼玛", "anima"],
    814: ["坏掉了", "坏掉", "崩坏"],
}

# Backward-compatible export of the curated built-in composer alias table
COMPOSER_ALIASES: Dict[str, List[str]] = BUILTIN_COMPOSER_ALIASES

_PUNCT_RE = re.compile(r"[\s\-_·・•.,!！?？'\"`~～()（）\[\]【】{}「」『』:：;；/\\+*@#&]+")


def _kata_to_hira(text: str) -> str:
    out: List[str] = []
    for ch in text:
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:
            out.append(chr(code - 0x60))
        else:
            out.append(ch)
    return "".join(out)


def _normalize_search_text(text: str) -> str:
    """Normalize text for cross-lingual (JP/ZH-CN/ZH-TW/EN) fuzzy matching."""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).lower()
    s = _kata_to_hira(s)
    s = s.translate(_CJK_SIMP_MAP)
    return s.strip()


def _compact_text(norm_text: str) -> str:
    return _PUNCT_RE.sub("", norm_text)


def _is_subsequence(needle: str, haystack: str) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    it = iter(haystack)
    return all(ch in it for ch in needle)


def format_level(play_level: int, is_plus: bool = False) -> str:
    """Format a PJSK chart level for display (e.g. 30 -> '30', 30 + is_plus -> '30+')."""
    lv = int(play_level or 0)
    if lv <= 0:
        return "0"
    return f"{lv}+" if is_plus else str(lv)


def level_sort_value(play_level: int, is_plus: bool = False) -> float:
    """Return an exact sortable numeric level (e.g. 30 -> 30.0, 30+ -> 30.5)."""
    lv = int(play_level or 0)
    if lv <= 0:
        return 0.0
    return float(lv) + (0.5 if is_plus else 0.0)


def parse_level_value(raw: Any) -> float:
    """Parse an integer/float/string level (e.g. 30, 30.5, '30+', 'Lv.30＋') to exact float (.0 or .5)."""
    if raw is None or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return 0.0
        base = int(val)
        return float(base) + (0.5 if (val - base) >= 0.25 else 0.0)
    s = unicodedata.normalize("NFKC", str(raw)).strip()
    if not s:
        return 0.0
    s = re.sub(r"^lv\.?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", "", s)
    if s in ("0", "0.0"):
        return 0.0
    m = re.fullmatch(r"(\d{1,2})(\+)?", s)
    if m:
        lv = int(m.group(1))
        return level_sort_value(lv, bool(m.group(2)))
    try:
        val = float(s)
    except ValueError:
        return 0.0
    if val <= 0:
        return 0.0
    base = int(val)
    return float(base) + (0.5 if (val - base) >= 0.25 else 0.0)


def format_level_value(val: Any) -> str:
    """Format a parsed level value (e.g. 30.5 -> '30+', 30.0 -> '30', 0 -> '0')."""
    num = parse_level_value(val)
    if num <= 0:
        return "0"
    base = int(num)
    return format_level(base, (num - base) >= 0.25)


def normalize_config_level(raw: Any, min_level: float = 10.0, max_level: float = 45.0) -> Union[int, str]:
    """Normalize a user-configured max level to 0 (unlimited), int (e.g. 30), or str (e.g. '30+')."""
    num = parse_level_value(raw)
    if num <= 0:
        return 0
    num = max(min_level, min(max_level, num))
    base = int(num)
    if (num - base) >= 0.25:
        return f"{base}+"
    return base


@dataclass
class DifficultyInfo:
    difficulty: str
    play_level: int
    total_note_count: int
    is_plus: bool = False

    @property
    def level_label(self) -> str:
        return format_level(self.play_level, self.is_plus)

    @property
    def sort_level(self) -> float:
        return level_sort_value(self.play_level, self.is_plus)


@dataclass
class MusicEntry:
    id: int
    title: str
    pronunciation: str
    composer: str
    filler_sec: float
    difficulties: Dict[str, DifficultyInfo] = field(default_factory=dict)
    published_at: int = 0
    seq: int = 0
    units: List[str] = field(default_factory=list)
    title_zh: str = ""
    title_en: str = ""
    composer_en: str = ""
    lyricist: str = ""
    arranger: str = ""
    aliases: List[str] = field(default_factory=list)
    composer_aliases: List[str] = field(default_factory=list)
    # Precomputed normalized search fields: list of (norm, compact, weight_boost)
    _search_fields: List[Tuple[str, str, int]] = field(default_factory=list, repr=False)

    def sorted_difficulties(self) -> List[DifficultyInfo]:
        return [
            self.difficulties[d]
            for d in DIFFICULTY_ORDER
            if d in self.difficulties
        ]

    def level_for(self, difficulty: str = "") -> float:
        diff = (difficulty or "").strip().lower()
        if diff and diff != "all":
            info = self.difficulties.get(diff)
            return info.sort_level if info else 0.0
        if not self.difficulties:
            return 0.0
        return max(d.sort_level for d in self.difficulties.values())

    def rebuild_search_index(self) -> None:
        fields: List[Tuple[str, str, int]] = []
        seen = set()

        def _add(raw: str, boost: int) -> None:
            norm = _normalize_search_text(raw)
            if not norm or norm in seen:
                return
            seen.add(norm)
            fields.append((norm, _compact_text(norm), boost))

        _add(self.title, 30)
        _add(self.title_zh, 28)
        _add(self.title_en, 24)
        _add(self.pronunciation, 20)
        for al in self.aliases:
            _add(al, 26)
        _add(self.composer, 15)
        _add(self.composer_en, 14)
        if self.lyricist and self.lyricist != "-":
            _add(self.lyricist, 13)
        if self.arranger and self.arranger != "-":
            _add(self.arranger, 12)
        for cal in self.composer_aliases:
            _add(cal, 14)
        self._search_fields = fields


class MusicCatalog:
    """Downloads, caches, and searches Project Sekai JP music metadata, translations,
    aliases, and SUS charts."""

    def __init__(self, cache_dir: Path = CACHE_DIR, charts_dir: Path = CHARTS_DIR) -> None:
        self.cache_dir = cache_dir
        self.charts_dir = charts_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.charts_dir.mkdir(parents=True, exist_ok=True)
        self.musics: Dict[int, MusicEntry] = {}
        self._session = requests.Session()
        self._session.headers.update(HTTP_HEADERS)
        self._direct_session = requests.Session()
        self._direct_session.trust_env = False
        self._direct_session.headers.update(HTTP_HEADERS)
        self._preferred_chart_src_idx: int = 0
        self._last_chart_req_ts: float = 0.0
        self.composer_alias_store = ComposerAliasStore(
            cache_dir=self.cache_dir,
            data_dir=DATA_DIR,
            session=self._session,
        )

    def _download_json_from(
        self,
        filename: str,
        sources: List[str],
        remote_path: Optional[str] = None,
        force_refresh: bool = False,
        optional: bool = False,
    ) -> object:
        local_path = self.cache_dir / filename
        if local_path.exists() and not force_refresh:
            age_sec = time.time() - local_path.stat().st_mtime
            if age_sec < 86400 * 3:  # 3-day cache
                try:
                    return json.loads(local_path.read_text(encoding="utf-8"))
                except Exception:
                    pass

        rpath = remote_path or filename
        last_err: Optional[Exception] = None
        for base in sources:
            url = f"{base}/{rpath}"
            try:
                resp = self._session.get(url, timeout=15)
                resp.raise_for_status()
                data = resp.json()
                local_path.write_text(
                    json.dumps(data, ensure_ascii=False),
                    encoding="utf-8",
                )
                return data
            except Exception as exc:
                last_err = exc

        if local_path.exists():
            try:
                return json.loads(local_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        if optional:
            return {}
        raise RuntimeError(f"Failed to download {filename}: {last_err}")

    def _download_json(self, filename: str, force_refresh: bool = False) -> list:
        res = self._download_json_from(filename, MASTER_DB_SOURCES, force_refresh=force_refresh, optional=False)
        return res if isinstance(res, list) else []

    def _load_user_aliases(self) -> Dict[int, List[str]]:
        path = DATA_DIR / "music_aliases.json"
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            out: Dict[int, List[str]] = {}
            if isinstance(raw, dict):
                for k, v in raw.items():
                    try:
                        mid = int(k)
                    except ValueError:
                        continue
                    if isinstance(v, list):
                        out[mid] = [str(x).strip() for x in v if str(x).strip()]
            return out
        except Exception:
            return {}

    def _apply_composer_aliases(self, entries: Dict[int, MusicEntry]) -> None:
        for entry in entries.values():
            entry.composer_aliases = self.composer_alias_store.get_aliases_for_credit(
                entry.composer,
                entry.composer_en,
                entry.lyricist,
                entry.arranger,
            )
            entry.rebuild_search_index()

    def _collect_all_credits(self, entries: Dict[int, MusicEntry]) -> List[str]:
        credits: List[str] = []
        for entry in entries.values():
            for c in (entry.composer, entry.lyricist, entry.arranger):
                if c and c != "-":
                    credits.append(c)
        return credits

    def sync_unknown_composers(
        self,
        background: bool = False,
        on_complete: Optional[Callable[[Dict[str, List[str]]], None]] = None,
    ) -> Dict[str, List[str]]:
        """Look up Chinese names & aliases online for any P-masters not yet in the alias store."""
        if not self.musics:
            return {}
        credits = self._collect_all_credits(self.musics)
        unknown = self.composer_alias_store.find_unknown_creators(credits)
        if not unknown:
            return {}

        def _run() -> Dict[str, List[str]]:
            fetched = self.composer_alias_store.fetch_and_cache_unknown(credits)
            if fetched:
                self._apply_composer_aliases(self.musics)
            if on_complete is not None:
                try:
                    on_complete(fetched)
                except Exception:
                    pass
            return fetched

        if background:
            threading.Thread(target=_run, daemon=True).start()
            return {}
        return _run()

    def load(
        self,
        force_refresh: bool = False,
        sync_new_composers: bool = True,
        background_composer_sync: bool = False,
        on_composer_sync: Optional[Callable[[Dict[str, List[str]]], None]] = None,
    ) -> Dict[int, MusicEntry]:
        musics_raw = self._download_json("musics.json", force_refresh=force_refresh)
        diffs_raw = self._download_json("musicDifficulties.json", force_refresh=force_refresh)
        music_tags_raw = self._download_json_from(
            "musicTags.json",
            MASTER_DB_SOURCES,
            force_refresh=force_refresh,
            optional=True,
        )

        # Optional translations (gracefully degraded if offline)
        zh_cn_raw = self._download_json_from(
            "i18n_zh_cn_music_titles.json",
            I18N_SOURCES,
            remote_path="zh-CN/music_titles.json",
            force_refresh=force_refresh,
            optional=True,
        )
        zh_tw_raw = self._download_json_from(
            "i18n_zh_tw_music_titles.json",
            I18N_SOURCES,
            remote_path="zh-TW/music_titles.json",
            force_refresh=force_refresh,
            optional=True,
        )
        en_titles_raw = self._download_json_from(
            "i18n_en_music_titles.json",
            I18N_SOURCES,
            remote_path="en/music_titles.json",
            force_refresh=force_refresh,
            optional=True,
        )
        en_musics_raw = self._download_json_from(
            "en_musics.json",
            EN_MASTER_DB_SOURCES,
            remote_path="musics.json",
            force_refresh=force_refresh,
            optional=True,
        )

        zh_cn_map: Dict[str, str] = zh_cn_raw if isinstance(zh_cn_raw, dict) else {}
        zh_tw_map: Dict[str, str] = zh_tw_raw if isinstance(zh_tw_raw, dict) else {}
        en_titles_map: Dict[str, str] = en_titles_raw if isinstance(en_titles_raw, dict) else {}
        en_music_by_id: Dict[int, dict] = {}
        if isinstance(en_musics_raw, list):
            for em in en_musics_raw:
                try:
                    en_music_by_id[int(em["id"])] = em
                except Exception:
                    pass

        unit_rank = {u: idx for idx, u in enumerate(UNIT_ORDER)}
        tags_by_mid: Dict[int, List[str]] = {}
        if isinstance(music_tags_raw, list):
            for tag_item in music_tags_raw:
                try:
                    t_mid = int(tag_item["musicId"])
                    tag_name = str(tag_item.get("musicTag", "")).strip().lower()
                except Exception:
                    continue
                if not tag_name or tag_name == "all":
                    continue
                bucket = tags_by_mid.setdefault(t_mid, [])
                if tag_name not in bucket:
                    bucket.append(tag_name)
            for bucket in tags_by_mid.values():
                bucket.sort(key=lambda u: unit_rank.get(u, 999))

        user_aliases = self._load_user_aliases()
        self.composer_alias_store.reload()

        entries: Dict[int, MusicEntry] = {}
        for m in musics_raw:
            mid = int(m["id"])
            mid_s = str(mid)
            title = str(m.get("title", f"Music {mid}"))
            composer = str(m.get("composer", ""))
            lyricist = str(m.get("lyricist", "") or "").strip()
            arranger = str(m.get("arranger", "") or "").strip()
            title_zh = str(zh_cn_map.get(mid_s, "") or "").strip()
            title_tw = str(zh_tw_map.get(mid_s, "") or "").strip()
            em = en_music_by_id.get(mid, {})
            title_en = str(en_titles_map.get(mid_s, "") or em.get("title", "") or "").strip()
            composer_en = str(em.get("composer", "") or "").strip()

            aliases: List[str] = []
            if title_tw and title_tw != title_zh and title_tw != title:
                aliases.append(title_tw)
            if mid in BUILTIN_MUSIC_ALIASES:
                aliases.extend(BUILTIN_MUSIC_ALIASES[mid])
            if mid in user_aliases:
                aliases.extend(user_aliases[mid])
            # Deduplicate preserving order
            dedup_aliases: List[str] = []
            seen_al = set()
            for al in aliases:
                if al and al not in seen_al:
                    seen_al.add(al)
                    dedup_aliases.append(al)

            dedup_comp = self.composer_alias_store.get_aliases_for_credit(
                composer,
                composer_en,
                lyricist,
                arranger,
            )

            entry = MusicEntry(
                id=mid,
                title=title,
                pronunciation=str(m.get("pronunciation", "")),
                composer=composer,
                filler_sec=float(m.get("fillerSec", 0.0) or 0.0),
                published_at=int(m.get("publishedAt", 0) or 0),
                seq=int(m.get("seq", 0) or 0),
                units=tags_by_mid.get(mid) or (["other"] if tags_by_mid else []),
                title_zh=title_zh,
                title_en=title_en,
                composer_en=composer_en,
                lyricist=lyricist,
                arranger=arranger,
                aliases=dedup_aliases,
                composer_aliases=dedup_comp,
            )
            entry.rebuild_search_index()
            entries[mid] = entry

        for d in diffs_raw:
            mid = int(d["musicId"])
            if mid not in entries:
                continue
            diff_name = str(d["musicDifficulty"]).lower()
            entries[mid].difficulties[diff_name] = DifficultyInfo(
                difficulty=diff_name,
                play_level=int(d.get("playLevel", 0)),
                total_note_count=int(d.get("totalNoteCount", 0)),
                is_plus=bool(d.get("isPlus", False)),
            )

        self.musics = entries

        if sync_new_composers:
            credits = self._collect_all_credits(self.musics)
            unknown = self.composer_alias_store.find_unknown_creators(credits)
            if unknown:
                use_bg = background_composer_sync or len(unknown) > 10
                self.sync_unknown_composers(background=use_bg, on_complete=on_composer_sync)

        return self.musics

    def available_level_labels(self, min_level: int = 10) -> List[str]:
        """Return sorted unique level labels (>= min_level) present in the loaded catalog."""
        vals = set()
        for lv in range(max(1, min_level), 39):
            vals.add(float(lv))
        for m in self.musics.values():
            for d in m.difficulties.values():
                if d.play_level >= min_level:
                    vals.add(d.sort_level)
        return [format_level_value(v) for v in sorted(vals)]

    def search(
        self,
        query: str = "",
        limit: int = 80,
        unit: str = "",
        difficulty: str = "",
        sort_by: str = "release",
        sort_dir: str = "desc",
    ) -> List[MusicEntry]:
        if not self.musics:
            self.load()
        q_raw = (query or "").strip()
        unit_norm = (unit or "").strip().lower()
        diff_norm = (difficulty or "").strip().lower()
        sort_mode = (sort_by or "release").strip().lower()
        if sort_mode not in ("release", "level"):
            sort_mode = "release"
        reverse = (sort_dir or "desc").strip().lower() != "asc"

        items = list(self.musics.values())
        if unit_norm and unit_norm != "all":
            items = [m for m in items if unit_norm in m.units]
        if diff_norm and diff_norm != "all":
            items = [m for m in items if diff_norm in m.difficulties]

        def _sort_key(m: MusicEntry) -> Tuple[Any, ...]:
            if sort_mode == "level":
                master_lv = m.difficulties["master"].sort_level if "master" in m.difficulties else 0.0
                return (m.level_for(diff_norm), master_lv, m.published_at, m.seq, m.id)
            return (m.published_at, m.seq, m.id)

        if not q_raw:
            items.sort(key=_sort_key, reverse=reverse)
            return items if limit <= 0 else items[:limit]

        q_norm = _normalize_search_text(q_raw)
        q_compact = _compact_text(q_norm)
        q_tokens = [t for t in re.split(r"\s+", q_norm) if t]

        scored: List[Tuple[float, MusicEntry]] = []

        for m in items:
            if not m._search_fields:
                m.rebuild_search_index()
            id_str = str(m.id)
            best = 0.0

            if q_raw == id_str:
                best = 1000.0
            elif q_raw.isdigit() and q_raw in id_str:
                best = max(best, 620.0)

            for norm, compact, boost in m._search_fields:
                if q_norm == norm or (q_compact and q_compact == compact):
                    best = max(best, 900.0 + boost)
                elif norm.startswith(q_norm) or (q_compact and compact.startswith(q_compact)):
                    best = max(best, 800.0 + boost)
                elif q_norm in norm or (q_compact and q_compact in compact):
                    best = max(best, 700.0 + boost)
                elif len(q_tokens) > 1 and all(tok in norm for tok in q_tokens):
                    best = max(best, 660.0 + boost)
                elif len(q_compact) >= 2 and _is_subsequence(q_compact, compact):
                    # Reward tighter subsequence coverage
                    density = len(q_compact) / max(1, len(compact))
                    best = max(best, 520.0 + boost + density * 80.0)
                elif len(q_compact) >= 2:
                    # Fuzzy similarity via SequenceMatcher for typos / partial translations
                    ratio = SequenceMatcher(None, q_compact, compact).ratio()
                    min_ratio = 0.56 if len(q_compact) <= 3 else 0.48
                    if ratio >= min_ratio:
                        best = max(best, 300.0 + ratio * 180.0 + boost * 0.5)

            if best > 0.0:
                scored.append((best, m))

        if sort_mode == "level":
            strong = [m for sc, m in scored if sc >= 620.0]
            weak = [(sc, m) for sc, m in scored if sc < 620.0]
            strong.sort(key=_sort_key, reverse=reverse)
            weak.sort(key=lambda x: (-x[0], -x[1].id))
            ordered = strong + [m for _, m in weak]
        else:
            # Preserve relevance ranking while breaking equal-score ties (e.g. composer searches) by release order
            scored.sort(key=lambda x: _sort_key(x[1]), reverse=reverse)
            scored.sort(key=lambda x: -x[0])
            ordered = [m for _, m in scored]

        return ordered if limit <= 0 else ordered[:limit]

    def get_chart_path(self, music_id: int, difficulty: str) -> Path:
        diff = difficulty.lower()
        return self.charts_dir / f"{music_id:04d}_{diff}.sus"

    def _fetch_chart_once(self, url: str, timeout: float = 20.0) -> str:
        """Fetch chart text from a single URL, falling back to direct connection on proxy/SSL errors."""
        now = time.monotonic()
        gap = 0.25 - (now - self._last_chart_req_ts)
        if gap > 0:
            time.sleep(gap)
        self._last_chart_req_ts = time.monotonic()

        sessions = [self._session]
        # If system proxy env is active, keep direct session as immediate fallback for proxy/TLS EOF issues
        if any(
            self._session.proxies.get(k)
            for k in ("http", "https")
        ) or any(
            os.environ.get(k)
            for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")
        ):
            sessions.append(self._direct_session)

        last_exc: Optional[Exception] = None
        for sess_idx, sess in enumerate(sessions):
            try:
                resp = sess.get(url, timeout=timeout)
                resp.raise_for_status()
                text = resp.text
                if "#BPM" not in text and "#000" not in text:
                    raise RuntimeError(f"Unexpected chart payload from {url}")
                return text
            except requests.HTTPError as exc:
                # HTTP 404/403 from origin won't be fixed by bypassing proxy unless proxy returned 403/407
                status = exc.response.status_code if exc.response is not None else 0
                last_exc = exc
                if status in (404, 410):
                    break
                if sess_idx == 0 and len(sessions) > 1 and status in (403, 407, 429, 502, 503, 504):
                    continue
                break
            except Exception as exc:
                last_exc = exc
                continue
        assert last_exc is not None
        raise last_exc

    def fetch_sus(self, music_id: int, difficulty: str, force_refresh: bool = False) -> Path:
        """Download and cache the SUS chart text with multi-mirror fallback and exponential backoff."""
        diff = difficulty.lower()
        local_path = self.get_chart_path(music_id, diff)
        if local_path.exists() and not force_refresh and local_path.stat().st_size > 100:
            return local_path

        num_sources = len(CHART_ASSET_TEMPLATES)
        order = [
            (self._preferred_chart_src_idx + offset) % num_sources
            for offset in range(num_sources)
        ]

        errors: List[str] = []
        backoff_schedule = (0.0, 1.2, 3.0)
        for attempt, delay in enumerate(backoff_schedule):
            if delay > 0:
                time.sleep(delay)
            all_404 = True
            for src_idx in order:
                url = CHART_ASSET_TEMPLATES[src_idx].format(music_id=music_id, diff=diff)
                try:
                    text = self._fetch_chart_once(url, timeout=20.0)
                    local_path.write_text(text, encoding="utf-8")
                    self._preferred_chart_src_idx = src_idx
                    return local_path
                except requests.HTTPError as exc:
                    status = exc.response.status_code if exc.response is not None else 0
                    if status != 404:
                        all_404 = False
                    errors.append(f"try{attempt + 1} [{url}]: HTTP {status}")
                except Exception as exc:
                    all_404 = False
                    errors.append(f"try{attempt + 1} [{url}]: {type(exc).__name__}: {exc}")
            if all_404:
                break

        detail = " | ".join(errors[-4:])
        raise RuntimeError(f"Failed to download chart {music_id:04d}_{diff} from all mirrors: {detail}")
