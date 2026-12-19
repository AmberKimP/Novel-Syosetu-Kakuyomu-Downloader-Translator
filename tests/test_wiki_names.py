"""위키 문서에서 등장인물 이름을 뽑아 한국어로 옮기기."""
import time

import pytest

from glossary import wiki_names as w

HTML = """
<h2>あらすじ</h2><dl><dt>第1巻</dt><dt>序章 太郎（じょしょう たろう）</dt></dl>
<div class="mw-heading"><h2>登場人物</h2></div>
<h3>清滝一門</h3>
<dl><dt>九頭竜 八一（くずりゅう やいち）<sup class="reference">[1]</sup></dt><dd>主人公</dd>
<dt>空 銀子（そら ぎんこ）</dt><dt>シャルロット・イゾアール</dt><dt>名人</dt></dl>
<h2>制作背景</h2><dl><dt>白鳥 士郎（しらとり しろう）</dt></dl>
"""


def _papago(text):
    table = {'シャルロット': '샤를롯', 'イゾアール': '이조아르', 'アリス': '앨리스'}
    return "\n".join(table.get(x[:-2], '?') + ' 씨' for x in text.split("\n"))


class _Session:
    def __init__(self, pages):
        self.pages = pages

    def get(self, url, params=None, **_k):
        page = self.pages.get(params['page'])
        body = {'parse': {'title': params['page'], 'text': page}} if page is not None else {'error': {'code': 'missingtitle'}}
        return type('R', (), {'raise_for_status': lambda s: None, 'json': lambda s: body})()


@pytest.mark.parametrize('kana, ko', [
    ('くずりゅう', '쿠즈류'), ('さとう', '사토'), ('いのうえ', '이노우에'), ('まつうら', '마츠우라'), ('ふくうら', '후쿠우라'), ('ゆうき', '유키'), ('おおうち', '오우치'),
    ('おおおか', '오오카'), ('ひろおか', '히로오카'), ('りゅうえん', '류엔'), ('とおる', '토오루'), ('おおた', '오타'), ('しょういち', '쇼이치'),
    ('はっとり', '핫토리'), ('ぎんこ', '긴코'), ('すゞ', '스즈'), ('せいいち', '세이이치'), ('アーサー', '아사'), ('abc', ''),
])
def test_kana_to_hangul(kana, ko):
    assert w.kana_to_hangul(kana) == ko


@pytest.mark.parametrize('url', [
    'https://ja.wikipedia.org/wiki/%E7%9B%BE_A!#%E7%99%BB', 'ja.wikipedia.org/wiki/盾_A!',
    'https://ja.m.wikipedia.org/wiki/盾_A!', 'https://ja.wikipedia.org/w/index.php?title=盾_A!&action=view',
])
def test_title_from_url(url):
    assert w.title_from_url(url) == '盾 A!'


@pytest.mark.parametrize('url', ['', 'https://ja.wikipedia.org.evil.com/wiki/A', 'file:///wiki/A', 'https://ja.wikipedia.org/'])
def test_bad_url(url):
    with pytest.raises(w.WikiNamesError):
        w.title_from_url(url)


def test_reads_only_character_section():
    terms, skipped = w.fetch_character_terms('https://ja.wikipedia.org/wiki/X', _Session({'X': HTML}), _papago)
    assert terms == {
        '九頭竜八一': '쿠즈류 야이치', '九頭竜': '쿠즈류', '八一': '야이치',
        '空銀子': '소라 긴코', '銀子': '긴코',        # 空 한 글자는 일반 단어라 따로 넣지 않는다
        'シャルロット・イゾアール': '샤를롯 이조아르', 'シャルロット': '샤를롯', 'イゾアール': '이조아르',
    }
    assert skipped == ['名人']


def test_follows_separate_character_page():
    page = '<h2>登場人物</h2><div class="hatnote">詳細は<a title="Xの登場人物">Xの登場人物</a>を参照</div><h2>他</h2>'
    other = '<h2>主人公</h2><dl><dt>岩谷 尚文（いわたに なおふみ）</dt></dl>'
    terms, _ = w.fetch_character_terms('https://ja.wikipedia.org/wiki/X', _Session({'X': page, 'Xの登場人物': other}), _papago)
    assert terms['岩谷尚文'] == '이와타니 나오후미'


def test_errors():
    for pages in ({}, {'X': '<h2>概要</h2>'}):
        with pytest.raises(w.WikiNamesError):
            w.fetch_character_terms('https://ja.wikipedia.org/wiki/X', _Session(pages), _papago)


def test_entry_shapes():
    parse = lambda t: [(f, r) for f, _p, r in w.parse_entry(t)[0]]
    assert parse('キリト（Kirito） / 桐ヶ谷 和人（きりがや かずと）') == [('キリト', None), ('桐ヶ谷和人', ['きりがや', 'かずと'])]
    assert parse('メルティ＝メルロマルク（別名）') == [('メルティ＝メルロマルク', None)]
    assert w.parse_entry('大賢者（エイチアルモノ）') == ([], ['大賢者'])
    assert w.parse_entry('サキュバスたち') == ([], [])


def test_odd_markup():
    parse = lambda t: [(f, r) for f, _p, r in w.parse_entry(t)[0]]
    yamada = [('山田太郎', ['やまだ', 'たろう'])]
    assert parse('「剣聖」 山田 太郎（やまだ たろう）') == yamada
    assert parse('山田 太郎〈やまだ たろう〉') == yamada
    assert parse('山田 太郎（やまだ たろう 声：X）') == yamada
    assert parse('アスナ：戸松遥') == [('アスナ', None)]
    assert parse('九頭竜（くずりゅう） 八一（やいち）') == [('九頭竜八一', ['くずりゅう', 'やいち'])]
    assert [f for f, _ in parse('佐藤（さとう）・鈴木（すずき）')] == ['佐藤', '鈴木']
    assert w.parse_entry('「大賢者」「捕食者」') == ([], ['「大賢者」「捕食者」'])


def test_huge_entry_is_fast():
    start = time.perf_counter()
    w.parse_entry('漢' * 20000)
    assert time.perf_counter() - start < 1


def test_song_section_is_not_characters_and_short_names_are_reported():
    page = ('<h2>登場人物</h2><dl><dt>空（そら）</dt><dt>ヴァン（Van）</dt></dl>'
            '<h2>キャラクターソング</h2><dl><dt>スターライト</dt></dl>')
    terms, skipped = w.fetch_character_terms('https://ja.wikipedia.org/wiki/X', _Session({'X': page}), lambda t: 'error')
    assert list(terms) == ['ヴァン'] and skipped == ['空']


def test_katakana_falls_back_when_papago_fails():
    names = w.parse_entry('アリス')[0]
    assert w.build_terms(names, _papago) == {'アリス': '앨리스'}
    for broken in (lambda t: 'error', lambda t: 'a\nb', lambda t: 1 / 0):
        assert w.build_terms(names, broken) == {'アリス': '아리스'}


def test_short_hiragana_name_is_not_registered_alone():
    terms = w.build_terms(w.parse_entry('雛鶴 あい（ひなつる あい）')[0], _papago)
    assert terms == {'雛鶴あい': '히나츠루 아이', '雛鶴': '히나츠루'}
