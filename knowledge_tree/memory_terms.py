"""Small multilingual lexical fallback shared by SQL and trajectory recall."""
import re


def memory_terms(text, limit=16):
    terms = []
    for word in re.findall(r"[a-zA-Z0-9_]{2,}|[\u4e00-\u9fff]+", str(text).lower()):
        tokens = [word] if not re.fullmatch(r"[\u4e00-\u9fff]+", word) else [word[i:i + 2] for i in range(len(word) - 1)]
        for token in tokens:
            if token not in terms: terms.append(token)
    return terms[:limit]
