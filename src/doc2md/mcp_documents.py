"""MCP document operations. Only spawned workers open documents or publish files."""
import base64
import os
import re
import stat
import unicodedata
from contextlib import contextmanager
from pathlib import Path

from . import AiOptions, ConvertOptions, SUPPORTED_EXTENSIONS, batch, convert, inspect
from ._paths import is_within, same_folder
from .errors import CloudDisabled, CorruptDocument, EncryptedDocument, InvalidOptions, UnsupportedFormat
from .export import ExportRecord, file_identity, publish_output
from .screen import screen
from .security import LimitExceeded, PathDenied, opaque, untrusted


def page_slice(text, pages):
    if not pages:
        return text
    markers = list(re.finditer(r"(?m)^\[\[PAGE_START: (\d+)\]\]$", text))
    start, end = pages["start"], pages["end"]
    if not markers:
        raise InvalidOptions()
    first = int(markers[0][1])
    if not first <= start <= end < first + len(markers) or any(
            int(m[1]) != i for i, m in enumerate(markers, first)):
        raise InvalidOptions()
    stop = end - first + 1
    return text[markers[start - first].start():markers[stop].start() if stop < len(markers) else None]


def window(text, source_id, args):
    text = page_slice(text, args.get("pages"))
    offset = args["offset"]
    end = min(offset + args["max_chars"], len(text))
    return dict(text=untrusted(source_id, text[offset:end]), offset=offset, total_chars=len(text),
                next_offset=end if end < len(text) else None, page_range=args.get("pages"))


@contextmanager
def pdf(path, limits, *, encrypted=False):
    import pymupdf
    if path.suffix.lower() != ".pdf":
        raise UnsupportedFormat()
    try:
        doc = pymupdf.open(path)
    except Exception:
        raise CorruptDocument() from None
    with doc:
        if doc.is_encrypted and not encrypted:
            raise EncryptedDocument()
        if len(doc) > limits.max_pages:
            raise LimitExceeded()
        yield doc


def examine(policy, egress, tool, args):
    path = policy.check(args["path"])
    source_id = opaque(path)
    egress.audit(tool, path)
    with policy.snapshot(path) as copy:
        if tool == "read_markdown":
            if path.suffix.lower() not in (".md", ".markdown"):
                raise UnsupportedFormat()
            return window(copy.read_text("utf-8"), source_id, args)
        if tool == "inspect_document":
            if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                raise UnsupportedFormat()
            if path.suffix.lower() == ".pdf":
                with pdf(copy, policy.limits, encrypted=True):
                    pass
            report = inspect(copy)
            low = [p.number for p in report.pages if p.chars < 40]
            chars = sum(p.chars for p in report.pages)
            return dict(source_id=source_id, format=report.source.format, size_bytes=report.source.size_bytes,
                        sha256=report.source.sha256, page_count=report.source.page_count,
                        encrypted=report.encrypted, has_text_layer=bool(chars), low_text_pages=low,
                        est_tokens=(chars + 3) // 4 if report.pages else None,
                        recommended_mode="local_ocr")
        with pdf(copy, policy.limits) as doc:
            if tool == "screen_hidden_text":
                return screen(doc, source_id, args["include_text"])
            if args["page"] > len(doc):
                raise InvalidOptions()
            page = doc[args["page"] - 1]
            w, h = page.rect.width * args["dpi"] / 72, page.rect.height * args["dpi"] / 72
            if max(w, h) > 10000 or w * h > 12_000_000:
                raise LimitExceeded()
            image = page.get_pixmap(dpi=args["dpi"])
            data = image.tobytes("png")
            if len(data) > 8 << 20:
                raise LimitExceeded()
            return dict(width=image.width, height=image.height, source_id=source_id,
                        trust="untrusted", png=base64.b64encode(data).decode("ascii"))


def _target(policy, value, overwrite):
    # Authorize the parent before classifying a leaf, without resolving a link.
    if overwrite:
        path = Path(value)
        parent = policy.check(path.parent, directory=True, write=True)
        try:
            info = (parent / path.name).lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise FileExistsError()
    return policy.check(value, write=True)


def _item(policy, source, target, overwrite, skip_existing=False):
    source = policy.check(source)
    if source.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise UnsupportedFormat()
    item = dict(source=str(source))
    if target:
        target = _target(policy, target, overwrite)
        expected = file_identity(target)
        if expected and source.samefile(target):
            if overwrite:
                raise FileExistsError()
            raise PathDenied()
        item.update(target=str(target), expected=expected, overwrite=overwrite,
                    skip=bool(expected and skip_existing))
    return item


def plan(policy, args):
    mode = args["mode"]
    if mode not in ("local_ocr", "force_ocr", "local_ai"):
        raise CloudDisabled()
    spec = dict(mode=mode, items=[], format="markdown")
    if mode == "local_ai":
        model = os.getenv("DOC2MD_LOCAL_MODEL")
        if not model:
            raise InvalidOptions()
        from .providers import cloud_model
        if cloud_model(model):
            raise CloudDisabled()
        spec["model"] = model
    if "folder" not in args:
        path = policy.check(args["path"])
        if args.get("pages"):
            if path.suffix.lower() != ".pdf" or mode == "local_ai":
                raise InvalidOptions()
            spec["pages"] = args["pages"]
        output = args.get("output") or {}
        spec["format"] = output.get("format", "markdown")
        ext = batch.OUTPUT_SUFFIX[spec["format"]]
        target = output.get("path")
        if output.get("dir"):
            target = Path(output["dir"]) / (path.stem + ext)
        if target and Path(target).suffix.lower() != ext:
            raise InvalidOptions()
        spec["items"].append(_item(policy, path, target, output.get("overwrite", False)))
        return spec

    root = policy.check(args["folder"], directory=True)
    dest = policy.check(args["output_dir"] or root / "markdown", write=True, directory=True)
    if same_folder(root, dest):
        raise PathDenied()
    if dest.exists():
        with policy.directory(dest, write=True) as fd:
            if batch.MANIFEST in os.listdir(fd) and not batch.read_manifest(".", dir_fd=fd):
                raise PathDenied()
    child = is_within(dest, root)
    spec.update(folder=str(root), output_dir=str(dest))
    extensions = {"." + e.lower().lstrip(".") for e in args["extensions"]} or set(SUPPORTED_EXTENSIONS)
    if not extensions.issubset(SUPPORTED_EXTENSIONS):
        raise UnsupportedFormat()
    manifests, targets = {}, set()
    with policy.directory(root) as parent:
        for folder, dirs, names, fd in os.fwalk(".", dir_fd=parent):
            current = root / folder
            dirs[:] = sorted(d for d in dirs if not child or not is_within(current / d, dest))
            if not args["recursive"]:
                dirs.clear()
            if current == policy.private:
                dirs.clear()
                continue
            # fwalk visits parents first. Read every manifest and any
            # claimed export relative to its own held directory descriptor.
            manifests[current] = batch.read_manifest(".", dir_fd=fd)
            for name in sorted(names):
                source = current / name
                if source.suffix.lower() not in extensions:
                    continue
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                    # Keep no usable path to a rejected object in a resumable job.
                    spec["items"].append(dict(source_id=opaque(source), skip=True, reason=PathDenied.code))
                    if len(spec["items"]) > args["max_files"]:
                        raise LimitExceeded()
                    continue
                if policy.check(source) != source:
                    raise PathDenied()
                if batch._verified_export(source, root, manifests, dir_fd=fd):
                    continue
                target = dest / source.relative_to(root).with_suffix(".md")
                try:
                    item = _item(policy, source, target, args["overwrite"],
                                 args["skip_existing"] and not args["overwrite"])
                except FileExistsError:
                    item = dict(source=str(source), error="OUTPUT_EXISTS")
                key = unicodedata.normalize("NFD", str(target.parent.resolve() / target.name)).casefold()
                if (key in targets or not is_within(target.parent, dest)
                        or (not child and is_within(target.parent, root))):
                    raise PathDenied()
                targets.add(key)
                if len(spec["items"]) >= args["max_files"]:
                    raise LimitExceeded()
                spec["items"].append(item)
    return spec


def _publish(policy, spec, item, result):
    target = Path(item["target"])
    if _target(policy, target, item["overwrite"]) != target:
        raise PathDenied()
    source = Path(item["source"])
    dest = Path(spec.get("output_dir", target.parent))
    with policy.directory(dest, write=True) as fd:
        manifest = batch.read_manifest(".", dir_fd=fd)
        if not manifest and batch.MANIFEST in os.listdir(fd):
            raise PathDenied()
        record = ExportRecord(manifest.get(target.relative_to(dest).as_posix()))
    with policy.output_directory(target.parent):
        name = Path(target.name)
        if result.failed_pages:
            actual = publish_output(source, batch.partial_path(name), result.markdown, spec["format"],
                                    unique=True, record=record)
        else:
            actual = publish_output(source, name, result.markdown, spec["format"],
                                    overwrite=item["overwrite"], expected=item["expected"], record=record)
    actual = target.parent / actual.name
    with policy.output_directory(dest):
        import fcntl
        fd = os.open(".", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            batch.record_exports(".", {actual.relative_to(dest).as_posix(): record.digest})
        finally:
            os.close(fd)
    return str(actual)


def convert_one(policy, egress, spec, item, token, progress, checkpoint):
    source = Path(item["source"])
    ai = None
    if spec["mode"] == "local_ai":
        if spec["model"] != os.getenv("DOC2MD_LOCAL_MODEL"):
            raise InvalidOptions()
        ai = AiOptions(model=spec["model"], base_url=os.getenv("DOC2MD_LOCAL_URL", AiOptions.base_url))
    elif spec["mode"] not in ("local_ocr", "force_ocr"):
        raise CloudDisabled()
    options = ConvertOptions(force_ocr=spec["mode"] == "force_ocr", ai=ai, checkpoint_store=checkpoint)
    egress.audit("convert_folder" if spec.get("folder") else "convert_document", source,
                 "local" if ai is None else ai.provider)
    warnings, info, low = [], [], []
    pages = spec.get("pages")
    offset = pages["start"] - 1 if pages else 0
    with policy.snapshot(source) as copy:
        if copy.suffix.lower() == ".pdf":
            with pdf(copy, policy.limits) as doc:
                if pages:
                    if not offset < pages["end"] <= len(doc):
                        raise InvalidOptions()
                    doc.select(range(offset, pages["end"]))
                    selected = copy.parent / "pages"
                    selected.mkdir()
                    doc.save(selected / copy.name, garbage=4)
                    copy = selected / copy.name
                findings = screen(doc, opaque(source), limit=20, cancel=token)
                info = [dict(entry, page=entry["page"] + offset) for entry in findings["info"]]
                for warning in findings["warnings"]:
                    warning["page"] += offset
                    warnings.append(warning)
                if findings["truncated"]:
                    warnings.append({"code": "MORE_FINDINGS"})
                low = [p.number + 1 + offset for p in doc if len(p.get_text().strip()) < 40]
        result = convert(copy, options, progress=progress, cancel=token)
    token.raise_if_cancelled()
    if offset:
        from dataclasses import replace
        markdown = re.sub(r"(?m)^\[\[PAGE_START: (\d+)\]\]$",
                          lambda m: f"[[PAGE_START: {int(m[1]) + offset}]]", result.markdown)
        result = replace(result, markdown=markdown,
                         pages=tuple(replace(p, number=p.number + offset) for p in result.pages))
    output = _publish(policy, spec, item, result) if item.get("target") else None
    for warning in result.warnings[:20]:
        warnings.append(dict(code="CONVERSION_WARNING", text=untrusted(opaque(source), warning[:300])))
    return dict(status=result.status, output_path=output, chars=len(result.markdown),
                page_count=len(result.pages), method=result.method, warnings=warnings, info=info,
                low_text_pages=low, failed_pages=result.failed_pages, blank_pages=result.blank_pages,
                est_tokens=(len(result.markdown) + 3) // 4,
                tokens=result.usage.input_tokens + result.usage.output_tokens), result.markdown
