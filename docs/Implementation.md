# Reference

- `ref/snusemo/`의 코드를 바탕으로 구현한다.

# 구현 연결

## 질의와 실행 계획

- `src/bkms/prompts.py`는 Semantic Operators의 공통·연산자·스키마 프롬프트를 읽는다.
	- 실행기와 토큰 추정기는 같은 함수로 프롬프트를 조립한다.
- `src/bkms/optimizer/use_case.py`는 Use Case의 Python 선언을 AST 리터럴로 읽는다.
	- Flow Chart의 노드·간선·입력 필드를 검사한다.
	- 이 질의에서는 5번 SemExtract의 `key_filterable`에 `detail_code`를 등록한다.
- `src/bkms/optimizer/rules.py`는 Cascade·Filter Fusion·Extract Restriction의 적용 패턴을 찾아 계획을 변환한다.
	- Extract Restriction은 오른쪽 조인 키가 `key_filterable`에 등록된 추출 필드에서 온 경우에만 적용한다.
	- [실험 계획](Experiments.md)의 Batch와 Filter–Extract Fusion은 구현 전이다.

## 연산과 실행

- `src/bkms/semantic.py`는 의미 연산자를 구현한다.
	- `SemMap`은 입력 행마다 독립적으로 판정하고 원래 열에 결과를 붙인다. 행 수는 $N\to N$이다.
	- `SemAggregate`는 전체 입력을 한 결과로 집계한다. 행 수는 $N\to 1$이다.
- `src/bkms/executor.py`는 DAG를 위상 순서로 실행한다.
	- 제한 추출의 키가 불확실하거나 추가 지시문으로 입력 한도를 넘으면 전체 추출을 한다. 제한 응답의 근거가 부족하거나 `missing`이 있으면 해당 쪽을 한 번 더 읽는다.
	- 단계별 DataFrame과 모델 호출의 근거를 저장한다.
	- 관계 연산은 `optimizer/replay.py`와 공유한다.
- `src/bkms/core.py`는 독립적인 행별 호출을 기본 4개씩 병렬 실행한다.
	- 결과는 입력 순서로, 감사 기록은 완료 순서로 남긴다.
	- 호출자 스레드에서 PDF 이미지를 준비한다. 병렬 Cascade에서는 이미지를 미리 렌더링하고 재판정할 때만 모델에 보낸다.
	- 호출 한도와 JSON 저장은 잠금으로 보호한다. 실패하거나 중단하면 실행 중인 CLI를 종료한다.
- `src/bkms/codex.py`와 `src/bkms/store.py`는 호출마다 새 세션을 만들고 실행 기록을 JSON에 저장한다.
	- 프롬프트·스키마·원본 응답·토큰·재판정 근거·실패를 기록한다.
	- 레코드별 미확인 정보는 `missing`에, 호출별 근거 충분성은 `evidence.sufficient`에 담는다.
- `src/bkms/preprocessing/`은 macOS Vision OCR로 원본 PDF를 읽고 페이지별 결과를 SQLite에 저장한다.
	- `python -m bkms.preprocessing`으로 실행한다.

## 실험과 보고

- 명령과 입력 파일 형식은 [README](../README.md)를 따른다.
	- `bkms run`과 `bkms study run`은 실제 모델을 호출한다.
	- 계획 준비와 보고에는 `bkms study`를 사용한다.
- `src/bkms/study.py`는 전체 문서 실험에서 후보별 예상 토큰을 비교해 AUTO를 정한다.
	- 전체 문서의 중간 출력과 이미지 비용 가정이 필요하다.
	- `study prepare --baseline-run`은 현재 코드로 완료한 V0의 중간 출력을 검증한다. 이 기록으로 AUTO 비용을 계산하고 V0를 기준선으로 등록한다.
	- 이때 이어지는 `study run`은 AUTO만 실행해 V0의 중복 호출을 피한다.
- 제출본에서 데모 CLI·일회성 실행기·테스트 코드는 제외했다.
