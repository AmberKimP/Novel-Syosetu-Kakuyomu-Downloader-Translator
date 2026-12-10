"""빌드 전 버전 자동 올리기 (build.bat 이 호출한다).

마지막 버전 태그(system/v.py 의 V) 이후 새 커밋이 있으면:
  1. 버전을 올린다 (기본: 패치 v1.1.0 -> v1.1.1, 인자 minor/major 로 바꿀 수 있음)
  2. MD/update.md 맨 위에 새 버전 항목을 넣는다 (그 사이 커밋 제목을 목록으로)
  3. 'vX.Y.Z' 커밋과 태그를 만든다 (푸시는 하지 않음: git push --follow-tags)
새 커밋이 없으면 버전을 그대로 두고 같은 버전으로 다시 빌드한다.

사용: python tools/bump_version.py [patch|minor|major]
"""
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
V_FILE = os.path.join(ROOT, 'system', 'v.py')
UPDATE_MD = os.path.join(ROOT, 'MD', 'update.md')
VERSION_RE = re.compile(r'v(\d+)\.(\d+)\.(\d+)$')
# 버전 커밋 자체는 업데이트 내역에 넣지 않는다
SKIP_SUBJECT = re.compile(r'^(버전 v\d|v\d+\.\d+\.\d+)')


def git(*args):
    return subprocess.run(['git', *args], cwd=ROOT, capture_output=True, text=True,
                          encoding='utf-8', check=True).stdout.strip()


def read_version():
    with open(V_FILE, encoding='utf-8') as f:
        m = re.search(r'V\s*=\s*"([^"]+)"', f.read())
    if not m or not VERSION_RE.match(m.group(1)):
        sys.exit(f'[버전] system/v.py 에서 vX.Y.Z 형식의 버전을 찾지 못했습니다.')
    return m.group(1)


def next_version(cur, part):
    major, minor, patch = map(int, VERSION_RE.match(cur).groups())
    if part == 'major':
        return f'v{major + 1}.0.0'
    if part == 'minor':
        return f'v{major}.{minor + 1}.0'
    return f'v{major}.{minor}.{patch + 1}'


def main():
    part = (sys.argv[1] if len(sys.argv) > 1 else 'patch').lower()
    if part not in ('patch', 'minor', 'major'):
        sys.exit(f'[버전] 알 수 없는 인자: {part} (patch|minor|major)')

    cur = read_version()

    if git('status', '--porcelain', '--untracked-files=no'):
        print(f'[버전] 커밋하지 않은 변경이 있어 버전을 올리지 않습니다 ({cur} 그대로 빌드). '
              f'변경을 커밋한 뒤 빌드하면 자동으로 올라갑니다.')
        return

    if not git('tag', '--list', cur):
        print(f'[버전] {cur} 태그가 없어 기준을 알 수 없습니다. 현재 커밋에 {cur} 태그를 만들고 그대로 빌드합니다.')
        git('tag', '-a', cur, '-m', cur)
        return

    log = git('log', f'{cur}..HEAD', '--no-merges', '--format=%s')
    subjects = [s for s in log.splitlines() if s.strip() and not SKIP_SUBJECT.match(s)]
    if not git('rev-list', f'{cur}..HEAD'):
        print(f'[버전] {cur} 이후 새 커밋이 없습니다. {cur} 그대로 빌드합니다.')
        return

    new = next_version(cur, part)

    with open(V_FILE, 'w', encoding='utf-8', newline='') as f:
        f.write(f'V="{new}"')

    with open(UPDATE_MD, encoding='utf-8') as f:
        md = f.read()
    items = '\n'.join(f'- {s}' for s in reversed(subjects)) or '- 내부 수정'
    with open(UPDATE_MD, 'w', encoding='utf-8', newline='') as f:
        f.write(f'## 업데이트 내역 ({new})\n{items}\n\n{md}')

    git('add', V_FILE, UPDATE_MD)
    git('commit', '-q', '-m', new)
    git('tag', '-a', new, '-m', new)
    print(f'[버전] {cur} -> {new} (커밋·태그 생성, 업데이트 내역 {len(subjects)}줄). '
          f'올리려면: git push --follow-tags')


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(f'[버전] git 실패: {" ".join(e.cmd)}\n{e.stderr}')
