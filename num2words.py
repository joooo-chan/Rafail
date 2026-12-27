"""Числа словами для TTS: Silero RU не читает цифры — проглатывает или молчит.

numbers_to_words() вызывается из voice.prepare_tts_text до синтеза:
«5659₽» -> «пять тысяч шестьсот пятьдесят девять рублей»,
«83%» -> «восемьдесят три процента», «50 м²» -> «пятьдесят квадратных метров»,
«4.5» -> «четыре целых пять десятых», «3.14» -> «три точка четырнадцать».

Чистый Python, без зависимостей (реестр toolbox не раздуваем).
Склонение единиц: _plural(n, (им.ед, род.ед, род.мн)).
Род числительных: секунда/минута/тысяча — жен. («две секунды»), остальное — муж.
"""
from __future__ import annotations

import re

_ONES_M = ["", "один", "два", "три", "четыре", "пять", "шесть",
           "семь", "восемь", "девять"]
_ONES_F = ["", "одна", "две", "три", "четыре", "пять", "шесть",
           "семь", "восемь", "девять"]
_TEENS = ["десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать",
          "пятнадцать", "шестнадцать", "семнадцать", "восемнадцать", "девятнадцать"]
_TENS = ["", "десять", "двадцать", "тридцать", "сорок", "пятьдесят",
         "шестьдесят", "семьдесят", "восемьдесят", "девяносто"]
_HUNDREDS = ["", "сто", "двести", "триста", "четыреста", "пятьсот",
             "шестьсот", "семьсот", "восемьсот", "девятьсот"]


def _triad(n: int, feminine: bool = False) -> str:
    """0..999 словами; feminine влияет на 1/2 («одна/две тысячи»)."""
    assert 0 <= n <= 999
    ones = _ONES_F if feminine else _ONES_M
    h, rest = divmod(n, 100)
    t, o = divmod(rest, 10)
    words = []
    if h:
        words.append(_HUNDREDS[h])
    if t == 1:
        words.append(_TEENS[o])
    else:
        if t:
            words.append(_TENS[t])
        if o:
            words.append(ones[o])
    return " ".join(words)


def _plural(n: int, forms: tuple[str, str, str]) -> str:
    """формы: (1 — рубль, 2..4 — рубля, 5+ — рублей)."""
    n = abs(n) % 100
    if 11 <= n <= 14:
        return forms[2]
    n %= 10
    if n == 1:
        return forms[0]
    if 2 <= n <= 4:
        return forms[1]
    return forms[2]


def int_to_words(n: int, feminine: bool = False) -> str:
    """Целое 0..999 млрд словами. feminine — род последней триады."""
    if n == 0:
        return "ноль"
    parts: list[str] = []
    groups = ((10**9, ("миллиард", "миллиарда", "миллиардов"), False),
              (10**6, ("миллион", "миллиона", "миллионов"), False),
              (10**3, ("тысяча", "тысячи", "тысяч"), True))
    for base, forms, fem in groups:
        value, n = divmod(n, base)
        if value:
            parts.append(_triad(value, fem))
            parts.append(_plural(value, forms))
    if n:
        parts.append(_triad(n, feminine))
    return " ".join(parts)


# --- текстовая подмена: числа + единицы ---

# единица -> (формы склонения, жен.род)
_UNITS = {
    "%": (("процент", "процента", "процентов"), False),
    "₽": (("рубль", "рубля", "рублей"), False),
}

_SQUARE_M = ("квадратный метр", "квадратных метра", "квадратных метров")

# словесные единицы после числа: «5 сек», «10 мин», «5659 рублей»
_WORD_UNITS = [
    (r"руб(?:лей|ля|ль|\.?)", ("рубль", "рубля", "рублей"), False),
    (r"сек(?:унд[ыа]?|\.?)", ("секунда", "секунды", "секунд"), True),
    (r"мин(?:ут[ыа]?|\.?)", ("минута", "минуты", "минут"), True),
]


def _words_for(num_raw: str) -> int:
    return int(num_raw.replace(" ", "").replace(" ", ""))


def numbers_to_words(text: str) -> str:
    """Числа в тексте -> слова с единицами и склонением. Латиница не трогается,
    числа, склеенные с буквами/подчёрком (PyQt6, v5_5, K3), пропускаются."""
    # 1. квадратные метры: «50 м²», «50 м2»
    def _sqm(m: re.Match) -> str:
        n = _words_for(m.group(1))
        return f"{int_to_words(n)} {_plural(n, _SQUARE_M)}"
    text = re.sub(r"(?<![\w.])(\d[\d ]*)\s*м[²2](?!\w)", _sqm, text)

    # 2. десятичные с одним знаком: «4,5»/«4.5» -> «четыре целых пять десятых»
    def _decimal(m: re.Match) -> str:
        whole, frac = int(m.group(1)), int(m.group(2))
        w = "одна целая" if whole == 1 else f"{int_to_words(whole)} целых"
        f = ("одна десятая" if frac == 1 else "две десятых" if frac == 2
             else f"{int_to_words(frac)} десятых")
        return f"{w} {f}"
    text = re.sub(r"(?<![\w.])(\d+)[.,](\d)(?![\d.])", _decimal, text)

    # 3. версии «3.14» -> «три точка четырнадцать»
    def _version(m: re.Match) -> str:
        return f"{int_to_words(int(m.group(1)))} точка {int_to_words(int(m.group(2)))}"
    text = re.sub(r"(?<![\w.])(\d+)\.(\d{2,})(?![\d.])", _version, text)

    # 4. символьные единицы: «83%», «5659₽» / «5659 ₽»
    def _symbol_unit(m: re.Match) -> str:
        n = _words_for(m.group(1))
        forms, fem = _UNITS[m.group(2)]
        return f"{int_to_words(n, fem)} {_plural(n, forms)}"
    text = re.sub(r"(?<![\w.])(\d[\d ]*)\s*(%|₽)(?![\w%₽])", _symbol_unit, text)

    # 5. словесные единицы: «5659 рублей», «2 сек», «10 мин»
    for pattern, forms, fem in _WORD_UNITS:
        def _word_unit(m: re.Match, forms=forms, fem=fem) -> str:
            n = _words_for(m.group(1))
            return f"{int_to_words(n, fem)} {_plural(n, forms)}"
        text = re.sub(rf"(?<![\w.])(\d[\d ]*)\s*{pattern}(?![\w.])",
                      _word_unit, text)

    # 6. оставшиеся целые: «15–25 тыс» -> «пятнадцать–двадцать пять тыс»
    text = re.sub(r"(?<![\w.])(\d[\d ]*)(?![\w.])",
                  lambda m: int_to_words(_words_for(m.group(1))), text)
    return text


if __name__ == "__main__":
    samples = ["5659₽", "83%", "50 м²", "4.5", "Python 3.14", "2 сек",
               "15–25 тыс", "цена 5659 рублей, скидка 83%"]
    for s in samples:
        print(f"{s!r} -> {numbers_to_words(s)!r}")
