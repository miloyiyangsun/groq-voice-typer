"""Offline punctuation suggestion engine (stdin/stdout JSON lines).

Reads one JSON object per stdin line: {"text": "raw text"}
Writes one JSON object per stdout line: {"text": "punctuated suggestion"}
On any failure writes: {"error": "inference"}

Only local files inside this engine directory are used. No network, no disk
writes, no logging. The caller is responsible for applying only punctuation.
"""

import difflib
import json
import os
import sys
import unicodedata

_BASE = os.path.dirname(os.path.abspath(__file__))
_DEPS = os.path.join(_BASE, "deps")
_MODEL = os.path.join(
    _BASE, "model", "zh_en_20240412", "model.onnx"
)

if _DEPS not in sys.path:
    sys.path.insert(0, _DEPS)

_engine = None
_init_failed = False


def _content(text):
    return [ch for ch in text if not ch.isspace()]


def _is_punctuation(ch):
    return unicodedata.category(ch).startswith("P")


def _only_insert_punctuation(original, raw):
    """Keep the original bytes verbatim; take only newly added punctuation.

    The CT-Transformer tokenizer discards spaces and can duplicate punctuation
    that is already present, so raw model output is aligned to the original
    text and reduced to punctuation-only insertions.
    """
    src = _content(original)
    got = _content(raw)
    matcher = difflib.SequenceMatcher(None, src, got, autojunk=False)
    result = []
    pos = 0
    consumed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "insert":
            for ch in got[j1:j2]:
                if not _is_punctuation(ch):
                    continue
                previous = src[consumed - 1] if consumed else ""
                following = src[consumed] if consumed < len(src) else ""
                if (previous and _is_punctuation(previous)) or (
                    following and _is_punctuation(following)
                ):
                    continue
                result.append(ch)
            continue
        for _ in range(i1, i2):
            while pos < len(original) and original[pos].isspace():
                result.append(original[pos])
                pos += 1
            if pos < len(original):
                result.append(original[pos])
                pos += 1
        consumed = i2
    while pos < len(original):
        result.append(original[pos])
        pos += 1
    return "".join(result)


def _load():
    global _engine, _init_failed
    if _engine is not None or _init_failed:
        return _engine
    try:
        import sherpa_onnx

        model_config = sherpa_onnx.OfflinePunctuationModelConfig(
            ct_transformer=_MODEL,
            num_threads=1,
            debug=False,
        )
        config = sherpa_onnx.OfflinePunctuationConfig(model=model_config)
        _engine = sherpa_onnx.OfflinePunctuation(config)
    except Exception:
        _init_failed = True
    return _engine


def _process(line):
    try:
        request = json.loads(line)
        if not isinstance(request, dict):
            return {"error": "inference"}
        text = request.get("text")
        if not isinstance(text, str):
            return {"error": "inference"}
        punctuator = _load()
        if punctuator is None:
            return {"error": "inference"}
        raw = punctuator.add_punctuation(text)
        if not isinstance(raw, str):
            return {"error": "inference"}
        return {"text": _only_insert_punctuation(text, raw)}
    except Exception:
        return {"error": "inference"}


def main():
    out = sys.stdout
    for line in sys.stdin:
        result = _process(line)
        out.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        out.write("\n")
        out.flush()


if __name__ == "__main__":
    main()
