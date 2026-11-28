#!/usr/bin/env python3
"""
kb_check.py — целостность базы. Проверки, которые не шумят.

    python3 kb_check.py <корень базы> [--area <путь>]

Это не линтер. Линтер пытался проверять два десятка правил, половину из них
машинно проверить нельзя, и на живом репозитории он давал сотни ложных
срабатываний — то есть выключался на второй день. Выключенный линтер хуже
отсутствующего: на нём висит всё обещание проверяемости.

Каждая проверка либо находит настоящую поломку, либо молчит.
Молчит — но не за счёт того, что не выполнилась: отчёт всегда печатает,
что именно проверено, и промах поиска входа сам становится находкой.

  1. Локальная цель ссылки не найдена. Проверяется путь, включая file:line,
     а не сохранность знания в других источниках.

  2. Истёкший valid_until.  Файл заявил срок, за который отвечает, и срок
     прошёл. Заявленно просроченный хуже просто старого: он выглядит
     дисциплинированным.

  3. Пустой verify.  Поле заведено и не заполнено — утверждение о
     совершённом действии без доказательства, выданное за факт.

  4. Runtime rules boot и current измеряются раздельно, symlink двух agent-имён
     считается один раз, inline current не считается второй раз. Сам размер не
     доказывает поломку. Красный исход появляется только против явно принятого
     проектом `project_boot_budget_bytes`. Не нашли current — отдельная находка.

  5. Ветки с неинтегрированными изменениями. Проверка называет ветки,
     даты и отличающиеся версии файлов для сверки. Семантическая полнота
     базы этим не проверяется.

  6. Адресация инбокса: локальная копия исходящего либо адресат, не совпавший
     с identity проекта. Доставка и прочтение этой проверкой не устанавливаются.

  7. Адрес инбокса отчётов.  Принятый сервисный контур обязан назвать
     существующий каталог напрямую. Ссылка на файл, где путь якобы должен
     находиться, не является маршрутом доставки.

Чего здесь намеренно нет: проверок «файл зарегистрирован в карте», «паспорт
неполон», «размер файла знания». Они либо шумят, либо проверяют форму вместо
содержания.

Выход: 0 — чисто, 1 — есть находки. Годится для pre-commit.

  8. Знание без дороги от индекса. Tracked-файлы объявленного корня знания,
     до которых не ведёт ни маршрут, ни цепочка локальных ссылок от boot,
     current, ролей и маршрутов. Отчёт UAD 14.09.2026: 112 файлов из 165 были
     невидимы агентам, ходящим по индексу, и ни одна проверка не говорила.
     Достижимость не доказывает чтение; недекларированный корень — NOT_CHECKED.

  9. Производный файл без проверяемого источника. `generated_from` указывает
     на scratchpad, /tmp или сессионный каталог либо на путь внутри проекта,
     которого нет в Git. Отчёт UAD 12.09.2026: выпуск для руководства собран
     из эфемерного каталога, поле стояло, воспроизводимости не было.

 10. Канон держит то, чего не будет у следующей сессии (8.1.0, отчёты 05.10.2026):
     ссылку во временный каталог (/tmp, scratchpad — стирается перезапуском), а во входе
     и правилах — и упоминание такого пути; ссылку на файл памяти агента (её нет у Codex,
     другого клиента и машины); ссылку на файл, который Git игнорирует (его нет в clone).
     Входящие, объявленные снимки и локальные файлы не проверяются. Код в ``` — тоже.
"""

import datetime
import fnmatch
import os
import re
import subprocess
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_dates import parse_dates, infer_order
import kb_index
import kb_paths

TEXT_EXT = {".md"}
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
             "_raw", "_work", "archive", "архив", "Archive"}

FENCE = re.compile(r"```.*?```", re.DOTALL)
INLINE = re.compile(r"`[^`]*`")
# Имя файла со скобками («скан (2).pdf») — одна пара вложенных скобок внутри
# адреса; ранний `)` резал путь и давал ложную битую ссылку (медицинский проект 26.09).
LINK = re.compile(r"\[[^\]]*\]\(((?:[^()]|\([^()]*\))+)\)")
LINE_LOCATOR = re.compile(r"([^:]+):0*[1-9][0-9]*\Z")
VALID_UNTIL = re.compile(r"^\s*valid_until\s*:\s*(\S+)", re.MULTILINE)
# Внешний аудит 03.10.2026: пустое поле не заимствует следующую строку.
VERIFY = re.compile(r"^[ \t]*verify[ \t]*:[ \t]*(.*)$", re.MULTILINE)
# Пути, которые не переживут сессию или машину (8.1.0). Плейсхолдеры «<…>» — не адрес.
TEMP_PATH = re.compile(r"(?<![\w.-])(?:/private)?/(?:tmp|var/folders)/[^\s`'\")\]>|,;]+"
                       r"|(?<![\w.-])[^\s`'\"(\[<|,;]*scratchpad/[^\s`'\")\]>|,;]+")
# Адрес факта в памяти агента: конкретный файл памяти Claude или «память `имя`». Упоминание
# памяти Codex как предмета разговора адресом факта не является. «Ключ памяти `catalogKey`» —
# кэш экрана, а не память агента (проект магазина, 12.10): «памяти» считается только после «в/из»
# или со словом «агента».
MEMORY_FILE = re.compile(r"\.claude/projects/[^/\s`'\"<>]+/memory/[^\s`'\")\]>|,;]+\.md"
                         r"|(?i:(?:\bпамять|\b(?:в|из)[ \t]+памяти)(?:[ \t]+агента)?[ \t]+`[\w.-]+`"
                         r"|\bпамят[ьи][ \t]+агента[ \t]+`[\w.-]+`)")
TEMP_ALLOWED_KEYS = ("временные пути допустимы", "temporary paths allowed")
LOCAL_ALLOWED_KEYS = ("локальные файлы допустимы", "local files allowed")
DATE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")

EMPTY_VERIFY = {"", "-", "—", "tbd", "TBD", "?", "null", "none", "нет"}

# Проверка заявляла «пустые verify» и этим создавала впечатление, что поле
# проверено вообще. Отрицательный тест с проекта: заменить `verify` на
# `verified` — и отчёт печатает «чисто». Поле, названное почти правильно,
# не существует для проверки, но выглядит выполненным обязательством.
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---", re.DOTALL)
HAS_VERIFY = re.compile(r"^\s*verify\s*:", re.MULTILINE)
# Квитанция внешней системы и есть способ перепроверки, который требует
# контракт: `sent_message_id` у отправленного письма давал «действие без
# verify» (налоговый проект, аудит проектов 26.09.2026). Пустое значение не считается.
# Значение — на той же строке ([ \t], не \s: пустое поле не заимствует
# следующую строку), не плейсхолдер шаблона `<…>`; собственный message_id
# конверта квитанцией внешней системы не является (ревью 7.3.0).
RECEIPT_FIELD = re.compile(r"^[ \t]*(?:sent_message_id|receipt\w*|evidence_receipt|"
                           r"transaction_id|tracking\w*|registro\w*|justificante\w*)[ \t]*:[ \t]*"
                           r"(?![\"'`]*(?:-|—|tbd|null|none|нет)?[\"'`]*[ \t]*$)(?![\"'`]*<)\S",
                           re.MULTILINE | re.IGNORECASE)
LOOKALIKE = re.compile(
    r"^\s*(verified|verify_at|подтверждено|proof)\s*:",
    re.MULTILINE | re.IGNORECASE)
# `verified_at` из списка изъят: справочник сам предписывает это поле
# паттерну зеркал (`retrieval.md` → `external_check`, «состояние сверено с внешней системой
# в момент X»). Проверка наказывала за выполнение собственной рекомендации —
# нашёл внешний критик, не эксплуатация.
STATUS = re.compile(r"^\s*status\s*:\s*([^\s#]+)", re.MULTILINE | re.IGNORECASE)

# Наследие: профиль зеркал изъят в 4.16, но файлы с `type: mirror` могли
# остаться в старых базах. Их словарь распознаётся по-прежнему — снятая
# способность не должна превращаться в поток ложных находок у тех, кто
# ею успел воспользоваться. Здесь `verified_against` и `verified_at` значат
# сверяли с внешней системой», а не «чем доказано совершённое действие». Своя
# же проверка нашла это в собственном шаблоне — признак, что список похожих
# имён надо ограничивать чужим словарём, а не расширять догадками.
MIRROR = re.compile(r"^\s*(type\s*:\s*mirror|verified_against\s*:)",
                    re.MULTILINE | re.IGNORECASE)

# Статусы совершённого действия: контракт требует verify именно здесь.
# Список короткий и закрытый — расширять его догадками значит производить шум.
ACTION_STATUS = {
    "sent", "submitted", "paid", "signed", "filed", "delivered", "executed",
    "отправлено", "подано", "оплачено", "подписано", "сдано", "исполнено",
}


GENERATED_FROM = re.compile(r"^[ \t]*generated_from[ \t]*:[ \t]*(.+)$", re.MULTILINE)
# Эфемерные адреса: живут ровно столько, сколько сессия или перезагрузка.
EPHEMERAL = re.compile(
    r"scratchpad|/tmp/|/private/tmp|/var/folders/|tool-results|\$TMPDIR|%TEMP%|"
    r"\bсессионн\w*\s+каталог", re.IGNORECASE)
PATH_TOKEN = re.compile(r"(?<![\w/])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,5})")


def generated_from_findings(root, rel, raw):
    """Источники generated_from, которые будущая сессия не сможет открыть.

    Свободный текст («живая база; повторяется скриптом §7», Google Sheet, чужой git)
    остаётся законным именованным каноном и находкой не является. Находка —
    эфемерный адрес либо локальный путь, отсутствующий на диске или в Git."""
    out = []
    for value in GENERATED_FROM.findall(raw[:4000]):
        value = value.strip()
        if EPHEMERAL.search(value):
            out.append((rel, value, "эфемерный адрес"))
            continue
        # Внешний аудит 03.10.2026: URL — внешний источник, пропавший
        # локальный файл — находка независимо от наличия его в Git.
        local = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s]+", "", value)
        tokens = PATH_TOKEN.findall(local)
        if re.fullmatch(r"[\w.-]+\.[A-Za-z0-9]{1,5}", local.strip("`\"' ")):
            tokens.append(local.strip("`\"' "))
        for token in tokens:
            candidate = os.path.normpath(os.path.join(root, token))
            if not candidate.startswith(root + os.sep):
                continue
            if not os.path.exists(candidate):
                out.append((rel, value, f"«{token}» отсутствует на диске"))
                break
            tracked = subprocess.run(
                ["git", "-C", root, "ls-files", "--error-unmatch", "--", token],
                capture_output=True)
            if tracked.returncode != 0:
                out.append((rel, value, f"«{token}» есть на диске, но не в Git"))
                break
    return out


MSG_FIELD = {
    "type": re.compile(r"^\s*type\s*:\s*(\S+)", re.MULTILINE | re.IGNORECASE),
    "from": re.compile(r"^\s*from_project\s*:\s*(.+)$", re.MULTILINE | re.IGNORECASE),
    "to": re.compile(r"^\s*to_project\s*:\s*(.+)$", re.MULTILINE | re.IGNORECASE),
    "state": re.compile(r"^\s*delivery_state\s*:\s*(\S+)", re.MULTILINE | re.IGNORECASE),
}


def imena_proekta(root, recipients=True):
    """Exact local/repository identities plus explicitly declared aliases.

    recipients=True добавляет адресатов внутри проекта — профили `_megamozg/*` и
    шаблоны алиасов. Для отправителя они не годятся: пакет своего Мегамозга
    проекту — входящее, а не исходящее в собственном инбоксе (ревью 7.3.0)."""
    imena = {os.path.basename(os.path.abspath(root))}
    git_root = kb_paths.find_git(root)
    if git_root:
        url, _ = kb_paths.git_out(git_root, "remote", "get-url", "origin", timeout=10)
        if url:
            hvost = url.strip().rstrip("/").rsplit("/", 1)[-1]
            imena.add(hvost[:-4] if hvost.endswith(".git") else hvost)
    aliases, source = kb_paths.declared_value(root, ("project_aliases", "алиасы проекта"))
    if aliases:
        # declared_value снимает «*» как markdown-выделение; шаблон алиаса
        # (`uad-*`) читается из той же строки как есть.
        m = re.search(r"(?:project_aliases|алиасы проекта)[`*_\"']{0,2}[ \t]*:[ \t]*(.+)$",
                      kb_paths.read(source), re.IGNORECASE | re.MULTILINE) if source else None
        raw = m.group(1).strip().strip("`") if m else aliases
        imena.update(a.strip().strip("`\"' ") for a in raw.strip().strip("[]").split(",")
                     if recipients or not is_pattern(a))
    # Профиль Мегамозга, живущий в самом проекте, — его собственный адресат.
    # UAD 26.09.2026: 55 находок «адресат не сопоставлен» на подпрофили зон
    # (uad-flow, uad-payments…) три недели горели известным шумом, и рядом с
    # ними терялась единственная настоящая.
    profiles = os.path.join(root, "_megamozg")
    if recipients and os.path.isdir(profiles):
        for name in os.listdir(profiles):
            if os.path.isfile(os.path.join(profiles, name, "profile.json")):
                imena.add(name)
    # identity() снимает «*» как выделение (**shop**); у шаблона `uad-*`
    # звёздочка — смысл, поэтому шаблон нормализуется без неё.
    out = set()
    for i in imena:
        value = i.strip().strip("`\"' ").casefold() if is_pattern(i) else identity(i)
        if value:
            out.add(value)
    return out


def is_pattern(value):
    v = (value or "").strip().strip("`\"' ")
    return ("*" in v or "?" in v) and not (v.startswith("*") and v.endswith("*"))


def identity(value):
    return (value or "").strip().strip("`*_\"' ").casefold()


def _match(value, svoi):
    # Объявленный алиас может быть шаблоном (`uad-*`); подстрока не ищется.
    return value in svoi or any(("*" in s or "?" in s) and fnmatch.fnmatchcase(value, s)
                                for s in svoi)


ROLE_WORDS = frozenset("""оператор писатель сборщик сверщик стратег аналитик супервизор сессия агент роль
    следующая следующий следующей operator writer collector strategist analyst supervisor session agent role
    next""".split())


def nash(znachenie, imena):
    """Адресат совпал с проектом целиком или частью до пояснения роли.

    `shop-odoo / next Claude supervisor`, `uad (супервизор Flow)`, `shop — сессия
    на Mac` адресованы проекту; пояснение о роли адресата проект не меняет
    (продукт на Odoo и UAD 26.09.2026, бухгалтерия — аудит проектов). Разделитель
    только с пробелом перед ним: `shop/sub` остаётся одним именем, подстрока не ищется."""
    svoi = {i if is_pattern(i) else identity(i) for i in imena}
    z = identity(znachenie)
    if not z:
        return False
    head = re.split(r" (?:/|\(|—|–) ?", z, maxsplit=1)[0]
    if _match(z, svoi) or _match(identity(head), svoi):
        return True
    # 8.4.1 (проект компании, обзор 18.11.2026): «оператор-писатель shop» — роль впереди имени;
    # 11 внутренних пакетов сборщика из 12 считались исходящим в собственном инбоксе. Своим адрес
    # становится, только когда имя проекта — последнее слово, а перед ним одни слова роли: «other shop»,
    # «копия для shop» и `shop-archive` остаются чужими (независимое чтение 18.11.2026). Иная роль —
    # форма «shop (роль)» или объявленный алиас.
    words = head.split()
    if len(words) < 2 or not _match(identity(words[-1]), svoi):
        return False
    return all(part in ROLE_WORDS for w in words[:-1] for part in w.strip(",:;").split("-") if part)


def inbox_dir(root):
    """Каталог входящих: объявленный строкой либо по известным именам."""
    dec, _ = kb_paths.declared_value(root, ("инбокс входящих", "inbox входящих",
                                            "incoming inbox"))
    if dec:
        path = os.path.join(root, dec.strip().strip("`*_\"' ").lstrip("/"))
        if os.path.isdir(path):
            return path
    for name in ("_inbox", "inbox", "входящие"):
        path = os.path.join(root, name)
        if os.path.isdir(path):
            return path
    return None


def report_inbox_state(root):
    """Проверяемый адрес отчётов: прямой существующий каталог или находка.

    Косвенный указатель намеренно не разыменовывается. Иначе декларация
    становится обещанием, что в другом файле когда-нибудь найдётся ещё одна
    декларация, а отправитель всё равно не получает точного target.
    """
    keys = ("инбокс отчётов", "report inbox", "defect report inbox")
    raw, source = kb_paths.declared_value(root, keys)
    route, route_source = kb_paths.declared_value(
        root, ("маршрут отчётов", "report route", "defect report route"))
    service, _ = kb_paths.declared_value(
        root, ("сервисный контур kb-architect", "kb-architect service layer"))
    accepted = bool(service and service.strip().lower() in
                    {"принят", "accepted", "enabled", "включён", "включен"})

    normalized_route = route.strip().lower() if route else None
    if normalized_route in {"github", "github-issue", "remote",
                            "удалённый", "удаленный"}:
        return None, None, "GitHub issue (remote)"
    # Честное «не принят» не хуже молчания: без принятого сервисного контура
    # проект, объявивший отказ, получал находку, а не объявивший — «неприменимо»
    # (проект стартапа, аудит проектов 26.09.2026).
    if normalized_route and not accepted and not raw and (
            kb_paths.declared_absent(route) or normalized_route.startswith(("не ", "not "))):
        return None, None, f"неприменимо (объявлено: «{route}»)"
    if normalized_route and normalized_route not in {
            "local", "local-inbox", "локальный", "локальный инбокс"}:
        where = os.path.relpath(route_source, root) if route_source else "правила проекта"
        return None, (f"{where}: неизвестный маршрут отчётов «{route}»; "
                      "нужен local-inbox или github-issue"), None

    if not raw:
        if accepted:
            return None, ("сервисный контур принят, но маршрут отчётов не закрыт: "
                          "объяви `маршрут отчётов: github-issue` либо local-inbox "
                          "и прямой адрес `инбокс отчётов: …`"), None
        return None, None, "неприменимо (не объявлен)"

    value = os.path.expanduser(raw.strip().strip("`*_\"' "))
    path = value if os.path.isabs(value) else os.path.join(root, value)
    path = os.path.normpath(path)
    where = os.path.relpath(source, root) if source else "правила проекта"
    shown = path if os.path.isabs(value) else value
    # Repo-relative адрес соседа принадлежит основному checkout, а не
    # физическому месту linked worktree.
    main = None if os.path.isabs(value) else kb_paths.canonical_checkout(root)
    if not os.path.isdir(path) and main and os.path.isdir(
            os.path.normpath(os.path.join(main, value))):
        path = os.path.normpath(os.path.join(main, value))
        shown = f"{value} → {path} (от основного checkout)"
    # Инбокс лаборатории владельца есть только на машине с её checkout. На
    # сервере тот же адрес вёл в папку-двойник, и отчёты «доставлялись» туда,
    # где их никто не читал (20–29.09.2026). Не checkout лаборатории — не адрес
    # доставки: kb_report отправит приватный issue лаборатории.
    if (os.path.basename(path) == "inbox"
            and os.path.basename(os.path.dirname(path)) == "kb-architect"):
        top = kb_paths.find_git(path) if os.path.isdir(path) else None
        remote, _ = kb_paths.git_out(top, "remote", "get-url", "origin", timeout=10) \
            if top else (None, None)
        lab_inbox = os.path.join(top, "inbox") if top else None
        if (top and re.search(r"[:/]sugestr/kb-architect-lab(?:\.git)?/?$", (remote or "").strip())
                and os.path.isdir(lab_inbox) and os.path.samefile(path, lab_inbox)):
            return path, None, shown
        return None, None, (f"{shown} — на этой машине не checkout лаборатории; "
                            "kb_report доставит приватный issue лаборатории")
    if os.path.isdir(path):
        return path, None, shown
    if os.path.exists(path):
        return None, (f"{where}: «{raw}» указывает на файл, а нужен каталог "
                      "доставки"), None
    return None, (f"{where}: «{raw}» не является существующим каталогом; "
                  "укажи прямой абсолютный или repo-relative путь"), None


def skl(n, one, few, many):
    """Число со словом. Отчёт читают люди, «1 файлов» стоит доверия."""
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        word = one
    elif 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        word = few
    else:
        word = many
    return f"{n} {word}"


def collect(root):
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in TEXT_EXT:
                out.append(os.path.join(dirpath, fn))
    return sorted(out)


def strip_code(text):
    """Код и примеры не проверяются: там живут плейсхолдеры и чужие пути."""
    text = FENCE.sub("", text)
    return INLINE.sub("", text)


def ignored_links(root, linked):
    """(файл, ссылка) для целей, которые Git игнорирует и не отслеживает; без репозитория — пусто.
    Ссылка из файла, который сам вне Git (приватные заметки), не считается: оба вне clone."""
    if not linked:
        return []
    root = os.path.realpath(root)
    sources = {os.path.realpath(os.path.join(root, rel)) for rel, _, _ in linked}
    paths = sorted({p for _, _, p in linked} | sources)

    def check(batch):
        try:
            got = subprocess.run(["git", "-C", root, "check-ignore", "--stdin"], input="\n".join(batch),
                                 capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        if got.returncode not in (0, 1):
            return None
        return {os.path.realpath(os.path.join(root, line)) for line in got.stdout.splitlines() if line.strip()}
    hit = check(paths)
    if hit is None:                      # одна странная цель не выключает проверку остальных
        hit = set()
        for p in paths[:400]:
            one = check([p])
            if one:
                hit |= one
    return [(rel, clean) for rel, clean, p in linked
            if p in hit and os.path.realpath(os.path.join(root, rel)) not in hit]


OTHER_HOME = re.compile(r"^/(?:home|Users)/[^/]+/(.+)$")


def same_checkout_elsewhere(clean, home_rel):
    """`/home/<u>/<адрес checkout>/x` → `x`, если адрес после домашнего каталога совпадает с
    адресом этого checkout от домашнего каталога здесь: проект «одинаково на обоих хостах»
    (продукт на Odoo, отчёт 26.10 §1: 70 из 75 «битых» ссылок были путями того же checkout на сервере)."""
    if not home_rel or home_rel.startswith(".."):
        return clean
    m = OTHER_HOME.match(clean)
    if not m:
        return clean
    rest = m.group(1)
    if rest == home_rel or rest.startswith(home_rel + "/"):
        return rest[len(home_rel):].lstrip("/") or "."
    return clean


FALSE_LINE = re.compile(r"ложное:\s*«([^»]{8,400})»")
ENTRY_START = re.compile(r"^\s*(?:-|\d+\.)\s+(?:20\d\d-\d\d-\d\d|\d{1,2}\.\d{1,2}(?:\.20\d\d)?)", re.MULTILINE)


def false_fingerprints(root):
    """[(текст, закрыта, строка)] из канала правок: машинная строка `ложное: «…»` в записи.
    8.4.0 (третий отчёт класса: хостинг 26.09, продукт на Odoo 12.10, компания 26.10 — 16 ложных записей
    пережили правку в сводках и ключах): правило «новое заменяет прежнее и копии» исполнялось памятью."""
    loc = kb_paths.locate(root, "corrections")
    if not loc.path:
        return None, []
    text = strip_code(kb_paths.read(loc.path))
    starts = [m.start() for m in ENTRY_START.finditer(text)] + [len(text)]
    out = []
    for a, b in zip(starts, starts[1:]):
        block = text[a:b]
        for m in FALSE_LINE.finditer(block):
            claim = " ".join(m.group(1).split())
            out.append((claim, "✔" in block, text.count("\n", 0, a + m.start()) + 1))
    return os.path.realpath(loc.path), out


def surviving_claims(root, files, fingerprints, corrections_path):
    """Копии ложных утверждений в каноне: (файл, строка, текст, закрыта ли запись)."""
    hits = []
    if not fingerprints:
        return hits
    for path in files:
        real = os.path.realpath(path)
        rel = os.path.relpath(real, os.path.realpath(root)).replace(os.sep, "/")
        if real == corrections_path or "/archive/" in "/" + rel or rel.startswith(("archive/", "arhiv/")):
            continue
        try:
            lines = strip_code(kb_paths.read(path)).splitlines()
        except OSError:
            continue
        for n, line in enumerate(lines, 1):
            flat = " ".join(line.split())
            for claim, closed, _ in fingerprints:
                if claim in flat and not FALSE_LINE.search(line):
                    hits.append((rel, n, claim, closed))
    return hits


def touches_area(v, area):
    paths = getattr(v, "paths", None) or (v.outside_path + v.outside_name + v.both_sides)
    area = area.replace(os.sep, "/")
    return any(p == area or p.startswith(area + "/") for p in paths)


# 8.4.1 (продукт на Odoo 11.11.2026): `[Имя](tg://user?id=…)` считалась битой локальной ссылкой.
# Адрес со схемой `имя://` — не путь; схемы без `//` перечислены, потому что `file.md:21` и
# `C:/…` — пути, и общий шаблон «слово, двоеточие» их бы съел.
URI_SCHEME = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://|(?:mailto|tel|data|tg|whatsapp|sms|viber|skype|"
                        r"callto|facetime|geo|magnet):)", re.IGNORECASE)


def is_internal(target):
    t = target.strip()
    if not t or t.startswith("#") or URI_SCHEME.match(t):
        return False
    if t.startswith("<") or "<" in t:   # плейсхолдер шаблона
        return False
    return True


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    root = os.path.abspath(sys.argv[1])
    if not os.path.isdir(root):
        print(f"нет такой папки: {root}")
        return 2
    # --area <путь>: проверка одной области после связного блока — ссылки, сроки, verify,
    # согласованность и долги только там; ветки, достижимость и общие долги — в полной проверке
    # (замер 15–18.10.2026: полный kb_check после каждой записи, 74 раза за четыре дня).
    area = None
    if "--area" in sys.argv[2:]:
        i = sys.argv.index("--area")
        if i + 1 >= len(sys.argv):
            print("--area требует путь области")
            return 2
        area = os.path.normpath(os.path.relpath(os.path.realpath(os.path.join(root, sys.argv[i + 1])),
                                                os.path.realpath(root)))
        if area.startswith(".."):
            print(f"область вне проекта: {sys.argv[i + 1]}")
            return 2
    # 8.3.2 (продукт на Odoo, отчёт 26.10 §9): незнакомый ключ принимался молча — `--json` давал обычный текст,
    # и чужой скрипт падал на разборе. Ключи кроме --area <путь> — отказ с кодом 2.
    extra, skip = [], False
    for tok in sys.argv[2:]:
        if skip:
            skip = False
            continue
        if tok == "--area":
            skip = True
            continue
        extra.append(tok)
    if extra:
        print(f"неизвестный ключ: {' '.join(extra)} — поддерживается только --area <путь>; "
              "вывода в JSON нет")
        return 2

    today = datetime.date.today()
    broken, expired, blank = [], [], []
    temporary, memory_refs, linked_files = [], [], []
    root_real = os.path.realpath(root)
    home_real = os.path.realpath(os.path.expanduser("~"))
    home_rel = (os.path.relpath(root_real, home_real).replace(os.sep, "/")
                if root_real.startswith(home_real + os.sep) else None)
    raw_temp, _ = kb_paths.declared_value(root, TEMP_ALLOWED_KEYS)
    temp_allowed = [g.strip().strip("`\"'«»") for g in re.split(r"[,;]", raw_temp or "") if g.strip()]
    raw_local, _ = kb_paths.declared_value(root, LOCAL_ALLOWED_KEYS)
    local_allowed = [g.strip().strip("`\"'«»") for g in re.split(r"[,;]", raw_local or "") if g.strip()]
    entry_doc = kb_paths.locate(root, "entry").path
    # Упоминание пути проверяется только во входе и правилах: в датированных квитанциях и
    # передачах оно — история (ревью 8.1.0: иначе красными стали все 9 проектов).
    boot_docs = {os.path.realpath(p) for p in [entry_doc] + [os.path.join(root, n) for n in
                 ("CLAUDE.md", "AGENTS.md", "KNOWLEDGE_INDEX.json")] if p}
    inbox_root = inbox_dir(root)
    inbox_root = os.path.realpath(inbox_root) + os.sep if inbox_root else None
    wrong_name, no_verify, nesource = [], [], []
    # Объявленное «вне знания» (исходники сайта, выходы сборки) — не база: ссылки там адреса
    # сайта, а не файлы (проект магазина, 10.10: 126 ложных битых ссылок статей).
    outside = kb_index.excluded_globs(root)
    collected = collect(root)
    if area:
        area_real = os.path.realpath(os.path.join(root, area))
        collected = [p for p in collected if os.path.realpath(p) == area_real
                     or os.path.realpath(p).startswith(area_real + os.sep)]
    files_all = [p for p in collected if not kb_index.is_excluded(os.path.relpath(p, root), outside)]
    skipped_outside = len(collected) - len(files_all)
    ORDER = infer_order(open(f, encoding="utf-8", errors="ignore").read() for f in files_all[:400])

    for path in files_all:
        rel = os.path.relpath(path, root)
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read()
        except OSError:
            continue
        body = strip_code(raw)
        prose = FENCE.sub("", raw)          # путь в `кавычках` — тоже адрес; блок кода — нет

        # 10. временное и память агента — адресом канона не бывают
        seen_here = set()
        snapshot = any(fnmatch.fnmatch(rel, g) for g in temp_allowed) or \
            bool(inbox_root and os.path.realpath(path).startswith(inbox_root))
        mentions = TEMP_PATH.finditer(prose) if os.path.realpath(path) in boot_docs else \
            (TEMP_PATH.search(t) for t in LINK.findall(body))
        for m in ([] if snapshot else [x for x in mentions if x]):
            target = m.group(0).rstrip(".:")
            if "<" not in target and target not in seen_here:
                seen_here.add(target)
                temporary.append((rel, target))
        for m in MEMORY_FILE.finditer(prose):
            if "<" not in m.group(0):
                memory_refs.append((rel, m.group(0)))

        # 1. битые ссылки
        for target in LINK.findall(body):
            if not is_internal(target):
                continue
            clean = target.split("#")[0].split("?")[0].strip()
            if not clean:
                continue
            if TEMP_PATH.search(clean):
                continue                       # временный путь — своя находка выше
            # Markdown-ссылка на имя с пробелами пишется `%20`; файл на диске —
            # с пробелом (02.10.2026: имя отчёта deep-research с пробелами).
            decoded = urllib.parse.unquote(clean)
            if decoded != clean and not os.path.exists(os.path.normpath(
                    os.path.join(os.path.dirname(path), clean))) and any(
                    os.path.exists(os.path.normpath(p)) for p in (
                        os.path.join(os.path.dirname(path), decoded),
                        os.path.join(root, decoded.lstrip("/")))):
                clean = decoded
            clean = same_checkout_elsewhere(clean, home_rel)
            # путь может быть задан относительно файла или относительно корня
            # базы — оба написания встречаются в живых репозиториях, и считать
            # второе поломкой значит производить шум вместо находок
            near = os.path.normpath(os.path.join(os.path.dirname(path), clean))
            from_root = os.path.normpath(os.path.join(root, clean.lstrip("/")))
            # ссылка, уводящая за пределы базы, внутренней не является:
            # так пишут относительные ссылки на разделы хостинга
            # (`../../releases`, `../../issues`), и файлом они не станут
            if not any(p == root or p.startswith(root + os.sep)
                       for p in (near, from_root)):
                continue
            if not os.path.exists(near) and not os.path.exists(from_root):
                # A positive line suffix addresses a file, not a filename.
                # Existing literal colon filenames retain the check above;
                # additional colons (URI/drive/column forms) are not reinterpreted.
                locator = LINE_LOCATOR.fullmatch(clean)
                if locator:
                    located_near = os.path.join(os.path.dirname(path), locator.group(1))
                    located_root = os.path.join(root, locator.group(1).lstrip("/"))
                    if os.path.isfile(located_near) or os.path.isfile(located_root):
                        continue
                broken.append((rel, clean))
                continue
            for p in (near, from_root):
                real = os.path.realpath(p)
                if os.path.isfile(p) and (real == root_real or real.startswith(root_real + os.sep)) \
                        and not any(fnmatch.fnmatch(os.path.relpath(real, root_real), g)
                                    for g in local_allowed):
                    linked_files.append((rel, clean, real))
                    break

        # 9. производный файл без проверяемого источника
        nesource.extend(generated_from_findings(root, rel, raw))

        # 2. истёкший срок годности
        for val in VALID_UNTIL.findall(raw):
            got, _ = parse_dates(val, day_first=ORDER)
            for d in got:
                if d < today:
                    expired.append((rel, d, (today - d).days))

        # 3. verify: пустой, подменённый именем, отсутствующий при статусе действия
        for val in VERIFY.findall(FENCE.sub("", raw)):   # пример в блоке кода — не утверждение
            if val.strip().strip("<>").lower() in EMPTY_VERIFY:
                blank.append(rel)

        fm = FRONTMATTER.match(raw)
        if fm and not MIRROR.search(fm.group(1)):
            head = fm.group(1)
            has_verify = bool(HAS_VERIFY.search(head))
            look = LOOKALIKE.search(head)
            if look and not has_verify:
                wrong_name.append((rel, look.group(1)))
            st = STATUS.search(head)
            # префикс, а не точное совпадение: живой проект написал
            # `status: sent-duplicate`, и точное сравнение прошло бы мимо
            val = st.group(1).strip().strip('"\'').lower() if st else ""
            if val and any(val.split("-")[0] == a or val == a for a in ACTION_STATUS) \
                    and not has_verify and not look and not RECEIPT_FIELD.search(head):
                no_verify.append((rel, val))

    # 4. Объём project bootstrap — измерение, а не универсальный приговор.
    #
    # Раньше вход искался двумя именами и только в корне. Проект, у которого
    # вход лежит в подпапке, получал пропуск проверки, неотличимый от
    # пройденной проверки: печаталось «чисто». Поиск теперь общий
    # (kb_paths.py), но чинит случай не он, а строка «CURRENT НЕ ПРОВЕРЕН»
    # ниже: она превращает промах поиска из молчания в находку.
    entry = kb_paths.locate(root, "entry")
    rules = kb_paths.rules_files(root)
    rules_sizes = []
    for path in rules:
        try:
            rules_sizes.append(
                (path, os.path.relpath(path, root), os.path.getsize(path)))
        except OSError:
            pass
    unchecked, entry_note = None, None
    size = entry.size()
    if size is None:
        if entry.broken:
            unchecked = (f"в правилах объявлен путь «{entry.broken}», которого нет. "
                         f"Опечатка в объявлении отключает проверку так же тихо, как "
                         f"её отсутствие"
                         + (f"; при этом рядом лежит {os.path.relpath(entry.others[0], root)}"
                            if entry.others else ""))
        elif entry.declared:
            entry_note = (f"байтовое измерение current не применяется: вход объявлен "
                          f"вычисляемым — «{entry.declared}»")
        else:
            unchecked = kb_paths.how_to_declare("entry")

    # Один опциональный бюджет относится к дедуплицированным статическим байтам,
    # которые новая сессия получает автоматически. Его отсутствие не является
    # отступлением: размер — proxy стоимости, а не доказательство достаточности.
    budget_raw, budget_source = kb_paths.declared_value(
        root, ("project_boot_budget_bytes",))
    budget, budget_error = None, None
    if budget_raw:
        if re.fullmatch(r"[1-9][0-9]*", budget_raw):
            budget = int(budget_raw)
        else:
            where = os.path.relpath(budget_source, root) if budget_source else "правила проекта"
            budget_error = (f"{where}: project_boot_budget_bytes должен быть целым "
                            f"положительным числом байт, получено «{budget_raw}»")

    entry_identity = None
    if entry.path:
        entry_identity = os.path.realpath(entry.path)
    elif entry.container:
        entry_identity = os.path.realpath(entry.container)

    bootstrap = None
    if rules_sizes:
        totals = []
        for path, _name, rule_size in rules_sizes:
            already_loaded = entry_identity == os.path.realpath(path)
            totals.append(rule_size + (0 if already_loaded or size is None else size))
        bootstrap = max(totals)
    elif size is not None:
        bootstrap = size

    budget_exceeded = bool(budget is not None and bootstrap is not None
                           and bootstrap > budget)

    # 5. Работа, доставленная в ветку, но не влитая в канон.
    #
    # Отчёт проекта 18.08: облачная сессия сделала коммит и push 14.08,
    # ветка осталась неслитой, и 29 файлов доказательств — включая реестр
    # требований и полис — четыре дня отсутствовали в каноне. Сессия, искавшая
    # полис, честно ответила «в базе нет» и разобрала его заново. Ни одна
    # проверка этого не видела: рабочее дерево чисто, вход не противоречит себе.
    #
    # Считается по именам файлов, а не только по путям: переезд каталога
    # выдаёт переименование за потерю всего содержимого. Первый счёт того же
    # случая назвал 27 потерянных путей, из которых потерян был один файл.
    # 6. Исходящее, лежащее в собственном инбоксе.
    #
    # Инбокс — входящий лоток. Сообщение, адресованное другому проекту и
    # оставленное здесь, доставленным не становится: адресат туда не смотрит,
    # а отправитель уже отчитался. Случай 18.08 — лаборатория написала
    # задание проекту в свой же inbox и сказала «передано»; правило
    # prepared/delivered существовало и было нарушено, потому что записать
    # себе стоит нисколько, а доставить — надо знать чужой путь.
    svoi = imena_proekta(root)
    otpraviteli = imena_proekta(root, recipients=False)
    inbox = inbox_dir(root)
    chuzhie, nedostavleno = [], []
    if inbox:
        for dirpath, dirnames, filenames in os.walk(inbox):
            # Архив — разобранное со следом: kb_debts его не считает, адресация тоже
            # (tg-archive 01.10: 44 строки ложных находок после переноса в _inbox/archive/).
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and d not in ("archive", "архив", "Archive")]
            for fn in sorted(filenames):
                if not fn.lower().endswith(".md"):
                    continue
                full = os.path.join(dirpath, fn)
                fm = FRONTMATTER.match(kb_paths.read(full))
                if not fm:
                    continue        # документ владельца шапки не обязан иметь
                head = fm.group(1)
                tip = MSG_FIELD["type"].search(head)
                if not tip or "agent-message" not in tip.group(1).lower():
                    continue
                rel = os.path.relpath(full, root)
                ot = MSG_FIELD["from"].search(head)
                komu = MSG_FIELD["to"].search(head)
                state = MSG_FIELD["state"].search(head)
                # Передача дел следующей сессии того же проекта — не исходящее:
                # конверт лежит у адресата, адресат — сам проект (сервер, 26.09.2026).
                if ot and nash(ot.group(1), otpraviteli) and not (
                        komu and nash(komu.group(1), svoi)):
                    nedostavleno.append((rel, (komu.group(1).strip() if komu else "не назван"),
                                         state.group(1).strip() if state else "не назван"))
                elif komu and not nash(komu.group(1), svoi):
                    chuzhie.append((rel, komu.group(1).strip()))

    vetki, vetki_why = kb_paths.unmerged_refs(root)
    poterya = [v for v in vetki if v.lost]
    if area:
        # 8.3.2 (архив переписки, отчёт 26.10 §3): проверка области показывала ветки всей базы и противоречила
        # своей строке охвата. В счёт идут только ветки, которые трогают файлы области.
        poterya = [v for v in poterya if touches_area(v, area)]
    lishnie = [v for v in vetki if not v.lost]
    report_inbox, report_inbox_error, report_inbox_note = report_inbox_state(root)

    # 8. Знание без дороги от индекса (см. kb_index.coverage).
    index_path = os.path.join(root, kb_index.DEFAULT_INDEX)
    if area:
        cover = {"status": "NOT_CHECKED", "reason": f"область {area}; дороги — в полной проверке"}
    elif os.path.isfile(index_path):
        cover = kb_index.coverage(kb_index.Path(root), kb_index.Path(index_path))
    else:
        cover = {"status": "NOT_CHECKED", "reason": "KNOWLEDGE_INDEX.json отсутствует"}

    found = 0

    if nedostavleno:
        found += len(nedostavleno)
        print(f"ИСХОДЯЩЕЕ В СОБСТВЕННОМ ИНБОКСЕ — {skl(len(nedostavleno), 'сообщение', 'сообщения', 'сообщений')}:")
        for rel, komu, state in nedostavleno[:10]:
            print(f"  {rel} → адресат {komu}, delivery_state: {state}")
        print("  Найдена локальная копия с from_project этого проекта.")
        print("  Она не подтверждает этап доставки или прочтение адресатом.")
        print("  Проверь инбокс адресата, его коммит или квитанцию с тем же message_id.\n")

    if chuzhie:
        found += len(chuzhie)
        print(f"АДРЕСАТ ИНБОКСА НЕ СОПОСТАВЛЕН С ПРОЕКТОМ — {skl(len(chuzhie), 'файл', 'файла', 'файлов')}:")
        for rel, komu in chuzhie[:10]:
            print(f"  {rel} → адресовано: {komu}")
        print("  Указанный адресат не совпал с обнаруженной identity проекта.")
        print("  Проверь recipient, project_aliases и квитанцию с тем же message_id.")
        print("  Доставка и прочтение этой проверкой не установлены.\n")

    if report_inbox_error:
        found += 1
        print("ИНБОКС ОТЧЁТОВ НЕ ПРОВЕРЕН — нет прямого каталога доставки.")
        print(f"  {report_inbox_error}.")
        print("  Указатель на inventory или runtime-конфиг не заменяет адрес:")
        print("  отправитель должен получить проверяемый target без второго поиска.\n")

    if vetki_why and vetki_why != "репозитория нет":
        found += 1
        print("НЕСЛИТЫЕ ВЕТКИ НЕ ПРОВЕРЕНЫ — git не ответил.")
        print(f"  {vetki_why}.")
        print("  Это не «веток нет»: невыполненная проверка выглядит здесь так же,")
        print("  как пройденная.\n")

    if poterya:
        found += len(poterya)
        print(f"РАЗЛИЧАЮТСЯ ВЕРСИИ В ВЕТКАХ — {skl(len(poterya), 'ветка', 'ветки', 'веток')} "
              f"для сверки с HEAD:")
        for v in poterya:
            hvost = (f", {skl(len(v.both_sides), 'файл изменён', 'файла изменены', 'файлов изменены')}"
                     " с обеих сторон" if v.both_sides else "")
            print(f"  {v.name} — последний коммит {v.last}, "
                  f"{skl(v.lost, 'версия файла', 'версии файлов', 'версий файлов')} для сверки "
                  f"(по путям {len(v.outside_path)}){hvost}")
            for p in v.outside_name[:5]:
                print(f"      {p}")
            if v.lost > 5:
                print(f"      … и ещё {v.lost - 5}")
        print("  Различие не доказывает, что работа не переносилась: возможны cherry-pick,")
        print("  последующая правка или отмена. Сверь историю и актуальность версий;")
        print("  только затем реши, нужно ли переносить изменения.")
        print("  При изменениях с обеих сторон проверь конфликты и актуальность версий.\n")

    if lishnie:
        print(f"НЕ СЛИТЫ, НО СОДЕРЖИМОЕ УЖЕ В КАНОНЕ — {len(lishnie)}: "
              + ", ".join(v.name for v in lishnie[:6])
              + (" …" if len(lishnie) > 6 else ""))
        print("  Это не находка, а хвост: закрой явным отказом с записью, иначе")
        print("  следующая проверка снова потратит на них внимание.\n")

    if unchecked:
        found += 1
        print("CURRENT НЕ ПРОВЕРЕН — вход не найден по известным путям.")
        print(f"  {unchecked}.")
        print("  Это не «всё в порядке»: проверка, которая не выполнилась, дороже")
        print("  отсутствующей — отсутствующую компенсируют вниманием, а на")
        print("  выполненную полагаются.\n")

    if entry.others:
        found += len(entry.others)
        print(f"ВХОД НАЙДЕН В НЕСКОЛЬКИХ МЕСТАХ — {1 + len(entry.others)}:")
        print(f"  {entry.where(root)}")
        for p in entry.others:
            print(f"  {os.path.relpath(p, root)}")
        print("  Инвариант входа — ровно один. Два независимо обновляемых входа")
        print("  означают, что сессия выберет из них произвольно. Оставь один,")
        print("  остальные переименуй или объяви путь строкой «вход:» в правилах.\n")

    if budget_error:
        found += 1
        print("БЮДЖЕТ BOOT ПРОЕКТА НЕ ПРОВЕРЕН — объявление некорректно.")
        print(f"  {budget_error}.\n")

    if budget_exceeded:
        found += 1
        print(f"PROJECT BOOT ПРЕВЫСИЛ ПРИНЯТЫЙ БЮДЖЕТ — {bootstrap} B > {budget} B.")
        print("  Это нарушение собственного решения проекта, а не универсального лимита.")
        print("  Не сокращай данные вслепую: сначала карта блоков и мест назначения,")
        print("  затем rollback и fresh-context проверка recall/authority/stops.\n")

    if cover["status"] == "FINDING":
        found += len(cover["unreachable"])
        print(f"ЗНАНИЕ БЕЗ ДОРОГИ ОТ ИНДЕКСА — {len(cover['unreachable'])} из {cover['files']} "
              f"(корень: {', '.join(cover['roots'])}):")
        for area, count in list(cover["by_area"].items())[:10]:
            print(f"  {area}: {count}")
        for rel in cover["unreachable"][:10]:
            print(f"  - {rel}")
        if len(cover["unreachable"]) > 10:
            print(f"  … и ещё {len(cover['unreachable']) - 10}; полный список: kb_index.py --coverage")
        print("  Ни маршрут индекса, ни ссылка от boot/current/роли/маршрута сюда не ведут.")
        print("  Агент, идущий по индексу, этого знания не видит. Заведи маршрут или ссылку")
        print("  от точки входа области; исключение объяви «допустимо без дороги: N».\n")

    if nesource:
        found += len(nesource)
        print(f"ПРОИЗВОДНЫЙ ФАЙЛ БЕЗ ПРОВЕРЯЕМОГО ИСТОЧНИКА — {len(nesource)}:")
        for rel, value, why in nesource[:20]:
            print(f"  {rel} → generated_from: {value[:80]} ({why})")
        if len(nesource) > 20:
            print(f"  … и ещё {len(nesource) - 20}")
        print("  Следующая сессия не сможет перегенерировать файл: адрес исчезает")
        print("  вместе с сессией или лежит вне Git. Перенеси скрипт/первичку в tracked")
        print("  путь или назови внешний канон.\n")

    corrections_path, fingerprints = false_fingerprints(root)
    survived = surviving_claims(root, files_all, fingerprints, corrections_path)
    survived_closed = [h for h in survived if h[3]]
    survived_open = [h for h in survived if not h[3]]
    if survived_closed:
        found += len(survived_closed)
        print(f"ЛОЖНОЕ УТВЕРЖДЕНИЕ ПЕРЕЖИЛО ПРАВКУ — {len(survived_closed)}:")
        for rel, n, claim, _ in survived_closed[:20]:
            print(f"  {rel}:{n} — «{claim[:80]}»")
        print("  Запись канала правок закрыта (✔), а копия утверждения живёт в каноне: сводка, реестр,")
        print("  календарь или ключ экзамена. Новое заменяет прежнее и его копии: исправь копию или дай")
        print("  ссылку на канон; ✔ ставится после поиска копий (capture.md → corrections).\n")
    if survived_open:
        print(f"живые копии открытых записей канала правок — {len(survived_open)}: "
              + "; ".join(f"{rel}:{n}" for rel, n, _, _ in survived_open[:8]) + "\n")
    if broken:
        found += len(broken)
        print(f"БИТЫЕ ССЫЛКИ — {len(broken)}:")
        for rel, target in broken[:20]:
            print(f"  {rel} → {target}")
        if len(broken) > 20:
            print(f"  … и ещё {len(broken) - 20}")
        print("  Локальная цель по этим адресам не найдена.")
        print("  Проверь путь ссылки и доступность файла в исходном источнике.\n")

    # Согласованность: где база вероятно противоречит себе и не проверена (проект магазина, 12.10:
    # ~130 противоречий при «целостность: чисто»). Сама проверка не ищет противоречий — она
    # не даёт назвать базу чистой, пока горячие главы не прочитаны.
    try:
        import kb_consistency
        consistency = kb_consistency.signals(root, only=area)
    except Exception as exc:
        consistency = {"status": "UNKNOWN", "reason": f"сбой проверки: {type(exc).__name__}: {exc}",
                       "chapters": []}
    if consistency.get("status") == "UNKNOWN":
        found += 1
        print(f"СОГЛАСОВАННОСТЬ НЕ ПРОВЕРЕНА — {consistency.get('reason')}.")
        print("  Проверка не состоялась: это не «сигналов нет». Повтори; повторяется — разбери причину.\n")
    conflicts = [c for c in consistency.get("chapters", []) if c.get("conflict")]
    if conflicts:
        found += len(conflicts)
        print(f"ПРОТИВОРЕЧИЯ НЕ ИСПРАВЛЕНЫ — {skl(len(conflicts), 'глава', 'главы', 'глав')}:")
        for c in conflicts[:20]:
            print(f"  {c['path']} — " + "; ".join(c["reasons"]))
        print("  Проверка нашла и подтвердила противоречия, а исправлены не все. Исправь по источнику")
        print("  правды и запиши заново: kb_consistency.py record.\n")
    pending = [c for c in consistency.get("chapters", []) if not c["reviewed"] and not c.get("conflict")]
    if pending:
        found += len(pending)
        print(f"СОГЛАСОВАННОСТЬ НЕ ПРОВЕРЕНА — {skl(len(pending), 'горячая глава', 'горячие главы', 'горячих глав')}:")
        for c in pending[:20]:
            print(f"  {c['path']} — " + "; ".join(c["reasons"]))
        print("  Сюда много дописывали поверх или глава потеряла форму, а прочитанной в этой версии")
        print("  её никто не отметил. Проверь: kb_consistency.py review <корень> (модель читает главу,")
        print("  находки сверяешь с источником), затем kb_consistency.py record. Не противоречие само")
        print("  по себе — знак, что здесь его вероятнее всего найти.\n")

    ignored = ignored_links(root, linked_files)
    for title, items, advice in (
            ("ССЫЛКИ НА ВРЕМЕННОЕ", temporary,
             ["Временный каталог стирается перезапуском машины или концом сессии.",
              "Перенеси файл в репозиторий или назови стойкий адрес. Датированные снимки, которые",
              "не переписывают, объяви в правилах: «временные пути допустимы: <маска>»."]),
            ("КАНОН ССЫЛАЕТСЯ НА ПАМЯТЬ АГЕНТА", memory_refs,
             ["Память одного клиента не видят Codex, другая машина и соседние сессии.",
              "Перенеси факт в канон, в памяти оставь адрес канона."]),
            ("НЕ ВОССТАНОВИТСЯ ИЗ CLONE", ignored,
             ["Ссылка канона ведёт на файл, который Git игнорирует: в clone его нет.",
              "Нужен в clone — сними исключение для этого файла. Намеренно вне Git (чувствительное,",
              "сборка) — объяви в правилах «локальные файлы допустимы: <маска>» и назови внешний канон."])):
        if not items:
            continue
        found += len(items)
        print(f"{title} — {len(items)}:")
        for rel, target in items[:20]:
            print(f"  {rel} → {target}")
        if len(items) > 20:
            print(f"  … и ещё {len(items) - 20}")
        for line in advice:
            print(f"  {line}")
        print()

    if expired:
        found += len(expired)
        print(f"ИСТЁК СРОК ГОДНОСТИ — {len(expired)}:")
        for rel, d, age in sorted(expired, key=lambda x: x[1])[:20]:
            print(f"  {rel} — valid_until {d}, просрочен на {age} дн.")
        if len(expired) > 20:
            print(f"  … и ещё {len(expired) - 20}")
        print("  Заявленно просроченный файл хуже просто старого: он выглядит дисциплинированным.\n")

    if blank:
        found += len(blank)
        uniq = sorted(set(blank))
        print(f"ПУСТОЙ verify — {len(uniq)} файлов:")
        for rel in uniq[:20]:
            print(f"  {rel}")
        if len(uniq) > 20:
            print(f"  … и ещё {len(uniq) - 20}")
        print("  Утверждение о совершённом действии без доказательства — это TBD, а не факт.\n")

    if wrong_name:
        found += len(wrong_name)
        print(f"ПОЛЕ НАЗВАНО ПОЧТИ ПРАВИЛЬНО — {len(wrong_name)}:")
        for rel, name in wrong_name[:20]:
            print(f"  {rel} → `{name}:` вместо `verify:`")
        if len(wrong_name) > 20:
            print(f"  … и ещё {len(wrong_name) - 20}")
        print("  Для проверки такого поля не существует, а выглядит оно выполненным")
        print("  обязательством. Имя поля — часть поля.\n")

    if no_verify:
        found += len(no_verify)
        print(f"СОВЕРШЁННОЕ ДЕЙСТВИЕ БЕЗ verify — {len(no_verify)}:")
        for rel, st in no_verify[:20]:
            print(f"  {rel} — status: {st}")
        if len(no_verify) > 20:
            print(f"  … и ещё {len(no_verify) - 20}")
        print("  Контракт требует verify именно здесь: отправлено, подано, оплачено,")
        print("  подписано. Утверждение без способа перепроверки — не факт.\n")

    # 10. Долги знания — не находки целостности и exit-код не меняют (проект
    # может держать kb_check в pre-commit), но «целостность: чисто» больше не
    # печатается над базой, в которую не дошла работа: UAD FLOW 26.09 — 122
    # находки и ни одной о пяти невнесённых пакетах; продукт на Odoo — «чисто»
    # при 22 из 30 модулях кода без описания.
    try:
        import kb_debts
        # Внешний аудит 03.10.2026: границы проверки сохраняются в итоге.
        debt_lines, debt_checks = kb_debts.summary_lines(kb_debts.debts(root, area=area))
        unchecked = [line for line in debt_checks if "НЕ ПРОВЕРЕН" in line]
        debt_scope = (f"долги знания — {len(debt_lines)}" if debt_lines
                      else "долги знания — НЕ ПРОВЕРЕНЫ полностью" if unchecked
                      else "долги знания — нет")
        if unchecked:
            debt_scope += "; " + "; ".join(unchecked)
    except Exception as exc:
        debt_lines, debt_scope = [], f"долги знания — НЕ ПРОВЕРЕНЫ ({exc})"
    if debt_lines:
        print(f"ДОЛГИ ЗНАНИЯ — работа, не дошедшая до базы ({len(debt_lines)}; не находки "
              "целостности, подробно: kb_debts.py):")
        for line in debt_lines:
            print(f"  • {line}")
        print()

    # Отчёт всегда называет объём проверенного. «Чисто» без списка — это
    # утверждение шире выполненного: именно так пропуск измерения current
    # читался как пройденная проверка. И формулировка не шире сделанного:
    # «пустые verify» звучало как «verify проверен», а поле, названное
    # `verified`, проходило чистым.
    scope = ["ссылки", "сроки годности",
             "verify (пустой · подменённый именем · отсутствующий при статусе действия)"]
    if vetki_why == "репозитория нет":
        scope.append("неслитые ветки — неприменимо (репозитория нет)")
    elif vetki_why:
        scope.append("неслитые ветки — НЕ ПРОВЕРЕНО")
    else:
        scope.append(f"неслитые ветки ({len(vetki)})")
    scope.append("адресация инбокса" if inbox else "адресация инбокса — неприменимо (инбокса нет)")
    if report_inbox:
        scope.append(f"инбокс отчётов ({report_inbox_note})")
    elif report_inbox_error:
        scope.append("инбокс отчётов — НЕ ПРОВЕРЕН")
    else:
        scope.append(f"инбокс отчётов — {report_inbox_note}")
    if rules_sizes:
        values = ", ".join(f"{name}={value} B" for _path, name, value in rules_sizes)
        scope.append(f"runtime rules boot — MEASURED ({values})")
    else:
        scope.append("runtime rules boot — NOT_CHECKED (root rules file not found)")
    if entry.found:
        scope.append(f"current entry — MEASURED ({entry.where(root)}={size} B)")
    elif entry_note:
        scope.append("current entry — NOT_APPLICABLE")
    else:
        scope.append("current entry — NOT_CHECKED")
    if bootstrap is not None:
        if budget is None:
            scope.append(f"max project bootstrap — {bootstrap} B "
                         "(informational; project budget not declared)")
        else:
            # 05.10.2026: вход на 39 977 из 40 000 Б — PASS, а новое правило работы агента во вход
            # уже не помещалось и ушло в память. 8.3.2 (продукт на Odoo, отчёт 26.10 §6): 39 945 из 40 000 снова PASS,
            # реорганизация понадобилась при 55 Б запаса — порог «почти полон» от 95 % или запаса
            # меньше 2 КБ. Это предупреждение с адресом, не находка.
            headroom = budget - bootstrap
            near = not budget_exceeded and budget and (bootstrap >= budget * 0.95 or headroom < 2048)
            state = "EXCEEDED" if budget_exceeded else ("NEAR_LIMIT" if near else "PASS")
            scope.append(f"project bootstrap budget — {state} "
                         f"({bootstrap}/{budget} B)")
            if near:
                print(f"ВХОД ПОЧТИ ЗАПОЛНЕН: {bootstrap} из {budget} B, запас {headroom} B. Новое правило "
                      "работы агента во вход не поместится — освободи вход: references/adopt-existing.md → "
                      "reorganization (карточка вместо хроники, закрытое — в архив с адресом); правило, "
                      "которому нет места, — в главу с адресом раздела входа, куда его поднять; "
                      "память агента местом не служит.\n")
    else:
        scope.append("max project bootstrap — NOT_CHECKED")

    if cover["status"] == "NOT_CHECKED":
        scope.append(f"достижимость знания — NOT_CHECKED ({cover['reason']})")
    else:
        scope.append(f"достижимость знания — {cover['status']} "
                     f"({cover['reachable']}/{cover['files']} в {', '.join(cover['roots'])})")
    scope.append("generated_from (эфемерный · отсутствующий · вне Git)")
    scope.append(f"отпечатки правок (ложное: «…») — {len(fingerprints)}" if fingerprints
                 else "отпечатки правок — нет записей с «ложное:»")
    scope.append("временные пути · память агента · игнорируемые файлы в каноне")
    scope.append(kb_consistency.status_line(consistency) if "kb_consistency" in sys.modules
                 else f"согласованность — НЕ ПРОВЕРЕНО ({consistency.get('reason')})")
    if skipped_outside:
        scope.append(f"вне знания по объявлению, не проверено: {skl(skipped_outside, 'файл', 'файла', 'файлов')}")
    scope.append(debt_scope)
    if area:
        scope.insert(0, f"ОБЛАСТЬ {area}: только её файлы и ветки, которые их трогают; достижимость "
                        "и долги всей базы — в полной проверке (обход, передача работы)")

    if not found:
        head = "целостность: чисто" if not debt_lines else \
            "целостность: чисто, но работа не дошла до базы (см. долги выше)"
        print(f"{head}. Проверено: " + ", ".join(scope) + ".")
        if entry_note:
            print(f"  {entry_note}.")
        return 0

    print(f"итого находок: {found}. Проверено: " + ", ".join(scope) + ".")
    return 1


if __name__ == "__main__":
    sys.exit(main())
