"""Full-input token budgets shared by ingestion, embedding and chat."""
from functools import lru_cache

from tokenizers import Tokenizer


@lru_cache(maxsize=4)
def tokenizer(path):
    counter = Tokenizer.from_file(path)
    counter.no_truncation()
    counter.no_padding()
    return counter


def count_tokens(settings, text):
    return len(tokenizer(settings.knowledge_tokenizer_path).encode(text, add_special_tokens=True).ids)
