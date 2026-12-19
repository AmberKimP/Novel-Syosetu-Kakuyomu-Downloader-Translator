"""일본어 위키백과 작품 문서의 '등장인물' 절에서 이름을 뽑아 용어집(일본어 -> 한국어)을 만든다.

- 한자 이름은 문서에 적힌 히라가나 읽기를 한글로 옮긴다: 九頭竜 八一（くずりゅう やいち） -> 쿠즈류 야이치
- 가타카나 이름은 파파고로 옮기고(アリス -> 앨리스), 실패하면 글자 단위로 옮긴다.
- 풀네임·성·이름을 함께 만든다. 풀네임 번역은 성·이름 번역을 이어 붙여, 따로 불러도 같은 이름이 된다.
"""
import re
from itertools import takewhile
from urllib.parse import parse_qs, unquote, urlsplit

from bs4 import BeautifulSoup

from system.net_events import TracedSession
from trans.trans_check_jp.hangul_utils import attach_jongsung

API_URL = "https://ja.wikipedia.org/w/api.php"
_HOSTS = ("ja.wikipedia.org", "ja.m.wikipedia.org")
_HEADERS = {"User-Agent": "Mozilla/5.0"}
TIMEOUT = 20
MAX_NAME_LEN = 40
MAX_ENTRY_LEN = 500
_PAPAGO_LINES = 40

_CHAR_HEADING = re.compile(r"登場人物|主要人物|キャラクター(?!ソング|デザイン|原案|グッズ|商品|人気|ボイス|CD)")
_SEP = re.compile(r"[\s・･＝=]+")
_KANA_NAME = re.compile(r"[ぁ-ゖゝゞァ-ヺーヽヾ\s・･＝=]+")
_HIRAGANA = re.compile(r"[ぁ-ゖゝゞー]+")
_KATAKANA = re.compile(r"[ァ-ヺ]")
_KANJI_NAME = re.compile(r"[一-鿿㐀-䶿豈-﫿々〆ヶヵノぁ-ゖゝゞァ-ヺーヽヾ\s・･＝=]+")
_JAPANESE = re.compile(r"[ぁ-ゖァ-ヺ一-鿿㐀-䶿豈-﫿々]")
_KANJI = re.compile(r"[一-鿿㐀-䶿豈-﫿々]")
_HANGUL_ONLY = re.compile(r"[가-힣]+(?: [가-힣]+)*")
_HONORIFIC = re.compile(r"\s*(?:씨|님|양|군)$")
# 이름 사이의 전치사: 풀네임에는 넣되 따로 등록하지 않는다
_NAME_PARTICLES = {"フォン", "ヴァン", "ファン", "デル", "デラ", "ディ", "ドゥ", "ラ", "ル", "ド", "デ"}


class WikiNamesError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 실패 사유."""


# ---------- 가나 -> 한글 ----------
def _rows(table):
    out = {}
    for line in table.split(";"):
        kana, hangul = line.split(":")
        out.update(zip(kana.split(), hangul.split()))
    return out


_KANA = _rows(
    "ア イ ウ エ オ:아 이 우 에 오;カ キ ク ケ コ:카 키 쿠 케 코;サ シ ス セ ソ:사 시 스 세 소;"
    "タ チ ツ テ ト:타 치 츠 테 토;ナ ニ ヌ ネ ノ:나 니 누 네 노;ハ ヒ フ ヘ ホ:하 히 후 헤 호;"
    "マ ミ ム メ モ:마 미 무 메 모;ヤ ユ ヨ:야 유 요;ラ リ ル レ ロ:라 리 루 레 로;"
    "ワ ヰ ヱ ヲ ヴ:와 이 에 오 부;ガ ギ グ ゲ ゴ:가 기 구 게 고;ザ ジ ズ ゼ ゾ:자 지 즈 제 조;"
    "ダ ヂ ヅ デ ド:다 지 즈 데 도;バ ビ ブ ベ ボ:바 비 부 베 보;パ ピ プ ペ ポ:파 피 푸 페 포;"
    "キャ キュ キョ:캬 큐 쿄;シャ シュ ショ シェ:샤 슈 쇼 셰;チャ チュ チョ チェ:차 추 초 체;"
    "ニャ ニュ ニョ:냐 뉴 뇨;ヒャ ヒュ ヒョ:햐 휴 효;ミャ ミュ ミョ:먀 뮤 묘;リャ リュ リョ:랴 류 료;"
    "ギャ ギュ ギョ:갸 규 교;ジャ ジュ ジョ ジェ:자 주 조 제;ヂャ ヂュ ヂョ:자 주 조;"
    "ビャ ビュ ビョ:뱌 뷰 뵤;ピャ ピュ ピョ:퍄 퓨 표;ファ フィ フェ フォ フュ:파 피 페 포 퓨;"
    "ヴァ ヴィ ヴェ ヴォ:바 비 베 보;ティ トゥ ディ ドゥ デュ:티 투 디 두 듀;"
    "ウィ ウェ ウォ:위 웨 워;ツァ ツィ ツェ ツォ:차 치 체 초;クァ クィ クェ クォ:콰 퀴 퀘 쿼;"
    "ァ ィ ゥ ェ ォ ャ ュ ョ ヮ:아 이 우 에 오 야 유 요 와"
)
_U_VOWEL = set("オコソトノホモヨロゴゾドボポウクスツヌフムユルグズヅブプォョュ")


def _is_long_vowel(kana, i):
    """kana[i] 가 앞소리를 늘이기만 하는 う·お 인가 (さとう, りゅう, おおた).

    다른 낱말의 첫소리는 아니다: 井上 いのうえ, 松浦 まつうら, 福浦 ふくうら, 広岡 ひろおか."""
    c, prev, nxt = kana[i], kana[i - 1] if i else "", kana[i + 1:i + 2]
    if c == "オ":
        return i == 1 and prev == "オ"
    if c != "ウ" or not prev or prev not in _U_VOWEL or prev == "ツ" or nxt in tuple("ァィェォ"):
        return False
    return kana[i + 1:] != "エ" and not (nxt == "ラ" and prev in "クスヌフムユルグズブプ")


def kana_to_hangul(text):
    """가나 낱말 하나를 한글로 옮긴다. 긴소리는 적지 않는다 (さとう -> 사토). 모르는 글자가 있으면 ''."""
    kana = "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" or c in "ゝゞ" else c for c in text)
    # 반복 부호: すゞ -> スズ
    chars = []
    for c in kana:
        if c in "ヽヾ" and chars:
            prev = chars[-1]
            c = chr(ord(prev) + 1) if c == "ヾ" and chr(ord(prev) + 1) in "ガギグゲゴザジズゼゾダヂヅデドバビブベボ" else prev
        chars.append(c)
    kana = "".join(chars)

    out = ""
    dropped = False
    i = 0
    while i < len(kana):
        c = kana[i]
        nxt = kana[i + 1:i + 2]
        if c == "ー":
            pass
        elif not dropped and _is_long_vowel(kana, i):
            dropped = True    # 바로 다음 모음은 남긴다: 大内 おおうち -> 오우치
            i += 1
            continue
        elif c == "ン":
            out = out[:-1] + attach_jongsung(out[-1], "ㄴ") if out else "은"
        elif c == "ッ":
            if out and nxt:
                out = out[:-1] + attach_jongsung(out[-1], "ㅅ")
        elif kana[i:i + 2] in _KANA and len(kana[i:i + 2]) == 2:
            out += _KANA[kana[i:i + 2]]
            i += 1
        elif c in _KANA:
            out += _KANA[c]
        else:
            return ""
        dropped = False
        i += 1
    return out if _HANGUL_ONLY.fullmatch(out) else ""


# ---------- 문서 읽기 ----------
def title_from_url(url):
    """위키 링크에서 문서 제목을 꺼낸다. 일본어 위키백과 문서가 아니면 WikiNamesError."""
    url = (url or "").strip()
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        raise WikiNamesError("링크 형식이 올바르지 않습니다.") from None
    if parts.scheme not in ("http", "https") or host not in _HOSTS:
        raise WikiNamesError("일본어 위키백과(ja.wikipedia.org) 링크만 사용할 수 있습니다.")
    if parts.path.startswith("/wiki/"):
        title = unquote(parts.path[len("/wiki/"):])
    else:
        title = (parse_qs(parts.query).get("title") or [""])[0]
    title = title.replace("_", " ").strip()
    if not title:
        raise WikiNamesError("링크에서 문서 제목을 찾을 수 없습니다.")
    return title


def fetch_page(title, session):
    """문서의 (제목, HTML). 넘겨주기 문서는 따라간다."""
    try:
        res = session.get(API_URL, params={
            "action": "parse", "format": "json", "formatversion": 2, "redirects": 1, "prop": "text", "page": title,
        }, headers=_HEADERS, timeout=TIMEOUT)
        res.raise_for_status()
        data = res.json()
    except Exception as e:
        raise WikiNamesError(f"위키 문서를 가져오지 못했습니다: {type(e).__name__}") from e
    if "error" in data:
        if data["error"].get("code") == "missingtitle":
            raise WikiNamesError(f"위키에 '{title}' 문서가 없습니다.")
        raise WikiNamesError(f"위키 오류: {data['error'].get('info', '')}")
    page = data.get("parse") or {}
    return page.get("title", title), page.get("text", "")


def extract_entries(title, html):
    """등장인물 절의 항목 이름들과, 그 절이 가리키는 별도 등장인물 문서 제목들: ([문자열], [제목])."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("sup.reference, style, script, .mw-editsection, #toc"):
        tag.decompose()
    whole_page = bool(_CHAR_HEADING.search(title))
    level = 1 if whole_page else 0    # 지금 안에 있는 등장인물 절의 제목 단계 (0 = 밖)
    entries, linked = [], []
    for tag in soup.find_all(["h2", "h3", "h4", "h5", "h6", "dt", "div"]):
        if tag.name == "dt":
            if level:
                entries.append(tag.get_text())
        elif tag.name == "div":
            if level and {"hatnote", "rellink"} & set(tag.get("class") or []):
                for a in tag.find_all("a"):
                    name = (a.get("title") or "").split("#")[0].strip()
                    if name != title and _CHAR_HEADING.search(name) and name not in linked:
                        linked.append(name)
        elif not whole_page:
            depth = int(tag.name[1])
            if level and depth <= level:
                level = 0
            if not level and _CHAR_HEADING.search(tag.get_text()):
                level = depth
    return entries, linked


def _split_outside_parens(text):
    """'A（a、b） / B（b）' -> ['A（a、b）', 'B（b）']"""
    parts, depth, cur = [], 0, ""
    for c in text:
        if c in "（(":
            depth += 1
        elif c in "）)":
            depth = max(0, depth - 1)
        if depth == 0 and c in "/／、,，→⇒":
            parts.append(cur)
            cur = ""
        else:
            cur += c
    return [p.strip() for p in (*parts, cur) if p.strip()]


def parse_entry(text):
    """항목 글에서 이름을 읽는다: ([(이름, 이름 조각들, 읽기 조각들 또는 None)], [읽을 수 없어 건너뛴 이름]).

    읽기 조각이 None 이면 이름 자체가 가나다."""
    names, skipped = [], []
    text = text[:MAX_ENTRY_LEN]    # 훼손된 문서의 아주 긴 항목에서 정규식이 오래 걸리지 않게
    text = re.sub(r"\s+", " ", text).translate(str.maketrans("〈〉(", "（）（")).replace(")", "）")
    text = re.sub(r"）\s*・", "）／", text)    # 佐藤（さとう）・鈴木（すずき）
    for piece in _split_outside_parens(text):
        bare = re.sub(r"^(?:[「『][^」』]*[」』]\s*)+", "", piece)    # 앞에 붙은 별명: 「剣聖」山田 太郎
        pairs = re.findall(r"([^（）]+)（([ぁ-ゖゝゞー]+)）", bare)
        if len(pairs) > 1:    # 九頭竜（くずりゅう） 八一（やいち）
            bare = f"{' '.join(n.strip() for n, _ in pairs)}（{' '.join(r for _, r in pairs)}）"
        m = re.match(r"([^（：:]+)(?:（([^（）]*))?", bare)
        name = m.group(1).strip(" ・･＝=") if m else ""
        if not name or len(name) > MAX_NAME_LEN:
            if _JAPANESE.search(piece):
                skipped.append(piece[:MAX_NAME_LEN])
            continue
        full = re.sub(r"\s+", "", name)    # 본문에는 띄어 쓰지 않는다. ・＝ 는 문서에 적힌 그대로 둔다
        parts = [p for p in _SEP.split(name) if p]
        if _KANA_NAME.fullmatch(name):
            if not name.endswith("たち"):    # サキュバスたち 같은 무리 이름
                names.append((full, parts, None))
            continue
        # '（やまだ たろう 声：X）'처럼 뒤에 다른 말이 붙으면 앞의 가나까지만 읽는다
        first = re.split(r"[、,，/／;；:：]", (m.group(2) or ""))[0]
        reading = " ".join(takewhile(_KANA_NAME.fullmatch, first.split()))
        # 읽기가 가타카나뿐이면 이름의 읽기가 아니라 덧붙인 뜻풀이일 때가 많다: 大賢者（エイチアルモノ）
        if _KANJI.search(name) and _KANJI_NAME.fullmatch(name) and re.search(r"[ぁ-ゖ]", reading):
            names.append((full, parts, [p for p in _SEP.split(reading) if p]))
        elif _JAPANESE.search(name):
            skipped.append(name)
    return names, skipped


# ---------- 이름 -> 용어집 ----------
def _papago(text):
    from trans.trans import Translator
    return Translator(text)


def translate_katakana(words, translate=_papago):
    """가타카나 이름 낱말들의 {낱말: 한국어}. 'さん'을 붙여 일반 단어가 아닌 이름으로 옮기게 한다 (クロ -> 크로)."""
    out = {}
    words = list(dict.fromkeys(words))
    for i in range(0, len(words), _PAPAGO_LINES):
        group = words[i:i + _PAPAGO_LINES]
        try:
            lines = str(translate("\n".join(w + "さん" for w in group))).split("\n")
        except Exception:
            lines = []
        if len(lines) != len(group):
            continue
        for word, line in zip(group, lines):
            ko = _HONORIFIC.sub("", line.strip())
            if _HANGUL_ONLY.fullmatch(ko):
                out[word] = ko
    return out


def _usable_alone(part):
    """성·이름만 따로 등록해도 되는 말인가. 짧은 말은 일반 단어와 겹친다 (空 = 하늘, あい = あいつ 의 일부)."""
    if part in _NAME_PARTICLES or len(part) < 2:
        return False
    return not (_HIRAGANA.fullmatch(part) and len(part) < 3)


def build_terms(names, translate=_papago):
    """parse_entry 의 이름들로 {일본어: 한국어}를 만든다. 같은 원어는 먼저 나온 것을 쓴다."""
    katakana = [p for _full, parts, reading in names if reading is None for p in parts if _KATAKANA.search(p)]
    known = translate_katakana(katakana, translate) if katakana else {}
    terms = {}
    for full, parts, reading in names:
        targets = [known.get(p) or kana_to_hangul(p) for p in (reading or parts)]
        if not targets or not all(targets):
            continue
        if len(parts) > 1 or _usable_alone(full) or full in _NAME_PARTICLES and len(full) > 1:
            terms.setdefault(full, " ".join(targets))
        if len(parts) > 1 and len(parts) == len(targets):
            for part, target in zip(parts, targets):
                if _usable_alone(part):
                    terms.setdefault(part, target)
    return terms


def fetch_character_terms(url, session=None, translate=_papago):
    """위키 링크 -> ({일본어: 한국어}, [등록하지 않은 이름]). 실패하면 WikiNamesError."""
    title = title_from_url(url)
    session = session or TracedSession()
    entries, linked = extract_entries(*fetch_page(title, session))
    for other in linked[:3]:    # 등장인물이 따로 떨어진 문서 ('○○の登場人物')
        try:
            entries += extract_entries(*fetch_page(other, session))[0]
        except WikiNamesError:
            if not entries:
                raise
    names, skipped = [], []
    for entry in entries:
        found, missed = parse_entry(entry)
        names += found
        skipped += missed
    if not names and not skipped:
        raise WikiNamesError("이 문서에서 등장인물 목록을 찾지 못했습니다.")
    terms = build_terms(names, translate)
    skipped += [full for full, _parts, _reading in names if full not in terms]    # 空（そら）처럼 너무 짧은 이름
    return terms, list(dict.fromkeys(skipped))
