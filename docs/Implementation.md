# Reference

- `ref/snusemo/`의 코드를 바탕으로 구현한다.

# 구현 연결

- `src/bkms/prompts.py`: Semantic Operators의 공통·연산자·스키마 프롬프트를 읽는다. 실행기와 토큰 추정기가 같은 조립 함수를 사용한다.
- `src/bkms/optimizer/use_case.py`: Use Case의 Python 선언은 AST 리터럴로 읽고 Flow Chart의 노드·간선·입력 필드를 검사한다.
- `src/bkms/executor.py`: DAG를 위상 순서로 실행하며 모든 단계의 DataFrame과 의미 호출의 근거를 저장한다. 관계 연산은 `optimizer/replay.py`와 공유한다.
- `src/bkms/optimizer/rules.py`: Cascade·필터 통합·추출 제한의 패턴 매칭과 계획 변환을 수행한다.
- `src/bkms/study.py`: 실행 전 V0~V7 예상 토큰을 비교해 AUTO를 고정하고, 별도 실행 명령에서 V0/AUTO를 실행한다. 전체 중간 출력 workload와 이미지 비용 가정을 명시해야 한다.
- `src/bkms/codex.py`, `store.py`: 호출마다 새 세션을 만들고 프롬프트·스키마·원본 응답·토큰·재판정/재추출 근거·실패를 JSON에 남긴다.
- `src/bkms/preprocessing/`: macOS Vision OCR로 원본 PDF를 읽고 페이지별 결과를 SQLite에 저장한다. `python -m bkms.preprocessing`으로 실행한다.
- `scripts/check_semantic_operators.py`: 지정된 PDF 페이지와 합성 입력으로 연산자를 개별 점검하고 기대값·응답·프롬프트 스냅샷을 남긴다.

명령과 입력 파일 형식은 [README](../README.md)를 따른다. 실제 모델 호출은 `bkms run`, `bkms study run`, 별도 연산자 점검 스크립트를 명시적으로 실행할 때 시작한다. 단위 테스트는 합성 데이터와 가짜 응답을 사용한다.
