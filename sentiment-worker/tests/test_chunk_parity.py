import ast
import random
from collections.abc import Callable
from pathlib import Path

from llm import chunk_text

ROOT = Path(__file__).resolve().parents[2]


def _function_node(path: Path, name: str) -> ast.FunctionDef:
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in {path}")


def test_chunk_text_source_identical():
    a = _function_node(ROOT / "sentiment-worker" / "llm.py", "chunk_text")
    b = _function_node(ROOT / "tools" / "repair_sentiment.py", "chunk_text")
    assert ast.dump(a) == ast.dump(b)


def test_chunk_text_behaviour_identical():
    node = _function_node(ROOT / "tools" / "repair_sentiment.py", "chunk_text")
    ns: dict[str, Callable[[str, int], list[str]]] = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "repair_sentiment", "exec"), ns)
    other = ns["chunk_text"]
    rng = random.Random(0)
    words = ["a", "federal", "x" * 50, "agency", "y" * 4100, "the"]
    samples = ["", "short", "word " * 2000, "z" * 9000]
    samples += [" ".join(rng.choice(words) for _ in range(rng.randint(1, 3000))) for _ in range(30)]
    for text in samples:
        for size in (4000, 1000):
            assert other(text, size) == chunk_text(text, size)
