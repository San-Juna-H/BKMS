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

- [실험 표본 60쪽](Experiments.md)에서 원본 계획 V0의 단계별 예상 출력은 다음과 같다.

| 단계 | 연산자 | 입력 | 예상 출력 |
| --- | --- | --- | --- |
| 1. M | SemFilter | 60쪽 | 마감표 4쪽 (91, 550–552) |
| 2. D | SemFilter | 60쪽 | 바닥 상세 10쪽 (92–93, 153–154, 214, 259, 340, 424, 553–554) |
| 3. S | SemFilter | 60쪽 | 단위세대 주단면도 13쪽 (140–152) |
| 4. ME | SemExtract | M의 4쪽 | 거실 바닥 지정 2건 |
| 5. DE | SemExtract | D의 10쪽 | 바닥 상세 128건 중 `F-10` 2건 |
| 6. G | SemMap | 주단면도 13쪽과 각 쪽에 붙인 후보 4쌍 | 13행 중 일치 7건, 불일치 2건, 확인 불가 4건 |

- **Filter–Extract Fusion**은 1·4번을 합친다. 60쪽 중 91·551쪽에서만 거실 바닥 지정이 한 건씩 나오고 나머지 58쪽은 `records=[]`다.
- **Extract Restriction**은 5번에서 92·553쪽의 `F-10` 두 건만 남긴다. 두 규칙 모두 조인 후보 네 쌍과 6번의 정답은 같다.
- **전체 669쪽**의 도면명과 OCR을 대조했다. 실내재료마감표 4쪽과 단위세대 주단면도 13쪽은 표본에 모두 들어 있다.
	- 바닥 상세는 표본 밖에도 있다. 437쪽 부분 단면상세도와 438쪽 발코니상세도가 그 예다.
	- 2번과 5번의 건수는 표본에만 적용한다. 표본 밖의 상세를 오탐으로 채점하지 않는다.
- 원본의 `page_id`·`page_no`·`title`은 출력에 보존한다. 이 PDF에서는 `page_id`와 `page_no`가 같다.
- `answer.reason`은 도면의 근거를 설명한다. `evidence.sufficient`는 해당 호출에 주어진 입력으로 판단할 수 있었는지를 나타낸다.
	- 근거가 충분해도 필터가 `false`를 반환하거나 추출 결과가 빈 배열일 수 있다.
	- 아래 정답은 원본 도면을 기준으로 한다. OCR만으로 재판정이 필요한지는 별도로 기록한다.

## 1–3. SemFilter

- 세 필터는 같은 입력을 독립적으로 판정한다. 각 필터는 `answer.decision=true`인 원본 행만 반환한다.
- 표에서 같은 판정의 쪽을 묶었다. 각 열은 60쪽에 대한 한 필터의 정답이다.

| PDF 쪽 | 1. M 마감표 | 2. D 바닥 상세 | 3. S 주단면도 | 판정 근거 |
| --- | --- | --- | --- | --- |
| 91, 550–552 | true | false | false | 실별 바닥·벽·천장 마감 지정 |
| 92–93, 553–554 | false | true | false | 아파트·부대시설의 바닥 및 걸레받이 단면에 바닥 구성층 표시 |
| 153–154 | false | true | false | 온돌·욕실·현관·PIT·확장 발코니 등의 부분 상세 |
| 214, 259 | false | true | false | 코아 단면상세에 승강기 홀과 계단 바닥의 재료·층 표시 |
| 340, 424 | false | true | false | 방수·단열 부분상세와 실별 단면상세에 바닥 구성층 표시 |
| 140–152 | false | false | true | 특정 단위세대형의 실과 층별 바닥을 보여 주는 주단면도 |
| 표본의 나머지 33쪽 | false | false | false | 세 조건 모두 미충족 |

- **1. M**은 시설을 제한하지 않는다. 411쪽 주요자재마감표는 창호·가구 등의 사양표여서 제외한다.
- **2. D**는 실내 바닥의 층과 재료를 직접 그린 상세도를 포함한다.
	- 93·554쪽은 걸레받이 옆의 수평 바닥층까지 그렸다. 94·555쪽은 벽·천장 상세만 있다.
	- 경계 사례는 도면의 용도로 구분했다. 98쪽은 열관류율 계산표, 140–152쪽과 584쪽은 일반 단면으로 분류했다.
	- 295·298쪽에는 평면이나 입면만 있다. 467쪽의 화강석 단면은 제연휀룸 위 외부 포장이다.
- **3. S**는 거실 구간이 없는 143·145·147·149쪽도 포함한다.
	- 153·154쪽은 부분상세, 161쪽은 동 전체 단면이다. 592·593·628쪽은 부대시설 주단면도다.

### 94쪽의 2번 필터 예상 응답

```json
{
  "answer": {"decision": false, "reason": "벽과 천장 상세만 있고 바닥 구성층은 없다."},
  "evidence": {"sufficient": true}
}
```

## 4. SemExtract 거실 바닥 지정

- `answer.records`의 원소마다 원본 행에 `detail_code`·`scope_label`·`missing`을 붙인다.
- 550·552쪽은 실명에 거실이 없어 `records=[]`다. 두 쪽 모두 출력 행이 없다.

| page_id | detail_code | scope_label | missing |
| ---: | --- | --- | --- |
| 91 | F-10 | 단위세대 1층 및 지상층 | [] |
| 551 | F-10 | 게스트하우스 거실/침실/주방 | [] |

- 91쪽은 거실 행만 추출한다. 주방·식당과 침실은 같은 기호를 쓰지만 별도 행이다.
- 551쪽은 거실·침실·주방을 한 행에 함께 지정했다. 기호가 같아도 91쪽과 시설이 다르므로 두 레코드를 유지한다.

### 91쪽의 예상 응답

```json
{
  "answer": {
    "records": [
      {"detail_code": "F-10", "scope_label": "단위세대 1층 및 지상층", "missing": []}
    ],
    "reason": "단위세대 1층 및 지상층의 거실 행에서 바닥 상세번호 F-10을 확인했다."
  },
  "evidence": {"sufficient": true}
}
```

## 5. SemExtract 바닥 상세

- `answer.records`의 원소마다 원본 행에 `detail_code`·`materials`·`missing`을 붙인다.
- [바닥 상세 정답표](<바닥 상세 정답표.md>)에 10쪽의 전체 예상 목록과 반복 도식의 집계 기준을 정리했다. 아래는 조인에 남는 두 레코드다.

| page_id | detail_code | materials | missing |
| ---: | --- | --- | --- |
| 92 | F-10 | ["강화합판마루", "THK40 시멘트 모르타르", "THK40 경량기포콘크리트 또는 기포콘크리트첨가제2", "THK30 바닥완충재"] | [] |
| 553 | F-10 | ["기능성 륨카펫트(4.5 또는 6.0T 이상)", "THK30 시멘트 모르타르", "THK50 경량기포콘크리트", "THK0.05 PE필름 2겹", "THK120 경질폴리우레탄(1종3호)"] | [] |

- 92쪽의 치수선에서 40·40·30을 읽는다. 합계 110은 개별 재료의 두께로 넣지 않는다.
- 553쪽의 `F-10A`는 논슬립자기질타일을 쓰는 별도 레코드다. `F-10`의 대안으로 합치지 않는다.

### 154쪽의 예상 응답

- 두 상세 모두 조인 대상에서 빠지지만 추출 단계에서는 두 건을 반환한다.

```json
{
  "answer": {
    "records": [
      {
        "detail_code": "7",
        "materials": ["THK24 보호모르타르", "THK4 시멘트 액체방수"],
        "missing": []
      },
      {
        "detail_code": "8",
        "materials": ["강화합판마루", "THK40 시멘트 모르타르", "THK40 경량기포콘크리트", "THK30 바닥완충재"],
        "missing": []
      }
    ],
    "reason": "7번 PIT 바닥과 8번 확장 발코니에 바닥 구성층이 표시돼 있다."
  },
  "evidence": {"sufficient": true}
}
```

### SemMap에 전달되는 후보

- LeftJoin은 기호에서 하이픈만 제거한다. 마감 지정 2건과 상세 2건이 모두 `F-10`이므로 후보는 $2\times 2=4$쌍이다.
- Aggregate가 네 쌍을 `candidates` 배열 한 행으로 모은다. CrossJoin이 이 배열을 주단면도 13행에 각각 붙인다.

| assignment.page_id | detail.page_id | 단위세대 주단면도에서의 처리 |
| ---: | ---: | --- |
| 91 | 92 | 아파트 지정과 아파트 상세다. 거실 구간이 표시된 곳에 적용한다. |
| 91 | 553 | 부대시설 상세이므로 제외한다. |
| 551 | 92 | 게스트하우스 지정이므로 제외한다. |
| 551 | 553 | 게스트하우스 지정과 부대시설 상세다. 단위세대에 적용하지 않는다. |

## 6. SemMap 단면 페이지별 비교

- 각 입력 행에 `answer.result`의 `판정`·`차이·미확인 항목`과 `answer.reason`을 붙인다.
- 146·148쪽은 2층과 1층을 한 행에서 비교한다. 2층은 일치하지만 1층에 차이가 있어 페이지 판정은 `불일치`다.
- 143·145·147·149쪽은 천장고 주석에 ‘거실’이 있어도 단면에서 거실 바닥을 찾을 수 없다. 네 행을 `확인 불가`로 남긴다.

### 146쪽의 예상 응답

```json
{
  "answer": {
    "result": {
      "판정": "불일치",
      "차이·미확인 항목": [
        {
          "detail_page_id": 92,
          "section_page_id": 146,
          "segment_no": 2,
          "issue": "55㎡B1형 1층 거실: F-10과 달리 PE 필름이 추가되고 바닥완충재 대신 비드법보온판이 표기되어 있다."
        }
      ]
    },
    "reason": "91쪽의 단위세대 지정과 92쪽 F-10을 적용했다. 2층은 일치하고 1층은 PE 필름과 보온판 구성이 다르다."
  },
  "evidence": {"sufficient": true}
}
```

## 구간별 판정

- 층 범위는 도면의 묶음 표기를 따른다. `segment_no`는 위에서 아래로, 같은 높이에서는 왼쪽부터 매긴다.
- 146·148쪽은 2층이 구간 1, 1층이 구간 2다. 마지막 열은 배열의 요약이다.

| PDF 쪽 | 도면번호 | 세대형 | 도면에서 확인한 거실 구간 | 판정 | 차이·미확인 항목 |
| --- | --- | --- | --- | --- | --- |
| 140 | AA-081 | 46㎡A1 | 4–18층 | 일치 | [] |
| 141 | AA-082 | 46㎡A2 | 4–22층 | 일치 | [] |
| 142 | AA-083 | 55㎡A1 | 4–15층 | 일치 | [] |
| 143 | AA-084 | 55㎡AS1 | 거실 구간 미표시 | 확인 불가 | 1건 · 구간 미확인 |
| 144 | AA-085 | 55㎡A2 | 4–19층 | 일치 | [] |
| 145 | AA-086 | 55㎡AS2 | 거실 구간 미표시 | 확인 불가 | 1건 · 구간 미확인 |
| 146 | AA-087 | 55㎡B1 | 2층 일치, 1층 불일치 | 불일치 | 1건 · 구간 2 |
| 147 | AA-088 | 55㎡BS1 | 거실 구간 미표시 | 확인 불가 | 1건 · 구간 미확인 |
| 148 | AA-089 | 55㎡B2 | 2층 일치, 1층 불일치 | 불일치 | 1건 · 구간 2 |
| 149 | AA-090 | 55㎡BS2 | 거실 구간 미표시 | 확인 불가 | 1건 · 구간 미확인 |
| 150 | AA-091 | 55㎡C1 | 4–11층 | 일치 | [] |
| 151 | AA-092 | 55㎡C2 | 4–18층 | 일치 | [] |
| 152 | AA-093 | 55㎡D | 4–17층 | 일치 | [] |

## 차이·미확인 항목

- 아래 항목을 `section_page_id`가 같은 행의 배열에 넣는다. 해당 항목이 없으면 `[]`를 반환한다.

| detail_page_id | section_page_id | segment_no | issue |
| --- | --- | --- | --- |
| 92 | 146 | 2 | 55㎡B1형 1층 거실: F-10과 달리 PE 필름이 추가되고 바닥완충재 대신 비드법보온판이 표기되어 있다. |
| 92 | 148 | 2 | 55㎡B2형 1층 거실: F-10과 달리 PE 필름이 추가되고 바닥완충재 대신 비드법보온판이 표기되어 있다. |
| null | 143 | null | 55㎡AS1형: 거실 바닥 구간이 표시되어 있지 않아 비교 구간을 확인할 수 없다. |
| null | 145 | null | 55㎡AS2형: 거실 바닥 구간이 표시되어 있지 않아 비교 구간을 확인할 수 없다. |
| null | 147 | null | 55㎡BS1형: 거실 바닥 구간이 표시되어 있지 않아 비교 구간을 확인할 수 없다. |
| null | 149 | null | 55㎡BS2형: 거실 바닥 구간이 표시되어 있지 않아 비교 구간을 확인할 수 없다. |

## 판정

- 전체 판정: **불일치**.
- 55㎡B1형과 55㎡B2형의 1층 거실에서 PE 필름이 추가되고 바닥완충재가 비드법보온판으로 바뀌었다.
- 전체 판정은 13행을 요약한 값이다. SemMap이 별도 합계 행을 만들지 않는다.

| 슬래브 위 바닥 | 마감면에서 아래로 읽은 재료 |
| --- | --- |
| 92쪽 F-10 | 강화합판마루 → 시멘트 모르타르 → 경량기포콘크리트 또는 기포콘크리트첨가제2 → 바닥완충재 |
| 146·148쪽 1층 거실 | 강화합판마루 → THK40 시멘트모르타르 → THK40 경량기포콘크리트 → THK0.05 PE필름 2겹 → THK90 비드법보온판(2종2호) |

- 두께는 5번 추출에 보존한다. 6번은 재료의 종류와 순서만 비교한다.
