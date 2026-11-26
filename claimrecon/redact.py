"""Redact personal health information before any text is sent to a model.

Health numbers and patient names are replaced with stable tokens like [HN_3] and
[PT_7]. The model only ever sees tokens. The mapping stays in memory on our side
and is used to put the real values back into the model's JSON answer.

Health numbers are matched loosely (OCR often reads 0 as O, 1 as l or I, 5 as S)
so a misread number is still redacted.
"""

import re

# 10 characters drawn from digits and common OCR confusions, with at least 7 real digits
_HN_RE = re.compile(r"(?<![A-Za-z0-9])[0-9OoIlS]{10}(?![A-Za-z0-9])")


class Redactor:
    def __init__(self, patient_names=None):
        self._fwd = {}      # real -> token
        self._rev = {}      # token -> real
        self._counts = {"HN": 0, "PT": 0}
        # Longest names first so "Ava Martin-Lee" wins over "Ava Martin"
        names = sorted({n for n in (patient_names or []) if n.strip()}, key=len, reverse=True)
        self._names = names
        self._by_len = {}
        for n in names:
            self._by_len.setdefault(len(n), []).append(n)
        self._name_re = (re.compile(r"\b(" + "|".join(re.escape(n) for n in names) + r")\b")
                         if names else None)

    def _token(self, kind: str, value: str) -> str:
        if value in self._fwd:
            return self._fwd[value]
        self._counts[kind] += 1
        tok = f"[{kind}_{self._counts[kind]}]"
        self._fwd[value], self._rev[tok] = tok, value
        return tok

    def token_for(self, kind: str, value: str) -> str:
        """Tokenize a known identifier directly (used when building structured prompts)."""
        return self._token(kind, value)

    def redact(self, text: str) -> str:
        def hn(m):
            v = m.group(0)
            return self._token("HN", v) if sum(ch.isdigit() for ch in v) >= 7 else v
        text = _HN_RE.sub(hn, text)
        if self._name_re:
            text = self._name_re.sub(lambda m: self._token("PT", m.group(0)), text)
        if self._names:
            text = self._fuzzy_names(text)
        return text

    def _fuzzy_names(self, text: str) -> str:
        """Catch OCR-mangled names ('Chioe Patel') that exact matching misses:
        any two adjacent words within edit distance 2 of a known full name."""
        from claimrecon.reconcile import edit_distance
        words = list(re.finditer(r"[A-Za-z][A-Za-z'\-]+", text))
        hits = []
        for a, b in zip(words, words[1:]):
            if text[a.end():b.start()].strip():      # must be separated by whitespace only
                continue
            cand = f"{a.group(0)} {b.group(0)}"
            if len(cand) < 7:
                continue
            for name in self._by_len.get(len(cand), []) + self._by_len.get(len(cand) - 1, []) \
                    + self._by_len.get(len(cand) + 1, []):
                if edit_distance(cand.lower(), name.lower()) <= 2:
                    hits.append((a.start(), b.end(), name))
                    break
        for start, end, name in reversed(hits):
            text = text[:start] + self._token("PT", name) + text[end:]
        return text

    def restore(self, obj):
        """Recursively replace tokens with real values in a model's JSON output."""
        if isinstance(obj, str):
            return re.sub(r"\[(?:HN|PT)_\d+\]", lambda m: self._rev.get(m.group(0), m.group(0)), obj)
        if isinstance(obj, list):
            return [self.restore(x) for x in obj]
        if isinstance(obj, dict):
            return {k: self.restore(v) for k, v in obj.items()}
        return obj

    @property
    def n_redacted(self) -> int:
        return len(self._fwd)


class PHILeakError(RuntimeError):
    pass


def assert_clean(text: str, known_health_numbers=(), known_names=()) -> None:
    """Hard stop: refuse to send a prompt if any known identifier survived redaction."""
    for hn in known_health_numbers:
        if hn in text:
            raise PHILeakError("a health number survived redaction; model call blocked")
    for n in known_names:
        if n in text:
            raise PHILeakError("a patient name survived redaction; model call blocked")
