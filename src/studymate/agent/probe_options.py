ACTIVITIES = {
    "studying": "在学习（含纸笔或思考）",
    "unrelated": "想无关的事",
    "distracted": "被外界分心",
    "resting": "在休息或离座",
    "uncertain": "不确定",
}
ENERGIES = {"good": "足", "low": "低"}
SUITABILITIES = {"yes": "适合", "no": "不适合", "unclear": "说不清"}
QUESTIONS = (
    ("刚才在做或想什么？", ACTIVITIES),
    ("精力怎么样？", ENERGIES),
    ("刚才适合被提醒吗？", SUITABILITIES),
)
REPORTS_EN = (
    {
        "studying": "studying", "unrelated": "unrelated thoughts", "distracted": "external distraction",
        "resting": "resting/away", "uncertain": "activity unclear",
    },
    {"good": "good energy", "low": "low energy"},
    {"yes": "suitable timing", "no": "unsuitable timing", "unclear": "timing unclear"},
)


def probe_answers(probe):
    answers = []
    for field, (question, options) in zip(("activity", "energy", "suitability"), QUESTIONS, strict=True):
        if (answer := options.get(getattr(probe, field))) is not None:
            answers.append({"question": question, "answer": answer})
    return answers


def probe_report_en(probe) -> str:
    return ", ".join(
        answer
        for field, options in zip(("activity", "energy", "suitability"), REPORTS_EN, strict=True)
        if (answer := options.get(getattr(probe, field))) is not None
    )
