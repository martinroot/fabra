"""AI one-page landing generator with a deliberately narrow, safe HTML contract."""
from __future__ import annotations

import html
import json
import re

import config as C
import engine as E

THEMES = {
    "minimal": "светлый минимализм, белый фон, графит, кобальтовый акцент, много воздуха",
    "dark-tech": "премиальный dark tech, тёмно-синий фон, фиолетово-голубое свечение, glass cards",
    "bold": "neo-brutalism, кремовый фон, чёрные рамки, кислотно-жёлтый и красный акценты",
    "editorial": "премиальный editorial, ivory, чёрный, бордовый акцент, журнальная типографика",
    "gradient": "современный startup gradient, индиго, маджента и коралл, мягкие стеклянные карточки",
    "product": "конверсионный ecommerce, песочный фон, чёрный и изумрудный, акцент на товаре",
    "expert": "личный бренд эксперта, тёплый белый, бежевый, тёмно-зелёный, доверительная подача",
    "local": "локальная услуга, белый, тёмно-синий и оранжевый, практичная понятная подача",
}


def _text(value, limit):
    return str(value or "").strip()[:limit]


def _json(raw):
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(raw).strip(), flags=re.S | re.I)
    try:
        return json.loads(text)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise ValueError("Модель вернула ответ в неверном формате")


def sanitize_html(source):
    """Keep the artifact portable and inert enough for sandboxed preview/download."""
    value = _text(source, 140_000)
    value = re.sub(r"<(script|iframe|object|embed)[^>]*>.*?</\1\s*>", "", value, flags=re.I | re.S)
    value = re.sub(r"<(script|iframe|object|embed|base)\b[^>]*/?>", "", value, flags=re.I | re.S)
    value = re.sub(r"<meta\b[^>]*http-equiv\s*=\s*[^>]+>", "", value, flags=re.I)
    value = re.sub(r"<link\b[^>]*(?:stylesheet|preload|prefetch)[^>]*>", "", value, flags=re.I)
    value = re.sub(r"\s+(?:src|poster)\s*=\s*(?:\"https?://[^\"]*\"|'https?://[^']*')", "", value, flags=re.I)
    value = re.sub(r"url\(\s*(['\"]?)https?://.*?\1\s*\)", "none", value, flags=re.I)
    value = re.sub(r"\s+on[a-z][a-z0-9_-]*\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)", "", value, flags=re.I)
    value = re.sub(r"javascript\s*:", "", value, flags=re.I)
    value = re.sub(r"<form\b([^>]*)\baction\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)([^>]*)>", r"<form\1\2>", value, flags=re.I)
    if "<html" not in value.lower() or "<style" not in value.lower() or "<body" not in value.lower():
        raise ValueError("Не удалось получить полный HTML-документ")
    return value


def _call(system, prompt, max_tokens=9000):
    provider, model, _ = E.route_model(C.DEFAULT_MODEL)
    return E.complete(provider, model, [{"role": "system", "content": system}, {"role": "user", "content": prompt}], max_tokens=max_tokens)


def _brief(data):
    data = data if isinstance(data, dict) else {}
    return {
        "business": _text(data.get("business"), 2400),
        "offer": _text(data.get("offer"), 1200),
        "audience": _text(data.get("audience"), 1000),
        "benefits": _text(data.get("benefits"), 2400),
        "proof": _text(data.get("proof"), 1200),
        "contact": _text(data.get("contact"), 500),
        "goal": _text(data.get("goal") or "Оставить заявку", 160),
    }


SYSTEM = """Ты — сильный UX-копирайтер, арт-директор и frontend-разработчик. Создай продающий одностраничный лендинг на русском языке.
Верни ТОЛЬКО валидный JSON без markdown: {"title":"...","summary":"...","sections":["..."],"html":"<!doctype html>..."}.
HTML — полностью самостоятельный документ с inline CSS, адаптивный от 360px, без внешних библиотек, шрифтов, картинок и сетевых запросов. Никаких script, iframe, object, embed, base, обработчиков on*, javascript:-ссылок, трекеров или отправки формы. Кнопки ведут на безопасный контакт/якорь; форма только визуальная и без action.
Обязательны: SEO title и description, аккуратная навигация, сильный hero с конкретным оффером, проблемы/выгоды, как это работает, доказательства (только данные пользователя; не выдумывать цифры/отзывы/клиентов), понятный тариф или оффер, FAQ, финальный CTA и footer. Используй CSS-градиенты, SVG или геометрические композиции вместо внешних изображений. Тексты должны быть конкретными, без канцелярита и клише. Лендинг должен выглядеть как готовый современный продукт, а не шаблон."""


def generate(data):
    data = data if isinstance(data, dict) else {}
    brief = _brief(data.get("brief"))
    if len(brief["business"]) < 8:
        raise ValueError("Опишите продукт или услугу хотя бы одним предложением")
    theme = data.get("theme") if data.get("theme") in THEMES else "minimal"
    prompt = "Стиль: " + THEMES[theme] + "\nБриф:\n" + json.dumps(brief, ensure_ascii=False, indent=2)
    result = _json(_call(SYSTEM, prompt))
    page = sanitize_html(result.get("html"))
    sections = result.get("sections") if isinstance(result.get("sections"), list) else []
    return {
        "theme": theme,
        "title": _text(result.get("title") or brief["business"], 180),
        "summary": _text(result.get("summary"), 700),
        "sections": [_text(x, 100) for x in sections[:16] if _text(x, 100)],
        "html": page,
    }


def refine(data):
    data = data if isinstance(data, dict) else {}
    current = sanitize_html(data.get("html"))
    instruction = _text(data.get("instruction"), 2400)
    if len(instruction) < 3:
        raise ValueError("Напишите, что нужно изменить")
    theme = data.get("theme") if data.get("theme") in THEMES else "minimal"
    system = SYSTEM + "\nОтредактируй существующий документ точечно по инструкции. Сохрани все удачные секции и рабочую адаптивность."
    prompt = f"Стиль: {THEMES[theme]}\nИнструкция: {instruction}\nТекущий HTML:\n{current}"
    result = _json(_call(system, prompt, 10000))
    page = sanitize_html(result.get("html"))
    sections = result.get("sections") if isinstance(result.get("sections"), list) else []
    return {
        "theme": theme,
        "title": _text(result.get("title"), 180),
        "summary": _text(result.get("summary"), 700),
        "sections": [_text(x, 100) for x in sections[:16] if _text(x, 100)],
        "html": page,
    }
