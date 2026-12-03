import json, random, sys
r = random.Random(20261201)
cards = []
for i in range(60):
    state = r.choices(["pause","engaged","uncertain","away"], [50,25,12,13])[0]
    goal = r.choice([25,45])
    habit = r.choice([25,40,60])
    elapsed = r.choice([3,8,15,22,30,40,50,65,80])
    declines = r.choices([0,1,2],[60,25,15])[0]
    c = {
      "id": f"v{i+1:03d}", "state": state,
      "pause_s": r.choice([15,45,120]) if state=="pause" else None,
      "energy": r.choices(["ok","low","none"],[35,25,40])[0],
      "co2": r.choices(["normal","high","high_rising"],[60,20,20])[0],
      "goal_min": goal, "elapsed_min": elapsed, "habit_min": habit,
      "declines": declines,
      "min_since_decline": r.choice([2,8,20]) if declines else None,
      "hist_accept": r.choices(["high","low","none"],[30,30,40])[0],
      "nudged": r.choices([0,1],[80,20])[0],
    }
    cards.append(c)
with open(sys.argv[1],"w") as f:
    for c in cards: f.write(json.dumps(c, ensure_ascii=False)+"\n")
for c in cards:
    print(c["id"], c["state"], c["pause_s"] or "-", "en="+c["energy"], c["co2"], f"g{c['goal_min']} e{c['elapsed_min']} h{c['habit_min']}", f"d{c['declines']}@{c['min_since_decline'] or '-'}", "acc="+c["hist_accept"], "n"+str(c["nudged"]))
