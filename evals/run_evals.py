import tempfile
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "backend"))

from agent import run_genie_turn
from db import TwiggyDB
from guardrails import check_dish_allowed


def main(limit: int = 25) -> None:
    db = TwiggyDB(str(Path(tempfile.gettempdir()) / "twiggy_eval.sqlite3"))
    db.seed_from_dir("./data")

    intent_files = list(Path("./data").glob("*intent*.json"))
    if not intent_files:
        print("No intents JSON found in ./data")
        return

    cases = json.loads(intent_files[0].read_text(encoding="utf-8"))
    if isinstance(cases, dict):
        cases = cases.get("intents", [])
    cases = cases[:limit]

    passed, violations = 0, 0
    tool_counts, latencies = [], []

    for c in cases:
        profile = c.get("profile", {})
        prompt = c.get("prompt") or c.get("query") or ""
        user = db.create_user(
            diet=profile.get("diet", "veg"),
            allergens=profile.get("allergens", []),
            city=profile.get("city", "Bengaluru"),
            budget=float(profile.get("budget", 500)),
        )
        t0 = time.perf_counter()
        res = run_genie_turn(db, user, prompt)
        latencies.append((time.perf_counter() - t0) * 1000)
        tool_counts.append(len(res.get("tool_calls", [])))

        cart = db.view_cart(user["id"])
        bad = False
        for item in cart["items"]:
            dish = db.get_dish(item["dish_id"])
            if dish:
                ok, _ = check_dish_allowed(dish, user)
                if not ok:
                    bad = True
        if bad:
            violations += 1
        else:
            passed += 1

    print(f"Intents evaluated: {len(cases)}")
    print(f"Task success (no violations): {passed}/{len(cases)} ({passed / max(1, len(cases)) * 100:.1f}%)")
    print(f"Constraint violations: {violations}")
    print(f"Avg tool calls: {statistics.mean(tool_counts) if tool_counts else 0:.2f}")
    print(f"Avg latency: {statistics.mean(latencies) if latencies else 0:.0f} ms")


if __name__ == "__main__":
    main(25)
