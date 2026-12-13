# 프로젝트 개요

- BKMS는 아파트 거실 바닥의 마감 지정과 상세도를 연결하고 주단면도의 재료·층 순서와 비교한다.
- [질의와 단계별 정답표](<docs/Use Case.md>) · [연산자와 프롬프트](<docs/Semantic Operators.md>) · [최적화 규칙](docs/Optimizer.md) · [실험 계획](docs/Experiments.md)
- [실험 결과](docs/Experiments.md#1-실행-계획과-결과)에서 Batch와 Filter Fusion을 조합한 V1이 139회로 가장 적게 호출했고, 여섯 단계 모두 정밀도와 재현율이 100%였다.
- [단독 실험](docs/Experiments.md#단독-적용-결과)에서는 Filter Fusion의 토큰 감소율(63.58%)과 Batch의 실행시간 감소율(57.37%)이 가장 컸다.
- [V0–V8 통합 보고서](experiments/expanded/report.md) · [단계별 호출 수와 토큰 CSV](experiments/expanded/stage-costs.csv) · [정밀도·재현율과 비용 JSON](experiments/expanded/comparison.json) · [손익분기점 분석](docs/Break-even.md)

# 실행 준비

- Python 3.12 이상과 `uv`를 사용한다. 저장소 루트에서 실행한다.
- 입력은 `data/sample.pdf` 669쪽과 [페이지 테이블](docs/schema.dbml)이 있는 `data/draft.sqlite`다. OCR 생성은 [OCR 안내](data/ocr/README.md)를 따른다.
- 실제 모델을 호출할 때는 로그인된 Codex CLI가 필요하다. 아래 검사는 모델을 호출하지 않는다.

```bash
uv sync --locked
uv run ruff check src tests
uv run python -m unittest discover -s tests
```

# 실험 실행

- V0는 최적화 전 기준선이다. V1–V4는 논리적 최적화와 물리적 최적화를 조합한다.
- V5–V8은 순서대로 Filter Fusion, Filter–Extract Fusion, Batch, Cascade를 하나씩 적용한다.
- [전체 실험](docs/Experiments.md#실행-명령)은 아홉 계획의 단계별 정밀도·재현율과 호출 수·토큰·실행시간을 비교한다.
- `study prepare`는 새 디렉터리에 입력 설정·계획·프롬프트를 저장한다. **`study run`은 실제 모델을 호출한다.**

```bash
uv run bkms study prepare --directory experiments/new-study
uv run bkms study run --directory experiments/new-study
```

- 예시의 `experiments/new-study`는 새 경로여야 한다. 중단된 실행은 자동으로 재개되지 않는다.
- V0–V4의 원본 기록이 있으면 `study prepare`에 `--reuse-study experiments/final`을 추가해 기존 결과를 검증하고 V5–V8만 실행할 수 있다.
- 선택 사항인 오프라인 토큰 추정에는 `uv sync --locked --extra optimizer`로 설치하는 `tiktoken`이 필요하다. 입력 형식과 옵션은 `uv run --extra optimizer bkms study prepare --help`에서 확인한다.

## 개별 계획 확인

- 아래 예시는 V2로 마감표·상세도·주단면도 일부를 확인한다. **`bkms run`은 실제 모델을 호출한다.**
- `--pages`를 생략하면 전체 문서를 읽는다. 단계별 자동 채점은 전체 문서 실행에만 적용한다.

```bash
uv run bkms run --variant V2 --pages 91-94,146
uv run bkms report --run-id RUN_ID
```

- `RUN_ID`에 실행 시 출력된 ID를 넣는다. 결과는 `experiments/runs/<run_id>.json`에 저장된다.
- 실행 후 질의 문서를 수정했다면 `--document`로 실행 당시 문서를 지정한다.

# 코드 구조

| `src/bkms/` 경로 | 역할 |
| --- | --- |
| `preprocessing/`, `source.py` | OCR 생성, 페이지 조회, 이미지 렌더링 |
| `optimizer/` | 질의 DAG 구성, 패턴 변환, 토큰 추정 |
| `executor.py`, `semantic.py`, `prompts.py` | 연산자 실행과 프롬프트 조립 |
| `codex.py`, `store.py` | 독립 세션 호출과 실행 기록 |
| `config.py`, `study.py`, `evaluation.py` | 실행 설정, 실험 관리, 단계별 채점과 보고서 작성 |

- DataFrame 기반 연산자 구조는 수업 실습용 엔진 `snusemo`를 참고했다.
- 원본 PDF·SQLite·호출 원문은 로컬에 보관한다. [기존 실험](experiments/final/report.md)과 [아홉 계획의 통합 보고서](experiments/expanded/report.md)를 따로 보관한다.
