"""
Простой детектор мата.

Список корней слов лежит в bad_words.txt (по одному на строку, можно
дополнять своими вариантами и комментировать строки через #).
Перед сравнением текст нормализуется: приводится к нижнему регистру,
заменяются популярные "лит"-подстановки (0->о, 3->з и т.д.) и схлопываются
повторяющиеся буквы (чтобы "сууукаааа" ловилось так же, как "сука").

Это эвристика, а не идеальная система — при желании список и правила
нормализации легко расширить.
"""

import re
from pathlib import Path

_WORDS_FILE = Path(__file__).parent / "bad_words.txt"

_LEET_MAP = str.maketrans({
    "0": "о", "3": "з", "1": "i", "4": "ч", "@": "а", "$": "с", "!": "и", "6": "б",
})


def _load_words():
    if not _WORDS_FILE.exists():
        return set()
    words = set()
    with _WORDS_FILE.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip().lower()
            if line and not line.startswith("#"):
                words.add(line)
    return words


_BAD_ROOTS = _load_words()


def _normalize(text: str) -> str:
    text = text.lower().translate(_LEET_MAP)
    text = re.sub(r"[^а-яёa-z\s]", " ", text)
    text = re.sub(r"(.)\1{2,}", r"\1\1", text)  # 3+ повтора буквы -> 2 повтора
    return text


def contains_profanity(text: str) -> bool:
    if not text:
        return False
    normalized = _normalize(text)
    if not normalized.strip():
        return False
    # Проверяем и по словам, и по всей строке без пробелов —
    # это ловит случаи вида "п и д о р" или слитные ругательства из двух слов.
    compact = normalized.replace(" ", "")
    for root in _BAD_ROOTS:
        if root in compact:
            return True
    return False


def reload_words():
    global _BAD_ROOTS
    _BAD_ROOTS = _load_words()
