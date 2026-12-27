"""Сравнение голосов: 3 спикера × (чистый / робот), одинаковая фраза."""
import wave
from pathlib import Path

from output.voice import Voice

PHRASE = ("Внимание. Дедлайн по проекту — до конца месяца. "
          "Рекомендую зафиксировать дату и критерии приёмки.")
OUT = Path("logs/voice_compare")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    v = Voice()
    v._load_model()
    for speaker in ("xenia", "kseniya", "baya"):
        for mode in ("clean", "robot"):
            v.speaker = speaker
            v.robotic = mode == "robot"
            audio = v.synthesize(PHRASE)
            name = f"{speaker}_{mode}.wav"
            with wave.open(str(OUT / name), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(48000)
                w.writeframes((audio * 32767).astype("int16").tobytes())
            print(name, flush=True)
    print("VOICE COMPARE DONE")


if __name__ == "__main__":
    main()
