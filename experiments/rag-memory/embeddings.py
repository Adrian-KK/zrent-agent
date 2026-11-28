"""Optional offline BGE encoder. The supplied model directory is trusted local input."""

import math
from pathlib import Path
from struct import pack, unpack
from typing import Protocol, Sequence


class Encoder(Protocol):
    profile: str

    def encode(self, texts: Sequence[str], *, query: bool = False) -> list[bytes]: ...


def cosine(left: bytes, right: bytes) -> float:
    if len(left) != len(right) or len(left) % 4:
        raise ValueError("Vector dimensions differ. Rebuild the knowledge index.")
    count = len(left) // 4
    return math.fsum(a * b for a, b in zip(unpack(f"<{count}f", left), unpack(f"<{count}f", right)))


class BgeEncoder:
    """CPU inference with local files. No document or query leaves the process."""

    def __init__(self, directory: Path):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        revision = (directory / "revision.txt").read_text(encoding="utf-8").strip()
        if not revision:
            raise ValueError("Missing model revision")
        self.profile = f"bge-small-zh-v1.5-onnx-q8-cls-v1:{revision}"
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self.session = ort.InferenceSession(
            str(directory / "model_quantized.onnx"),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self.inputs = {item.name for item in self.session.get_inputs()}

    def encode(self, texts: Sequence[str], *, query: bool = False) -> list[bytes]:
        import numpy as np

        vectors: list[bytes] = []
        for start in range(0, len(texts), 16):
            batch = texts[start : start + 16]
            if query:
                batch = ["为这个句子生成表示以用于检索相关文章：" + text for text in batch]
            encoded = self.tokenizer.encode_batch(list(batch))
            inputs = {
                "input_ids": np.asarray([item.ids for item in encoded], dtype=np.int64),
                "attention_mask": np.asarray([item.attention_mask for item in encoded], dtype=np.int64),
                "token_type_ids": np.asarray([item.type_ids for item in encoded], dtype=np.int64),
            }
            output = self.session.run(["last_hidden_state"], {k: v for k, v in inputs.items() if k in self.inputs})[0]
            cls = output[:, 0, :]
            for row in cls:
                length = float(np.linalg.norm(row))
                if not math.isfinite(length) or not length:
                    raise ValueError("Invalid embedding returned by local model")
                vectors.append(pack(f"<{len(row)}f", *(row / length)))
        return vectors
