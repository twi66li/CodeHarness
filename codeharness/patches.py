"""Parse and apply multi-file patches with staged replacement and rollback."""

import os
from pathlib import Path
import re
import tempfile
from typing import TYPE_CHECKING

from .workspace_files import ToolError

if TYPE_CHECKING:
    from .tools import Workspace


def read_patch_hunks(lines, index, path, at_boundary=None):
    hunks = []
    while index < len(lines) and lines[index].startswith("@@"):
        head = lines[index].rstrip("\n")
        number = len(hunks) + 1
        if head != "@@" and "@@" not in head[2:]:
            raise ToolError(f"{path} 的第 {number} 个片段头无效，请使用 @@ 或完整的 @@ ... @@")
        location = re.match(r"@@\s*-(\d+)(?=[,\s]|$)", head)
        offset = int(location[1]) if location else None
        index += 1
        before, after = [], []
        while index < len(lines):
            raw = lines[index]
            if raw.startswith("@@") or (at_boundary is not None and at_boundary(index)):
                break
            if raw == "\n":
                raw = " \n"
            sign, line = raw[0], raw[1:]
            if sign not in {" ", "+", "-"}:
                raise ToolError(f"{path} 的第 {number} 个片段缺少正文前缀，请用空格、- 或 +")
            index += 1
            if index < len(lines) and lines[index].rstrip("\n") == "\\ No newline at end of file":
                line = line.removesuffix("\n")
                index += 1
            elif not line.endswith("\n"):
                line += "\n"
            if sign != "+":
                before.append(line)
            if sign != "-":
                after.append(line)
        if not (before or after):
            raise ToolError(f"{path} 的第 {number} 个片段没有正文")
        if offset is None and not before:
            raise ToolError(f"{path} 的第 {number} 个片段为纯插入，请提供旧文件起始行号")
        hunks.append((offset, before, after))
    if not hunks:
        raise ToolError(f"{path} 没有补丁片段")
    return hunks, index


def parse_openai_patch(lines):
    if any(line.startswith("*** Move to:") for line in lines):
        raise ToolError("OpenAI 风格补丁不支持 *** Move to:")
    index = 0
    while index < len(lines):
        heading = lines[index].rstrip("\n")
        operation, separator, path = heading.partition(": ")
        if not separator or not path or path == "/dev/null":
            raise ToolError(f"无效的 OpenAI 补丁文件头：{heading}")
        index += 1
        start = index
        while index < len(lines) and not lines[index].startswith("*** "):
            index += 1
        body = lines[start:index]
        if operation == "*** Update File":
            hunks, end = read_patch_hunks(body, 0, path)
            if end != len(body):
                raise ToolError(f"{path} 的补丁有未识别的正文")
            yield path, path, hunks
        elif operation == "*** Add File":
            if any(not line.startswith("+") for line in body):
                raise ToolError(f"{path} 的 Add File 正文每行都需要 +")
            yield "/dev/null", path, [(0, [], [line[1:] for line in body])]
        elif operation == "*** Delete File":
            if any(line.strip() for line in body):
                raise ToolError(f"{path} 的 Delete File 不接受正文")
            yield path, "/dev/null", None
        else:
            raise ToolError(f"无效的 OpenAI 补丁操作：{operation}")


def parse_unified_patch(patch: str, workspace: "Workspace"):
    lines = patch.replace("\r\n", "\n").splitlines(keepends=True)
    first = next((i for i, line in enumerate(lines) if line.strip()), len(lines))
    last = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip()), None)
    has_end = last is not None and lines[last].rstrip("\n") in {"*** End Patch", "--- End Patch"}
    if first < len(lines) and lines[first].rstrip("\n") == "*** Begin Patch":
        if not has_end:
            raise ToolError("OpenAI 风格补丁缺少 *** End Patch")
        yield from parse_openai_patch(lines[first + 1:last])
        return
    if has_end:
        lines = lines[:last]
    metadata = ("diff --git ", "index ", "new file mode ", "deleted file mode ")

    def is_file(path):
        try:
            return workspace.path(path).is_file()
        except ToolError:
            return False

    def headers(index):
        if index + 1 >= len(lines) or not lines[index].startswith("--- "):
            return None
        old = lines[index][4:].rstrip("\n").split("\t", 1)[0]
        following = lines[index + 1]
        if following.startswith("@@"):
            if old.startswith("a/") and not is_file(old):
                old = old[2:]
            return old, old, index + 1
        if not following.startswith("+++ "):
            return None
        new = following[4:].rstrip("\n").split("\t", 1)[0]
        if old.startswith("a/") and (new.startswith("b/") or new == "/dev/null"):
            old = old[2:]
        if new.startswith("b/") and (old == "/dev/null" or old == new[2:]):
            new = new[2:]
        return old, new, index + 2

    def at_boundary(index):
        if lines[index].startswith(metadata):
            return True
        candidate = headers(index)
        return candidate is not None and (candidate[0] == "/dev/null" or is_file(candidate[0]))

    index = 0
    while index < len(lines):
        if not lines[index].strip() or lines[index].startswith(metadata):
            index += 1
            continue
        header = headers(index)
        if header is None:
            raise ToolError(f"补丁第 {index + 1} 行缺少成对的文件头，请使用 --- 路径和 +++ 路径")
        old, new, index = header
        if not old or not new or (old != new and "/dev/null" not in (old, new)) or old == new == "/dev/null":
            raise ToolError("文件头必须指向同一文件，新增或删除用 /dev/null")
        hunks, index = read_patch_hunks(lines, index, new if old == "/dev/null" else old, at_boundary)
        yield old, new, hunks


def patch_text(path: str, text: str, hunks) -> str:
    lines = text.replace("\r\n", "\n").splitlines(keepends=True)
    shift = 0
    for number, (offset, old, new) in enumerate(hunks, 1):
        if old:
            positions = [i for i, line in enumerate(lines) if line == old[0] and lines[i:i + len(old)] == old]
            if not positions:
                raise ToolError(f"{path} 的第 {number} 个片段未找到原文，请重新读取文件后用 edit_file 或补充正确上下文")
            nearest = positions
            if offset is not None and len(positions) > 1:
                hint = max(offset - 1, 0) + shift
                distance = min(abs(i - hint) for i in positions)
                nearest = [i for i in positions if abs(i - hint) == distance]
            if len(nearest) != 1:
                numbers = ", ".join(str(i + 1) for i in positions)
                raise ToolError(f"{path} 的第 {number} 个片段匹配多处，起始行：{numbers}，请用 edit_file 或补充更多上下文")
            position = nearest[0]
        else:
            position = offset + shift
            if not 0 <= position <= len(lines):
                raise ToolError(f"{path} 的第 {number} 个插入位置无效")
        lines[position:position + len(old)] = new
        shift += len(new) - len(old)
    updated = "".join(lines)
    return updated.replace("\n", "\r\n") if "\r\n" in text else updated


def replace_patch_files(updates):
    staged, applied = [], []
    temporary = []

    def stage(path, content, mode):
        if content is None:
            return None
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".codeharness-patch-", delete=False) as stream:
            temp = Path(stream.name)
            temporary.append(temp)
            stream.write(content)
        temp.chmod(mode)
        return temp

    try:
        for _, path, before, after in updates:
            path.parent.mkdir(parents=True, exist_ok=True)
            mode = path.stat().st_mode & 0o777 if before is not None else 0o644
            staged.append((path, before, stage(path, before, mode), stage(path, after, mode)))
        for path, before, backup, after in staged:
            current = path.read_bytes() if path.exists() else None
            if current != before:
                raise ToolError(f"补丁验证后文件已变化：{path.name}")
            if after is None:
                path.unlink()
            elif before is None:
                try:
                    os.link(after, path)
                except FileExistsError:
                    raise
                except OSError:
                    with path.open("xb") as stream:
                        applied.append((path, backup))
                        stream.write(after.read_bytes())
                    path.chmod(after.stat().st_mode & 0o777)
                    continue
            else:
                os.replace(after, path)
            applied.append((path, backup))
    except (OSError, ToolError):
        for path, backup in reversed(applied):
            if backup is None:
                path.unlink()
            else:
                os.replace(backup, path)
        raise
    finally:
        for path in temporary:
            path.unlink(missing_ok=True)
