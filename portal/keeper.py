"""
keeper — сторож воркеров-агентов (оживление).

Синхронизирует набор запущенных systemd-инстансов "fabra-agent@<slug>"
с таблицей agents:
  - LIVE-агенты обязаны иметь запущенный воркер (если нет - стартуем);
  - не-LIVE (paused/blacklisted/удалённые) - воркер должен быть остановлен.

Так агент "оживляется" после каждого прохода: один живой цикл умирать не
должен (Restart=always в шаблоне дотянет), а keeper закрывает случаи, когда
агента добавили в agents или прибили вручную - набор инстансов приводится
к таблице. Запускать по таймеру (каждую минуту) или из крона.

  python portal/keeper.py [--dry]   # один проход проверки
"""
from __future__ import annotations
import subprocess, sys
import engine as E


def running() -> set:
    """Множество slug, у которых есть активный systemd-инстанс fabra-agent@slug."""
    out = subprocess.run(
        ["systemctl", "list-units", "--no-legend", "--no-pager",
         "--type=service", "fabra-agent@*", "--plain"],
        capture_output=True, text=True).stdout
    s = set()
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0].endswith(".service") and "@" in parts[0]:
            slug = parts[0].rsplit("@", 1)[-1].rsplit(".service", 1)[0]
            s.add(slug)
    return s


def main():
    dry = "--dry" in sys.argv
    live = {a["slug"] for a in E.list_agents() if (a.get("status") or "") == "live"}
    cur = running()

    # 1) останавливаем не-live
    for slug in sorted(cur - live):
        if dry:
            print("[dry] остановлю %s (нет в live)" % slug, flush=True)
        else:
            subprocess.run(["systemctl", "stop", "fabra-agent@%s" % slug])
            print("остановлен %s" % slug, flush=True)

    # 2) запускаем недостающих live
    for slug in sorted(live - cur):
        if dry:
            print("[dry] запущу %s" % slug, flush=True)
        else:
            subprocess.run(["systemctl", "start", "fabra-agent@%s" % slug])
            print("запущен %s" % slug, flush=True)

    if not live and not dry:
        print("агентов live нет — инстансы не трогаю", flush=True)


if __name__ == "__main__":
    main()
