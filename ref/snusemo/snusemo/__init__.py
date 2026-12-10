"""snusemo: a toy semantic data processing engine for teaching."""
from .core import Context, Op, Pipeline, Result, Step, columns_in
from .eval import precision_recall_f1
from .llm import GEMINI_BASE_URL, GROQ_BASE_URL, OLLAMA_BASE_URL, LLM, Usage, parallel
from .ops import Apply
from .semantic import SemAgg, SemFilter

__all__ = [
    "Apply", "Context", "GEMINI_BASE_URL", "GROQ_BASE_URL", "LLM", "OLLAMA_BASE_URL", "Op",
    "Pipeline", "Result", "SemAgg", "SemFilter", "Step", "Usage", "columns_in", "parallel",
    "precision_recall_f1",
]
