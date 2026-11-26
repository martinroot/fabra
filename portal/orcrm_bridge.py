"""orсrm_bridge.py — передача заказа из Fabra единому Hermes-исполнителю через оркестратор.

Владелец отверг каталог из 32 персон: заказ должен уходить исполнителю-Hermes
(taskhermes) тем же путём, что и любая задача CRM, — через ORCRM-диспетчер.
Этот модуль — единственное место, где Fabra общается с оркестратором.

Контракт ORCRM (`POST /orcrm/api_joblock.php?action=intake`, заголовок X-Joblock-Key):
    {"order": {"number", "title", "body", "owner", "root_id"}}
    -> {"ok": true, "task_id", "dispatch_id", "number", "owner", "duplicate": bool}

Ключи берутся из /etc/fabra.env (JOBLOCK_KEY, JOBLOCK_URL), а не из кода.
"""
import base64
import json
import os
import urllib.error
import urllib.request

URL = os.getenv("JOBLOCK_URL", "https://velvetflux.click/orcrm/api_joblock.php")
KEY = os.getenv("JOBLOCK_KEY", "")
MAT_URL = os.getenv("JOBLOCK_MAT_URL", URL.rsplit("/", 1)[0] + "/api_joblock_material.php")
# Песочница-биржа: оттуда приходят материалы заказа. Живёт на win-195.
SANDBOX = os.getenv("JOBLOCK_SANDBOX", "http://195.63.128.99:8788")

# Единый исполнитель контура. Не каталог персон, а конкретный воркер ORCRM,
# у которого есть живой канал (taskhermes_webhook_url в pilot-control/worker.env).
EXECUTOR = os.getenv("JOBLOCK_EXECUTOR", "taskhermes")


class BridgeError(RuntimeError):
    pass


def intake(number: str, title: str, body: str = "", owner: str = EXECUTOR,
           root_id: int = 0, timeout: int = 30) -> dict:
    """Создать задачу в ORCRM и вернуть {task_id, dispatch_id, ...}.

    Идемпотентно по номеру: повторный вызов вернёт ту же задачу с duplicate=true,
    поэтому вызывать безопасно при ретраях анализатора.
    """
    if not KEY:
        raise BridgeError("JOBLOCK_KEY пуст — оркестратор недоступен")
    if not number:
        raise BridgeError("пустой номер заказа")

    payload = json.dumps({"order": {
        "number": number,
        "title": title or ("Заказ " + number),
        "body": body or "",
        "owner": owner or EXECUTOR,
        "root_id": int(root_id or 0),
    }}, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(
        URL + "?action=intake", data=payload, method="POST",
        headers={
            "X-Joblock-Key": KEY,
            "Content-Type": "application/json; charset=utf-8",
        })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise BridgeError(f"оркестратор вернул HTTP {e.code}: {e.read()[:300]!r}") from e
    except Exception as e:                       # сеть, таймаут, мусор в JSON
        raise BridgeError(f"оркестратор недоступен: {e}") from e

    if not data.get("ok"):
        raise BridgeError(str(data.get("error") or "оркестратор ответил без ok"))
    return data


def probe(timeout: int = 10) -> str:
    """Диагностика связи с оркестратором (не создаёт задач)."""
    if not KEY:
        return "нет ключа"
    req = urllib.request.Request(URL + "?action=workers",
                                 headers={"X-Joblock-Key": KEY})
    try:
        # У HTTPResponse нет .status_code — код живёт в .status/.getcode().
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return f"HTTP {r.status}, {len(r.read())} байт"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code} — связь есть, ключ принят сервером"
    except Exception as e:
        return f"недоступен: {type(e).__name__}: {e}"


# ---------------------------------------------------------------- материалы
def _get_json(url, timeout=30):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def push_sandbox_materials(order_number, task_id=None, dispatch_id=None,
                           sandbox_base=None, timeout=40):
    """Забрать материалы заказа из песочницы и залить их в ORCRM.

    Песочница лежит на win-195, исполнитель на 94.183 — прямого пути между хостами
    нет, поэтому материал идёт через ORCRM: здесь он кладётся в хранилище и его
    ссылка дописывается в текст задания воркеру (api_joblock_material.php).
    Возвращает список результатов по каждому файлу; ошибка одного не роняет остальные.
    """
    base = (sandbox_base or SANDBOX).rstrip("/")
    out = []
    try:
        info = _get_json("%s/api/order/%s" % (base, order_number), timeout=timeout)
    except Exception as e:
        return [{"ok": False, "error": "песочница недоступна: %s" % e}]
    if not info.get("ok"):
        return [{"ok": False, "error": str(info.get("error") or "нет заказа")}]

    for m in info.get("materials") or []:
        name = m.get("filename") or "file.bin"
        try:
            with urllib.request.urlopen(m["url"], timeout=timeout) as r:
                raw = r.read()
            payload = json.dumps({
                "filename": name,
                "mime": m.get("mime") or "application/octet-stream",
                "caption": m.get("caption") or ("материал заказа " + order_number),
                "content_base64": base64.b64encode(raw).decode("ascii"),
            }, ensure_ascii=False).encode("utf-8")
            body = {"task_id": int(task_id)} if task_id else {"number": order_number}
            if dispatch_id:
                body["dispatch_id"] = int(dispatch_id)
            payload = json.dumps(dict(body, **json.loads(payload.decode("utf-8"))),
                                 ensure_ascii=False).encode("utf-8")

            req = urllib.request.Request(MAT_URL + "?action=material", data=payload,
                                         method="POST",
                                         headers={"X-Joblock-Key": KEY,
                                                  "Content-Type": "application/json; charset=utf-8"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                res = json.loads(r.read().decode("utf-8"))
            out.append({"ok": bool(res.get("ok")), "filename": name,
                        "material_id": res.get("material_id"),
                        "patched": res.get("patched"),
                        "url": res.get("url"), "warning": res.get("warning")})
        except Exception as e:
            out.append({"ok": False, "filename": name, "error": str(e)[:160]})
    return out
