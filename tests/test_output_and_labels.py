import sys, os
from unittest import mock


def test_epub_output_always_writes_merged_txt(tmp_path):
    from trans.trans_ai import chunk_utils
    fake_down = mock.MagicMock()
    fake_down.downin.base_data.OUTFOLDER = str(tmp_path)
    fake_down.create_epub_from_merged_txt.return_value = True
    logs = []
    text = '책/제목_번역\n1~10\n+---+\n본문'
    with mock.patch.object(chunk_utils, 'down', fake_down):
        assert chunk_utils.emit_translation_output(text, raw=False, log_callback=logs.append) is True
        fake_down.create_epub_from_merged_txt.assert_called_once_with(txt_value=text, RAW=False, translated=True)
        out = tmp_path / 'epub' / 'txt' / '책_제목_번역 _ 1~10.txt'
        assert out.read_text(encoding='utf-8') == text
        # txt 저장이 실패해도 EPUB은 만든다
        with mock.patch('builtins.open', side_effect=OSError('disk full')):
            assert chunk_utils.emit_translation_output('a\nb', raw=True, log_callback=logs.append) is True
    assert any('병합 TXT 저장 실패' in l for l in logs)


def test_episode_range_labels():
    from trans.trans_ai_utils import episode_range_labels
    # 일반 형식: 맨 앞 '+---+'는 호출부에서 떼어짐 -> 본문 시작이 1화
    chunks = ["1화 제목\n본문\n+---+\n2화\n본문\n", "+---+\n3화\n본문\n", "3화 이어짐\n", "+---+\n4화\n+---+\n5화\n"]
    assert episode_range_labels(chunks) == ['1~2화', '3화', '3화', '4~5화']
    eq = "=" * 30
    # 실제 다운로드 형식(downin.create_merged_txt): 헤더 닫는 줄 뒤에 빈 줄
    raw_chunks = [f"\n{eq}\n第1話\n{eq}\n\n本文\n\n{eq}\n第2話\n{eq}\n\n本文\n",
                  f"\n{eq}\n第3話\n{eq}\n\n本文\n{eq}\n本文B\n"]
    assert episode_range_labels(raw_chunks, raw=True) == ['1~2화', '3화']
    # 빈 줄 없이 본문 한 줄인 화: 닫는 '=' 줄을 다음 화 시작으로 세지 않는다
    assert episode_range_labels([f"{eq}\nT1\n{eq}\nbody\n{eq}\nT2\n{eq}\nb2\n"], raw=True) == ['1~2화']


def test_text_only_setting_removed():
    from system import data_clean as dc
    from system.config import DATA_FILE_TRANS
    import trans.trans_ai.config as cfg
    assert 'translate_text_only' not in dc.data_clean({'translate_text_only': True})[DATA_FILE_TRANS]
    assert not hasattr(cfg, 'TEXT_ONLY_OUTPUT')
