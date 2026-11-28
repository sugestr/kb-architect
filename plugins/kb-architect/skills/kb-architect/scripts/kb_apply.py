#!/usr/bin/env python3
"""
kb_apply.py — что новая редакция значит для ЭТОЙ базы.

    python3 kb_apply.py <корень базы>
    python3 kb_apply.py <корень базы> --target-version 6.0.1

Скрипт **сам ничего не применяет**: он детерминированно обнаруживает дельту.
Это не делает весь workflow read-only. В action-first задаче «Обнови скилл базы
знаний» вызывающий агент после кода 1 продолжает обратимые локальные изменения по
`references/migration.md`; в явном audit/read-only режиме он только сообщает итог.
Post-results acceptance, secrets/private runtime и push остаются отдельными gates.
Migration unit is the minimum compatible project level (currently 7.0.0);
a future patch does not reopen a project already accepted there.

Код 1 означает `NEEDS_APPLICATION` либо `APPLICATION_UNPROVEN`: проект отстаёт
по минимальному уровню или его 6.0+ marker не подтверждён короткой финальной квитанцией.
Patch history не превращается в project ledger.

Зачем отдельная команда. `kb_due.py` умеет сказать «проект записан на 4.0,
установлен 4.5 — посмотри таблицу выпусков». Это верно и бесполезно:
таблица выпусков — семьдесят килобайт, и владелец не должен её читать,
чтобы узнать, касается ли его хоть одна строка. Здесь строки между двумя
редакциями достаются сами, и рядом с каждой — признак: есть ли в этой
базе то, чего она касается.

Признаки грубые и помечены как грубые. Они отвечают «возможно, касается»,
а не «касается»; ошибка в сторону лишнего внимания здесь дешевле, чем
пропуск. Точный ответ даёт прогон проверок после применения.
"""

import argparse
import datetime
import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kb_paths

ROW = re.compile(r"^\|\s*(\d+(?:\.\d+)+)\s*\|\s*(.+?)\s*\|\s*[^|]*\|\s*$", re.MULTILINE)
# Метка «что обязан сделать проект». Ставится только у выпусков, менявших
# обязанности проекта.
ACT = re.compile(r"⟦Д:\s*(.+?)⟧", re.DOTALL)
# Метка новой опциональной возможности. Она не становится обязанностью оттого,
# что приехала со скиллом, но должна быть видна владельцу: 4.19 добавил работу
# Claude + Codex, а старый kb_apply.py напечатал «дел нет», поэтому ни один
# проект не узнал о способности. Молчание смешало «действий нет» и «решение не
# принято» — тот же fail-open, ради которого существует весь скрипт.
CHOICE = re.compile(r"⟦В:\s*(.+?)⟧", re.DOTALL)
# A release series may advance without changing the project contract.  New
# decoupled releases record the mapping explicitly; older rows keep the
# historical major.minor fallback.
LINE = re.compile(r"⟦LINE:\s*(\d+(?:\.\d+)+)\s*⟧")
MIN_PROJECT = re.compile(r"⟦MIN_PROJECT:\s*(\d+(?:\.\d+)+)\s*⟧")
APPLICATION_RECEIPT = "KB_RELEASE_APPLICATION.json"
# Внешний аудит 03.10.2026: неиспользуемая RECEIPT_REQUIRED_FROM удалена.
APPLICATION_DECISIONS = {
    "applied", "deferred", "declined", "not-applicable", "tool-inherited",
}
VERSION_MARKER = re.compile(
    r"^[ \t]*(?:[-*>+][ \t]*)?[`*_\"']{0,2}[ \t]*"
    r"kb_standard_version[`*_\"']{0,2}[ \t]*:[ \t]*([^\n]+)$",
    re.IGNORECASE | re.MULTILINE,
)


def ver_key(v):
    return tuple(int(x) for x in v.split("."))


def contract_line(v):
    """Return the minimum project level; patch builds do not create migrations."""
    parts = ver_key(v)
    if len(parts) < 2:
        raise ValueError(v)
    # From 6.3 onward the public vocabulary uses a full minimum project
    # version. Missing patch means .0; release patches never reopen migration.
    if parts[:2] >= (6, 3):
        return parts[:2] + (0,)
    return parts[:2]


def line_text(v):
    return ".".join(str(part) for part in contract_line(v))


def releases_between(low, high):
    """Строки таблицы выпусков в (low, high] — по возрастанию."""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     os.pardir, "references", "releases.md")
    rows = []
    for v, text in ROW.findall(kb_paths.read(p)):
        try:
            if ver_key(low) < ver_key(v) <= ver_key(high):
                rows.append((v, text))
        except ValueError:
            continue
    return sorted(rows, key=lambda r: ver_key(r[0]))


TAG_ROW = re.compile(r"^\|\s*(\d+(?:\.\d+)+)\s*\|.*\|\s*([^|]*?)\s*\|\s*$", re.MULTILINE)


def RELEASE_TAGS(low, high):
    """(версия, краткие метки третьей колонки) выпусков в (low, high]."""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     os.pardir, "references", "releases.md")
    out = []
    for v, tag in TAG_ROW.findall(kb_paths.read(p)):
        try:
            if ver_key(low) < ver_key(v) <= ver_key(high):
                out.append((v, tag))
        except ValueError:
            continue
    return sorted(out, key=lambda r: ver_key(r[0]))


def release_contract_line(version):
    """Return the minimum project level carried by one release."""
    for current, text in releases_between("0", version):
        if current != version:
            continue
        match = MIN_PROJECT.search(text) or LINE.search(text)
        return contract_line(match.group(1)) if match else contract_line(version)
    return contract_line(version)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def git(root, *args, binary=False):
    return subprocess.run(
        ["git", "-C", root, *args], capture_output=True,
        text=not binary, timeout=30)


def marker_from_bytes(data):
    match = VERSION_MARKER.search(data.decode("utf-8", errors="replace"))
    if not match:
        return None
    return match.group(1).strip().strip("`*_ ").strip()


def source_bytes_at_commit(root, commit, source):
    """Read the runtime source at a commit, following safe in-repo symlinks.

    Git stores a symlink as a blob containing its target.  A migration records
    the file through which the marker was actually read, so a recommended
    ``AGENTS.md -> CLAUDE.md`` canon must be verified against the target bytes,
    not against the link text.  Resolution remains inside the same commit and
    project root; absolute, escaping, looping and over-deep links fail closed.
    """
    current = source.replace("\\", "/")
    seen = set()
    for _ in range(16):
        if current in seen:
            return None, "version_source symlink loop"
        seen.add(current)
        listing = git(root, "ls-tree", "-z", commit, "--", current, binary=True)
        if listing.returncode or not listing.stdout:
            return None, "version_source is absent at source commit"
        record = listing.stdout.split(b"\0", 1)[0]
        header, separator, _name = record.partition(b"\t")
        fields = header.split()
        if not separator or len(fields) < 3:
            return None, "version_source tree record is unreadable"
        shown = git(root, "show", f"{commit}:{current}", binary=True)
        if shown.returncode:
            return None, "version_source is absent at source commit"
        if fields[0] != b"120000":
            return shown.stdout, None
        try:
            target = shown.stdout.decode("utf-8")
        except UnicodeDecodeError:
            return None, "version_source symlink target is not UTF-8"
        if not target or posixpath.isabs(target):
            return None, "version_source symlink leaves project root"
        current = posixpath.normpath(posixpath.join(posixpath.dirname(current), target))
        if current == ".." or current.startswith("../"):
            return None, "version_source symlink leaves project root"
    return None, "version_source symlink chain is too deep"


def marker_line_at_commit(root, commit, source):
    """Return the contract line visible through ``source`` at one commit."""
    data, error = source_bytes_at_commit(root, commit, source)
    if error:
        return None
    marker = marker_from_bytes(data)
    if not marker:
        return None
    try:
        return line_text(marker)
    except (AttributeError, ValueError):
        return None


def actual_transition_parent(root, source_commit, source, from_version, to_version, marker):
    """Find the actual parent on which the current project-version candidate was based.

    A session-start commit may remain an ancestor after another writer advances the
    branch.  That makes it useful provenance but no longer the exact pre-change
    rollback promised by the compact receipt.  Check the uncommitted candidate first,
    then the first-parent history after the recorded source.
    """
    head_run = git(root, "rev-parse", "HEAD")
    if head_run.returncode:
        return None, "cannot resolve candidate HEAD"
    head = head_run.stdout.strip()
    head_line = marker_line_at_commit(root, head, source)
    expected_from = line_text(from_version) if from_version is not None else None
    expected_to = line_text(to_version)
    try:
        current_line = line_text(marker)
    except (AttributeError, ValueError):
        return None, "current marker is not a project version"

    # Before commit, HEAD itself is the only honest candidate parent.
    if head_line != current_line:
        if head_line == expected_from and current_line == expected_to:
            return head, None
        return None, "working-tree marker is not based on the declared from_version"

    if expected_from is None:
        # Новый проект рождается с маркером: состояния «до» нет. Переход — коммит, где
        # маркер появился впервые (обычно первый коммит репозитория); он и есть
        # source.commit (02.10.2026: kb_init пишет from_version null, а поиск ждал
        # перехода после source и не находил его).
        parent = git(root, "rev-parse", "--verify", "--quiet", f"{source_commit}^1")
        before = (marker_line_at_commit(root, parent.stdout.strip(), source)
                  if parent.returncode == 0 else None)
        if marker_line_at_commit(root, source_commit, source) == expected_to and before is None:
            return source_commit, None

    history = git(root, "rev-list", "--first-parent", "--reverse",
                  f"{source_commit}..HEAD")
    if history.returncode:
        return None, "cannot inspect project-version transition history"
    for candidate in history.stdout.splitlines():
        parent_run = git(root, "rev-parse", f"{candidate}^1")
        if parent_run.returncode:
            continue
        parent = parent_run.stdout.strip()
        before = marker_line_at_commit(root, parent, source)
        after = marker_line_at_commit(root, candidate, source)
        if before == expected_from and after == expected_to:
            return parent, None
    return None, "cannot locate the declared project-version transition after source commit"


def _evidence_errors(root, value, label):
    if not isinstance(value, list) or not value:
        return [f"{label} has no evidence"]
    errors = []
    for index, item in enumerate(value):
        item_label = f"{label}.evidence[{index}]"
        if not isinstance(item, str) or not item.strip():
            errors.append(f"{item_label} is not a project-relative path")
            continue
        normalized = item.replace("\\", "/")
        if os.path.isabs(item) or ".." in normalized.split("/"):
            errors.append(f"{item_label} leaves project root")
            continue
        path = os.path.join(root, item)
        if not os.path.isfile(path):
            errors.append(f"{item_label} is missing")
        elif git(root, "ls-files", "--error-unmatch", item).returncode:
            errors.append(f"{item_label} is not Git-tracked")
    return errors


def first_marker_commit(root, locator):
    """Первый коммит, в котором через locator виден номер проекта: переход нового проекта
    (from_version null). 8.3.3: kb_init пишет квитанцию до первого коммита с пустым source.commit."""
    run = git(root, "log", "--reverse", "--format=%H", "-S", "kb_standard_version", "--", locator)
    if run.returncode or not run.stdout.strip():
        return None
    return run.stdout.split()[0]


def application_receipt_errors(root, marker):
    """Prove that a v6+ marker came from a complete, reviewable migration.

    The receipt does not decide project duties.  It makes the already-made
    decisions, immutable source snapshot and post-results owner acceptance
    mechanically visible so changing the marker cannot erase its own preconditions.
    """
    path = os.path.join(root, APPLICATION_RECEIPT)
    if not os.path.isfile(path):
        return [f"missing {APPLICATION_RECEIPT}"]
    tracked = git(root, "ls-files", "--error-unmatch", APPLICATION_RECEIPT)
    if tracked.returncode:
        return [f"{APPLICATION_RECEIPT} is not Git-tracked"]
    try:
        data = json.loads(kb_paths.read(path))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{APPLICATION_RECEIPT} is unreadable: {exc}"]
    schema = data.get("schema")
    if schema in {2, 3}:
        application = data.get("application")
        if not isinstance(application, dict):
            return [f"{APPLICATION_RECEIPT} schema {schema} requires one application object"]
        errors = []
        # Schema 3 uses the one-version vocabulary. Schema 2 remains readable
        # so an already accepted project is not forced through a cosmetic migration.
        from_key, to_key = (("from_version", "to_version") if schema == 3
                            else ("from_line", "to_line"))
        from_version = application.get(from_key)
        to_version = application.get(to_key)
        if application.get("status") != "finalized" or not application.get("finalized_at"):
            errors.append("compact application is not finalized")
        try:
            if line_text(marker) != line_text(to_version):
                errors.append(f"compact application {to_key} does not match project version")
            if from_version is not None:
                contract_line(from_version)
        except (AttributeError, ValueError):
            errors.append(f"compact application has invalid {from_key}/{to_key}")
        source = application.get("source")
        if not isinstance(source, dict) or not source.get("version_source") \
                or (not source.get("commit") and from_version is not None):
            errors.append("compact application source needs commit and version_source")
        else:
            commit = source.get("commit")
            locator = source["version_source"]
            if not commit:
                # новый проект: переход — коммит, где маркер появился впервые; до него проверять нечего
                commit = first_marker_commit(root, locator)
            if not commit:
                return errors
            if os.path.isabs(locator) or ".." in locator.replace("\\", "/").split("/"):
                errors.append("compact application version_source leaves project root")
            elif git(root, "rev-parse", "--verify", commit + "^{commit}").returncode:
                errors.append("compact application source commit is unavailable")
            elif git(root, "merge-base", "--is-ancestor", commit, "HEAD").returncode:
                errors.append("compact application source commit is not an ancestor of HEAD")
            else:
                shown, source_error = source_bytes_at_commit(root, commit, locator)
                if source_error:
                    errors.append(source_error)
                else:
                    old_marker = marker_from_bytes(shown)
                    if from_version is not None and (not old_marker or
                                                     line_text(old_marker) !=
                                                     line_text(from_version)):
                        errors.append("compact application source marker does not match "
                                      f"{from_key}")
                    transition_parent, transition_error = actual_transition_parent(
                        root, commit, locator, from_version, to_version, marker)
                    if transition_error:
                        errors.append(transition_error)
                    elif transition_parent != commit:
                        errors.append("compact application source commit is not the actual "
                                      f"candidate parent; expected {transition_parent}")
        owner = application.get("owner")
        if not isinstance(owner, dict) or not owner.get("accepted_by") \
                or not owner.get("accepted_at"):
            errors.append("compact application lacks owner acceptance")
        if not isinstance(application.get("open", []), list):
            errors.append("compact application open must be an array")
        return errors

    applications = data.get("applications")
    if data.get("schema") != 1 or not isinstance(applications, list) or not applications:
        return [f"{APPLICATION_RECEIPT} requires schema 1 and applications array"]

    errors = []
    previous_to = None
    for index, application in enumerate(applications):
        label = f"application[{index}]"
        if not isinstance(application, dict):
            errors.append(f"{label} is not an object")
            continue
        kind = application.get("kind", "migration")
        from_version = application.get("from_version")
        to_version = application.get("to_version")
        try:
            if kind not in {"migration", "initial-adoption"}:
                raise ValueError
            if not isinstance(to_version, str):
                raise ValueError
            if kind == "migration" and (not isinstance(from_version, str)
                                        or ver_key(from_version) >= ver_key(to_version)):
                errors.append(f"{label} version range is not increasing")
            if kind == "initial-adoption" and (index != 0 or from_version is not None):
                errors.append(f"{label} initial-adoption must be first with null from_version")
        except ValueError:
            errors.append(f"{label} has invalid kind/from_version/to_version")
            continue
        if previous_to is not None and from_version != previous_to:
            errors.append(f"{label} does not continue previous to_version {previous_to}")
        previous_to = to_version
        if application.get("status") != "finalized":
            errors.append(f"{label} is not finalized")

        snapshot = application.get("source_snapshot")
        if not isinstance(snapshot, dict):
            errors.append(f"{label} has no source_snapshot")
        else:
            commit = snapshot.get("commit")
            ref = snapshot.get("ref")
            source = snapshot.get("version_source")
            expected_sha = snapshot.get("version_source_sha256")
            if not all(isinstance(value, str) and value for value in
                       (commit, ref, source, expected_sha)):
                errors.append(f"{label} source_snapshot is incomplete")
            elif os.path.isabs(source) or ".." in source.replace("\\", "/").split("/"):
                errors.append(f"{label} version_source leaves project root")
            else:
                commit_probe = git(root, "rev-parse", "--verify", commit + "^{commit}")
                ref_probe = git(root, "rev-parse", "--verify", ref + "^{commit}")
                ancestor = git(root, "merge-base", "--is-ancestor", commit, "HEAD")
                if commit_probe.returncode:
                    errors.append(f"{label} source commit is unavailable")
                elif ref_probe.returncode or ref_probe.stdout.strip() != commit_probe.stdout.strip():
                    errors.append(f"{label} source ref does not resolve to source commit")
                elif ancestor.returncode:
                    errors.append(f"{label} source commit is not an ancestor of HEAD")
                else:
                    shown, source_error = source_bytes_at_commit(root, commit, source)
                    if source_error:
                        errors.append(f"{label} {source_error}")
                    else:
                        if sha256(shown) != expected_sha:
                            errors.append(f"{label} version_source hash does not match snapshot")
                        source_marker = marker_from_bytes(shown)
                        if kind == "migration" and source_marker != from_version:
                            errors.append(f"{label} source marker does not match from_version")
                        if kind == "initial-adoption" and source_marker is not None:
                            errors.append(f"{label} initial source unexpectedly has a marker")

        ledger = application.get("release_ledger")
        known_to = any(version == to_version for version, _ in
                       releases_between("0", to_version))
        if not known_to:
            errors.append(f"{label} to_version is absent from release history")
        expected_versions = ([to_version] if kind == "initial-adoption" else
                             [version for version, _ in
                              releases_between(from_version, to_version)])
        observed_versions = []
        if not isinstance(ledger, list):
            errors.append(f"{label} has no release_ledger array")
        else:
            for row_index, row in enumerate(ledger):
                row_label = f"{label}.release_ledger[{row_index}]"
                if not isinstance(row, dict):
                    errors.append(f"{row_label} is not an object")
                    continue
                version = row.get("version")
                observed_versions.append(version)
                if row.get("decision") not in APPLICATION_DECISIONS:
                    errors.append(f"{row_label} has unsupported decision")
                errors.extend(_evidence_errors(root, row.get("evidence"), row_label))
            if observed_versions != expected_versions:
                errors.append(
                    f"{label} release ledger must be exact {expected_versions}, "
                    f"got {observed_versions}")

        acceptance = application.get("owner_acceptance")
        if not isinstance(acceptance, dict) or not acceptance.get("accepted_by") \
                or not acceptance.get("accepted_at"):
            errors.append(f"{label} lacks post-results owner acceptance evidence")
        else:
            errors.extend(_evidence_errors(
                root, acceptance.get("evidence"), f"{label}.owner_acceptance"))
        if not application.get("finalized_at"):
            errors.append(f"{label} lacks finalized_at")

    if previous_to != marker:
        errors.append(f"receipt ends at {previous_to}, project marker is {marker}")
    return errors


def base_traits(root):
    """Грубые признаки базы: что в ней есть такого, чего касаются правки."""
    t = {}
    entry = kb_paths.locate(root, "entry")
    journal = kb_paths.locate(root, "journal")
    corr = kb_paths.locate(root, "corrections")
    quest = kb_paths.locate(root, "questions")

    t["вход"] = entry.found or bool(entry.declared)
    t["вход не в корне"] = bool(entry.path) and os.path.dirname(
        os.path.abspath(entry.path)) != os.path.abspath(root)
    t["журнал разделом"] = journal.found and journal.path is None
    t["журнал"] = journal.found
    t["канал правок"] = corr.found
    t["многострочные записи канала"] = corr.found and any(
        not ln.lstrip().startswith(("- ", "* ", "#")) and ln.strip()
        for ln in corr.text().splitlines())
    t["контрольные вопросы"] = quest.found
    t["журнал прогонов"] = quest.found and kb_paths.section(
        quest.text(), ("ЖУРНАЛ ПРОГОНОВ", "ПРОГОНЫ")) is not None
    marker = os.path.join(root, ".git")
    t["git"] = os.path.isdir(marker) or os.path.isfile(marker)
    rules = kb_paths.rules_path(root)
    rtext = kb_paths.read(rules) if rules else ""
    t["несколько пишущих"] = bool(re.search(r"владени|несколько пишущих|две линии|"
                                            r"два агента|codex", rtext, re.IGNORECASE))
    t["зеркала"] = bool(re.search(r"зеркал|mirror", rtext, re.IGNORECASE))
    return t


# Внешний аудит 03.10.2026: неиспользуемая APPLICABLE удалена.


def patch_actions(proj, target):
    """Дела ⟦Д⟧ выпусков в (proj, target], кроме пустого «миграции нет»."""
    acts = []
    for version, text in releases_between(proj, target):
        for m in ACT.findall(text):
            value = re.sub(r"^миграции нет[;,.]?\s*", "", " ".join(m.split()), flags=re.I)
            if value and value not in {"…", "..."}:
                acts.append((version, value))
    return acts


def bump_line(m, proj, target):
    """Строка версии с новым номером: меняется только первый номер, остальное — байт в байт.

    8.4.1 (архив переписки 17.11.2026 и проба лаборатории): замена всего хвоста строки теряла
    закрывающую обратную кавычку (`kb_standard_version: 8.3.1`) и пояснение после номера, а номер
    в кавычках (kb_standard_version: `8.3.1`) не находился вовсе, хотя читался."""
    number = re.search(r"\d+(?:\.\d+)+", m.group(1))
    if not number or number.group(0) != proj:
        return m.group(0)
    start = m.start(1) - m.start(0) + number.start()
    line = m.group(0)
    return line[:start] + target + line[start + len(proj):]


def bump(root, proj, target):
    """Поднять номер проекта до выпуска: маркер в правилах и to_version квитанции, без коммита."""
    path = os.path.join(root, APPLICATION_RECEIPT)
    try:
        data = json.loads(kb_paths.read(path))
    except (OSError, ValueError) as exc:
        print(f"BUMP_REFUSED: {APPLICATION_RECEIPT} не прочитан: {exc}")
        return 2
    application = data.get("application") if isinstance(data, dict) else None
    key = "to_version" if data.get("schema") == 3 else "to_line"
    if not isinstance(application, dict):
        print(f"BUMP_REFUSED: в {APPLICATION_RECEIPT} нет application")
        return 2
    changed = []
    for rules in kb_paths.rules_files(root):
        real = os.path.realpath(rules)
        if real in changed:
            continue
        text = kb_paths.read(rules)
        new, n = VERSION_MARKER.subn(lambda m: bump_line(m, proj, target), text)
        if n and new != text:
            with open(real, "w", encoding="utf-8") as f:
                f.write(new)
            changed.append(real)
    if not changed:
        print(f"BUMP_REFUSED: строка kb_standard_version: {proj} в правилах не найдена")
        return 2
    application[key] = target
    if line_text(proj) != line_text(target):
        # Переход через линию — новая запись перехода: источник — коммит, на котором сделан
        # подъём, «до» — прежний номер; проверка квитанции ищет ровно этот переход.
        head = git(root, "rev-parse", "HEAD")
        if head.returncode:
            print("BUMP_REFUSED: нет HEAD — подъём через линию требует коммита до него")
            return 2
        application["from_version" if data.get("schema") == 3 else "from_line"] = proj
        source = application.get("source") if isinstance(application.get("source"), dict) else {}
        source.update({"commit": head.stdout.strip(),
                       "version_source": os.path.relpath(changed[0], os.path.realpath(root))})
        application["source"] = source
        application["finalized_at"] = datetime.date.today().isoformat()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    names = ", ".join(os.path.relpath(p, os.path.realpath(root)) for p in changed)
    print(f"BUMPED: kb_standard_version {proj} → {target}; {APPLICATION_RECEIPT} {key} → {target}. "
          f"Закоммить {names} и {APPLICATION_RECEIPT}.")
    return 0


def release_actions(root):
    """Действия выпуска без нового номера проекта (7.4: вход исполняет среда)."""
    try:
        import kb_start
        actions = kb_start.project_actions(root)
    except Exception as exc:
        print(f"PROJECT_RELEASE_ACTIONS: НЕ ПРОВЕРЕНЫ ({type(exc).__name__}: {exc})")
        return
    if not actions:
        print("PROJECT_RELEASE_ACTIONS: нет — действий выпуска для проекта не осталось.")
        return
    print(f"PROJECT_RELEASE_ACTIONS: {len(actions)} — номер не меняется, но сделать:")
    for line in actions:
        print(f"  • {line}")


def main():
    parser = argparse.ArgumentParser(
        description="Проверить применение release delta к конкретной базе")
    parser.add_argument("root", help="корень базы")
    parser.add_argument("--bump", action="store_true",
                        help="поднять номер проекта до установленного выпуска, когда дел нет")
    parser.add_argument(
        "--target-version",
        help=("явная граница текущего migration cycle; более новая установленная "
              "редакция остаётся следующей дельтой и не расширяет scope"),
    )
    args = parser.parse_args()
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print(f"нет такой папки: {root}")
        return 2

    proj, raw = kb_paths.project_version(root)
    inst = kb_paths.skill_version()
    declared_line = kb_paths.skill_contract_line()

    if not inst:
        print("не вижу установленной редакции — читать нечего")
        return 2
    if not declared_line:
        print("минимальный уровень проекта отсутствует или записан некорректно — "
              "нельзя определить обязательное обновление")
        return 2
    target = args.target_version or inst
    try:
        target_key = ver_key(target)
        installed_key = ver_key(inst)
        # Цель «обновись» — полный уровень выпуска (его линия), а минимум 7.2.0 — только порог
        # совместимости (владелец 11.10, проект стартапа: «должен требовать подъём на полный уровень»).
        target_line = contract_line(target)
        installed_line = contract_line(declared_line)
        released_line = release_contract_line(inst)
    except (AttributeError, ValueError):
        print(f"некорректная целевая редакция: {target}")
        return 2
    if released_line != installed_line:
        print(f"минимальный уровень {declared_line} расходится с release history "
              f"для build {inst} — migration state неизвестен")
        return 2
    if target_key > installed_key:
        print(f"целевая редакция {target} новее установленного скилла {inst} — "
              "эта копия не может проверить будущую версию")
        return 2
    known_targets = {version for version, _ in releases_between("0", inst)}
    known_lines = {release_contract_line(version) for version in known_targets}
    known_lines.add(installed_line)
    if target not in known_targets and target_line not in known_lines:
        print(f"целевая версия проекта {line_text(target)} отсутствует в release history "
              f"установленного скилла {inst}")
        return 2
    if not proj:
        print(f"Редакция проекта не записана числом{f' (записано: «{raw}»)' if raw else ''}.")
        print(f"Установлен скилл {inst}. Впиши в «Соответствие» строку")
        print(f"«kb_standard_version: {line_text(target)}» только после короткой приёмки —")
        print("без исходной редакции сначала надо восстановить source snapshot.")
        return 1
    try:
        project_line = contract_line(proj)
    except (AttributeError, ValueError):
        print(f"некорректная редакция проекта: {proj}")
        return 2
    # Отстаёт по номеру от установленного выпуска; без дел ⟦Д⟧ в выпусках выше — поднять номер
    # одной правкой можно и через линию (8.2.5 → 8.3.0), лишь бы проект был не ниже минимума.
    behind = target == inst and ver_key(proj) < ver_key(inst)
    acts_above = patch_actions(proj, inst) if behind else []
    bumpable = behind and not acts_above and project_line >= installed_line
    if (project_line >= target_line and not (behind and acts_above)) or bumpable:
        if project_line >= (6, 2):
            receipt_errors = application_receipt_errors(root, proj)
            if receipt_errors:
                print(f"APPLICATION_UNPROVEN: версия проекта {line_text(proj)} не имеет короткой "
                      "финальной квитанции.")
                for error in receipt_errors:
                    print("  ERROR:", error)
                return 1
            print(f"APPLICATION_RECEIPT_OK: {APPLICATION_RECEIPT} подтверждает версию проекта "
                  f"{proj}.")
        if target != inst:
            print(f"TARGET_APPLICATION_OK: версия проекта {proj} уже покрывает "
                  f"цель {line_text(target)}.")
            return 0
        if behind:
            # Номер проекта равен номеру выпуска (владелец 18.10): «8.2.0 при скилле 8.2.5»
            # читалось как требование ниже установленного. Сюда попадает только проект без дел
            # в выпусках выше; выпуск с делом идёт обычным переходом ниже.
            if args.bump:
                return bump(root, proj, inst)
            print(f"Версия проекта {proj}, цель {inst} — номер установленного выпуска; дел для "
                  "проекта в выпусках выше нет.")
            print(f"Подними номер одной правкой: python3 {os.path.abspath(__file__)} "
                  f"{shlex.quote(root)} --bump — затем commit и push.")
            print("NEEDS_APPLICATION: номер проекта ниже установленного выпуска.")
            return 1
        print(f"PROJECT_VERSION_OK: проект {proj} на уровне выпуска {inst}; "
              "номер проекта менять не нужно.")
        release_actions(root)
        return 0
    if args.bump:
        print("BUMP_REFUSED: подъём номера одной правкой — только когда проект не ниже минимума и "
              "в выпусках выше его номера нет дел; иначе — переход по references/migration.md")
        return 2

    # Переход ведёт к полному уровню выпуска: дела и возможности — из выпусков выше номера
    # проекта. Патчи внутри принятой линии миграцию не открывают.
    # Цель и маркер — номер выпуска (8.2.1), а не его линия «8.2.0»: проект на 8.2.0 видел «цель
    # 8.2.0» и считал актуальным 8.2.0 (владелец 15.10). Патч внутри линии миграцию не открывает.
    target_line_name = target
    below_minimum = project_line < installed_line
    # Ниже минимума проект сразу принимает минимум, не проигрывая старую историю (5.x → 7.2.0
    # без чисток 5.4): дельта считается от минимума, а не от номера проекта.
    floor = proj if not below_minimum else line_text(declared_line)
    rows = [r for r in releases_between("0", target)
            if ver_key(r[0]) >= ver_key(floor) and (below_minimum or ver_key(r[0]) > ver_key(proj))]
    traits = base_traits(root)

    dela = []
    vozmozhnosti = []
    for v, text in rows:
        for m in ACT.findall(text):
            value = " ".join(m.split())
            # Releases 4.17/4.21 name the marker syntax itself as `⟦Д: …⟧`.
            # The ellipsis is documentation, not an instruction to a project.
            # «миграции нет» — отметка выпуска, не дело проекта; дело — то, что после неё.
            value = re.sub(r"^миграции нет[;,.]?\s*", "", value, flags=re.I)
            if value and value not in {"…", "..."}:
                dela.append((v, value))
        for m in CHOICE.findall(text):
            value = " ".join(m.split())
            if value not in {"…", "..."}:
                vozmozhnosti.append((v, value))

    print(f"Версия проекта {proj}, цель {target_line_name} — полный уровень выпуска; "
          f"установлен скилл {inst}, минимум совместимости {line_text(declared_line)}.\n")
    if below_minimum:
        print("Проект ниже минимума совместимости: сначала блоки references/migration.md "
              "для его уровня, затем дела ниже.\n")
    tags = [f"{v} — {t}" for v, t in RELEASE_TAGS("0", target)
            if ver_key(v) >= ver_key(floor) and (below_minimum or ver_key(v) > ver_key(proj))]
    if tags:
        print(f"ВЫПУСКИ ВЫШЕ НОМЕРА ПРОЕКТА: {len(tags)}. Сверь с проектом то, что касается "
              "его устройства; неизменное подтверди, а не переделывай.")
        for line in tags:
            print(f"  · {line}")
        print()

    if not dela:
        print("ОБЯЗАТЕЛЬНЫХ ДЕЛ НЕТ. Правки инструментов и текста уже работают,")
        print("потому что скилл установлен.\n")
    else:
        print(f"ТРЕБУЮТ ДЕЙСТВИЯ: {len(dela)} для версии {target_line_name}.\n")
        for k, (v, act) in enumerate(dela, 1):
            print(f"  {k}. [{v}] {act}\n")

    if vozmozhnosti:
        print(f"НОВЫЕ ВОЗМОЖНОСТИ НА РЕШЕНИЕ: {len(vozmozhnosti)}.")
        print("Они не применяются автоматически и не становятся обязанностью проекта.\n")
        for k, (v, choice) in enumerate(vozmozhnosti, 1):
            print(f"  {k}. [{v}] {choice}\n")
    else:
        print("НОВЫХ ВОЗМОЖНОСТЕЙ, ТРЕБУЮЩИХ РЕШЕНИЯ, НЕТ.\n")

    if target == inst:
        # Действия выпуска — требования установленной редакции; явная ранняя цель их не берёт
        # (ревью 8.2.0: 7.2.0 → 7.3.0 получал требования 7.4).
        release_actions(root)
    hits_all = sorted({t for t in traits if traits[t]})
    if hits_all:
        print(f"Что в этой базе вообще есть: {', '.join(hits_all)}.")
    print()
    print("─" * 70)
    print("Короткий путь:")
    print("  1. сохранить exact pre-change Git commit;")
    print("  2. применить дела выше и проверить выпуски из списка, не проигрывая patch history;")
    print("  3. проверить затронутую дельту; неизменную принятую миграцию/роли не повторять;")
    print("  4. показать владельцу изменения и честные OPEN;")
    print(f"  5. после acceptance записать одну schema-3 квитанцию в {APPLICATION_RECEIPT},")
    print(f"     поставить kb_standard_version: {target_line_name}, commit и отдельно push.")
    print("Full core suite, повтор каждого runtime и mutation receipts принадлежат")
    print("выпуску скилла или специальному аудиту, а не обычной миграции проекта.")
    print("\nNEEDS_APPLICATION: дельта проекта не закрыта.")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.TimeoutExpired as exc:
        # Под нагрузкой git может не ответить: это «не проверено», не трассировка (проект стартапа, 11.10).
        print(f"APPLICATION_UNKNOWN: git не ответил за {exc.timeout:g} с "
              f"({' '.join(exc.cmd[3:5])}); уровень проекта не проверен — повтори позже")
        sys.exit(2)
