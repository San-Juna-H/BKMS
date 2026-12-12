# 프로젝트 개요

- BKMS는 설계도서의 마감표가 거실 바닥에 지정한 상세와 주단면도의 재료 종류·위아래 순서를 비교한다.
- 질의와 연산자는 [Use Case](<docs/Use Case.md>)와 [Semantic Operators](<docs/Semantic Operators.md>)를 따른다.
- 최적화 규칙은 [Optimizer](docs/Optimizer.md)에, 실험 계획은 [Experiments](docs/Experiments.md)에 정리했다.
- DataFrame 기반 연산자 구조는 `ref/snusemo`를 참고했다.

# 설치

- Python 3.12 이상을 사용한다. 저장소 루트에서 실행한다.

```bash
uv sync --locked --extra optimizer
uv run bkms --help
uv run ruff check src
```

# 현재 질의 실행

- `bkms run`은 현재 문서의 `use-case` 질의를 실행한다.
	- 기본 계획은 이미지 기준선 `V0`다. `V1`은 Cascade, `V2`는 Filter Fusion, `V3`는 Extract Restriction을 적용한다.
	- **아래 `run` 명령은 실제 모델을 호출한다.** 로그인된 Codex CLI, `data/sample.pdf`, `data/draft.sqlite`가 필요하다.

```bash
uv run bkms run --task use-case --variant V0
uv run bkms run --task use-case --variant V2
uv run bkms report --run-id RUN_ID
```

## 입력과 실행 범위

- 질의 선언·프롬프트·스키마는 `docs`에서 읽는다. 문서의 DAG와 선언이 다르면 실행 전에 중단한다.
- 기본 범위는 DB의 전체 페이지다. `--pages 91-94,140-152`로 PDF 쪽 번호를 제한할 수 있다.
	- `page_no`는 쪽 번호다. `page_id`는 원본 이미지를 찾는 키다.
- `--variant`로 실행 계획을 정한다. 이와 충돌하는 `--strategy` 설정은 거부한다.
	- 통합 필터는 조건마다 판정을 정확히 한 건씩 반환해야 한다.
	- Cascade는 근거가 부족한 조건만 이미지로 한 번 재판정한다.

## 추출과 비교

- 추출과 최종 비교에는 이미지를 사용한다.
	- Extract Restriction은 조인 왼쪽의 키로 오른쪽 SemExtract의 출력을 제한한다. 이 질의에서는 마감표에서 읽은 기호에 해당하는 바닥 상세만 추출한다.
- LeftJoin은 상세기호에서 하이픈만 제거해 비교한다.
	- `null`은 매칭하지 않는다. 대응하는 상세가 없는 마감 지정과 중복 행을 보존한다.
- 최종 SemMap은 단면 페이지마다 이미지 한 장과 마감 지정·상세 후보 목록을 받는다.
	- 원래 행에 판정·차이·미확인 항목·근거를 추가한다. 거실 구간을 별도 행으로 추출하지 않는다.
- 응답의 `evidence`에는 `sufficient`만 둔다.
	- 호출 전체의 부족한 근거는 `answer.reason`에 기록한다.
	- 추출 레코드별 미확인 정보는 해당 레코드의 `missing`에 기록한다.

## 병렬 실행과 기록

- 독립적인 행별 호출은 기본 4개씩 병렬 실행한다. `--workers 1`이면 순차 실행한다.
	- 결과 행은 입력 순서를 유지한다.
	- 실패·중단 시 실행 중인 CLI도 종료하고 기록을 보존한다. 같은 명령을 다시 실행하면 처음부터 새로 시작한다.
- 호출마다 메모리를 비활성화한 새 Codex 세션을 사용한다.
- 호출 원문·사용량·판단 근거와 단계별 행은 `experiments/runs/<run_id>.json`에 저장한다. DB는 읽기 전용이다.

# 제출 실험

- [실험 계획](docs/Experiments.md)의 고정 표본 60쪽에서 V0, [다섯 규칙](docs/Optimizer.md)의 단독 계획, 전체 결합 계획을 각각 한 번씩 비교한다.
	- Original(V0)·Cascade(V1)·Filter Fusion(V2)·Extract Restriction(V3)은 `bkms run`으로 실행할 수 있다.
	- Batch는 5쪽씩 판정한다. Filter–Extract Fusion은 마감표 판정과 거실 바닥 상세기호 추출을 한 번에 처리한다. 두 규칙과 전체 결합 계획은 구현 전이다.
- 제출 실험에는 실험 계획 6절의 공통 인수를 사용한다. 위 실행 예시에서 `--pages`를 생략하면 전체 669쪽을 읽는다.
	- 일곱 계획 모두 `gpt-6.1-terra`, 추론 강도 `low`, 300 DPI PNG, CLI 기본 `high` 전처리, 병렬도 4를 사용한다.
- [정답표](<docs/Use Case.md#ground-truth>)로 주단면도 13쪽의 판정·근거를 채점한다. 중간 결과는 계획별로 출력하는 필터 판정과 추출 레코드를 검수한다.
- 전체 파이프라인의 LLM 호출 수·토큰 사용량·실행시간을 함께 보고한다.
- 실험 실행은 중단 상태다. 제출 실험에서는 재호출률 예측과 자동 계획 선택을 실행하지 않는다.

# 별도 실험 V0/AUTO 비교

## 전체 문서의 계획 선택

- `prepare`는 모델 호출 없이 후보별 예상 총 토큰을 계산한다. 제출 실험 범위 밖의 후보도 포함한다.
	- 입력 한도를 넘는 후보는 제외한다. V0가 한도를 넘으면 준비를 중단한다.
	- 예상 총 토큰이 가장 적은 계획을 선택한다. 동률이면 번호가 작은 후보를 고른다.
- 비용 추정에는 **전체 페이지의 중간 출력이 담긴 `workload.json`과 이미지 비용 가정**이 필요하다.
	- 처음 보는 문서의 선택도와 출력 크기를 자동으로 예측하지 않는다.
	- 이미지 비용은 `patch_high2500_1.2`로 추정한다. 조건별 이미지 재판정률 가정은 25%다. 실측 비용은 호출 기록으로 계산한다.
- `workload.json`에 다음 필드를 넣는다.

| 필드 | 내용 |
| --- | --- |
| `source_sha256` | 현재 Use Case 문서의 SHA-256 |
| `pages` | Scan 열을 포함하는 전체 페이지 행 |
| `filter_ids` | M·D·S별 선택된 page_id 배열 |
| `extracted` | ME·DE별 page_id → 추출 레코드 배열 |
| `expected_rows` | 최종 SemMap이 받는 페이지별 입력 행 |

```bash
# 계획 준비만 수행: 모델 호출 없음
uv run bkms study prepare \
  --directory experiments/studies/EXPERIMENT_ID \
  --workload /path/to/workload.json \
  --image-profile patch_high2500_1.2 --uncertainty 0.25

# 별도의 실제 실행 명령: V0와 고정된 AUTO를 각각 한 번 실행
uv run bkms study run --directory experiments/studies/EXPERIMENT_ID

# 저장된 기록만으로 보고서 갱신
uv run bkms study report --directory experiments/studies/EXPERIMENT_ID
```

- 준비 단계에서 설정·후보 계획·선택 근거·GT·문서 스냅샷·데이터 및 코드 해시를 저장한다.
	- 준비 후 데이터·코드·환경이 달라지면 실행을 거부한다.
	- AUTO로 V0를 선택하면 한 번만 실행한다.
	- 이미 실행한 실험 디렉터리는 재사용하지 않는다. 새 실행에는 새 실험 ID를 사용한다.

## 보고서와 검수

- `report.md`에는 비교 표와 결론, 실행 흐름, AUTO 선택 근거, 단계별 사용량, GT 항목별 차이를 담는다.
	- 완료된 실험의 상세 분석은 `report-details.md`에 저장한다. `study report`로 갱신해도 보고서에 포함된다.
- 총 토큰은 입력과 출력의 합이다. 재판정·실패 호출을 포함하고 캐시·추론 토큰은 중복 합산하지 않는다.
	- 실패·미완료·사용량 누락 시 절감률은 `N/A`다.
- 판정·항목·출처·설명을 전체 GT와 대조한다.
	- 모두 일치하면 `정답`이다. 판정 오류나 출처·구간의 누락·추가가 있으면 `오답`이다.
	- 설명의 표현이나 묶음 방식만 다르면 `검수 대기`로 둔다. 해당 표는 중간 보고로 취급한다.
	- 전체 GT가 없으면 `미평가`, 실행에 실패하면 `미완료`로 표시한다.
- 검수 대기 항목은 GT와 의미를 대조한 뒤 `study review`로 정답 또는 오답을 확정한다.

```bash
uv run bkms study review --directory experiments/studies/EXPERIMENT_ID \
  --plan AUTO --verdict 정답 --note '판정·차이·미확인 항목·출처 전체 대조 결과'
```

## 완료된 전체 V0를 기준선으로 사용하는 경우

- 전체 문서의 V0/AUTO 비교는 제출 실험에서 제외했다.
	- AUTO는 아직 실행하지 않았다. 이전 완료 실험 결과는 삭제했고 이번 중단 기록은 보존한다.
	- 설정과 선택 기준은 [실험 계획의 부록](docs/Experiments.md)에 정리했다.
- 새 V0의 전체 기록을 비용 추정과 기준선에 함께 사용하면 V0를 중복 실행하지 않는다.

```bash
uv run bkms run --variant V0 --runs-dir experiments/baseline --workers 4
uv run bkms study prepare --directory experiments/studies/EXPERIMENT_ID \
  --baseline-run experiments/baseline/V0_RUN_ID.json \
  --image-profile patch_high2500_1.2 --uncertainty 0.25
uv run bkms study run --directory experiments/studies/EXPERIMENT_ID
```

- V0를 완료한 뒤 AUTO 실행 전에 계획 선택을 고정한다.
- 기준선의 코드·프롬프트·입력·설정이 현재 준비 조건과 다르면 해당 기록을 사용하지 않는다.
- 표본 실험과 구분하기 위해 별도 디렉터리를 사용한다.

# 코드와 저장 구조

| 경로 | 역할 |
| --- | --- |
| `src/bkms/semantic.py`, `prompts.py` | 문서 프롬프트와 의미 연산자 |
| `src/bkms/executor.py` | 관계 연산과 의미 연산의 DAG 실행 |
| `src/bkms/optimizer/` | 패턴 변환·재생·토큰 추정 |
| `src/bkms/study.py` | 사전 선택·실행·보고·답변 검수 |
| `src/bkms/codex.py`, `store.py` | 독립 세션과 호출/단계 기록 |
| `src/bkms/preprocessing/` | Apple Vision OCR 실행·페이지 저장·Swift OCR 엔진 |

- 페이지 스키마는 [DBML](docs/schema.dbml)을 따른다.
- 프롬프트는 `docs/Semantic Operators.md`에서만 관리한다.
	- `PromptBook()`은 작업 디렉터리를 기준으로 경로를 찾는다.
	- 다른 위치에서 실행하면 `PromptBook(path)` 또는 CLI의 `--operators`로 문서 경로를 지정한다.
- `experiments`의 결과는 함께 저장된 설정·코드·프롬프트 버전으로 실행한 기록이다.
	- 제출본에는 마지막 실험 결과만 버전 관리한다.
	- 원본 PDF·SQLite·OCR 로그·백업·편집기 설정·임시 렌더링·캐시는 로컬에만 보관한다.
- 새 체크아웃에서 도면을 처리하려면 `data/sample.pdf`와 `data/draft.sqlite`를 준비한다.
	- OCR 생성 방법은 [OCR 안내](data/ocr/README.md)를 따른다.

```bash
uv run python -m bkms.preprocessing --database data/draft.sqlite --workers 3
```
