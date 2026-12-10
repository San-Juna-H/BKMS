# 도면 PDF OCR

- `data/sample.pdf`를 macOS Apple Vision의 한국어·영어 OCR로 읽고, **`data/draft.sqlite`의 `pages` 테이블에 페이지당 한 행으로 저장**한다.
- 외부 API를 호출하지 않으며 원본 PDF를 수정하지 않는다.

## DB 저장 형식

```dbml
model: ../../docs/schema.dbml
tables: pages
height: 550
```

- `pages`에 페이지 식별자·번호·도면번호·제목과 OCR 결과를 저장한다.
- 기존 669개 행과 식별자를 보존하며 도면번호·제목은 OCR로 덮어쓰지 않는다.

## 처리 설정과 좌표

- 400 DPI로 렌더링하고 PDF 페이지 회전을 적용한다.
- 최대 2,400 × 2,400픽셀 영역으로 나눠 읽으며, 인접 영역은 최소 192픽셀 겹친다.
- 겹치는 부분은 중간 경계를 기준으로 출력 담당 영역을 정해 중복을 줄인다.
- 한국어(`ko-KR`)와 영어(`en-US`), 정확도 우선 모드를 사용한다.
- 기호와 재료명을 임의로 교정하지 않도록 언어 교정은 끈다.

- `ocr_lines`의 항목은 다음 형태다.

```json
{"text": "인식한 문자열", "confidence": 0.8, "bbox": [100.0, 200.0, 300.0, 230.0]}
```

- `bbox`는 회전을 적용한 이미지의 픽셀 좌표 `[x0, y0, x1, y1]`다.
- 원점은 왼쪽 위이며 x는 오른쪽, y는 아래로 증가한다.
- `ocr_metadata`의 `image_width`, `image_height`로 나누면 정규화 좌표가 된다.

- `page_text`는 인식 문자열을 대체로 위에서 아래, 같은 높이면 왼쪽에서 오른쪽으로 정렬한 값이다.
- 표의 행·열 관계, 인출선 연결, 재료의 실제 구성 순서를 복원한 결과는 아니다.
- 긴 문장이 인식 영역 경계에서 나뉘거나 일부 구절이 겹칠 수 있다.
- 작은 주석, 회전된 글자, 숫자·기호에는 오인식이나 누락이 있을 수 있으므로 필요하면 좌표와 원본 이미지로 확인한다.

- `confidence`는 OCR 엔진 점수이며 정답 확률이 아니다.
- 높은 점수도 정확성을 보장하지 않는다.
- 결과는 LLM 입력용 OCR 초안이며 수동 정답 데이터가 아니다.

## 실행과 재개

- 한국어 Vision OCR을 지원하는 macOS, Swift 컴파일러(Xcode Command Line Tools), Python 3.12 이상이 필요하다.
- 프로젝트 의존성을 `uv sync --locked`로 설치한다.
- 구현은 `src/bkms/preprocessing/`의 Python 실행기·저장 모듈과 `ocr_pdf.swift`에 있다.
- 저장소 루트에서 실행한다.

```bash
uv run python -m bkms.preprocessing --database data/draft.sqlite --workers 3
```

- 한 페이지의 OCR이 완료될 때마다 해당 DB 행을 갱신하고 커밋한다.
- 재실행 시 원본·설정이 같은 완료 행은 재사용한다.
- 프로세스 간 전달용 페이지 JSON은 DB 저장에 성공하면 삭제한다.
- 최종 텍스트를 JSONL이나 TXT로 합치지 않는다.

- 설정을 바꿔 비교하려면 별도 DB와 작업 디렉터리를 지정한다.

```bash
uv run python -m bkms.preprocessing --dpi 300 --database data/ocr-300dpi.sqlite --work-dir data/ocr-300dpi
```

## 작업 기록

- `manifest.json`: 원본과 설정, 저장 DB, 전체 페이지 수, 완료 상태.
- `status=complete`이면 전체 OCR 및 구조 검증이 완료된 것이다.
- `summary.json`: 페이지별 글자 수·인식 문자열 수·신뢰도 통계와 빈 결과 페이지 목록.
- `logs/`: 프로세스별 실행 기록.
- `before-pages-ocr.sqlite`: 테이블 이름 변경과 OCR 저장 전의 DB 백업.

- 완료 시 DB에서 모든 페이지를 다시 읽어 페이지 번호, 본문·OCR 문자열 일치, 좌표 범위, 무결성, 외래 키를 검사하고 원본 PDF의 SHA-256 불변 여부를 확인한다.
- 전체 문구의 의미 정확성까지 검증하는 것은 아니다.

## DB에서 읽기

```sql
SELECT page_id, page_no, drawing_no, title, page_text
FROM pages
WHERE ocr_status = 'ok'
ORDER BY page_no;
```

- pandas를 사용하는 경우:

```python
import sqlite3
import pandas as pd

with sqlite3.connect("data/draft.sqlite") as db:
    pages_df = pd.read_sql_query(
        "SELECT * FROM pages WHERE ocr_status = 'ok' ORDER BY page_no", db
    )
```
