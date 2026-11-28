#!/usr/bin/env python3
"""
kb_due.py — что в базе просрочено. Запускается при входе в сессию.

    python3 kb_due.py <корень базы>

Ничего не требует сверх контракта: все даты уже лежат в файлах, которые
контракт и так велит вести. Скрипт их читает и считает — владельцу не надо
помнить ни одной из них.

Смотрит:

  вход           строка «Обновлено» — не устарел ли снимок
  ожидания       раздел «ЧЕГО ЖДЁМ» — не просрочено ли что-то
  журнал         последняя запись — давно ли разбирали
  вопросы        последний прогон — давно ли проверяли базу
  git            незакоммиченное и незапушенное — цела ли точка возврата
  объём          сколько изменилось за неделю — большой прирост требует проверки
  рост           не пора ли повторить диагностику: база могла сменить класс
  редакция       по какой версии контракта живёт проект и не отстала ли она

Где искать вход, журнал и вопросы, решает kb_paths.py: файл в корне, файл
в подпапке, раздел внутри правил проекта или объявленный там путь. Не нашли
— так и сказано в «ПОРА», а не тихо пропущено: молчание при промахе
неотличимо от порядка, и именно этим оба скрипта однажды соврали.

Зачем скрипт, а не памятка владельцу. Напоминание, которое должен помнить
человек, — не механизм: оно провалит тот же тест цены, что провалило правило
о поиске перед выводом. Проверка стоит две секунды и выполняется тем, кто и
так открывает эти файлы в начале работы.
"""

import datetime
import os
import re
import shlex
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_dates import parse_dates as _parse, last_date as _last, infer_order
import kb_paths

STALE_ENTRY_DAYS = 7        # вход старше — снимок протух
REVIEW_DAYS = 30            # журнал и вопросы: давно не разбирали
STALE_LOCK_MINUTES = 10     # lock в .git старше — брошен, а не держится командой
# Внешний аудит 03.10.2026: неиспользуемая DATE_RE удалена.


# Markdown emphasis before the mark is formatting, not content: projects write
# «- **✔ Закрыто 2026-09-25 · тема:** внесено в …» (an accounting project since 4.12).
EMPHASIS = re.compile(r"^(?:\*\*|__|\*|_)+\s*")
CLOSURE_MARK = re.compile(r"✔\s*(?:закрыт\w*|closed|решено|учтено|применено|вход\s+учт[её]н)\b",
                          re.I)
# Шаблон CORRECTIONS.md велит дописывать отметку в конец самой записи:
# «… Источник: … ✔ закрыто ДАТА, внесено в ПУТЬ». Проверка видела её только
# в начале строки, и три проекта с 34 честными закрытиями получали «ни одной»
# (аудит проектов 26.09.2026). В середине строки отметка засчитывается только
# с адресом внесения — так и требует шаблон; «пример: ✔ закрыто» не закрывает.
# Отметка с датой закрывает при любом продолжении: этот же скрипт советует «✔ закрыто <дата>
# в той же записи», а «✔ закрыто 2026-09-26 как неактуальное: …» не узнавал (проект магазина, 12.10).
TAIL_CLOSURE = re.compile(r"(?<![`>«\"'“])✔\s*(?:закрыт\w*|closed)\b(?:[^\n`]*?"
                          r"(?:\bвнес[её]?\w*\s+в\b|\bотклон\w*|\brejected\b|\bmerged into\b)"
                          r"|[ \t*_]+(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?)\b)",
                          re.I)


def mark_value(line):
    """A line without its list marker and leading emphasis."""
    return EMPHASIS.sub("", re.sub(r"^\s*[-*]\s+", "", line).strip())


def is_closure_item(line):
    """A list item that is only a closure mark: it closes the entry above it."""
    return bool(re.match(r"^\s*[-*]\s+", line)) and bool(CLOSURE_MARK.match(mark_value(line)))


def correction_status(text):
    """Read explicit status, never a word inside a description or quotation."""
    status = "unknown"
    fenced = False
    prose = []
    for line in text.splitlines():
        value = mark_value(line)
        if value.startswith("```"):
            fenced = not fenced
        if fenced or value.startswith((">", "`")):
            continue
        if re.match(r"(?:\[x\](?:\s|$)|✔\s*(?:закрыт\w*|closed|решено|учтено|применено)\b)", value, re.I):
            status = "closed"
        elif TAIL_CLOSURE.search(value):
            status = "closed"
        elif re.match(r"(?:\[ \]|(?:status|статус):\s*(?:open|pending|открыт\w*))", value, re.I):
            status = "open"
        elif re.match(r"(?:status|статус):\s*(?:closed|resolved|закрыт\w*|применено)\b", value, re.I):
            status = "closed"
        if not fenced and not value.startswith((">", "`")):
            prose.append(value)
    # 8.4.1 (лаборатория 06.11.2026): «… — ✔ закрыто⏎ 2026-10-27: …» — отметка и дата на соседних
    # строках одной записи; построчно запись оставалась «не закрыта» девять дней.
    if status == "unknown" and TAIL_CLOSURE.search(" ".join(prose)):
        status = "closed"
    return status


def correction_entry_synced(text):
    return any(re.match(r"✔\s*Вход\s+учт[её]н\b", mark_value(line), re.I)
               for line in text.splitlines())


def full_key(version):
    try:
        return tuple(int(value) for value in version.split("."))
    except (AttributeError, ValueError):
        return ()


def contract_line(version):
    try:
        parts = tuple(int(value) for value in version.split("."))
    except (AttributeError, ValueError):
        return None
    if len(parts) < 2:
        return None
    return parts[:2] + (0,) if parts[:2] >= (6, 3) else parts[:2]


def find(root, names):
    for n in names:
        p = os.path.join(root, n)
        if os.path.isfile(p):
            return p
    return None


ORDER = None


def dates_in(text, past_only=False, today=None):
    """Даты из текста в любом из принятых форматов (см. kb_dates.py).
    past_only отсекает будущие: в журнале и в наборе вопросов встречаются
    сроки и плановые даты, и без фильтра «последняя запись» уезжает в
    будущее — счётчик показывает отрицательные дни."""
    dates, _ = _parse(text, past_only=past_only, today=today, day_first=ORDER)
    return dates


def dates_or_unknown(text, today=None):
    """(последняя прошедшая дата, было ли нераспознанное).

    Различие несущее: «дат нет» и «даты есть, но формат не распознан» —
    разные утверждения, и второе не даёт права сказать «ни разу»."""
    return _last(text, today=today, day_first=ORDER)


def collect_all(root):
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in
                       {"node_modules", "__pycache__", "venv", ".venv"}]
        out.extend(os.path.join(dirpath, f) for f in filenames if not f.startswith("."))
    return out


def read(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


UPDATED = re.compile(r"^[ \t>*-]*(?:обновлено|updated|обновлён|обновлен)[ \t]*:[ \t]*(.+)$",
                     re.IGNORECASE | re.MULTILINE)


def freshness_of(text):
    """Строка «Обновлено», а не максимум дат в шапке.

    Контрпример внешней критики: `Обновлено: 2020-01-01` плюс посторонняя
    свежая дата рядом — и вход объявлялся обновлённым сегодня. Максимум
    по шапке отвечает на вопрос «какая дата тут самая свежая», а нужен
    ответ «за какой срок отвечает автор»."""
    m = UPDATED.search(text)
    return m.group(1) if m else None


def head_of(text, extra=5, cap=25):
    """Шапка входа: frontmatter целиком плюс несколько строк после него.

    Раньше брались первые пять строк — и проект, у которого frontmatter
    длиннее пяти строк, получал «вход без строки „Обновлено“» при
    заполненной дате. Ложная тревога того же рода, что и остальные здесь:
    инструмент судил не о базе, а о своей мерке."""
    lines = text.splitlines()
    end = 0
    if lines and lines[0].strip() == "---":
        for i, ln in enumerate(lines[1:], start=1):
            if ln.strip() in ("---", "..."):
                end = i + 1
                break
    return "\n".join(lines[:min(end + extra, cap)] if end else lines[:extra])


def section(text, *titles):
    """Раздел файла — через общий парсер, различающий уровни заголовков.

    Своя реализация обрывала раздел на **любом** следующем заголовке, в том
    числе вложенном: после «## ЧЕГО ЖДЁМ» строка «### Внешнее» обнуляла
    захват, и все ожидания под подзаголовками исчезали до анализа — молча,
    без единой строки в отчёте. Найдено внешним аудитом 08.08 и
    воспроизведено на фикстуре. Правильное правило «до следующего заголовка
    того же или высшего уровня» уже жило рядом, в kb_paths.section, и просто
    не использовалось здесь.
    """
    got = kb_paths.section(text, list(titles))
    return got or ""


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    root = sys.argv[1]
    if not os.path.isdir(root):
        print(f"нет такой папки: {root}")
        return 2

    today = datetime.date.today()
    due = []
    ok = []

    # конвенция дат определяется один раз по всей базе
    global ORDER
    ORDER = infer_order(read(f) for f in collect_all(root)[:400]
                        if os.path.splitext(f)[1].lower() in {".md", ".txt", ".yml", ".yaml"})

    # 1. Вход
    #
    # Поиск общий с kb_check.py (kb_paths.py) и различает четыре исхода:
    # файл, раздел внутри правил, объявленный не-файл и «не найден».
    # Раньше искались два имени в корне, и проект, ведущий вход в подпапке
    # или разделом, попадал в «в порядке» — то есть отсутствие проверки
    # печаталось как её прохождение.
    entry = kb_paths.locate(root, "entry")
    if entry.found:
        where = entry.where(root)
        raw_entry = entry.text()
        stamp = freshness_of(raw_entry)
        head = stamp if stamp is not None else head_of(raw_entry)
        ds, head_unknown = _parse(head, past_only=True, today=today, day_first=ORDER)
        if ds:
            age = (today - max(ds)).days
            line = f"вход ({where}) обновлён {age} дн. назад"
            (due if age > STALE_ENTRY_DAYS else ok).append(
                line + (" — снимок протух, обнови" if age > STALE_ENTRY_DAYS else "")
            )
        elif head_unknown:
            ok.append(f"вход ({where}): дата есть, но формат не распознан")
        else:
            due.append(f"вход ({where}) без строки «Обновлено» — не видно, протух ли")
    elif entry.declared:
        due.append(f"вход объявлен вычисляемым — «{entry.declared}», но его свежесть "
                   f"НЕ ПРОВЕРЕНА: kb_due.py не получил датированного результата. "
                   f"Вычисляемая форма допустима, зелёный исход без выполнения — нет")
    else:
        due.append("вход не найден, и в правилах не объявлен — а значит не проверены "
                   "ни свежесть, ни объём. " + kb_paths.how_to_declare("entry"))

    # 1а. Канал правок новее входа — вход считается устаревшим.
    #
    # Наблюдение с проекта: владение входом принадлежало одной линии,
    # вторая линия отправила внешний пакет, обновила профильный узел и
    # положила предложение в канал правок — как и велено. Вход несколько
    # часов утверждал, что ничего не отправлено. Строка «Обновлено»
    # проблему не показывала: событие и старый снимок пришлись на одну
    # календарную дату.
    #
    # Правило «прочитай ещё и канал правок» здесь не годится: оно провалит
    # тот же тест цены. Признак вычисляется из файлов, которые контракт
    # и так велит вести.
    #
    # Два захода отброшены на живых базах до выпуска. Сравнение времени
    # правки файлов загорелось во всех шести сразу: канал append-only, его
    # трогают чаще входа, это норма. Счёт всех неразобранных записей — тоже
    # шум: в одной базе их 35, тревога горела бы каждый день.
    # Значимо не любое неразобранное, а неразобранное **про сам вход** — именно так выглядел
    # случай: «предложение обновить NOW» лежало в канале, а вход утверждал
    # обратное. Правило про то, чего в файлах нет, машина выводить не должна:
    # проект без отметок о разборе получает не тревогу, а объяснение.
    corrections = kb_paths.locate(root, "corrections")
    # Раньше весь разбор канала висел на одном условии, а всех прочих
    # исходов не существовало вовсе: битый объявленный путь и полное
    # отсутствие канала не давали ни одной строки. Молчание о непроверенном
    # неотличимо от проверенного — это тот же fail-open, только в форме
    # пропущенной ветки. Внешний аудит 08.08.
    if corrections.broken:
        due.append(f"канал правок объявлен по адресу «{corrections.broken}», и по этому "
                   f"адресу его нет — канал НЕ ПРОВЕРЕН, а он обязателен по контракту")
    elif kb_paths.declared_absent(corrections.declared):
        due.append(f"канал правок объявлен отсутствующим («{corrections.declared}») — "
                   f"но это единственная конструкция контракта, которая делает "
                   f"правильное действие дешевле неправильного")
    elif not corrections.found:
        due.append("канала правок нет — плохие новости писать некуда, и они не будут "
                   "написаны. " + kb_paths.how_to_declare("corrections"))
    elif not entry.found:
        ok.append(f"канал правок ({corrections.where(root)}) есть, но разобранность "
                  f"относительно входа не считалась: вход не найден")
    if corrections.found and entry.found:
        where_c = corrections.where(root)
        # Запись канала правок многострочна: первая строка плюс продолжения
        # до следующей записи или заголовка. Разбор построчно искал отметку
        # закрытия только в первой строке, marked всегда выходил False, и
        # ветка «неразобранное про вход» была недостижима в принципе — то
        # есть проверка, написанная против fail-open, сама была fail-open.
        # Отдельный пункт «✔ закрыто …» сразу под записью закрывает её, а не
        # становится новой записью: иначе он и не помечал исходную, и раздувал
        # знаменатель (бухгалтерский проект 25.09: 31 отметка, счётчик 4 из 175).
        lines, cur, orphan_marks = [], None, 0
        for ln in corrections.text().splitlines():
            if is_closure_item(ln):
                if cur is not None:
                    cur.append(ln)
                else:
                    orphan_marks += 1
            elif ln.lstrip().startswith(("- ", "* ")):
                if cur is not None:
                    lines.append("\n".join(cur))
                cur = [ln]
            elif ln.startswith("#"):
                if cur is not None:
                    lines.append("\n".join(cur))
                cur = None
            elif cur is not None:
                cur.append(ln)
        if cur is not None:
            lines.append("\n".join(cur))
        # Отметка закрытия — не «есть или нет», а доля. Прежний код различал
        # только два состояния: ноль отметок — «не отслеживается», хоть одна —
        # считать все непомеченные неразобранными. Реальная база живёт между:
        # на медицинском архиве 239 записей и 59 отметок, 25%. Проставить
        # отметку — та же дешёвая-дорогая пара, что и внесение факта в канон,
        # и её пропускают. Из-за этого счётчик горел неделю не падая, а
        # шаблон отчёта сам называет постоянно горящий сигнал классом дефекта.
        # Порог взят с потолка: половина. Ниже — справка, выше — тревога.
        DOLYA_OTMETOK = 0.5
        zakryto = [ln for ln in lines if correction_status(ln) == "closed" or correction_entry_synced(ln)]
        dolya = (len(zakryto) / len(lines)) if lines else 0.0
        entry_name = os.path.basename(entry.path) if entry.path else ""
        about_entry = re.compile(
            (re.escape(entry_name) + r"|" if entry_name else "") + r"\bвход\b|\bNOW\b|\bSTATUS\b",
            re.IGNORECASE)
        pending = [ln for ln in lines if correction_status(ln) != "closed"
                   and not correction_entry_synced(ln) and about_entry.search(ln)]
        explicitly_open = [ln for ln in pending if correction_status(ln) == "open"]
        if not lines:
            ok.append(f"канал правок ({where_c}) пуст")
        elif dolya < DOLYA_OTMETOK and not explicitly_open:
            skolko = ("ни одной" if not zakryto
                      else f"{len(zakryto)} из {len(lines)} ({dolya:.0%})")
            ok.append(f"UNKNOWN: канал правок ({where_c}): {len(lines)} записей, отметку о разборе "
                      f"несут {skolko} — разобранность отсюда не видна, и записей про вход "
                      f"({len(pending)}) я по этой причине в находки не выношу: непомеченное "
                      f"здесь не значит неразобранное. Помечай применённое "
                      f"(«✔ закрыто <дата>» в той же записи или отдельным пунктом сразу "
                      f"под ней — это дописывание, а не правка), "
                      f"и проверка начнёт различать")
        elif pending:
            dts = [d for ln in pending for d in dates_in(ln, past_only=True, today=today)]
            when = f", самая свежая {max(dts)}" if dts else ""
            due.append(
                f"в канале правок ({where_c}) неразобранных записей про сам вход: "
                f"{len(pending)}{when}. Вход считается устаревшим, пока они не применены: "
                f"подтверждённое событие могло дойти до канала и не дойти до входа")
        else:
            ok.append(f"канал правок ({where_c}): записей про вход, ждущих применения, нет")
        if orphan_marks:
            ok.append(f"канал правок ({where_c}): пунктов «✔ …» без записи над ними — "
                      f"{orphan_marks}; они ни к чему не привязаны и не засчитаны")

    # 2. Ожидания, которые ждут слишком долго.
    #
    # Здесь была встроенная вечная ложная тревога, и нашёл её внешний
    # критик, а не эксплуатация. Колонка входа называется «с какого числа»
    # — это дата НАЧАЛА ожидания, по определению прошедшая. Скрипт считал
    # всякую прошедшую дату просрочкой, и правильно заполненный по
    # собственному шаблону вход давал «ожиданий с прошедшей датой: N»
    # с первого дня. Владельцу это сообщалось как находка о его проекте.
    #
    # Прошедшая дата начала — не событие. Событие — что ждём слишком долго.
    WAITING_DAYS = 21
    if entry.found:
        wait = section(entry.text(), "ЧЕГО ЖДЁМ", "ЖДЁМ", "WAITING")
        # Счёт по строкам таблицы, а не по датам: в одной строке ожидания
        # легально стоят две даты (с какого числа и что делать, если не будет),
        # и подсчёт дат давал двойной результат — контрпример внешней критики.
        # Заголовок таблицы — строка перед разделителем |---|, как бы ни
        # назывались колонки; раньше его узнавали только по «с какого числа»
        # (сервер, 26.09.2026: «| Вопрос | Кто / когда |» считался ожиданием).
        wlines = wait.splitlines()
        # Разделитель — строка с «---»; пустая строка таблицы «|  |  |» им не является.
        header = {i - 1 for i, ln in enumerate(wlines)
                  if ln.lstrip().startswith("|") and re.match(r"^[\s|:]*-{3,}[\s|:-]*$", ln)
                  and i > 0}
        rows = [ln for i, ln in enumerate(wlines)
                if ln.lstrip().startswith("|") and not re.match(r"^[\s|:-]+$", ln)
                and i not in header and "с какого числа" not in ln.lower()]

        def row_start(ln):
            got = dates_in(ln, past_only=True, today=today)
            if got:
                return min(got)
            # «с 07.07» без года: ближайшая прошедшая такая дата. Только после
            # «с/since/from/от»: «релиз 7.3», «звонок в 12.05» — не даты начала.
            found = []
            for d, m in re.findall(r"(?:\bс|\bот|\bsince|\bfrom)\s+(\d{1,2})\.(\d{1,2})(?![\d.]|\.\d)",
                                   ln, re.IGNORECASE):
                # Ближайшая прошедшая такая дата; 29.02 ищется до високосного года.
                for year in range(today.year, today.year - 5, -1):
                    try:
                        cand = datetime.date(year, int(m), int(d))
                    except ValueError:
                        continue
                    if cand <= today:
                        found.append(cand)
                        break
            return min(found) if found else None
        per_row = [d for d in (row_start(ln) for ln in rows) if d]
        started = per_row if rows else dates_in(wait, past_only=True, today=today)
        undated = len(rows) - len(per_row) if rows else 0
        if undated:
            # Строка без даты молча выпадала из счёта (аудит 26.09: 10 строк в одном проекте, 4 из 5 в другом).
            ok.append(f"ожиданий без даты начала: {undated} — их возраст не считается (UNKNOWN); "
                      f"впиши «с какого числа»")
        if started:
            longest = min(started)
            age = (today - longest).days
            if age > WAITING_DAYS:
                due.append(f"ожиданий: {len(started)}, самое давнее ждём с {longest} — "
                           f"{age} дн. Это не просрочка, а возраст: спроси ещё раз или "
                           f"закрой ожидание, если оно уже неактуально")
            else:
                ok.append(f"ожиданий: {len(started)}, самое давнее ждём {age} дн.")

    # 3. Журнал. Может вестись отдельным файлом или разделом внутри правил
    # проекта — справочник сам предлагает второе, а скрипт знал только первое
    # и рапортовал «журнала нет» о журнале с семью записями.
    journal = kb_paths.locate(root, "journal")
    if journal.found:
        where = journal.where(root)
        last, unknown = dates_or_unknown(journal.text(), today=today)
        ds = [last] if last else []
        if ds:
            age = (today - max(ds)).days
            line = f"журнал ({where}) — последняя запись {age} дн. назад"
            (due if age > REVIEW_DAYS else ok).append(
                line + (" — пора разбирать" if age > REVIEW_DAYS else "")
            )
        elif unknown:
            ok.append("журнал: даты есть, но формат не распознан — судить о давности не берусь")
        else:
            ok.append(f"журнал ({where}) пуст — это «не наблюдали», а не «не работает»")

        # Состав, а не только свежесть. Журнал двухколоночный по устройству,
        # но имя файла несёт только одну половину — «сломалось». Проект,
        # переносящий журнал разделом внутрь документа, переносит смысл
        # имени, а не текст шапки: наблюдение с базы, где неделю копились
        # восемь записей, все одного класса, и не заметили ни три сессии,
        # ни этот скрипт — он смотрел давность и не смотрел состав.
        #
        # Цена односторонности не косметическая: разбор, видящий только
        # левую колонку, получает картину «правила дороги и всё ломается»
        # и голосует за резку. Пустая «сработало» читается как
        # «не наблюдали», а не как «не работает», — но только если видно,
        # что колонка вообще есть.
        jtext = journal.text()
        broke = re.search(r"СЛОМАЛ|не сработал|ложная тревог", jtext, re.IGNORECASE)
        worked = re.search(r"СРАБОТАЛ|поймал|предотврат", jtext, re.IGNORECASE)
        if jtext.strip() and bool(broke) != bool(worked):
            odna = "«сломалось»" if broke else "«сработало»"
            vtoraya = "«сработало»" if broke else "«сломалось»"
            due.append(f"журнал ({where}) ведётся одной колонкой — только {odna}. "
                       f"Вторая, {vtoraya}, обязательна: работающее правило следов не "
                       f"оставляет, и разбор по одной колонке систематически голосует "
                       f"за резку правил. Перенося журнал в раздел, переноси оба "
                       f"заголовка, а не название")
    elif kb_paths.declared_absent(journal.declared):
        ok.append(f"журнала нет, и это объявленное отступление: «{journal.declared}»")
    elif journal.declared:
        # Было в «в порядке»: объявление указывает в пустоту, а раздел зелёный.
        # Опечатка в пути тихо отключала разбор журнала. Тот же класс, что
        # объявленный несуществующий вход, который мы уже чинили, — здесь
        # остался незамеченным. Внешний аудит 08.08, воспроизведено.
        due.append(f"журнал объявлен по адресу «{journal.declared}», и по этому адресу "
                   f"его нет — значит журнал НЕ ПРОВЕРЕН. Поправь путь или объяви "
                   f"отсутствие явно")
    else:
        due.append("журнала эксплуатации нет — разбирать будет нечего, и повтор "
                   "проблемы никто не заметит. " + kb_paths.how_to_declare("journal"))

    # 4. Контрольные вопросы
    # Явное утверждение файла весомее даты, найденной где-то рядом:
    # «прогонов не было» плюс дата ответа в таблице давали «последний прогон
    # 0 дн. назад» — контрпример внешней критики. Файл прямо сказал, что
    # прогона не было; выводить обратное из соседней даты нельзя.
    NEVER_RUN = re.compile(r"прогон\w*\s+(?:ещё\s+|еще\s+)?не\s+(?:было|провод|дела|запуска)|"
                           r"ни\s+разу\s+не\s+прогон|прогон(?:ов|а)?\s+нет|not\s+run\s+yet",
                           re.IGNORECASE)
    RUN_ROW = re.compile(r"^\s*(?:\|\s*|[-*]\s+)?(?:\*\*)?\d{1,4}[-./]\d{1,2}[-./]\d{1,4}")
    # Строка прогона называет результат; план, перенос и «не выполнен» прогоном не считаются
    # (независимое чтение 18.11.2026).
    RUN_DONE = re.compile(r"(?i)\d+\s*(?:из|/|of)\s*\d+|\b(?:PASS|FAIL|PARTIAL|OK)\b|верн|частичн|ошиб|"
                          r"экзамен|exam|run id|прогон")
    RUN_NOT_DONE = re.compile(r"(?i)запланир|планиру|не\s+выполн|не\s+состоял|не\s+провод|отмен[её]н|перенес[её]н|"
                              r"\b(?:planned|pending|cancel\w*|skipped|postponed)\b")
    questions = kb_paths.locate(root, "questions")
    # Дата прогона берётся из журнала прогонов, а не откуда попало в файле.
    # Контрпример: заголовок колонки «Верный ответ (на 2026-08-02)» —
    # это дата эталона, и она засчитывалась как дата прогона. Эталон
    # редактируют чаще, чем прогоняют, и чем активнее с файлом работают,
    # тем надёжнее он выглядит проверенным.
    if questions.found:
        run_log = kb_paths.section(questions.text(),
                                   ("ЖУРНАЛ ПРОГОНОВ", "ПРОГОНЫ", "ЖУРНАЛ"))
        q_text = run_log if run_log is not None else None
    else:
        q_text = None
    never = bool(questions.found and NEVER_RUN.search(q_text if q_text is not None else questions.text()))
    if never and q_text is not None:
        # 8.4.1 (лаборатория 06.11.2026): строка «дата — прогона не было» остаётся в журнале историей,
        # и после первого прогона находка горела дальше. Строка прогона — строка журнала, которая
        # начинается с даты и сама не говорит «не было»; дата где-то рядом прогоном не считается.
        ran = [ln for ln in q_text.splitlines()
               if not NEVER_RUN.search(ln) and RUN_ROW.match(ln) and RUN_DONE.search(ln)
               and not RUN_NOT_DONE.search(ln) and dates_in(ln, past_only=True, today=today)]
        if ran:
            never, q_text = False, "\n".join(ran)
    if never:
        due.append(f"контрольные вопросы ({questions.where(root)}): файл прямо говорит, "
                   f"что прогонов не было — база приёмочной проверки не проходила")
    elif questions.found:
        where = questions.where(root)
        if q_text is None:
            due.append(f"контрольные вопросы ({where}): журнала прогонов нет — "
                       f"когда проверяли базу, отсюда не видно. Заведи раздел "
                       f"«Журнал прогонов» и пиши дату каждого прогона")
            q_text = ""
        last, unknown = dates_or_unknown(q_text, today=today)
        ds = [last] if last else []
        if ds:
            age = (today - max(ds)).days
            line = f"контрольные вопросы ({where}) — последний прогон {age} дн. назад"
            (due if age > REVIEW_DAYS else ok).append(
                line + (" — пора прогнать с чистого контекста" if age > REVIEW_DAYS else "")
            )
        elif unknown:
            ok.append("контрольные вопросы: даты есть, но формат не распознан — "
                      "о давности прогона не сужу")
        else:
            due.append("контрольные вопросы ни разу не прогонялись — база не проверена ни разу")
    elif kb_paths.declared_absent(questions.declared):
        due.append(f"контрольных вопросов нет: «{questions.declared}». Это объявлено, "
                   f"но обязательная приёмочная проверка от объявления не появляется")
    else:
        due.append("контрольных вопросов нет — приёмочной проверки у базы нет. "
                   + kb_paths.how_to_declare("questions"))

    # 5. Git: незакоммиченное и незапушенное
    # Репозиторий ищется вверх по дереву: база может лежать подпапкой
    # внутри репозитория, и «git-репозитория нет» было ложью — контрпример
    # внешней критики, воспроизведённый на каталоге самого скилла.
    def find_git(start):
        cur = os.path.abspath(start)
        while True:
            marker = os.path.join(cur, ".git")
            # В обычном checkout .git — каталог, в linked worktree — файл
            # с адресом административного каталога. Оба являются Git-корнем.
            if os.path.isdir(marker) or os.path.isfile(marker):
                return cur
            parent = os.path.dirname(cur)
            if parent == cur:
                return None
            cur = parent

    git_root = find_git(root)
    if git_root:
        # Прежняя обёртка отдавала "" и при исключении, и при ненулевом коде,
        # и это было неотличимо от честного пустого stdout. Дальше пустые
        # dirty и ahead складывались в строку «дерево чистое» под заголовком
        # «в порядке». Внешний аудит 08.08 воспроизвёл: git, всегда выходящий
        # с кодом 2 и молчащий, давал «git: дерево чистое». Полный путь от
        # невыполненной проверки к уверенно неверному утверждению — то есть
        # нарушение приёмочной метрики самим инструментом.
        # Теперь неудача возвращает None, и None нигде не читается как «пусто».
        git_sboi = []

        def git(*args):
            try:
                r = subprocess.run(["git", "-C", git_root, *args], capture_output=True,
                                   text=True, timeout=15)
            except Exception as e:
                git_sboi.append(f"{args[0]}: {e}")
                return None
            if r.returncode != 0:
                prichina = (r.stderr.strip().splitlines() or [f"код {r.returncode}"])[0]
                git_sboi.append(f"{args[0]}: {prichina}")
                return None
            return r.stdout.strip()
        status_raw = git("status", "--porcelain")
        if status_raw is None:
            due.append("git не ответил — состояние репозитория НЕ ПРОВЕРЕНО, "
                       "и это не то же самое, что «чисто»: " + "; ".join(git_sboi[:2]))
            dirty = None
        else:
            dirty = [l for l in status_raw.splitlines() if l.strip()]
            if dirty:
                due.append(f"незакоммиченных изменений: {len(dirty)} — точка возврата не полна")

        # Брошенный lock останавливает следующий коммит любой сессии и сам
        # не исчезает (бухгалтерский проект 18.09.2026: index.lock и HEAD.lock, два
        # упавших коммита). Свежий lock — нормальная работа git, старый — нет.
        git_dir = git("rev-parse", "--absolute-git-dir")
        if git_dir:
            stale = []
            now_ts = datetime.datetime.now().timestamp()
            for sub, dirs, files in os.walk(git_dir):
                # Внешний аудит 03.10.2026: отсечь спуск, а не только обработку.
                if sub == git_dir:
                    dirs[:] = [d for d in dirs if d in ("refs", "logs")]
                rel_sub = os.path.relpath(sub, git_dir)
                if rel_sub != "." and not rel_sub.split(os.sep)[0] in ("refs", "logs"):
                    dirs[:] = []
                    continue
                for f in files:
                    if f.endswith(".lock"):
                        path = os.path.join(sub, f)
                        try:
                            age = (now_ts - os.path.getmtime(path)) / 60
                        except OSError:
                            continue
                        if age >= STALE_LOCK_MINUTES:
                            stale.append(f"{os.path.relpath(path, git_dir)} ({age:.0f} мин)")
            if stale:
                due.append(f"в git-каталоге висят lock-файлы старше {STALE_LOCK_MINUTES} минут: "
                           f"{', '.join(sorted(stale)[:6])} — прерванная команда или другой "
                           f"писатель в этом checkout; следующий коммит упадёт. Удаляй только "
                           f"убедившись, что живого git-процесса нет")

        if dirty is not None:
            ahead = git("rev-list", "--count", "@{u}..HEAD")
            # Отставание видно только по последнему fetch: kb_due в сеть не ходит.
            # «Всё запушено» при checkout, отставшем на 6 коммитов, прочиталось как
            # «git в порядке», и проверки судили о старом дереве (сервер, 20.09.2026:
            # один checkout делят несколько сессий, origin уезжает во время входа).
            behind = git("rev-list", "--count", "HEAD..@{u}")
            fetched = None
            # FETCH_HEAD у linked worktree свой: спрашиваем git, где он.
            head_file = git("rev-parse", "--git-path", "FETCH_HEAD")
            if head_file:
                if not os.path.isabs(head_file):
                    head_file = os.path.join(git_root, head_file)
                try:
                    fetched = (datetime.datetime.now().timestamp()
                               - os.path.getmtime(head_file)) / 3600
                except OSError:
                    fetched = None
            when = (f"последний fetch {fetched:.0f} ч назад" if fetched is not None
                    else "время fetch неизвестно")
            if ahead is None:
                # Отсутствие upstream — законное состояние, а не сбой; но и
                # «запушено» отсюда не следует. Раньше обе ситуации давали ""
                # и складывались в «дерево чистое».
                ok.append("git: незапушенное не проверено — удалённой ветки не видно "
                          "(upstream не настроен или git не ответил). Незакоммиченного "
                          + ("нет" if not dirty else f"{len(dirty)}"))
            else:
                if ahead.isdigit() and int(ahead) > 0:
                    due.append(f"коммитов не запушено: {ahead} — для второй линии и для завтра "
                               f"этого не существует")
                if behind and behind.isdigit() and int(behind) > 0:
                    due.append(f"checkout отстаёт от origin на {behind} коммитов ({when}) — "
                               f"git pull до работы, иначе проверки судят о старом дереве")
                elif not dirty and ahead == "0":
                    ok.append(f"git: всё закоммичено, неотправленного нет; отставания от origin "
                              f"нет на момент fetch ({when}). Новее этого без fetch НЕ ПРОВЕРЕНО")

        # Commit ancestry identifies refs to inspect; it does not prove that
        # their knowledge is absent after cherry-pick or later canonical edits.
        head = git("symbolic-ref", "--short", "HEAD")
        vetki_raw = git("for-each-ref", "--format=%(refname:short)", "refs/heads/")
        if head is None or vetki_raw is None:
            if status_raw is not None:
                ok.append("git: ветки не проверены — репозиторий не ответил на запрос о них")
        else:
            pusto, rabota, netu = [], [], []
            for b in vetki_raw.splitlines():
                b = b.strip()
                if not b or b == head:
                    continue
                cnt = git("rev-list", "--count", f"{head}..{b}")
                if cnt is None or not cnt.isdigit():
                    netu.append(b)
                elif int(cnt) > 0:
                    rabota.append((b, int(cnt)))
                else:
                    pusto.append((b, 0))
            if rabota:
                def perenos(b):
                    # Патчи ветки уже в каноне — перенесено cherry-pick; версии
                    # всё равно сверяет kb_check, откат в каноне остаётся виден.
                    rest = git("rev-list", "--count", "--right-only", "--cherry-pick",
                               f"{head}...{b}")
                    return f", патчи уже в {head}" if rest == "0" else ""
                spisok = ", ".join(f"{b} ({c}{perenos(b)})" for b, c in rabota[:6])
                due.append(f"веток с коммитами вне истории {head}: {len(rabota)} — {spisok}. "
                           "Это не доказывает отсутствие работы в каноне: проверь "
                           "перенос patches, последующие правки и отмены до нового слияния.")
            if pusto:
                ok.append(f"веток без единого уникального коммита: {len(pusto)} "
                          f"({', '.join(b for b, _ in pusto[:6])}) — работа уже в {head}, "
                          f"сами ветки можно удалять")
            if netu:
                ok.append(f"веток, по которым счёт не получен: {len(netu)} "
                          f"({', '.join(netu[:6])}) — они не проверены, а не пусты")
            if not rabota and not pusto and not netu:
                ok.append(f"веток кроме {head} нет")

        # объём изменений за неделю: время не единственный повод для проверки.
        # После большой сессии база могла обрасти быстрее, чем протухнуть.
        recent = git("log", "--since=7.days", "--pretty=%H")
        changed = git("log", "--since=7.days", "--name-only", "--pretty=format:")
        if recent is None or changed is None:
            ok.append("git: объём изменений за неделю не посчитан — журнал коммитов не отдан")
        else:
            n_commits = len([x for x in recent.splitlines() if x.strip()])
            n_files = len({x.strip() for x in changed.splitlines() if x.strip()})
            if n_files >= 25 or n_commits >= 15:
                due.append(f"за неделю изменено файлов: {n_files} в {n_commits} коммитах — "
                           f"объём большой, прогони проверку целостности (kb_check.py)")
            elif n_files:
                ok.append(f"за неделю изменено файлов: {n_files} в {n_commits} коммитах")
    else:
        due.append("git-репозитория нет — восстановить базу после потери будет нечем, "
                   "и историю правок никто не увидит")

    # 6. Рост базы против базовой линии диагностики
    rules = kb_paths.rules_path(root)
    total = len(collect_all(root))
    if rules:
        rtext = read(rules)
        m = re.search(r"диагностика проведена\s*:\s*(\S+)[^\n]*?файлов\s*:\s*(\d+)", rtext, re.I)
        if m:
            base = int(m.group(2))
            if base and (total >= base * 2 or total - base >= 50):
                due.append(f"база выросла: было {base} файлов на момент диагностики, стало {total} — "
                           f"повтори диагностику (references/adopt-existing.md → diagnosis), могли появиться новые классы")
            else:
                ok.append(f"файлов: {total} (на момент диагностики {base})")
        else:
            ok.append(f"файлов: {total}; базовая линия не записана — после диагностики впиши "
                      f"в правила строку «диагностика проведена: <дата>, файлов: {total}»")
    else:
        due.append("файла правил проекта нет (CLAUDE.md / AGENTS.md) — сессии неоткуда "
                   "узнать соглашения, и объявить отступления тоже негде")

    # 7. По какой версии стандарта живёт проект.
    #
    # Поле kb_standard_version было объявлено способностью — «сравню версию
    # проекта с установленной» — и не имело шага, на котором данные
    # появляются: шаблон предлагал строку, но ничто не говорило её заполнить,
    # и никто не замечал незаполненную. Способность без входных данных не
    # выполняется никогда и сигнала об этом не подаёт. Проверка ниже и есть
    # тот сигнал: незаполненное поле теперь видно.
    skill_version_now = kb_paths.skill_version()
    skill_line_now = kb_paths.skill_contract_line()
    if rules:
        proj_v, proj_raw = kb_paths.project_version(root)
        skill_v = skill_version_now
        if not proj_raw:
            due.append(f"версия проекта не записана — сессия не знает, по какой версии "
                       f"живёт проект, а стандарт меняется. Впиши в «Соответствие» строку "
                       f"«kb_standard_version: {skill_line_now or '<minimum project version>'}»")
        elif not proj_v:
            due.append(f"версия проекта записана словами: «{proj_raw}» — сравнить не с чем. "
                       f"Поставь номер: «kb_standard_version: {skill_line_now or '<номер>'}», "
                       f"описание можно оставить рядом")
        elif skill_v and contract_line(proj_v) and contract_line(skill_v) \
                and contract_line(proj_v) > contract_line(skill_v):
            due.append(f"версия проекта {proj_v} новее установленного скилла {skill_v} — "
                       "скилл на этой машине отстал: обнови его (kb_update.py --public "
                       "--сделать), номер проекта не трогай")
        elif skill_v and contract_line(proj_v) and contract_line(skill_v) \
                and full_key(proj_v) < full_key(skill_v):
            # Номер проекта — номер установленного выпуска (владелец 11.10 и 18.10): проект
            # на 8.2.0 при скилле 8.2.5 отстаёт; патч без дел поднимается `kb_apply.py --bump`.
            apply_command = shlex.join([
                sys.executable,
                os.path.join(os.path.dirname(os.path.realpath(__file__)), "kb_apply.py"),
                os.path.abspath(root),
            ])
            due.append(f"версия проекта {proj_v}, установлен скилл {skill_v}; полный уровень проекта "
                       f"для него — {skill_v}. «Обновись»: "
                       f"запусти `{apply_command}` (он покажет, что менялось "
                       f"между ними и чего это касается здесь), примени применимое и обнови "
                       f"строку; нет дел — он предложит `--bump`, одну правку номера. Без разбора "
                       f"строку не двигай: она говорит, по какой редакции проект собран")
        elif skill_v and skill_line_now:
            ok.append(f"версия проекта: {proj_v} — полный уровень скилла {skill_v}; "
                      "номер проекта менять не нужно")
            try:
                import kb_start
                for line in kb_start.project_actions(root):
                    due.append(f"действие выпуска {skill_v} для проекта: {line}")
            except Exception as exc:
                due.append(f"действия выпуска для проекта НЕ ПРОВЕРЕНЫ ({type(exc).__name__})")
        elif skill_v:
            due.append(f"установлен скилл {skill_v}, но metadata.minimum_project_version отсутствует "
                       "или некорректна — migration state неизвестен")
    if skill_version_now:
        # Печатается всегда, даже когда всё сходится: скилл меняется под
        # сессией молча, и «я читал этот код час назад» — не то же самое,
        # что «этот код сейчас такой». Строка в отчёте, который сессия
        # и так читает первым, стоит одно чтение файла.
        ok.append(f"установлен скилл: {skill_version_now} (сверяй с ним, а не с памятью "
                  f"о прочитанном коде — он обновляется молча)")
        # Редакций три, и они расходятся независимо: загруженная в сессию,
        # установленная на диске, исходная в репозитории скилла. Отсюда
        # видно две; про третью честнее сказать, что её не видно, чем
        # умолчать — умолчание читается как совпадение.
        skill_dir = os.path.dirname(os.path.dirname(
            os.path.realpath(kb_paths.__file__)))
        src = ""
        try:
            src = subprocess.run(["git", "-C", skill_dir, "status", "--porcelain", "."],
                                 capture_output=True, text=True, timeout=15).stdout.strip()
        except Exception:
            pass
        if src:
            due.append(f"исходник скилла правится прямо сейчас: несохранённых файлов "
                       f"{len([l for l in src.splitlines() if l.strip()])}. Установленная копия "
                       f"({skill_version_now}) и репозиторий разошлись — выводы о поведении "
                       f"скриптов делай по установленной")
        # Diagnostics never fetch or pull the tree whose code is executing.
        # Stable updates have one owner, kb_update.py, at a safe service boundary.
        # 7.4.0: вход исполняет hook сессии; без него вход снова держится на памяти
        # сессии — 01.10.2026 так прошли шесть часов работы без роли.
        try:
            import kb_start
            entry_lines = kb_start.install_status()
        except Exception as exc:
            entry_lines = [f"исполняемый вход: НЕ ПРОВЕРЕН ({type(exc).__name__})"]
        start_cmd = os.path.join(os.path.dirname(os.path.realpath(__file__)), "kb_start.py")
        for line in entry_lines:
            if ": INSTALLED" in line:
                ok.append(line)
            else:
                agent = "codex" if " codex " in line else "claude"
                due.append(f"{line.split(' · ')[0]} — новые сессии на этой машине входят по памяти. "
                           f"«Обновись» поставит его сам; вручную — "
                           f"`python3 {start_cmd} install --agent {agent}`")
        ok.append("public freshness здесь НЕ ПРОВЕРЕНА; kb_due read-only. "
                  "Принятый сервисный контур использует kb_update.py --public "
                  "на безопасной границе, без hot reload и поднятия project marker.")
        ok.append("загруженная в сессию редакция отсюда не видна: инструкции не "
                  "перечитываются на лету. Разошлась с установленной — узнать об этом "
                  "нельзя, поэтому опровергая собственное недавнее наблюдение, сначала "
                  "проверь версию")

    # 8. Долги знания: работа, не дошедшая до базы (kb_debts.py). Возраст и
    # формы проверены выше; здесь база сверяется с потоками работы — входящими,
    # ветками и worktree, модулями кода, сроками во входе. Все проверки выше
    # зелёные бывали и при пустой базе там, где шла основная работа
    # (продукт на Odoo и UAD, 26.09.2026).
    try:
        import kb_debts
        lines, clean = kb_debts.summary_lines(kb_debts.debts(root, today=today))
        due.extend(f"долг знания: {line}" for line in lines)
        ok.extend(clean)
        if lines:
            ok.append(f"подробно по долгам: {sys.executable} "
                      f"{os.path.join(os.path.dirname(os.path.realpath(__file__)), 'kb_debts.py')} "
                      f"{os.path.abspath(root)}")
    except Exception as exc:
        due.append(f"долги знания НЕ ПРОВЕРЕНЫ: {exc}")

    if due:
        print("ПОРА:")
        for x in due:
            print(f"  • {x}")
        print()
    if ok:
        print("Сведения и границы проверки:")
        for x in ok:
            print(f"  · {x}")
    if not due:
        print("\nЯвных сигналов просрочки в проверенном охвате нет; UNKNOWN остаётся непроверенным.")
    print("DIAGNOSTIC_REPORT: exit 0 означает сформированный отчёт, не готовность проекта.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
