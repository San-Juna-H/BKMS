# BKMS

설계도서의 마감표가 거실 바닥에 지정한 상세와 주단면도의 재료 종류·위아래 순서를 비교한다. 현재 계약은 [Use Case](<docs/Use Case.md>), [Semantic Operators](<docs/Semantic Operators.md>), [Optimizer](docs/Optimizer.md), [Experiments](docs/Experiments.md)를 따른다. DataFrame 기반 연산자 구조는 `ref/snusemo`를 참고했다.

## 설치

Python 3.12 이상을 사용한다. 저장소 루트에서 실행한다.

```bash
uv sync --locked --extra optimizer
uv run bkms --help
uv run ruff check src
```

## 현재 질의 실행

`bkms run`은 현재 문서의 `use-case` 질의를 실행하며, 기본 계획은 이미지 기준선 `V0`다. `V0`~`V7`은 Cascade·필터 통합·추출 제한 조합이다.

**아래 `run` 명령은 실제 모델을 호출한다.** 로그인된 Codex CLI, `data/sample.pdf`, `data/draft.sqlite`가 필요하다.

```bash
uv run bkms run --task use-case --variant V0
uv run bkms run --task use-case --variant V7
uv run bkms report --run-id RUN_ID
```

- 질의 선언·프롬프트·스키마는 `docs`에서 읽는다. 문서의 DAG와 선언이 다르면 실행 전에 실패한다.
- 모델 응답의 `evidence`에는 `sufficient`만 둔다. 호출 전체의 부족한 근거는 `answer.reason`, 추출 레코드별 미확인 정보는 해당 레코드의 `missing`에 기록한다.
- 기본 범위는 DB의 전체 페이지다. `--pages 91-94,140-152`는 PDF 페이지 번호로 범위를 제한한다. `page_id`는 `page_no`와 별개로 원본 이미지를 찾는 키다.
- 독립적인 행별 모델 호출은 기본 4개씩 병렬 실행한다. `--workers 1`이면 순차 실행하며, 결과 행 순서는 입력 순서를 유지한다. 실패·중단 시 진행 중인 CLI도 종료하고 기록을 보존한다. 같은 명령을 다시 실행하면 새 run에서 처음부터 시작한다.
- Use Case의 필터 전략은 `--variant`가 결정하며, 충돌하는 `--strategy` 설정은 거부한다. 추출·최종 비교는 이미지를 사용한다. 최종 `SemMap`은 단면 페이지마다 해당 이미지 하나와 마감 지정·상세 후보 목록을 받아, 원래 행에 판정·차이·미확인 항목·근거를 추가한다. 거실 구간을 별도 행으로 추출하지 않는다.
- LeftJoin은 상세기호의 하이픈만 제거해 비교하며 null은 매칭하지 않는다. 미매칭 마감 지정과 중복 행을 보존한다.
- 통합 필터는 조건마다 정확히 한 판정을 요구한다. Cascade는 불확실한 조건만 이미지로 한 번 재판정한다.
- 추출 제한은 확정된 빈 키 목록에서 호출을 생략한다. 키가 불확실하거나 입력 한도를 넘거나 추출 근거가 부족하면 원래 지시로 추출한다.
- 호출마다 메모리를 비활성화한 새 Codex 세션을 사용한다. 호출 원문·사용량·판단 근거와 단계별 행은 `experiments/runs/<run_id>.json`에 저장한다. DB는 읽기 전용이다.

## V0/AUTO 실험 준비와 실행

`prepare`는 모델 호출 없이 예상 총 토큰이 최소인 후보를 선택한다. 동률이면 번호가 작은 후보를 선택한다. 입력 한도를 넘는 후보는 제외하고, 불확실한 키·제한 프롬프트 초과 시 원래 추출 비용을 반영한다. V0가 입력 한도를 넘으면 준비를 중단한다. 현재 비용 추정기는 **전체 페이지의 중간 출력이 담긴 `workload.json`과 명시적인 이미지 비용 가정**을 요구한다. 처음 보는 문서의 선택도·출력 크기를 자동으로 예측하지 않는다. 이미지 프로필은 현재 모델의 검증된 비용표가 아니다.

`workload.json`의 필드는 다음과 같다.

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
  --image-profile patch_high2500_1.2

# 별도의 실제 실행 명령: V0와 고정된 AUTO를 각각 한 번 실행
uv run bkms study run --directory experiments/studies/EXPERIMENT_ID

# 저장된 기록만으로 보고서 갱신
uv run bkms study report --directory experiments/studies/EXPERIMENT_ID
```

준비 단계에서 설정·후보 계획·선택 근거·GT·문서 스냅샷·데이터/코드 해시를 저장한다. 준비 후 데이터·코드·환경이 달라지면 실행을 거부한다. AUTO=V0이면 한 번만 실행하며, 실행한 실험 디렉터리는 재실행하지 않는다. 새 실행에는 새 실험 ID를 사용한다.

`report.md`는 비교 표와 결론에 이어 실행 흐름·AUTO 선택 근거·단계별 사용량·GT 항목별 차이를 설명한다. 완료된 실험의 상세 분석은 `report-details.md`에 저장하며, `study report`로 갱신해도 함께 포함된다. 총 토큰은 재판정·재추출·실패 호출을 포함한 입력+출력이며 캐시·추론 토큰은 중복 합산하지 않는다. 실패·미완료·사용량 누락 시 절감률은 `N/A`다. 전체 GT와 판정·항목·출처·설명이 일치하면 `정답`, 판정 오류나 출처·구간의 누락·추가는 `오답`으로 표시한다. 설명의 표현이나 묶음 방식만 다르면 `검수 대기`로 두고, 전체 GT와 의미를 대조한 뒤 `study review`로 정답/오답을 확정한다. `미평가`는 전체 GT가 없을 때만 사용하며, 실행 실패는 `미완료`로 표시한다. 검수 대기가 있는 표는 중간 보고다.

```bash
uv run bkms study review --directory experiments/studies/EXPERIMENT_ID \
  --plan AUTO --verdict 정답 --note '판정·차이·미확인 항목·출처 전체 대조 결과'
```

## 제출 실험

전체 669쪽을 현재 코드·프롬프트로 V0와 AUTO 각각 한 번 실행한다. 이전 실험 결과는 삭제했다. 실행 순서와 보고서 작성 기준은 [실험 계획](docs/Experiments.md)을 따른다.

새 V0 기록을 비용 추정 입력과 기준선으로 사용하면 V0를 중복 실행하지 않는다.

```bash
uv run bkms run --variant V0 --runs-dir experiments/baseline --workers 4
uv run bkms study prepare --directory experiments/final \
  --baseline-run experiments/baseline/V0_RUN_ID.json \
  --image-profile patch_high2500_1.2
uv run bkms study run --directory experiments/final
```

AUTO 선택은 V0 완료 후, AUTO 실행 전에 고정한다. 기준선의 코드·프롬프트·입력·설정이 현재 준비 조건과 다르면 받아들이지 않는다. 최종 결과와 비교 보고서는 `experiments/final/`에 저장한다.

## 코드와 저장 구조

| 경로 | 역할 |
| --- | --- |
| `src/bkms/semantic.py`, `prompts.py` | 문서 프롬프트와 의미 연산자 |
| `src/bkms/executor.py` | 관계 연산과 의미 연산의 DAG 실행 |
| `src/bkms/optimizer/` | 패턴 변환·재생·토큰 추정 |
| `src/bkms/study.py` | 사전 선택·실행·보고·답변 검수 |
| `src/bkms/codex.py`, `store.py` | 독립 세션과 호출/단계 기록 |
| `src/bkms/preprocessing/` | Apple Vision OCR 실행·페이지 저장·Swift OCR 엔진 |

페이지 스키마는 [DBML](docs/schema.dbml)을 따른다. 프롬프트는 `docs/Semantic Operators.md`에서만 관리한다. `PromptBook()`의 기본 경로는 작업 디렉터리 기준이며, 다른 위치에서 실행할 때는 `PromptBook(path)` 또는 CLI의 `--operators`로 문서 경로를 지정한다. `experiments`의 각 결과는 함께 저장된 설정·코드·프롬프트 버전의 실행 기록이다.

원본 PDF·SQLite·OCR 로그·백업, 편집기 설정, 임시 렌더링과 캐시는 로컬에만 보관한다. 새 체크아웃에서 실제 도면 작업을 하려면 `data/sample.pdf`와 `data/draft.sqlite`를 준비한다. OCR 생성 방법은 [OCR 안내](data/ocr/README.md)를 따른다. 제출본에는 마지막 실험 결과만 버전 관리한다.

```bash
uv run python -m bkms.preprocessing --database data/draft.sqlite --workers 3
```
