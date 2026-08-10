"""Background-safe attachment and folder preparation helpers."""

from __future__ import annotations

import multiprocessing
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Iterable, Mapping


def prepare_message_text(
    base_text: str,
    attachments: Iterable[Path],
    vi_folders: Iterable[Mapping[str, object]],
    *,
    max_input_chars: int,
    stop_event: object = None,
) -> str:
    paths = list(attachments)
    folders = list(vi_folders)
    text_file_count = sum(1 for path in paths if path.suffix.lower() != ".vi")
    file_char_limit = max(
        2000,
        min(
            12000,
            int(max_input_chars) // max(2, text_file_count + 1),
        ),
    )
    blocks: list[str] = []
    for path in paths:
        if _stopped(stop_event):
            break
        if path.suffix.lower() == ".vi":
            blocks.append(
                "\n\n本地 VI 路径：`{}`\n请使用本地工具读取该 VI。".format(
                    path.resolve()
                )
            )
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(content) > file_char_limit:
            marker = "\n...[附件中间内容已压缩；原文件仍保留在本地路径]...\n"
            remaining = max(200, file_char_limit - len(marker))
            head = remaining // 2
            content = content[:head] + marker + content[-(remaining - head):]
        blocks.append("\n\n文件：{}\n```\n{}\n```".format(path.name, content))
    for item in folders:
        if _stopped(stop_event):
            break
        folder = Path(str(item.get("path"))).resolve()
        count = int(item.get("count", 0))
        blocks.append(
            "\n\n本地 VI 文件夹：`{}`\n"
            "递归发现 {} 个 VI。请使用本地批量工具解析该文件夹中的全部 VI。".format(
                folder,
                count,
            )
        )
    return str(base_text or "").strip() + "".join(blocks)


def prepare_message_text_cancellable(
    base_text: str,
    attachments: Iterable[Path],
    vi_folders: Iterable[Mapping[str, object]],
    *,
    max_input_chars: int,
    stop_event: object = None,
) -> str:
    """Prepare text attachments in a process that can be terminated on stop."""

    paths = list(attachments)
    folders = [dict(item) for item in vi_folders]
    if not any(path.suffix.lower() != ".vi" for path in paths):
        return prepare_message_text(
            base_text,
            paths,
            folders,
            max_input_chars=max_input_chars,
            stop_event=stop_event,
        )
    if _stopped(stop_event):
        raise CancelledError()

    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(
        target=_prepare_message_process,
        args=(
            sender,
            str(base_text or ""),
            [str(path) for path in paths],
            folders,
            int(max_input_chars),
        ),
        name="lvagent-attachment-reader",
        daemon=True,
    )
    started = False
    try:
        process.start()
        started = True
        sender.close()
        while True:
            if _stopped(stop_event):
                raise CancelledError()
            if receiver.poll(0.05):
                status, value = receiver.recv()
                if status == "ok":
                    return str(value)
                raise RuntimeError(str(value))
            if not process.is_alive():
                if receiver.poll():
                    continue
                raise RuntimeError(
                    "attachment reader exited with code {}".format(
                        process.exitcode
                    )
                )
    finally:
        try:
            sender.close()
        except OSError:
            pass
        receiver.close()
        if started:
            if process.is_alive():
                process.terminate()
            process.join(timeout=1.0)


def _prepare_message_process(
    connection: object,
    base_text: str,
    attachments: list[str],
    vi_folders: list[dict[str, object]],
    max_input_chars: int,
) -> None:
    try:
        value = prepare_message_text(
            base_text,
            [Path(path) for path in attachments],
            vi_folders,
            max_input_chars=max_input_chars,
        )
        connection.send(("ok", value))
    except BaseException as exc:
        try:
            connection.send(
                (
                    "error",
                    "{}: {}".format(type(exc).__name__, exc),
                )
            )
        except Exception:
            pass
    finally:
        connection.close()


def _stopped(stop_event: object) -> bool:
    return bool(
        stop_event is not None
        and getattr(stop_event, "is_set", lambda: False)()
    )
