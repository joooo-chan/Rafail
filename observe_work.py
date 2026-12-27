import base64, io, time

import requests
from mss import MSS
from PIL import Image

PROMPT = (
    "Ты — аналитик рабочего контекста. Посмотри на скриншот и выпиши:\n"
    "1. Какие рабочие приложения/системы открыты (мессенджеры, трекеры, CI/CD, почта, IDE) — конкретные названия.\n"
    "2. Названия проектов, сервисов, внутренних систем, видных на экране.\n"
    "3. Профессиональная лексика/термины, характерные для работы пользователя.\n"
    "4. С кем идёт переписка/созвон (роли, имена) — если видно.\n"
    "Отвечай списком, без воды. Если на экране не рабочее — так и скажи."
)


def grab() -> str:
    with MSS() as sct:
        shot = sct.grab(sct.monitors[1])
    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    img.thumbnail((1280, 720))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode()


def main() -> None:
    for i in range(4):
        b64 = grab()
        r = requests.post("http://localhost:11434/v1/chat/completions", json={
            "model": "qwen3-vl:8b",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}},
            ]}],
            "max_tokens": 1800, "temperature": 0,
        }, timeout=180)
        msg = r.json()["choices"][0]["message"]
        print(f"=== кадр {i + 1} ({time.strftime('%H:%M:%S')}):", flush=True)
        print(msg["content"], flush=True)
        if i < 3:
            time.sleep(45)
    print("OBSERVATION DONE", flush=True)


if __name__ == "__main__":
    main()
