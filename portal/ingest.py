"""
Шлюз входящих заказов с бирж (ingest).

Принимает карточку, как её присылает parser.ts (title/description/price/source),
подбирает подходящего агента по ключевым словам из его role/inputs и создаёт
заказ в orders со статусом 'new' — воркер сам подберёт и исполнит. Это и есть
точка, где деньги входят в контур без ручной правки.

Матчинг консервативный: без уверенного совпадения агент не назначается —
карточка уходит как 'need-agent' (человек/след. версия решает), но НЕ теряется.
"""
from __future__ import annotations
import re, json
import engine as E


# Жёсткие сигналы темы → слаг. Для самых ходовых, где keywords могут не совпасть.
HARD = [
    (['стать', 'пост', 'текст', 'копирайт', 'публикац', 'статья', 'описан', 'презентац', 'содержание', 'реферат', 'сообщение'], 'text-copy'),
    (['смет', 'документ', 'отчёт', 'таблиц', 'реестр'], 'docs-work'),
    (['нейро', 'портрет', 'фотосесси', 'образ', 'стиль'], 'neuro-photo'),
    (['реставр', 'восстанов', ' старое фото', 'поцарапан', 'поврежден'], 'photo-restore'),
    (['озвуч', 'голос', 'диктор', 'закадр'], 'ai-voice'),
    (['монтаж', 'нарезк', 'субтитр', 'видео', 'ролик'], 'video-cut'),
    (['карточк', 'озон', 'wildberries', 'маркетплейс'], 'market-cards'),
    (['логотип', 'лого', 'знак'], 'logo-gen'),
    (['лендинг', 'посадочн', 'продающ'], 'promo-site'),
    (['бот', 'телеграм', 'telegram', 'whatsapp', 'вк'], 'tg-bot'),
    (['почини', 'не работает сайт', 'упал сайт', 'ошибка на сайте', 'после обновления', 'сломан'], 'site-fix'),
    (['доработ', 'правк', 'изменени на сайте', 'додел'], 'site-edits'),
    (['wordpress', 'wp', 'вордпресс'], 'wp-install'),
]


def _hit(text, k):
    """Маркер в тексте как слово, а не как случайная подстрока.

    Баг, пойманный на реальной подаче: ключ 'бот' матчился внутри «работ» и
    «доработка» → сайт-редактирование уходило агенту-боту. Короткие маркеры
    (<4) должны стоять отдельно (обрамлены не-буквой), длинные — по корню (4)
    осмысленных слов.
    """
    if len(k) <= 3:
        # короткий маркер: только самостоятельное слово
        return re.search(r'(?<![а-яёa-z0-9])' + re.escape(k) + r'(?![а-яёa-z0-9])', text) is not None
    return k in text or k[:4] in text


def pick_agent(card: dict):
    """Возвращает слаг агента или None, если уверенного совпадения нет."""
    text = ((card.get('title') or '') + ' ' + (card.get('description') or '')).lower()

    for kws, slug in HARD:
        if any(_hit(text, k) for k in kws):
            return slug

    # мягкий матч по role каждого агента: ищем его значимые слова в карточке
    agents = E.list_agents()
    best, best_score = None, 0
    for a in agents:
        if a.get('status') != 'live':
            continue  # только live-агенты берут реальные заказы
        role = (a.get('role') or '').lower()
        words = [w for w in re.split(r'[^а-яёa-z0-9-]+', role) if len(w) > 4]
        score = sum(1 for w in set(words) if w in text)
        if score > best_score:
            best, best_score = a['slug'], score
    return best if best_score >= 2 else None


def ingest(card: dict) -> dict:
    """Создаёт заказ из карточки. Возвращает {ok, number, agent, ...}."""
    source = (card.get('source') or 'manual').lower()
    external = (card.get('external_id') or card.get('id') or '')
    slug = (card.get('slug') or pick_agent(card) or '')

    if not slug:
        return {'ok': False, 'error': 'не удалось подобрать агента', 'need_agent': True}

    agent = E.find_agent(slug)
    if not agent:
        return {'ok': False, 'error': f'нет агента {slug}'}
    if agent.get('status') != 'live':
        return {'ok': False, 'error': f'агент {slug} ещё не live', 'status': agent.get('status')}

    # номер заказа — тот же идемпотентный хеш, что и order.php: source первые 2 + sha1
    import hashlib
    number = source[:2].upper() + '-' + hashlib.sha1(f'{source}:{external}'.encode()).hexdigest()[:8]

    payload = {
        'external_id': external,
        'title': card.get('title', ''),
        'description': card.get('description', ''),
        'price': card.get('price'),
    }
    payload_json = json.dumps(E.clean_json(payload), ensure_ascii=False)
    c = E.db()
    with c.cursor() as cur:
        cur.execute("""INSERT INTO orders (number,source,job,agent_code,client,payload,amount,tokens,status)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'new')
                       ON DUPLICATE KEY UPDATE id=LAST_INSERT_ID(id)""",
                    (number, source, slug, agent['code'], card.get('client', ''),
                     payload_json, card.get('price') or 0, agent.get('tokens') or 0))
        c.commit()
        inserted = cur.rowcount != 0  # false = дубликат (уже видели)
    c.close()
    return {'ok': True, 'number': number, 'agent': slug, 'new': inserted}