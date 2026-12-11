# Reference

- `ref/snusemo/`의 코드를 바탕으로 구현한다.

# 구현 연결

- `src/bkms/prompts.py`: Semantic Operators의 공통·연산자·스키마 프롬프트를 읽는다. 실행기와 토큰 추정기가 같은 조립 함수를 사용한다.
- `src/bkms/optimizer/use_case.py`: Use Case의 Python 선언은 AST 리터럴로 읽고 Flow Chart의 노드·간선·입력 필드를 검사한다.
- `src/bkms/semantic.py`: `SemMap`은 입력 행마다 독립 판정하여 원래 열에 결과를 붙인다(N→N). `SemAggregate`는 전체 입력을 한 결과로 집계한다(N→1).
- `src/bkms/executor.py`: DAG를 위상 순서로 실행하며 모든 단계의 DataFrame과 의미 호출의 근거를 저장한다. 관계 연산은 `optimizer/replay.py`와 공유한다.
- `src/bkms/core.py`: 독립적인 행별 호출을 기본 4개로 제한해 병렬 실행하며 입력 순서를 보존한다. PDF 이미지는 호출자 스레드에서 준비한다. 병렬 Cascade도 이미지를 미리 렌더링하지만 이미지 재판정이 필요할 때만 모델에 전달한다. 호출 한도·JSON 저장은 잠금으로 보호하며 감사 기록은 완료 순서로 남긴다. 실패·중단 시 실행 중인 CLI를 종료한다.
- `src/bkms/optimizer/rules.py`: Cascade·필터 통합·추출 제한의 패턴 매칭과 계획 변환을 수행한다.
- `src/bkms/study.py`: 실행 전 V0~V7 예상 토큰을 비교해 AUTO를 고정하고, 별도 실행 명령에서 V0/AUTO를 실행한다. 전체 중간 출력 workload와 이미지 비용 가정을 명시해야 한다.
- `src/bkms/codex.py`, `store.py`: 호출마다 새 세션을 만들고 프롬프트·스키마·원본 응답·토큰·재판정/재추출 근거·실패를 JSON에 남긴다.
- `src/bkms/preprocessing/`: macOS Vision OCR로 원본 PDF를 읽고 페이지별 결과를 SQLite에 저장한다. `python -m bkms.preprocessing`으로 실행한다.

명령과 입력 파일 형식은 [README](../README.md)를 따른다. 실제 모델 호출은 `bkms run` 또는 `bkms study run`을 명시적으로 실행할 때 시작한다. 계획 준비·보고는 `bkms study`로 통합한다. 제출본에서 데모 CLI·일회성 실행기·테스트 코드는 제외했다.

현재 공통 응답은 레코드 `missing`과 호출 `evidence.sufficient`를 사용한다. `study prepare --baseline-run`은 현재 코드로 완료한 V0의 중간 출력을 검증한 뒤 AUTO 비용을 계산하고, 해당 V0를 기준선으로 등록한다. 이어지는 `study run`은 선택된 AUTO만 실행하므로 V0를 중복 호출하지 않는다.
