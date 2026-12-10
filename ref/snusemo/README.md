# snusemo

- BKMS1 과제 3을 위한 교육용 toy semantic data processing 엔진이다.
- 실제 서비스용 프레임워크가 아니다.
- LOTUS 같은 시스템의 구조를 흉내 내되, 한 번에 다 읽을 수 있을 만큼 작게 만들었다.
- 테이블은 pandas DataFrame이고, 연산자는 DataFrame을 받아 DataFrame을 돌려준다.

    pip install ./snusemo

| 모듈 | 내용 |
|---|---|
| `core.py` | `Context`, `Op`, `Pipeline`, `Result`(단계별 기록), `columns_in` |
| `llm.py` | `LLM`: `openai.OpenAI`의 하위 클래스(같은 API)에 `rpm`, `cache`, `usage`를 더함. 많은 호출용 `parallel`. 제공자 주소 `GROQ_BASE_URL`, `GEMINI_BASE_URL`, `OLLAMA_BASE_URL` |
| `ops.py` | `Apply`: LLM 없는 파이썬 단계 |
| `semantic.py` | `SemFilter`, `SemAgg`: 실습의 semantic operator. 새 연산자는 이 중 하나를 복사해서 시작한다 |
| `eval.py` | `precision_recall_f1` |

- 로컬 실행(파이썬 환경, API 키, Ollama)은 `Lab_Semantic_Operators.ipynb`의 부록을 본다.
