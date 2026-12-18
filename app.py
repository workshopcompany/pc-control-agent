#!/usr/bin/env python3
"""더블클릭 실행 진입점 — 설정 UI를 연다.

--autostart: 시작프로그램 자동 실행. 설정이 있으면 잠금 상태로 바로
접속 대기하고 창은 최소화한다 (v1.26).
"""
import sys

from settings_ui import main

if __name__ == "__main__":
    main(sys.argv[1:])
