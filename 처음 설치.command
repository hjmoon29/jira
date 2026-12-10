#!/bin/zsh
# IoT업무봇 처음 설치 (Mac) — PC마다 한 번. 더블클릭으로 실행
cd "$(dirname "$0")"
PY=/usr/bin/python3
command -v python3 >/dev/null && PY=$(command -v python3)
echo "[1/2] 패키지 설치: playwright, openpyxl, python-docx, faster-whisper(회의록 음성 인식)"
"$PY" -m pip install --user --quiet playwright openpyxl python-docx faster-whisper "av>=11,<16"
echo "[2/2] Jira 토큰·Claude Code 스킬"
"$PY" setup.py
echo
echo "끝. 'IoT업무봇 실행.command'로 실행한 뒤 http://127.0.0.1:8765/ 를 여세요."
echo "회의록 바로 녹음: 처음 녹음할 때 브라우저 마이크 허용 + 시스템 설정 › 개인정보 보호 및 보안 › 마이크에서 브라우저 허용"
read -k1 "?아무 키나 누르면 닫힙니다"
