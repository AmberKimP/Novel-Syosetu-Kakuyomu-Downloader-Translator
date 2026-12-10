import os
import tempfile
from unittest import mock

from trans.trans_ai_utils import split_text_by_episodes, split_text_by_lines, expand_dot_ruby_tags
from trans.trans_ai import chunk_utils, config


def ep(n, size):
    return '+---+\n' + f'제{n}화\n' + ('가' * size + '\n')


def test_pack_whole_episodes_normal():
    text = ep(1, 40) + ep(2, 40) + ep(3, 40)
    chunks = split_text_by_episodes(text, 100)
    assert len(chunks) == 3 or all(c.count('+---+') >= 1 for c in chunks)
    assert ''.join(chunks) == text
    for c in chunks:
        assert c.startswith('+---+')
    chunks = split_text_by_episodes(text, 110)
    assert [c.count('+---+') for c in chunks] == [2, 1]


def test_pack_raw():
    def r(n, size):
        return '=' * 30 + f'\n제{n}화\n' + '=' * 30 + '\n' + '가' * size + '\n'
    text = r(1, 40) + r(2, 40) + r(3, 40)
    chunks = split_text_by_episodes(text, 230, raw=True)
    assert ''.join(chunks) == text
    assert len(chunks) == 2
    for c in chunks:
        assert c.startswith('=' * 30)


def test_oversize_episode_split_only_itself():
    big = '+---+\n' + ''.join('나' * 20 + '\n' for _ in range(10))
    text = ep(1, 10) + big + ep(3, 10)
    chunks = split_text_by_episodes(text, 100)
    assert ''.join(chunks) == text
    assert chunks[0] == ep(1, 10)
    assert chunks[-1] == ep(3, 10)
    assert len(chunks) > 3


def test_no_marker_equals_old():
    text = ''.join(f'줄{i} ' + '다' * 30 + '\n' for i in range(50))
    assert split_text_by_episodes(text, 200) == split_text_by_lines(text, 200)
    assert split_text_by_episodes(text, 200, raw=True) == split_text_by_lines(text, 200)
    assert split_text_by_episodes('', 100) == []


def test_leading_segment_and_ruby():
    text = '머리말\n' + ep(1, 10)
    chunks = split_text_by_episodes(text, 20)
    assert ''.join(chunks) == text
    ruby = '<ruby>漢字<rt>・</rt></ruby>\n' + ep(1, 5)
    assert ''.join(split_text_by_episodes(ruby, 1000)) == expand_dot_ruby_tags(ruby)


def test_cache_sidecar(tmp_path):
    p = str(tmp_path / '1.txt')
    assert chunk_utils.read_chunk_cache(p, 'src') is None
    (tmp_path / '1.txt').write_text('번역', encoding='utf-8')
    assert chunk_utils.read_chunk_cache(p, 'src') == '번역'  # legacy: no sidecar -> reuse
    chunk_utils.write_chunk_cache(p, '번역', 'src')
    assert os.path.exists(str(tmp_path / '1.src.sha1'))
    assert chunk_utils.read_chunk_cache(p, 'src') == '번역'
    assert chunk_utils.read_chunk_cache(p, 'other') is None


def test_raw_scene_break_inside_body_is_not_a_boundary():
    from trans.trans_ai_utils import split_text_by_episodes
    eq = "=" * 30
    ep1 = f"{eq}\n第1話\n{eq}\n\n本文A\n{eq}\n本文B\n\n"
    ep2 = f"{eq}\n第2話\n{eq}\n\n本文C\n"
    chunks = split_text_by_episodes(ep1 + ep2, max_chars=len(ep1) + 5, raw=True)
    assert chunks == [ep1, ep2]
