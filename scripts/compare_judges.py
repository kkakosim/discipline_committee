"""Compare the judge on Sonnet, on Opus, and Sonnet + Opus review, on a few researchers. Spends real API money
(roughly $0.05-0.15 per researcher). Nothing is saved to the rankings; token usage is logged with a tag.

    python scripts/compare_judges.py <discipline id> [researcher ids...]   (default: the first 3 of the shortlist
                                                                          or of the pool)
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, llm, service  # noqa: E402

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


def cost(rows):
    usd = 0.0
    for u in rows:
        pin, pout = service.PRICES.get(u["model"], service.PRICES[OPUS])
        usd += ((u["input_tokens"] + u["cache_read_tokens"]) * pin + u["output_tokens"] * pout) / 1e6 / (2 if u["batch"] else 1)
    return usd


def run(did: int, ids: list[str]) -> None:
    d = service.get_discipline(did)
    decomp = service.ensure_decomposition(d)
    d = service.get_discipline(did)
    tag = f"compare-{int(time.time())}"
    out = []
    for aid in ids:
        author, works, _ = service.load_author_works(aid)
        prep = service.prepare_scoring(author, works, decomp, f"{d['title']}\n\n{d['description']}")
        row = {"id": aid, "name": author.get("name"), "papers": len(works)}
        llm.usage_tag.set(f"{tag}:{aid}:classify")
        verdicts = llm.merge_verdicts(works, [llm.call(p, "classify", llm.InFieldClassification) for p in prep["classify"]])
        results = {}
        for label, model in (("sonnet", SONNET), ("opus", OPUS)):
            llm.usage_tag.set(f"{tag}:{aid}:{label}")
            params = {**prep["judge"], "model": model}
            j = llm._parse_with_model(params, "judge", llm.MatchJudgment)
            results[label] = service.finish_scoring(author, works, decomp, {**prep, "judge": params}, j, verdicts)
        llm.usage_tag.set(f"{tag}:{aid}:review")
        tiered = json.loads(json.dumps(results["sonnet"]))
        rv = llm._parse_with_model({**service.review_params(d, aid, tiered), "model": OPUS}, "review", llm.ReviewJudgment)
        service.apply_review(tiered, rv, OPUS, ["comparison"])
        results["tiered"] = tiered
        use = {k: cost(db.usage_rows(tag=f"{tag}:{aid}:{k}")) for k in ("classify", "sonnet", "opus", "review")}
        row.update({
            "subarea_score": {k: r["overall_percent"] for k, r in results.items()},
            "per_subarea": {s["name"]: {k: next(x["ai_score"] for x in r["subareas"] if x["name"] == s["name"]) for k, r in results.items()}
                            for s in results["sonnet"]["subareas"]},
            "same_field": {k: r["legal_inputs"]["same_scientific_field"] for k, r in results.items()},
            "review_note": rv.review_note,
            "usd": {"opus_only": round(use["classify"] + use["opus"], 4), "sonnet_only": round(use["classify"] + use["sonnet"], 4),
                    "tiered_when_reviewed": round(use["classify"] + use["sonnet"] + use["review"], 4),
                    "judge_sonnet": round(use["sonnet"], 4), "judge_opus": round(use["opus"], 4), "review": round(use["review"], 4)},
        })
        out.append(row)
        print(json.dumps(row, ensure_ascii=False, indent=1), flush=True)
    n = len(out)
    avg = {k: round(sum(r["usd"][k] for r in out) / n, 4) for k in out[0]["usd"]}
    print("\nAverage per researcher (direct calls; a batch halves these):", json.dumps(avg, indent=1))


if __name__ == "__main__":
    did = int(sys.argv[1])
    ids = sys.argv[2:] or (service.shortlist_ids(did) or db.pool_ids())[:3]
    run(did, ids)
