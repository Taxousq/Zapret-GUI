"""Управление службой Windows ``zapret`` через sc/net/reg, плюс автозапуск.

Запрет ставится как обычная служба Windows (service.bat -> sc create), поэтому
GUI работает не с процессом, а со службой: ``sc query/start/stop/delete``.

Ключевой момент — установка службы с выбранной стратегией. Файлы стратегий
(``general (ALT11).bat``) сами службу не создают: они запускают ``winws.exe``
как отдельный процесс. Службу создаёт ``service.bat``, разбирая .bat-стратегию
и передавая её аргументы в ``sc create``. Здесь тот же разбор повторён на
Python, потому что интерактивное меню service.bat (set /p + pause) для GUI
непригодно. Разбор проверен сравнением с реальным ImagePath установленной
службы — результат совпадает.

Кодировка вывода Windows-команд — cp866 (русская Windows), см. decode_output.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Sequence

from config import (
    AUTOSTART_CMD_NAME,
    AUTOSTART_LNK_NAME,
    COMMAND_TIMEOUT,
    SERVICE_DELETE_DELAY_SEC,
    SERVICE_DESCRIPTION,
    SERVICE_DISPLAY_NAME,
    SERVICE_NAME,
    SERVICE_REGISTRY_KEY,
    STARTUP_DIR,
    PROBE_LINES,
    PROBE_TIMEOUT_SEC,
    STATE_WAIT_TIMEOUT,
    STATE_COLORS,
    STRATEGY_REGISTRY_VALUE,
    ZAPRET_PATH,
)
from core.win_utils import CREATE_NO_WINDOW
from core.zapret_locator import is_zapret_dir

log = logging.getLogger(__name__)

#: Текст, по которому распознаётся «нет прав администратора».
_ACCESS_DENIED_MARKERS = (
    "отказано в доступе",
    "access is denied",
    "failed 5:",
    "error 5",
    "access denied",
)

#: Текст, по которому распознаётся «служба не установлена» (код 1060).
_NOT_INSTALLED_MARKERS = (
    "1060",
    "не установлена",
    "does not exist as an installed service",
    "указанная служба не установлена",
)

#: Состояния службы в выводе sc.exe всегда печатаются по-английски,
#: даже на русской Windows (локализуется только подпись «СОСТОЯНИЕ»).
_STATE_NAMES = (
    "RUNNING",
    "STOPPED",
    "START_PENDING",
    "STOP_PENDING",
    "CONTINUE_PENDING",
    "PAUSE_PENDING",
    "PAUSED",
)
_STATE_RE = re.compile(r"\b(" + "|".join(_STATE_NAMES) + r")\b")

#: Аргументы winws.exe, значение которых в service.bat склеивается через «=».
_ARGS_WITH_VALUE = ("sni", "host", "altorder")

#: Имя главного .bat-файла запрета (упоминается в подсказках пользователю).
SERVICE_BAT_NAME = "service.bat"

#: cmd-шный `for %%i in (...)` делит строку по пробелам, запятым, «;», «=» и табу,
#: но кавычки сохраняют группу целиком. Повторяем это поведение.
_TOKEN_RE = re.compile(r'"[^"]*"|[^ \t,;=]+')

#: Подстановки переменных батника. Ключи в нижнем регистре.
_BATCH_VAR_RE = re.compile(r"%([^%]{1,40})%")


# ---------------------------------------------------------------------------
#  Запуск внешних команд
# ---------------------------------------------------------------------------
def decode_output(data: bytes) -> str:
    """Декодирует вывод Windows-команд.

    Основная кодировка — cp866 (OEM-кодировка русской Windows, как и требует
    ТЗ), но многие .bat-файлы запрета переключают консоль в UTF-8
    (``chcp 65001``). Поэтому сначала проверяем, является ли вывод корректным
    UTF-8 — иначе русский текст превратился бы в кракозябры. Для чистой
    латиницы оба варианта дают одинаковый результат.
    """
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for encoding in ("cp866", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("cp866", errors="replace")


def run_command(
    args: Sequence[str],
    cwd: Path | None = None,
    timeout: float = COMMAND_TIMEOUT,
) -> tuple[int, str]:
    """Запускает внешнюю команду и возвращает ``(код возврата, вывод)``.

    ``args`` — обязательно **список** аргументов: ``["sc.exe", "start", "zapret"]``.
    Строка вида ``"sc.exe start zapret"`` недопустима: ``subprocess`` на Windows
    принимает её как одну команду, а построчный разбор превратил бы её в
    последовательность символов и попытался запустить программу «s». Поэтому
    строка отвергается явной ошибкой, а `shell=True` не используется нигде —
    иначе пробелы в аргументах снова стали бы разделителями.

    stderr подмешивается к stdout: sc/net пишут ошибки именно туда, а нам
    нужен их текст для понятного сообщения пользователю.

    ``creationflags=CREATE_NO_WINDOW`` — чтобы Windows не создавала дочернему
    процессу отдельное консольное окно (иначе оно мигает на экране при каждом
    опросе статуса службы). На других платформах флаг равен 0.
    """
    if isinstance(args, (str, bytes)):
        raise TypeError(
            "run_command() принимает список аргументов, а не строку: "
            f"{args!r}. Пример: ['sc.exe', 'query', SERVICE_NAME]"
        )
    command = [str(a) for a in args]
    log.debug("Запуск команды: %s (cwd=%s)", command, cwd)
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            timeout=timeout,
            shell=False,
            creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        message = f"Команда не ответила за {timeout:g} с: {' '.join(command)}"
        log.error(message)
        return 1, message
    except FileNotFoundError:
        message = f"Не найдена команда: {command[0]}"
        log.error(message)
        return 1, message
    except OSError as exc:
        message = f"Не удалось выполнить {' '.join(command)}: {exc}"
        log.error(message)
        return 1, message

    output = decode_output(completed.stdout) + decode_output(completed.stderr)
    output = output.strip()
    log.debug("Код %s, вывод: %s", completed.returncode, output[:2000])
    return completed.returncode, output


def is_access_denied(output: str) -> bool:
    lowered = (output or "").lower()
    return any(marker in lowered for marker in _ACCESS_DENIED_MARKERS)


def is_admin() -> bool:
    """Запущено ли приложение с правами администратора."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001 — проверка не должна ронять приложение
        log.debug("Не удалось определить права администратора", exc_info=True)
        return False


ADMIN_HINT = (
    "Операция требует прав администратора.\n\n"
    "Закройте приложение и запустите его заново от имени администратора "
    "(правый клик по ярлыку → «Запуск от имени администратора»)."
)


# ---------------------------------------------------------------------------
#  Состояние службы
# ---------------------------------------------------------------------------
class ServiceState(Enum):
    """Состояние службы zapret."""

    RUNNING = "Работает"
    STOPPED = "Остановлена"
    NOT_INSTALLED = "Не установлена"
    UNKNOWN = "Неизвестно"

    @property
    def label(self) -> str:
        """Текст для интерфейса."""
        return self.value

    @property
    def color(self) -> str:
        return STATE_COLORS.get(self.name, STATE_COLORS["UNKNOWN"])

    @property
    def is_installed(self) -> bool:
        return self in (ServiceState.RUNNING, ServiceState.STOPPED)

    @property
    def is_running(self) -> bool:
        return self is ServiceState.RUNNING


@dataclass
class ServiceStatus:
    """Подробный статус службы."""

    state: ServiceState
    raw: str = ""
    message: str = ""

    @property
    def label(self) -> str:
        return self.state.label

    @property
    def color(self) -> str:
        return self.state.color


# ---------------------------------------------------------------------------
#  Разбор стратегии -> аргументы winws.exe
# ---------------------------------------------------------------------------
def _valid_game_range_item(item: str) -> bool:
    """Один элемент диапазона портов: ``443`` или ``1024-65535``."""
    if not re.fullmatch(r"[1-9][0-9]*(-[1-9][0-9]*)?", item):
        return False
    start, _, end = item.partition("-")
    end = end or start
    if len(start) > 5 or len(end) > 5:  # как service.bat: не больше 5 знаков
        return False
    first, last = int(start), int(end)
    return first <= 65535 and last <= 65535 and first <= last


def _validate_game_range(text: str) -> str | None:
    """Повторяет :validate_game_filter_range — ``None``, если диапазон невалиден."""
    cleaned = text.replace(" ", "")
    if not cleaned:
        return None
    items = cleaned.split(",")
    if all(_valid_game_range_item(item) for item in items):
        return cleaned
    return None


def game_filter_variables(zapret_path: Path) -> dict[str, str]:
    """Повторяет :game_switch_status из service.bat.

    Файл ``utils\\game_filter.enabled`` — это набор строк ``ключ=значение``::

        mode=all
        tcp=1024-65535
        udp=1024-65535

    ``mode`` (или отдельная строка ``all``) задаёт режим, ``tcp=``/``udp=``
    без значения переключают режим, со значением — задают свой диапазон портов.
    Диапазоны проверяются (:validate_game_filter_range): невалидный остаётся
    дефолтным. Нет файла или неизвестный режим — фильтр выключен («12»).
    """
    disabled = {"GameFilter": "12", "GameFilterTCP": "12", "GameFilterUDP": "12"}
    flag = zapret_path / "utils" / "game_filter.enabled"
    if not flag.is_file():
        return dict(disabled)
    try:
        text = flag.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        log.warning("Не удалось прочитать %s: %s", flag, exc)
        return dict(disabled)

    tcp_range = "1024-65535"
    udp_range = "1024-65535"
    mode = "disabled"
    tcp_candidate = ""
    udp_candidate = ""
    for line in text.splitlines():
        if not line.strip():
            continue  # for /f пропускает пустые строки
        key, _, value = line.partition("=")
        key = key.strip().lower()
        if key == "mode":
            mode = value.strip().lower()
        elif key == "all":
            mode = "all"
        elif key == "udp":
            if value.strip():
                udp_candidate = value.strip()
            else:
                mode = "udp"
        elif key == "tcp":
            if value.strip():
                tcp_candidate = value.strip()
            else:
                mode = "tcp"

    tcp_range = _validate_game_range(tcp_candidate) or tcp_range
    udp_range = _validate_game_range(udp_candidate) or udp_range

    if mode == "all":
        return {"GameFilter": tcp_range, "GameFilterTCP": tcp_range, "GameFilterUDP": udp_range}
    if mode == "tcp":
        return {"GameFilter": tcp_range, "GameFilterTCP": tcp_range, "GameFilterUDP": "12"}
    if mode == "udp":
        return {"GameFilter": udp_range, "GameFilterTCP": "12", "GameFilterUDP": udp_range}
    return dict(disabled)


def expand_batch_variables(text: str, variables: dict[str, str]) -> str:
    """Подставляет значения переменных батника (аналог ``call set "line=!line!"``).

    Неизвестные ``%VAR%`` превращаются в пустую строку — ровно так ведёт себя cmd.
    """

    def replace(match: re.Match[str]) -> str:
        return variables.get(match.group(1).strip().lower(), "")

    return _BATCH_VAR_RE.sub(replace, text)


def _unescape_carets(token: str) -> str:
    """Снимает cmd-экранирование с токена: ``^!`` -> ``!``, ``^^`` -> ``^``.

    В .bat-стратегиях значение пишется с кареткой, потому что ``!`` ломает
    ``set`` при отложенном раскрытии::

        --dpi-desync-fake-tls=^!

    cmd снимает каретку перед запуском winws.exe, поэтому winws получает
    ``!`` — в его справке это допустимое значение
    (``--dpi-desync-fake-tls=[+ofs]@<filename>|0xHEX|![+offset]``). Если
    каретку не снять, winws считает ``^!`` именем файла, не находит его и
    завершается с «could not read ^!» — служба стартует и сразу падает.

    Внутри двойных кавычек cmd каретку не трогает, такие токены не меняются.
    """
    if token.startswith('"') or "^" not in token:
        return token
    return re.sub(r"\^(.)", r"\1", token)


def _quote_argument(arg: str, root: str) -> str:
    """Повторяет обработку кавычек из service.bat (строки 304-314)."""
    if not arg.startswith('"'):
        return arg
    inner = arg[1:-1] if len(arg) >= 2 else ""
    if ":" in inner:
        return f'"{inner}"'
    if inner.startswith("@"):
        return f'"@{root}{inner[1:]}"'
    return f'"{root}{inner}"'


def reassemble_args(tokens: Sequence[str], zapret_path: Path) -> str:
    """Склеивает токены обратно в строку аргументов (порт service.bat 296-343)."""
    root = str(zapret_path)
    if not root.endswith("\\"):
        root += "\\"

    args = ""
    merge_args = 0  # 0 — обычный токен, 1 — продолжение через «,», 2 — после «--x», 3 — через «=»
    for token in tokens:
        # Каретки-переносы строк в батнике — просто выбрасываются.
        if token in ("^", "^^"):
            continue
        arg = _quote_argument(_unescape_carets(token), root)

        if arg.startswith("--") and merge_args != 0:
            merge_args = 0

        if merge_args == 1:
            args += "," + arg
        elif merge_args == 3:
            args += "=" + arg
            merge_args = 1
        else:
            args += " " + arg

        if arg.startswith("--"):
            merge_args = 2
        elif merge_args >= 1:
            if merge_args == 2:
                merge_args = 1
            if arg.lower() in _ARGS_WITH_VALUE:
                merge_args = 3
    return args.strip()


def strategy_engine(strategy_path: Path) -> str:
    """Определяет движок стратегии по её тексту: ``"winws2"`` или ``"winws"``.

    В одной папке могут лежать стратегии и от 1.x (``winws.exe``), и от 2.0
    (``winws2.exe``). Смотреть только на наличие exe в ``bin`` нельзя: после
    обновления 2.0 старые .bat-файлы остаются, и запуск их через winws2 даст
    ошибку неизвестных аргументов.
    """
    try:
        text = strategy_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        log.warning("Не удалось прочитать стратегию %s: %s", strategy_path, exc)
        return "winws"
    return "winws2" if "winws2.exe" in text.lower() else "winws"


def engine_exe(zapret_path: Path, engine: str) -> Path:
    """Путь к исполняемому файлу движка: ``bin\\winws2.exe`` или ``bin\\winws.exe``."""
    name = "winws2.exe" if engine == "winws2" else "winws.exe"
    return Path(zapret_path) / "bin" / name


#: Режимы YouTube WS из service.bat 2.0: ``mode`` -> (действия, доп. blobs).
_YOUTUBE_WS_MODES: dict[str, tuple[str, str]] = {
    "ws-fake": (
        "--lua-desync=fake:blob=gz:tcp_seq=-10000:tcp_ack=-66000:ip_id=zero:repeats=5 "
        "--lua-desync=multidisorder:pos=1,midsld:ip_id=zero",
        "--blob=gz:0x00000000",
    ),
    "ws-disorder": ("--lua-desync=multidisorder:pos=1,midsld-1:ip_id=zero", ""),
    "ws-disorder2": (
        "--lua-desync=multidisorder:pos=1,sld+2,midsld+2,endhost-3:ip_id=zero",
        "",
    ),
}

_YOUTUBE_WS_MODE_RE = re.compile(
    r"^\s*mode\s*=\s*([a-z][a-z0-9-]*)\s*$", re.IGNORECASE | re.MULTILINE
)


def youtube_ws_variables(zapret_path: Path) -> dict[str, str]:
    """Повторяет :youtube_ws_status из service.bat 2.0.

    Файл ``utils\\youtube_ws.enabled`` содержит строку ``mode=...``. Если файла
    нет, service.bat 2.0 включает ``ws-disorder`` — повторяем это. Пустые
    значения означают, что профиль YouTube WS не добавляется (режим disabled).
    """
    disabled = {"YoutubeWSOptions": "", "YoutubeWSProfile": ""}
    flag = Path(zapret_path) / "utils" / "youtube_ws.enabled"
    mode = "ws-disorder"  # поведение service.bat при отсутствии файла
    try:
        if flag.is_file():
            match = _YOUTUBE_WS_MODE_RE.search(
                flag.read_text(encoding="utf-8", errors="replace")
            )
            if match:
                mode = match.group(1).strip().lower()
    except OSError as exc:
        log.warning("Не удалось прочитать %s: %s", flag, exc)
        return dict(disabled)

    if mode not in _YOUTUBE_WS_MODES:
        log.debug("YouTube WS: режим %r неизвестен — профиль не добавляю", mode)
        return dict(disabled)

    actions, extra = _YOUTUBE_WS_MODES[mode]
    # Пути относительные: служба запускает winws2 с --chdir, рабочая папка — bin.
    options = (
        "--wf-tcp-empty=1 --ipcache-hostname=1 "
        '--lua-init=@"..\\lua\\wssize-compensate.lua" '
        '--lua-init=@"..\\lua\\wssize-retry.lua"'
    )
    if extra:
        options += " " + extra
    profile = (
        "--name=GooglevideoWS --filter-tcp=443 "
        "--hostlist-domains=googlevideo.com --payload=all --in-range=-s1 "
        "--lua-desync=wssize_first_retry --lua-desync=wssize_compensate "
        "--in-range=x --lua-desync=wssize:wsize=1:scale=1 "
        "--payload=tls_client_hello "
        f"{actions} --new"
    )
    return {"YoutubeWSOptions": options, "YoutubeWSProfile": profile}


def build_winws2_args(strategy_path: Path, zapret_path: Path = ZAPRET_PATH) -> str:
    """Аргументы ``winws2.exe`` из .bat-стратегии zapret 2.0.

    Повторяет разбор из ``service.bat`` 2.0: берётся хвост строки запуска
    после ``winws2.exe`` и все строки-продолжения (заканчиваются ``^``),
    переменные подставляются, строки склеиваются через пробел. ``%BIN%``,
    ``%LISTS%`` и ``%LUA%`` заменяются на пути **относительно bin**, потому
    что служба запускает winws2 с ``--chdir`` (рабочая папка = ``bin``).

    :raises OSError: если файл стратегии недоступен.
    :raises ValueError: если в файле нет вызова winws2.exe.
    """
    text = strategy_path.read_text(encoding="utf-8", errors="replace")

    variables: dict[str, str] = {
        "~dp0": str(zapret_path).rstrip("\\") + "\\",
        "~n0": strategy_path.stem,
        "~f0": str(strategy_path),
        "bin": ".\\",
        "lists": "..\\lists\\",
        "lua": "..\\lua\\",
    }
    for source in (game_filter_variables(zapret_path), youtube_ws_variables(zapret_path)):
        variables.update({key.lower(): value for key, value in source.items()})

    parts: list[str] = []
    captured = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not captured:
            match = re.search(r"winws2\.exe\"?\s*(.*)$", line, re.IGNORECASE)
            if not match:
                continue
            captured = True
            line = match.group(1).strip()
        if not line:
            # `for /f` в service.bat пропускает пустые строки — команда
            # продолжается следующей непустой, а не обрывается.
            continue
        continues = line.endswith("^")
        if continues:
            line = line[:-1].rstrip()
        parts.append(expand_batch_variables(line, variables))
        if not continues:
            break

    args = " ".join(part for part in parts if part.strip())
    if not args:
        raise ValueError(
            f"В файле стратегии не найдены аргументы winws2.exe: {strategy_path.name}"
        )
    if not re.search(r"(?:^|\s)--chdir(?:\s|$)", args):
        args = "--chdir " + args
    log.debug("Аргументы winws2.exe из %s: %s", strategy_path.name, args[:400])
    return args


def build_winws_args(strategy_path: Path, zapret_path: Path = ZAPRET_PATH) -> str:
    """Извлекает строку аргументов движка из .bat-файла стратегии.

    Выбор разбора — по самому файлу: стратегии zapret 2.0 запускают
    ``winws2.exe`` и разбираются как в service.bat 2.0, старые — прежним
    способом (``winws.exe``).

    :raises OSError: если файл стратегии недоступен.
    :raises ValueError: если в файле нет вызова движка.
    """
    if strategy_engine(strategy_path) == "winws2":
        return build_winws2_args(strategy_path, zapret_path)

    text = strategy_path.read_text(encoding="utf-8", errors="replace")

    variables = {
        "~dp0": str(zapret_path).rstrip("\\") + "\\",
        "~n0": strategy_path.stem,
        "~f0": str(strategy_path),
        "bin": str(zapret_path).rstrip("\\") + "\\bin\\",
        "lists": str(zapret_path).rstrip("\\") + "\\lists\\",
    }
    for key, value in game_filter_variables(zapret_path).items():
        variables[key.lower()] = value

    tokens: list[str] = []
    captured = False
    stripped = False
    for raw_line in text.splitlines():
        line = expand_batch_variables(raw_line, variables)
        if "winws.exe" in line.lower():
            captured = True
        if not captured:
            continue
        if not stripped:
            # Отрезаем всё до winws.exe вместе с закрывающей кавычкой:
            # `start "..." /min "%BIN%winws.exe" ^` -> ` ^`
            line = re.sub(r"^.*?winws\.exe\"?", "", line, count=1, flags=re.IGNORECASE | re.DOTALL)
            stripped = True
        tokens.extend(_TOKEN_RE.findall(line))

    args = reassemble_args(tokens, zapret_path)
    if not args:
        raise ValueError(
            f"В файле стратегии не найдены аргументы winws.exe: {strategy_path.name}"
        )
    log.debug("Аргументы winws.exe из %s: %s", strategy_path.name, args[:400])
    return args


# ---------------------------------------------------------------------------
#  Менеджер службы
# ---------------------------------------------------------------------------
class ServiceManager:
    """Управляет службой Windows ``zapret``."""

    def __init__(
        self,
        service_name: str = SERVICE_NAME,
        zapret_path: Path | None = None,
    ) -> None:
        self.service_name = service_name
        self.zapret_path = Path(zapret_path) if zapret_path else Path(ZAPRET_PATH)

    # -- вспомогательное ---------------------------------------------------
    def _run(
        self, args: Sequence[str], cwd: Path | None = None, timeout: float = COMMAND_TIMEOUT
    ) -> tuple[int, str]:
        return run_command(args, cwd=cwd, timeout=timeout)

    def _sc(self, *args: str) -> tuple[int, str]:
        return self._run(["sc.exe", *args])

    # -- статус ------------------------------------------------------------
    def get_status(self) -> ServiceStatus:
        """Текущее состояние службы (никогда не выбрасывает исключений)."""
        # Без папки запрета опрашивать нечего: служба могла остаться от прежней
        # установки, но управлять ею нельзя — пользователю нужна подсказка.
        if not is_zapret_dir(self.zapret_path):
            return ServiceStatus(
                ServiceState.NOT_INSTALLED,
                message=(
                    "Запрет не найден: "
                    f"{self.zapret_path}\n"
                    "Укажите папку в разделе «Настройки»."
                ),
            )

        code, output = self._sc("query", self.service_name)
        lowered = output.lower()

        if code != 0:
            if any(marker in lowered for marker in _NOT_INSTALLED_MARKERS):
                return ServiceStatus(
                    ServiceState.NOT_INSTALLED,
                    raw=output,
                    message="Служба zapret не установлена.",
                )
            if is_access_denied(output):
                return ServiceStatus(
                    ServiceState.UNKNOWN,
                    raw=output,
                    message="Нет прав для опроса службы. " + ADMIN_HINT,
                )
            return ServiceStatus(
                ServiceState.UNKNOWN,
                raw=output,
                message=output or f"sc query вернул код {code}.",
            )

        # Имя состояния sc.exe печатает по-английски даже на русской Windows.
        match = _STATE_RE.search(output)
        state_name = match.group(1) if match else ""
        if state_name == "RUNNING":
            return ServiceStatus(ServiceState.RUNNING, raw=output)
        if state_name == "STOPPED":
            return ServiceStatus(ServiceState.STOPPED, raw=output)
        if state_name in ("START_PENDING", "CONTINUE_PENDING"):
            return ServiceStatus(
                ServiceState.RUNNING, raw=output, message=f"Служба запускается ({state_name})."
            )
        if state_name in ("STOP_PENDING", "PAUSE_PENDING", "PAUSED"):
            return ServiceStatus(
                ServiceState.STOPPED, raw=output, message=f"Служба останавливается ({state_name})."
            )
        return ServiceStatus(
            ServiceState.UNKNOWN, raw=output, message="Не удалось разобрать состояние службы."
        )

    def _wait_for_state(self, target: ServiceState, timeout: float = STATE_WAIT_TIMEOUT) -> bool:
        """Ждёт перехода службы в нужное состояние."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.get_status().state is target:
                return True
            time.sleep(0.4)
        return self.get_status().state is target

    def _wait_until_uninstalled(self, timeout: float = STATE_WAIT_TIMEOUT) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.get_status().state is ServiceState.NOT_INSTALLED:
                return True
            time.sleep(0.4)
        return self.get_status().state is ServiceState.NOT_INSTALLED

    # -- старт / стоп ------------------------------------------------------
    def start(self) -> tuple[bool, str]:
        """Запускает службу."""
        status = self.get_status()
        if status.state is ServiceState.NOT_INSTALLED:
            return False, "Служба zapret не установлена. Сначала примените стратегию."
        if status.state is ServiceState.RUNNING and not status.message:
            return True, "Служба уже запущена."

        code, output = self._sc("start", self.service_name)
        if code != 0 and "1056" not in output:  # 1056 — уже запущена
            if is_access_denied(output):
                return False, ADMIN_HINT
            return False, f"Не удалось запустить службу:\n{output}"

        if self._wait_for_state(ServiceState.RUNNING):
            return True, "Служба запущена."

        # Состояние RUNNING не дождались. По выводу `sc start` этого не видно:
        # он показывает состояние сразу после запроса («4 RUNNING»), хотя
        # служба могла успеть упасть. Поэтому смотрим, что с ней сейчас.
        current = self.get_status()
        log.warning(
            "Служба не перешла в RUNNING за %.0f с: state=%s, message=%s",
            STATE_WAIT_TIMEOUT,
            current.state,
            current.message or "-",
        )

        processes = self._winws_processes()
        service_owned = [pid for pid, parent in processes if parent == "services.exe"]
        manual = [(pid, parent) for pid, parent in processes if parent != "services.exe"]
        if service_owned:
            # Обход поднят самой службой, просто SCM не успел отрапортовать.
            return True, "Служба запущена (процесс движка работает)."
        if manual:
            # winws уже работает вне службы — типично, если батник запускали
            # вручную. Второй экземпляр с тем же фильтром winws не поднимает
            # («A copy of winws is already running with the same filter»),
            # поэтому служба сразу останавливается.
            pids = ", ".join(str(pid) for pid, _parent in manual)
            return False, (
                f"Служба не запустилась: уже работает процесс winws2.exe/winws.exe (PID {pids}), "
                "запущенный вне службы — обычно это ручной запуск батника.\n\n"
                "Второй экземпляр winws с тем же фильтром не поднимается.\n"
                "Закройте найденный процесс winws2.exe/winws.exe и повторите запуск."
            )
        if current.state is ServiceState.STOPPED:
            return False, self._stopped_message()

        if current.message:
            return False, f"Служба не перешла в состояние «Работает»: {current.message}"
        return False, f"Служба не перешла в состояние «Работает».\n{output}"

    def _stopped_message(self) -> str:
        """Объяснение для случая «служба стартовала и сразу упала».

        SCM пишет в журнал только «служба неожиданно прервана» — причину
        знает сам ``winws.exe``. Поэтому его запускают ещё раз с теми же
        аргументами (взятыми из ImagePath службы) и показывают его вывод:
        без этого пользователю остаётся только гадать.
        """
        head = (
            "Служба запустилась и сразу остановилась — процесс движка завершился.\n\n"
            "Что проверить:\n"
            "• журнал в разделе «Логи»;\n"
            "• не заняты ли порты другим VPN, прокси или вторым экземпляром запрета;\n"
            "• что папка запрета полная: есть bin\\winws2.exe (или winws.exe) и папка lists."
        )
        probe = self._probe_winws()
        if not probe:
            return head
        return f"{head}\n\nwinws сообщает:\n{probe}"

    def _image_path_text(self) -> str:
        """Значение ``ImagePath`` службы (полная команда запуска) или ``""``.

        Реестр читается напрямую: ``sc qc`` печатает ключи по-разному в
        зависимости от языка Windows, а имя значения ``ImagePath`` одинаково
        всегда.
        """
        try:
            import winreg

            path = rf"SYSTEM\CurrentControlSet\Services\{self.service_name}"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                image, _kind = winreg.QueryValueEx(key, "ImagePath")
        except (OSError, ImportError):
            log.debug("Не удалось прочитать ImagePath службы", exc_info=True)
            return ""
        return str(image or "").strip()

    def _image_path_tokens(self) -> list[str]:
        """ImagePath, разбитый на токены (первый — сам exe)."""
        text = self._image_path_text()
        if not text:
            return []
        import shlex

        try:
            tokens = shlex.split(text, posix=False)
        except ValueError:
            return []
        return [token.strip('"') for token in tokens]

    def service_exe(self) -> Path | None:
        """Путь к движку, с которым установлена служба.

        После обновления запрета на 2.0 служба запускает ``winws2.exe``;
        диагностике нужен именно он, а не жёстко прописанный ``winws.exe``.
        """
        tokens = self._image_path_tokens()
        if not tokens:
            return None
        return Path(tokens[0])

    def service_arguments(self) -> list[str]:
        """Аргументы движка из конфигурации службы (``ImagePath`` в реестре)."""
        return self._image_path_tokens()[1:]

    def _probe_winws(self, timeout: float = PROBE_TIMEOUT_SEC) -> str:
        """Запускает движок с аргументами службы и возвращает его вывод.

        Запускается тот же exe, что прописан в ImagePath (``winws2.exe`` в
        сборках 2.0), иначе диагностика падения была бы бессмысленной.

        Процесс убивается принудительно: даже если он поднимется, оставлять
        второй экземпляр нельзя — он начнёт перехватывать трафик в обход
        службы. Пустая строка — вывода нет или проверить не удалось.
        """
        winws = self.service_exe()
        if winws is None or not winws.is_file():
            # Служба не установлена или ImagePath не читается — берём движок
            # из папки запрета, предпочитая новый.
            for name in ("winws2.exe", "winws.exe"):
                candidate = self.zapret_path / "bin" / name
                if candidate.is_file():
                    winws = candidate
                    break
        if winws is None or not winws.is_file():
            return ""
        args = self.service_arguments()
        if not args:
            return ""

        try:
            process = subprocess.Popen(
                [str(winws), *args],
                cwd=str(winws.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            log.debug("Не удалось запустить winws для диагностики", exc_info=True)
            return f"(не удалось запустить winws: {exc})"

        try:
            raw, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            raw, _ = process.communicate()
            return "(winws не завершился за отведённое время — аргументы приняты)"
        finally:
            if process.poll() is None:  # страховка: процесс не должен остаться
                process.kill()

        text = (raw or b"").decode("cp866", errors="replace").strip()
        if not text:
            return ""
        log.warning("Диагностический запуск winws: %s", text[-1500:])
        tail = text.splitlines()[-PROBE_LINES:]
        return "\n".join(tail)

    def _winws_processes(self) -> list[tuple[int, str]]:
        """Процессы ``winws*``: пары ``(pid, имя родителя в нижнем регистре)``.

        Родитель отделяет обход, поднятый службой (``services.exe``), от
        запущенного вручную батником (``cmd.exe``): во втором случае второй
        экземпляр winws уже не поднимется — у него тот же фильтр.

        Без ``psutil`` список пуст, и решение принимает только SCM.
        """
        try:
            import psutil  # ленивый импорт: без пакета приложение работает
        except ImportError:
            log.debug("psutil не установлен — проверка winws.exe недоступна")
            return []

        found: list[tuple[int, str]] = []
        try:
            for process in psutil.process_iter(["name", "ppid"]):
                try:
                    info = process.info or {}
                    name = str(info.get("name") or "").lower()
                    if not name.startswith("winws"):
                        continue
                    parent_name = ""
                    try:
                        parent_name = psutil.Process(info.get("ppid")).name().lower()
                    except (psutil.Error, OSError):
                        parent_name = ""
                    found.append((process.pid, parent_name))
                except (psutil.Error, OSError):
                    continue  # процесс завершился, пока его читали
        except (psutil.Error, OSError):
            log.debug("Не удалось перечислить процессы", exc_info=True)
        return found

    def stop(self) -> tuple[bool, str]:
        """Останавливает службу."""
        status = self.get_status()
        if status.state is ServiceState.NOT_INSTALLED:
            return False, "Служба zapret не установлена."
        if status.state is ServiceState.STOPPED and not status.message:
            return True, "Служба уже остановлена."

        code, output = self._sc("stop", self.service_name)
        if code != 0 and "1062" not in output:  # 1062 — ещё не запущена
            if is_access_denied(output):
                return False, ADMIN_HINT
            return False, f"Не удалось остановить службу:\n{output}"

        if self._wait_for_state(ServiceState.STOPPED):
            return True, "Служба остановлена."
        return False, f"Служба не перешла в состояние «Остановлена».\n{output}"

    def restart(self) -> tuple[bool, str]:
        """Перезапускает службу."""
        status = self.get_status()
        if status.state is ServiceState.NOT_INSTALLED:
            return False, "Служба zapret не установлена. Сначала примените стратегию."

        if status.state is ServiceState.RUNNING:
            ok, message = self.stop()
            if not ok:
                return False, f"Не удалось остановить службу перед перезапуском.\n{message}"
        ok, message = self.start()
        if not ok:
            return False, f"Не удалось запустить службу после остановки.\n{message}"
        return True, "Служба перезапущена."

    # -- текущая стратегия -------------------------------------------------
    def get_current_strategy(self) -> str | None:
        """Имя стратегии, с которой установлена служба (из реестра).

        service.bat пишет в параметр ``zapret-discord-youtube`` имя файла
        стратегии без расширения, например ``general (ALT11)``.

        Именно этот метод читает активную стратегию тестер
        (``core.strategy_tester``): в режиме «Проверить текущую» он проверяет
        её, не переключая службу, а в режиме «Тестировать все» — запоминает,
        чтобы вернуть после теста.
        """
        code, output = self._run(
            [
                "reg.exe",
                "query",
                SERVICE_REGISTRY_KEY,
                "/v",
                STRATEGY_REGISTRY_VALUE,
            ]
        )
        if code != 0:
            log.debug("Не удалось прочитать стратегию из реестра: %s", output)
            return None
        # Вывод: "    zapret-discord-youtube    REG_SZ    general (ALT11)"
        match = re.search(
            rf"{re.escape(STRATEGY_REGISTRY_VALUE)}\s+REG_SZ\s+(.+)", output, re.IGNORECASE
        )
        if not match:
            return None
        return match.group(1).strip() or None

    def get_installed_strategy(self) -> str | None:
        """Прежнее имя :meth:`get_current_strategy` — оставлено для совместимости."""
        return self.get_current_strategy()

    # -- установка / удаление ---------------------------------------------
    def _stop_if_running(self) -> None:
        if self.get_status().state is ServiceState.RUNNING:
            self.stop()

    def _kill_winws(self) -> None:
        """Гасит оставшиеся процессы движка (как это делает service.bat 2.0)."""
        for name in ("winws2.exe", "winws.exe"):
            code, output = self._run(["taskkill.exe", "/IM", name, "/F"])
            if code == 0:
                log.info("Процесс %s остановлен принудительно.", name)

    def remove(self) -> tuple[bool, str]:
        """Останавливает и удаляет службу zapret."""
        if not is_admin():
            return False, ADMIN_HINT

        status = self.get_status()
        if status.state is ServiceState.NOT_INSTALLED:
            return True, "Служба zapret и так не установлена."

        self._stop_if_running()

        code, output = self._sc("delete", self.service_name)
        if code != 0 and not any(m in output.lower() for m in _NOT_INSTALLED_MARKERS):
            if is_access_denied(output):
                return False, ADMIN_HINT
            return False, f"Не удалось удалить службу:\n{output}"

        # Windows помечает службу удалённой не мгновенно.
        time.sleep(SERVICE_DELETE_DELAY_SEC)
        self._wait_until_uninstalled()
        self._kill_winws()

        if self.get_status().state is ServiceState.NOT_INSTALLED:
            return True, "Служба zapret удалена."
        return False, (
            "Служба помечена на удаление, но Windows ещё не завершила удаление.\n"
            "Подождите несколько секунд и обновите статус."
        )

    def install(self, strategy_path: Path | str, display_name: str | None = None) -> tuple[bool, str]:
        """Устанавливает (или переустанавливает) службу с указанной стратегией.

        Порядок важен: сначала удаляется старая служба, затем пауза 2 секунды
        (иначе Windows не даёт создать службу с тем же именем), и только потом
        ``sc create`` с аргументами выбранной стратегии.
        """
        strategy_path = Path(strategy_path)
        if not is_admin():
            return False, ADMIN_HINT
        if not strategy_path.is_file():
            return False, f"Файл стратегии не найден:\n{strategy_path}"

        if not is_zapret_dir(self.zapret_path):
            return False, (
                f"Папка запрета не найдена или не похожа на запрет:\n{self.zapret_path}\n\n"
                "Укажите папку в разделе «Настройки» "
                f"(нужен файл {SERVICE_BAT_NAME} или bin\\winws.exe / winws2.exe)."
            )

        engine = strategy_engine(strategy_path)
        winws = engine_exe(self.zapret_path, engine)
        if not winws.is_file():
            name = winws.name
            return False, (
                f"Не найден {name}:\n{winws}\n\n"
                "Проверьте путь к папке запрета в разделе «Настройки» и что "
                "сборка распакована полностью."
            )

        try:
            args = build_winws_args(strategy_path, self.zapret_path)
        except (OSError, ValueError) as exc:
            log.exception("Не удалось разобрать стратегию %s", strategy_path)
            return False, f"Не удалось разобрать стратегию:\n{exc}"

        # 1. Удаляем старую службу.
        self._stop_if_running()
        code, output = self._sc("delete", self.service_name)
        if code != 0 and not any(m in output.lower() for m in _NOT_INSTALLED_MARKERS):
            log.warning("sc delete вернул ошибку: %s", output)
        time.sleep(SERVICE_DELETE_DELAY_SEC)
        self._wait_until_uninstalled()
        self._kill_winws()

        # 2. Создаём службу с аргументами стратегии.
        # service.bat 2.0 перед созданием включает TCP timestamps — без них
        # winws2 не может опираться на TCP-опции при обходе DPI.
        if engine == "winws2":
            code, output = self._run(
                ["netsh", "interface", "tcp", "set", "global", "timestamps=enabled"]
            )
            if code != 0:
                log.debug("Не удалось включить TCP timestamps: %s", output)

        bin_path = f'"{winws}" {args}'
        code, output = self._sc(
            "create",
            self.service_name,
            "binPath=",
            bin_path,
            "DisplayName=",
            display_name or SERVICE_DISPLAY_NAME,
            "start=",
            "auto",
        )
        if code != 0:
            if is_access_denied(output):
                return False, ADMIN_HINT
            return False, f"Не удалось создать службу:\n{output}"

        self._sc("description", self.service_name, SERVICE_DESCRIPTION)

        # 3. Запоминаем выбранную стратегию — так же, как service.bat.
        code, output = self._run(
            [
                "reg.exe",
                "add",
                SERVICE_REGISTRY_KEY,
                "/v",
                STRATEGY_REGISTRY_VALUE,
                "/t",
                "REG_SZ",
                "/d",
                strategy_path.stem,
                "/f",
            ]
        )
        if code != 0:
            log.warning("Не удалось записать стратегию в реестр: %s", output)

        # 4. Запускаем.
        started, start_message = self.start()
        if not started:
            return False, (
                "Служба создана, но запустить её не удалось.\n"
                f"{start_message}\n\nСтратегия: {strategy_path.stem}"
            )

        return True, (
            f"Служба zapret установлена и запущена.\nСтратегия: {strategy_path.stem}"
        )


# ---------------------------------------------------------------------------
#  Автозапуск
# ---------------------------------------------------------------------------
class AutostartManager:
    """Автозапуск GUI при входе в систему.

    Живёт в core/service_manager.py, потому что это системная интеграция
    (реестр/Startup), а не логика интерфейса, а структура проекта задана
    фиксированным списком файлов.

    Ярлык (.lnk) создаётся через COM-объект WScript.Shell средствами
    PowerShell — это не требует pywin32 и не показывает окно консоли: при
    запуске из исходников цель ярлыка — ``pythonw.exe``, а в собранном
    приложении — сам ``ZapretGUI.exe`` (см. :meth:`_pythonw`). Если PowerShell
    недоступен, создаётся резервный .cmd-файл.
    """

    def __init__(self, app_dir: Path | None = None, startup_dir: Path | None = None) -> None:
        self.app_dir = Path(app_dir) if app_dir else Path(__file__).resolve().parent.parent
        self.startup_dir = Path(startup_dir) if startup_dir else Path(STARTUP_DIR)

    @property
    def lnk_path(self) -> Path:
        return self.startup_dir / AUTOSTART_LNK_NAME

    @property
    def cmd_path(self) -> Path:
        return self.startup_dir / AUTOSTART_CMD_NAME

    def _pythonw(self) -> Path:
        """Что запускать: exe приложения (в сборке) или pythonw.exe (из исходников).

        В собранном PyInstaller-приложении ``sys.executable`` — это сам
        ``ZapretGUI.exe``: запускать его как скрипт (с аргументом ``main.py``)
        нельзя, поэтому в сборке используется он сам и без аргументов.
        """
        if getattr(sys, "frozen", False):
            return Path(sys.executable)
        candidate = Path(sys.executable).with_name("pythonw.exe")
        if candidate.is_file():
            return candidate
        return Path(sys.executable)

    @property
    def main_script(self) -> Path | None:
        """Скрипт запуска. ``None`` — сборка exe (запускается сам exe)."""
        if getattr(sys, "frozen", False):
            return None
        return self.app_dir / "main.py"

    def _launch_arguments(self) -> str:
        """Аргументы командной строки для ярлыка/автозапуска."""
        script = self.main_script
        if script is None:
            return ""
        return chr(34) + str(script) + chr(34)

    def is_enabled(self) -> bool:
        try:
            return self.lnk_path.is_file() or self.cmd_path.is_file()
        except OSError:
            return False

    def _create_shortcut(self) -> tuple[bool, str]:
        def ps_quote(value: str) -> str:
            return "'" + str(value).replace("'", "''") + "'"

        script = (
            "$ws = New-Object -ComObject WScript.Shell; "
            f"$sc = $ws.CreateShortcut({ps_quote(self.lnk_path)}); "
            f"$sc.TargetPath = {ps_quote(self._pythonw())}; "
            f"$sc.Arguments = {ps_quote(self._launch_arguments())}; "
            f"$sc.WorkingDirectory = {ps_quote(self.app_dir)}; "
            f"$sc.Description = {ps_quote('Zapret GUI')}; "
            f"$sc.IconLocation = {ps_quote(str(self._pythonw()) + ',0')}; "
            "$sc.Save()"
        )
        code, output = run_command(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            timeout=30,
        )
        if code != 0 or not self.lnk_path.is_file():
            return False, output or f"PowerShell вернул код {code}."
        return True, ""

    def _create_cmd(self) -> tuple[bool, str]:
        arguments = self._launch_arguments()
        command = f'"{self._pythonw()}"' + (f" {arguments}" if arguments else "")
        content = (
            "@echo off\r\n"
            "rem Автозапуск Zapret GUI (создано приложением Zapret GUI)\r\n"
            f'start "" {command}\r\n'
        )
        try:
            self.cmd_path.write_text(content, encoding="cp866", errors="replace")
        except OSError as exc:
            return False, f"Не удалось создать {self.cmd_path}: {exc}"
        return True, ""

    def enable(self) -> tuple[bool, str]:
        """Включает автозапуск. Возвращает (успех, сообщение)."""
        script = self.main_script
        if script is not None and not script.is_file():
            return False, f"Не найден файл запуска: {script}"
        try:
            self.startup_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return False, f"Не удалось открыть папку автозапуска:\n{self.startup_dir}\n{exc}"

        self.disable()

        ok, error = self._create_shortcut()
        if ok:
            log.info("Автозапуск включён: %s", self.lnk_path)
            return True, f"Автозапуск включён.\nЯрлык: {self.lnk_path}"

        log.warning("Не удалось создать ярлык (%s), пробую .cmd", error)
        ok, cmd_error = self._create_cmd()
        if ok:
            return True, f"Автозапуск включён (резервный способ).\nФайл: {self.cmd_path}"
        return False, (
            f"Не удалось включить автозапуск.\nЯрлык: {error}\nФайл: {cmd_error}"
        )

    def disable(self) -> tuple[bool, str]:
        """Выключает автозапуск, удаляя созданные файлы."""
        removed: list[str] = []
        errors: list[str] = []
        for path in (self.lnk_path, self.cmd_path):
            try:
                if path.is_file():
                    path.unlink()
                    removed.append(path.name)
            except OSError as exc:
                errors.append(f"{path.name}: {exc}")

        if errors:
            return False, "Не удалось удалить файлы автозапуска:\n" + "\n".join(errors)
        if removed:
            log.info("Автозапуск выключен (%s)", ", ".join(removed))
            return True, "Автозапуск выключен."
        return True, "Автозапуск и так выключен."
