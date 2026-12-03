"""Generate labelled scenario cards. python3 gen.py <out_dir>  (seeded, reproducible)."""
import json, random, sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rubric import label
def card(r, i, prefix, goals=(25,30,45,50,60), habits=(20,25,30,40,50,60), w=(62,20,9,9)):
    state = r.choices(["pause","engaged","uncertain","away"], list(w))[0]
    goal = r.choice(list(goals)); habit = r.choice(list(habits))
    elapsed = max(1, int(r.choice([r.uniform(1,15), r.uniform(10,goal), r.uniform(goal*0.8,goal*1.3), r.uniform(goal,goal*2)])))
    declines = r.choices([0,1,2],[60,27,13])[0]
    c = {"id": f"{prefix}{i:05d}", "state": state,
      "pause_s": int(r.choice([r.uniform(5,40), r.uniform(30,100), r.uniform(90,300)])) if state=="pause" else None,
      "engaged_ratio_10m": round(r.choice([r.uniform(0.2,0.6), r.uniform(0.5,0.9), r.uniform(0.8,1.0)]),2),
      "energy": r.choices(["ok","low","none"],[35,25,40])[0],
      "co2_ppm": int(r.choice([r.uniform(450,900), r.uniform(450,900), r.uniform(900,1200), r.uniform(1100,1900)])),
      "co2_slope_10m": int(r.choice([r.uniform(-80,60), r.uniform(-30,90), r.uniform(80,300)])),
      "goal_min": goal, "elapsed_min": elapsed, "habit_min": habit, "declines": declines,
      "min_since_decline": int(r.choice([r.uniform(0,5), r.uniform(4,12), r.uniform(10,40)])) if declines else None,
      "hist_accept": r.choices(["high","low","none"],[30,30,40])[0], "nudged": r.choices([0,1],[80,20])[0]}
    c["label"] = label(c); return c
def main(out):
    for name, seed, n, prefix in [("train",11,4800,"t"),("val",11,1200,"v"),("test",22,2000,"e")]:
        r = random.Random(seed if name != "val" else 44); dist = {}
        with open(os.path.join(out, name+".jsonl"),"w") as f:
            for i in range(n):
                c = card(r, i+1, prefix); dist[c["label"]] = dist.get(c["label"],0)+1
                f.write(json.dumps(c, ensure_ascii=False)+"\n")
        print(name, n, dist)
    # Boundary test: pause cards with one feature moved onto a rubric threshold (just below / at).
    r = random.Random(33); dist = {}
    with open(os.path.join(out, "test_boundary.jsonl"), "w") as f:
        i = 0
        while i < 2000:
            c = card(r, i+1, "b")
            if c["state"] != "pause": continue
            k = r.choice(["pause_s","elapsed_goal","elapsed_near","co2","slope","since","ratio","elapsed_half"])
            if k == "pause_s": c["pause_s"] = r.choice([9,10,44,45,89,90,119,120])
            elif k == "elapsed_goal": c["elapsed_min"] = c["goal_min"] + r.choice([-1,0])
            elif k == "elapsed_near": c["elapsed_min"] = max(1, int(0.85*c["goal_min"]) + r.choice([-1,0,1]))
            elif k == "elapsed_half": c["elapsed_min"] = max(1, int(0.5*c["goal_min"]) + r.choice([-1,0,1]))
            elif k == "co2": c["co2_ppm"] = r.choice([999,1000,1399,1400])
            elif k == "slope": c["co2_slope_10m"] = r.choice([99,100])
            elif k == "since":
                if not c["declines"]: c["declines"] = r.choice([1,2])
                c["min_since_decline"] = r.choice([4,5,14,15])
            elif k == "ratio": c["engaged_ratio_10m"] = r.choice([0.59,0.6])
            c["label"] = label(c); dist[c["label"]] = dist.get(c["label"],0)+1
            f.write(json.dumps(c, ensure_ascii=False)+"\n"); i += 1
    print("test_boundary", 2000, dist)
    # Shift test: goal/habit values never seen in training and a different state mix.
    r = random.Random(55); dist = {}
    with open(os.path.join(out, "test_shift.jsonl"), "w") as f:
        for i in range(2000):
            c = card(r, i+1, "s", goals=(20,35,40,75,90), habits=(15,35,45,70), w=(75,15,5,5))
            dist[c["label"]] = dist.get(c["label"],0)+1
            f.write(json.dumps(c, ensure_ascii=False)+"\n")
    print("test_shift", 2000, dist)
    # Rare-class test: 300 selfcheck cards and 300 near misses (early, long pause, but not selfcheck).
    r = random.Random(66); pos = []; neg = []; i = 0
    while len(pos) < 300 or len(neg) < 300:
        i += 1; c = card(r, i, "r")
        if c["state"] != "pause" or c["elapsed_min"] >= 0.5 * c["goal_min"] or c["pause_s"] < 90: continue
        if c["label"] == "selfcheck" and len(pos) < 300: pos.append(c)
        elif c["label"] != "selfcheck" and len(neg) < 300: neg.append(c)
    rows = pos + neg; r.shuffle(rows); dist = {}
    with open(os.path.join(out, "test_rare.jsonl"), "w") as f:
        for c in rows:
            dist[c["label"]] = dist.get(c["label"],0)+1; f.write(json.dumps(c, ensure_ascii=False)+"\n")
    print("test_rare", len(rows), dist)

if __name__ == "__main__":
    main(sys.argv[1])
