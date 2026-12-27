"""Среднее по доступным оценкам без весов. Сравнения до округления."""
import re
from fractions import Fraction
from math import ceil
from html import escape
from datetime import timedelta


def goal(text):
    text = text.strip().replace(",", ".")
    if re.fullmatch(r"[1-5](?:\.\d{1,8})?", text) and Fraction(text) <= 5:
        return Fraction(text)
    return None


def average(values):
    return Fraction(sum(values), len(values))


def fmt(value):
    return f"{float(value):.2f}".replace(".", ",")


def needed(values, target, grade):
    gap = target * len(values) - sum(values)
    if gap <= 0:
        return 0
    if grade <= target:
        return None
    return ceil(gap / (grade - target))


def result(name, values, target):
    lines = [f"🧮 <b>{escape(name[:100])}</b>",
             f"Сейчас {fmt(average(values))} · оценок {len(values)}",
             f"Цель — не ниже {str(float(target)).replace('.', ',')}"]
    if average(values) >= target:
        lines.append("✅ Цель уже достигнута!")
    else:
        for grade, title in [(5, "Пятёрок"), (4, "Четвёрок")]:
            n = needed(values, target, grade)
            if n is None:
                lines.append("Только пятёрками цель недостижима." if grade == 5 else "Только четвёрками цель недостижима.")
            else:
                after = (sum(values) + grade * n) / (len(values) + n)
                lines.append(f"{title} нужно <b>{n}</b> → {fmt(after)}")
    return "\n".join(lines) + "\n\nВсе оценки равнозначны. Цель проверяется до округления."


def report(groups, today):
    start = today - timedelta(days=today.weekday())
    lines = []
    for name, entries in sorted(groups.items()):
        before = [v for day, v in entries if day and day < start]
        week = [v for day, v in sorted((d, v) for d, v in entries if d and start <= d <= today)]
        if not week:
            continue
        now = average(before + week)
        if before:
            old = average(before)
            arrow = "📈" if now > old else "📉" if now < old else "➖"
            change = f"{arrow} {fmt(old)} → {fmt(now)}"
        else:
            change = f"🆕 {fmt(now)} · первые оценки"
        marks = ", ".join(str(float(v)).removesuffix(".0").replace(".", ",") for v in week)
        lines.append(f"<b>{escape(name[:80])}</b> · {marks}\n{change}")
    if not lines:
        return ""
    return f"📊 <b>Итоги недели {start:%d.%m}–{today:%d.%m}</b>\n\n" + "\n\n".join(lines)
