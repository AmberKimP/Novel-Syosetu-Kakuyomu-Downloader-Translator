import sys

# 콘솔/파이프에 연결해 실행하면 표준 출력이 cp949라 일부 문자(진행 막대 등)를 쓰다 예외가 난다.
# print 하나 때문에 작업이 중단되지 않도록, 못 쓰는 문자는 대체 문자로 바꾼다. 창 실행이면 None이라 건너뛴다.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

import load as load
load.main()
