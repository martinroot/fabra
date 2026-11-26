"""
Шлюз выполнимости заказа (gate).

До того как движок начнёт гонять пайплайн, мы жёстко оцениваем: может ли
агент реально довести ЭТУ задачу «соло под ключ». Человеческий фактор — то,
мимо чего сегодня проваливается первый заказ: нужны доступы к чужому серверу,
личный контакт, офлайн-действие или инструмент, которого у агента (в его kind)
нет. Если не хватает входных данных — это не 'failed', а 'need-info':
заказ просто не должен запускаться, пока заказчик не дал всё.

Вердикты:
  go        — входных данных хватает, человеческого фактора нет, можно исполнять
  need-info — агент способен, но не хватает обязательных вводов из io.inputs
  blocked   — нужен человеческий фактор или инструмент, которого у агента нет;
              двигать его дальше бессмысленно и дорого
"""
from __future__ import annotations
import re


def has(txt, words) -> bool:
    if not txt:
        return False
    return any(w.lower() in txt.lower() for w in words)


# Повод заблокировать: работа требует того, чего агент из туду-логики не сделает.
# Списки грубые — главное не пропустить, а не не отбросить лишнее (порог жёсткий).
NEED_ACCESS = ['ssh', 'хостинг', 'панель', 'доступ', 'логин', 'пароль', 'ftp',
               'хттп://', 'api key', 'токен', 'ключ доступа', 'cpanel', 'домен',
               'сервер', 'vps', 'подключ']
NEED_OFFLINE = ['курьер', 'приехать', 'приедь', 'приеду', 'приезжай', 'встреч', 'отнести',
                'забрать', 'позвонить', 'обзвон', 'телефон', 'смс-центр', 'ногам', 'выезд',
                'в офисе', 'на объекте', 'монтажник', 'поставить лично']
NEED_TOOL = ['ffmpeg', 'render', 'gpu рендер', 'озвучк', 'tts',
             'маркетплейс api', 'ozon api', 'wb api', 'авито api']


def assess(agent, order) -> dict:
    """Вердикт выполнимости: может ли агент довести заказ соло под ключ."""
    desc = (order.get('description') or '') + ' ' + (order.get('title') or '')
    inputs = []
    io = agent.get('io') or {}
    if isinstance(io, dict):
        inputs = io.get('inputs') or []
    elif isinstance(io, list):
        inputs = io
    if not inputs:
        inputs = agent.get('inputs') or []

    reasons = []

    # 1) человеческий фактор грубо, но перестраховочно
    if has(desc, NEED_OFFLINE):
        reasons.append(f'офлайн: нужен человек на месте ({_hit(desc, NEED_OFFLINE)})')
    if has(desc, ['взлом', 'восстановить доступ', 'снят блокировк']):
        reasons.append('требуются доступы/разбирательства, не делается соло')

    # 2) обещание доступов «позже/дам» — по сути их нет, это почти всегда
    #    человеческий фактор (нужно ждать заказчика, а цикл соло не для этого)
    if has(desc, ['доступ пришлёт позже', 'доступы пришлёт позже', 'дам позже',
                  'дадим позже', 'дадут позже', 'нет доступа', 'подключу позже',
                  'доступы позже', 'иного доступа', 'без доступа']):
        reasons.append('доступы обещаны «позже» — соло не сделать, нужен обмен с заказчиком')
    if (has(desc, ['доступ']) and has(desc, ['позже', 'после', 'завтра', 'приеду', 'уточню', 'дадим', 'дам'])):
        reasons.append('доступ упомянут как будущий/недоступный — реального нет')

    # 2) инструмент, которого нет у агента по kind/host
    kind = (agent.get('kind') or '').lower()
    host = (agent.get('host') or '').lower()
    text_agent = kind in ('text', 'docs', 'api')
    if has(desc, ['монтаж видео', 'нарезка видео', 'субтитр', 'ролик']) and kind not in ('video',) and not text_agent:
        reasons.append('нужен видеомонтаж (ffmpeg/рендер), агент это не умеет')
    if has(desc, NEED_TOOL) and not text_agent:
        reasons.append(f'нужен инструмент вне агента ({_hit(desc, NEED_TOOL)})')

    # 3) полнота брифа. Ввод считаем покрытым, если в описании видно хотя бы
    #    одно значимое слово фразы («тема и объём» покрыто словом «тема»/«тему»).
    #    Сравниваем по корню (4 буквы): русские падежи иначе не ловятся.
    #    Дословного совпадения ждать нельзя — заказчики не пишут по шаблону.
    covered = 0
    missing = []
    dnorm = desc.lower()
    REQUIRES_ACCESS = ('доступ', 'ssh', 'хостинг', 'сервер', 'ftp', 'cpanel', 'логин')
    # реально ли доступ дан (не просто упомянут сервер, а ssh/пароль/токен/панель)
    GIVEN_ACCESS = has(desc, ['ssh', 'парол', 'логин', 'токен', 'token', 'ftps?://',
                              'api ключ', 'http://', 'https://', 'прикрепил', 'в письме',
                              'cpanel', 'панель хостин', 'доступ выдал', 'есть доступ'])
    for inp in inputs:
        keys = _keys(inp)
        low = inp.lower()
        # вход про доступ: покрыт ТОЛЬКО если доступ реально дан (слова «доступ/ssh»
        # в брифе, когда сам заказчик их не дал, не считается — сервер упомянут,
        # но доступ к нему не передан)
        if any(w in low for w in REQUIRES_ACCESS):
            if GIVEN_ACCESS or any(w in low for w in ('домен',)) and 'домен' in dnorm:
                covered += 1
            else:
                missing.append(inp)
            continue
        if any(has(desc, [inp]) or (k and (k in dnorm or _root(k) in dnorm)) for k in keys):
            covered += 1
        else:
            missing.append(inp)
    # Доступы обработаны в цикле покрытия выше: если вход требовал доступ, а его
    # нет — он уже в missing. Ниже — только проверка, остались ли недоступы,
    # чтобы отличить «просим доступ» от «просим тему» (и то и другое need-info).
    need_access = any(any(w in (m or '').lower() for w in ['доступ', 'ssh', 'хостинг', 'ftp', 'сервер'])
                      for m in missing)

    # Приоритет: офлайн/человеческий фактор/невозможный инструмент — окончательный
    # blocked. А вот НЕХВАТКА ДОСТУПОВ — не приговор: доступ можно ПОПРОСИТЬ
    # у заказчика (интерфейс уточнения). Только отсутствие доступа само по себе
    # НЕ делает задачу невыполнимой «соло» — она невыполнима без данных, а данные
    # запрашиваются. Поэтому сюда относимся как к need-info.
    if reasons:
        return {'verdict': 'blocked', 'reasons': reasons, 'missing': []}

    if need_access:
        missing = list(dict.fromkeys(missing + ['доступы (SSH/хостинг)']))
        return {'verdict': 'need-info', 'reasons': [], 'missing': missing,
                'note': 'не хватает доступов — нужно запросить у заказчика'}

    # Достаточно, чтобы просвечивал хоть какой-то ввод; полную полноту оценивает
    # первый шаг пейплайна (probe), а не грубый шлюз.
    if covered == 0 and missing:
        return {'verdict': 'need-info', 'reasons': [],
                'missing': missing, 'note': 'не видно ни одного ввода: ' + ', '.join(missing)}

    return {'verdict': 'go', 'reasons': [], 'missing': []}


def _keys(inp: str):
    """Все значимые слова ввода (>=3 букв) для сравнения с описанием."""
    return [w for w in re.split(r'[^\w\u0400-\u04FF-]+', inp.lower()) if len(w) >= 3] or [inp]


def _root(word: str) -> str:
    """Корень слова: первые 3 буквы — ловит падежи и короткие слова («тон», «тема»)."""
    return word[:3] if len(word) > 3 else word


def _loose(inp: str, desc: str) -> bool:
    """Слабое совпадение: ввод-фраза vs описание (по отдельным значимым словам)."""
    words = [w for w in re.split(r'[^\w\u0400-\u04FF-]+', inp.lower()) if len(w) > 3]
    return any(w in desc.lower() for w in words) if words else False


def _hit(text: str, words) -> str:
    t = text.lower()
    for w in words:
        if w in t:
            return w
    return words[0]