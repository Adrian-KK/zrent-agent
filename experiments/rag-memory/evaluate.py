"""Run a small, labeled retrieval evaluation against the public fixture."""

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

from embeddings import BgeEncoder
from store import connect, index_knowledge, retrieve

ROOT = Path(__file__).resolve().parent
CASES = (
    ("B02 收入预检月收入门槛", "income_result"),
    ("停车资格通过就分配车位吗", "parking"),
    ("健身房每小时可以预约几个人", "gym"),
    ("篮球全场需要几个半场空闲", "courts"),
    ("改约冲突时会保留原预约吗", "reschedule"),
    ("CLI 发起申请后在哪里调用钱包", "cli_wallet"),
    ("原始钱包证明会进聊天吗", "proof_privacy"),
    ("租约确认后由谁签发居住凭证", "move_in"),
    ("评价正文修改后还能直接发布吗", "review"),
    ("精确收入会发给模型吗", "income_local"),
    ("如果新时段被抢订，之前的预约还能用吗", "reschedule"),
    ("几个人能同时使用健身设施", "gym"),
    ("想把订场换个钟点，换不成还能按原计划去吗", "reschedule"),
)
UNKNOWN = ("量子纠缠的数学推导", "米其林餐厅红酒菜单", "土星卫星环的光谱")


def evaluate(encoder: BgeEncoder | None) -> dict:
    details, times, ranks = [], [], []
    with tempfile.TemporaryDirectory() as temp:
        with connect(Path(temp) / "evaluation.sqlite3") as db:
            index_knowledge(db, ROOT / "knowledge.json", encoder)
            for query, expected in CASES:
                start = time.perf_counter()
                received = [item["id"].rsplit(".", 1)[0] for item in retrieve(db, query, 3, encoder)]
                times.append((time.perf_counter() - start) * 1000)
                rank = received.index(expected) + 1 if expected in received else None
                ranks.append(rank)
                details.append({"query": query, "expected": expected, "top3": received, "rank": rank})
            unknown = [{"query": query, "hits": [item["id"] for item in retrieve(db, query, 3, encoder)]}
                       for query in UNKNOWN]
    return {
        "mode": "hybrid" if encoder else "lexical",
        "queries": len(ranks),
        "top1": sum(rank == 1 for rank in ranks),
        "recall_at_3": round(sum(rank is not None for rank in ranks) / len(ranks), 3),
        "mrr_at_3": round(sum(1 / rank for rank in ranks if rank) / len(ranks), 3),
        "median_retrieval_ms": round(statistics.median(times), 2),
        "unknown": unknown,
        "cases": details,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path)
    args = parser.parse_args()
    local_deps = ROOT / ".local" / "deps"
    if local_deps.is_dir():
        sys.path.append(str(local_deps))
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(evaluate(BgeEncoder(args.model_dir) if args.model_dir else None), ensure_ascii=False, indent=2))
