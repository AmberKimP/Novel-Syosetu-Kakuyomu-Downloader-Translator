@echo off
rem 마지막 버전 이후 커밋이 있으면 버전을 자동으로 올린다 (build.bat minor / major 로 단위 지정)
python tools\bump_version.py %1 || exit /b 1
pyinstaller -w -F --name MineDownloader --collect-all playground_on_python --collect-all selenium --exclude-module torch --exclude-module torchvision --exclude-module torchaudio --exclude-module transformers --exclude-module protobuf --add-data "css/main.qss;css" --add-data "theme/theme.json;theme" --add-data "trans/txt/Offensive.txt;trans/txt" --add-data "trans/txt/Sexual.txt;trans/txt" --add-data "find/tag.json;find" --add-data "main.ico;." --add-data "MD/update.md;MD" --icon=main.ico run.py
