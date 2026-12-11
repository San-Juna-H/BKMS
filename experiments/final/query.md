# Target Query

- **마감표가 거실 바닥에 지정한 상세와 주단면도의 재료 순서가 일치하는가?**
- 입력: PDF 전체 669쪽.
- 비교 대상: 세대형·층별 거실 바닥의 재료 종류와 위→아래 순서. 두께값 자체는 비교 대상에서 제외한다.
- 최종 결과는 단면 페이지마다 한 행이다. 각 행에 해당 페이지의 판정·차이·미확인 사항·근거를 남긴다.

# Flow Chart

- 화살표에는 다음 연산자가 직접 읽는 필드만 표시한다. 뒤에서 사용하는 나머지 열은 행에 계속 보존한다.
- `page_image(page_id)`는 `page_id`로 원본 페이지를 찾는 가상 입력이다.

```mermaid
flowchart TB
    P["Scan"] -->|"page_id, page_no, title"| R["Project"]
    R -->|"title, page_image(page_id)"| M["1. SemFilter"]
    R -->|"title, page_image(page_id)"| D["2. SemFilter"]
    R -->|"title, page_image(page_id)"| S["3. SemFilter"]

    M -->|"page_image(page_id)"| ME["4. SemExtract"]
    D -->|"page_image(page_id)"| DE["5. SemExtract"]

    ME -->|"page_id, page_no, title,<br/>detail_code, scope_label, missing"| A["Project"]
    DE -->|"page_id, page_no, title,<br/>detail_code, materials, missing"| B["Project"]

    A -->|"assignment.detail_code"| J["LeftJoin"]
    B -->|"detail.detail_code"| J

    J -->|"assignment, detail"| C["Aggregate"]
    S -->|"page_id, page_no, title"| I["Project"]
    I -->|"page_id, page_no, title"| U["CrossJoin"]
    C -->|"candidates"| U
    U -->|"title, candidates, page_image(page_id)"| G["6. SemMap"]
```

- LeftJoin은 `assignment.detail_code`와 `detail.detail_code`에서 하이픈을 제거한 값으로 후보를 연결한다. 적용 관계를 확정하는 연산은 아니며, 시설·세대형·층 조건은 SemMap에서 확인한다. null은 매칭하지 않으며, 대응 상세가 없는 마감 지정은 `detail=null`로 남긴다.
- 일반 Aggregate는 연결 후보를 `candidates` 배열 한 행으로 모은다. 후보가 없어도 빈 배열 한 행을 반환한다. CrossJoin은 각 단면 페이지에 그 배열을 붙이며 단면 페이지 수를 유지한다. 여기서는 모델을 호출하지 않는다.
- SemMap은 단면 이미지 한 장과 후보 목록을 한 번에 받아 그 페이지의 결과 한 행을 반환한다. 페이지 내부 구간은 결과의 항목으로 기록하며, 별도 거실 구간 추출 단계는 없다.

# Detail

- 각 선언의 `instruction`이 작업 프롬프트이며, 공통·연산자 프롬프트는 [[Semantic Operators]]를 따른다.

## 1. SemFilter: 실별 마감 지정이 적힌 페이지 선택

```python
SemFilter(
    instruction="실명과 바닥·벽·천장의 마감 지정이 정리된 실내재료마감표 페이지를 선택하라.",
    inputs=["title", "page_image"],
)
```

## 2. SemFilter: 바닥 상세와 구성 재료가 그려진 페이지 선택

```python
SemFilter(
    instruction="실내 바닥의 구성층과 재료가 직접 그려진 상세도 페이지를 선택하라. 다른 도면의 상세기호만 참조하는 페이지는 제외하라.",
    inputs=["title", "page_image"],
)
```

## 3. SemFilter: 단위세대의 실과 바닥을 보여 주는 단면 페이지 선택

```python
SemFilter(
    instruction=(
        "특정 단위세대형 내부의 실과 층별 바닥을 보여 주는 주단면도 페이지를 선택하라. "
        "동 전체의 종·횡단면도와 표준 바닥 상세는 제외한다. 거실 표시 유무는 선택 조건이 아니다."
    ),
    inputs=["title", "page_image"],
)
```

## 4. SemExtract: 거실 바닥의 상세기호와 적용 조건 추출

```python
SemExtract(
    instruction=(
        "마감표에서 거실 바닥의 마감 지정마다 레코드 하나를 추출하라. "
        "detail_code에는 바닥 상세기호를 원문대로 적고, scope_label에는 행·열 제목과 주석에서 "
        "확인한 세대형·층 등 적용 조건을 적어라. 적용 조건이 다른 지정은 구분하라. "
        "별도 적용 조건이 없다고 확인되면 scope_label은 '공통'으로 적어라. "
        "기호나 조건을 판독하지 못하면 해당 값을 null로 두고 missing에 미확인 사항을 적어라."
    ),
    inputs=["page_image"],
    record_schema={
        "type": "object",
        "properties": {
            "detail_code": {"type": ["string", "null"]},
            "scope_label": {"type": ["string", "null"]},
            "missing": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["detail_code", "scope_label", "missing"],
        "additionalProperties": False,
    },
)
```

## 5. SemExtract: 상세별 재료를 위에서 아래 순서로 추출

- 상세 후보의 바닥 상세를 각각 추출하며, 적용할 상세는 최종 비교에서 선택한다.

```python
SemExtract(
    instruction=(
        "페이지에 직접 그려진 바닥 상세마다 상세기호와 재료 목록을 추출하라. "
        "detail_code는 원문대로 적고, materials는 마감면에서 아래로 한 층씩 순서대로 적어라. "
        "재료명과 주기·치수선의 두께를 materials에 함께 적고, 같은 층의 대안은 한 항목에 적어라. "
        "읽지 못한 층은 null로 남기고, 재료·순서·상세기호를 확정하지 못한 사항만 missing에 적어라. "
        "두께 미표기는 누락으로 보지 마라. "
        "다른 도면을 가리키는 참조기호만 있으면 상세로 추출하지 마라."
    ),
    inputs=["page_image"],
    record_schema={
        "type": "object",
        "properties": {
            "detail_code": {"type": ["string", "null"]},
            "materials": {"type": "array", "items": {"type": ["string", "null"]}},
            "missing": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["detail_code", "materials", "missing"],
        "additionalProperties": False,
    },
)
```

## 6. SemMap: 단면 페이지별 적용 조건과 재료 순서 비교

```python
SemMap(
    instruction=(
        "이 단면 페이지의 거실 바닥을 candidates의 마감 지정·상세와 비교하라.\n"
        "1. candidates는 상세기호만 같은 조합이다. 단면·assignment·detail의 title과 scope_label로 "
        "시설·세대형·층의 적용 범위를 먼저 맞추고, 범위가 다른 지정·상세는 제외하라. '공통'도 해당 "
        "시설 안에서만 적용한다. 남은 후보의 적용이 불명확하거나 서로 충돌하면 임의로 선택하지 마라.\n"
        "2. detail.materials와 단면의 실제 표기를 위에서 아래로 비교하라. 같은 재료의 표기 변형·명시된 "
        "대안은 일치로 보고 두께 차이·미표기는 판정과 미확인 항목에서 제외하라. "
        "참조기호만으로 구성층을 추정하지 마라.\n"
        "3. 이 페이지에서 적용이 확인된 구간에 재료나 순서 차이가 있으면 '불일치', 비교 대상이 있고 "
        "모든 대상의 적용·재료·순서가 확인되어 같으면 '일치', 그 외에는 '확인 불가'로 답하라.\n"
        "4. 비교 대상의 차이·미확인 사항을 '차이·미확인 항목'에 남겨라. 적용 상세 부재, 재료·순서에 "
        "관한 missing, 적용 불명·충돌, 거실 구간 미표시·판독 한계를 포함하되 제외된 후보는 보고하지 마라. "
        "issue에는 양쪽 재료 차이나 부족한 근거를 적고, 문제가 없으면 빈 배열로 답하라.\n"
        "5. 출처는 후보 detail.page_id와 현재 단면 이미지의 page_id다. segment_no는 이 페이지의 거실 구간을 "
        "위→아래, 같은 높이는 왼쪽부터 1부터 매겨라. 거실 구간 미확인 시 detail_page_id와 "
        "segment_no는 null, section_page_id는 해당 페이지로 남겨라. 그 밖의 미확인 출처도 null로 "
        "두고 issue에 이유를 적어라. 결론은 제공된 자료로 한정하라."
    ),
    inputs=["title", "candidates", "page_image"],
    result_schema={
        "type": "object",
        "properties": {
            "판정": {"type": "string", "enum": ["일치", "불일치", "확인 불가"]},
            "차이·미확인 항목": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "detail_page_id": {"type": ["integer", "null"]},
                        "section_page_id": {"type": ["integer", "null"]},
                        "segment_no": {"type": ["integer", "null"]},
                        "issue": {"type": "string"},
                    },
                    "required": [
                        "detail_page_id", "section_page_id", "segment_no", "issue"
                    ],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["판정", "차이·미확인 항목"],
        "additionalProperties": False,
    },
)
```

# Ground Truth

## 판정

- 전체 판정: **불일치**.
- 마감 지정: 91쪽의 `단위세대 1층 및 지상층` 거실 바닥, 상세기호 `F-10`.
- 불일치 구간: 146쪽 55㎡B1형 1층 거실, 148쪽 55㎡B2형 1층 거실.

## 출처

| 자료 | PDF 쪽 |
| --- | --- |
| 실내재료마감표 | 91 |
| 실내재료마감상세도 | 92~94 |
| 단위세대 주단면도 AA-081~AA-093 | 140~152 |

## 재료 비교

| 비교 대상 | 마감면에서 아래로 읽은 재료 |
| --- | --- |
| 92쪽 F-10 | 강화합판마루 → 시멘트 모르타르 → 경량기포콘크리트 또는 기포콘크리트첨가제2 → 바닥완충재 |
| 146·148쪽 1층 거실 | 강화합판마루 → THK40 시멘트모르타르 → THK40 경량기포콘크리트 → THK0.05 PE필름 2겹 → THK90 비드법보온판(2종2호) |

- 차이: PE 필름 추가, 바닥완충재를 비드법보온판으로 대체.
- 비교 범위: 슬래브 위 바닥 구성층.

## 구간별 판정

| PDF 쪽 | 도면번호 | 세대형 | 도면에서 확인한 거실 구간 | 판정 |
| --- | --- | --- | --- | --- |
| 140 | AA-081 | 46㎡A1 | 4~18층 | 일치 |
| 141 | AA-082 | 46㎡A2 | 4~22층 | 일치 |
| 142 | AA-083 | 55㎡A1 | 4~15층 | 일치 |
| 143 | AA-084 | 55㎡AS1 | 거실 구간 미표시 | 확인 불가 |
| 144 | AA-085 | 55㎡A2 | 4~19층 | 일치 |
| 145 | AA-086 | 55㎡AS2 | 거실 구간 미표시 | 확인 불가 |
| 146 | AA-087 | 55㎡B1 | 2층 / 1층 | 일치 / **불일치** |
| 147 | AA-088 | 55㎡BS1 | 거실 구간 미표시 | 확인 불가 |
| 148 | AA-089 | 55㎡B2 | 2층 / 1층 | 일치 / **불일치** |
| 149 | AA-090 | 55㎡BS2 | 거실 구간 미표시 | 확인 불가 |
| 150 | AA-091 | 55㎡C1 | 4~11층 | 일치 |
| 151 | AA-092 | 55㎡C2 | 4~18층 | 일치 |
| 152 | AA-093 | 55㎡D | 4~17층 | 일치 |

- 층 범위는 도면의 묶음 표기를 따른다.
- 146·148쪽의 `segment_no`: 2층 거실은 1, 1층 거실은 2.
- 불일치 출처: `detail_page_id=92`, `section_page_id=146` 또는 `148`, `segment_no=2`.
- 바닥 상세 필터: 92·93쪽 포함, 벽·천장 상세인 94쪽 제외.

## 차이·미확인 항목

| detail_page_id | section_page_id | segment_no | issue |
| --- | --- | --- | --- |
| 92 | 146 | 2 | 55㎡B1형 1층 거실: F-10과 달리 PE 필름이 추가되고 바닥완충재 대신 비드법보온판이 표기되어 있다. |
| 92 | 148 | 2 | 55㎡B2형 1층 거실: F-10과 달리 PE 필름이 추가되고 바닥완충재 대신 비드법보온판이 표기되어 있다. |
| null | 143 | null | 55㎡AS1형: 거실 바닥 구간이 표시되어 있지 않아 비교 구간을 확인할 수 없다. |
| null | 145 | null | 55㎡AS2형: 거실 바닥 구간이 표시되어 있지 않아 비교 구간을 확인할 수 없다. |
| null | 147 | null | 55㎡BS1형: 거실 바닥 구간이 표시되어 있지 않아 비교 구간을 확인할 수 없다. |
| null | 149 | null | 55㎡BS2형: 거실 바닥 구간이 표시되어 있지 않아 비교 구간을 확인할 수 없다. |
