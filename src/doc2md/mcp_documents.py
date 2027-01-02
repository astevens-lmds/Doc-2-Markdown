"""MCP document operations. Only spawned workers open documents or publish files."""
import base64
import hashlib
import os
import re
import stat
import unicodedata
from contextlib import contextmanager
from pathlib import Path

from . import _safe_files as fs
from . import AiOptions, ConvertOptions, IMAGE_EXTENSIONS, SUPPORTED_EXTENSIONS, batch, convert, inspect
from ._paths import is_appledouble, is_within, same_folder
from .errors import CloudDisabled, CorruptDocument, EncryptedDocument, InvalidOptions, UnsupportedFormat
from .export import (ExportRecord, destination_lock, file_identity, publish_output, publish_volumes,
                     recover, verify_volume_set)
from .results import ranges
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


def stored_window(store, job_id, idx, source_id, args):
    """:func:`window` over a job's stored segments, reading only the ones needed.

    Segments are page-aligned slices of the output, so a page range needs the
    overlapping segments only, and a plain offset window at most two or three.
    """
    segments = store.segments(job_id, idx)
    if not segments:
        return window(store.markdown(job_id, idx), source_id, args)
    pages = args.get("pages")
    if pages:
        chosen = [seg for seg in segments
                  if seg[1] <= pages["end"] and (seg[2] >= pages["start"] or seg[2] == 0)]
        if not chosen:
            raise InvalidOptions()
        text = "".join(store.segment_text(job_id, idx, seg[0]) for seg in chosen)
        return window(text, source_id, args)
    offset, limit = args["offset"], args["max_chars"]
    total = segments[-1][3] + segments[-1][4]
    end = min(offset + limit, total)
    parts = []
    for seg, _, _, start, chars in segments:
        if start + chars <= offset or start >= end:
            continue
        text = store.segment_text(job_id, idx, seg)
        parts.append(text[max(0, offset - start):end - start])
    return dict(text=untrusted(source_id, "".join(parts)), offset=offset, total_chars=total,
                next_offset=end if end < total else None, page_range=None)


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
            raw = copy.read_bytes()
            data = window(raw.decode("utf-8"), source_id, args)
            # Verified against the exact bytes returned, not the file as it is now.
            volume_set = _volume_set(policy, path, hashlib.sha256(raw).hexdigest())
            if volume_set is not None:
                data["volume_set"] = volume_set
            return data
        if tool == "inspect_document":
            ext = path.suffix.lower()
            if ext not in SUPPORTED_EXTENSIONS:
                raise UnsupportedFormat()
            if ext == ".pdf":
                with pdf(copy, policy.limits, encrypted=True):
                    pass
            elif ext in IMAGE_EXTENSIONS:
                from .engine.image_engine import image_frame_count
                if image_frame_count(copy) > policy.limits.max_pages:
                    raise LimitExceeded()
            report = inspect(copy)
            low = [p.number for p in report.pages if p.chars < 40]
            chars = sum(p.chars for p in report.pages)
            page_classes = ([{"page": p.number, "triage": p.triage} for p in report.pages]
                            if report.pages else None)
            triage_counts = report.triage_counts() if report.pages else None
            return dict(source_id=source_id, format=report.source.format, size_bytes=report.source.size_bytes,
                        sha256=report.source.sha256, page_count=report.source.page_count,
                        encrypted=report.encrypted, has_text_layer=bool(chars), low_text_pages=low,
                        est_tokens=(chars + 3) // 4 if report.pages else None,
                        recommended_mode="local_ocr",
                        triage_counts=triage_counts,
                        page_classes=page_classes,
                        estimate=report.estimate(policy.limits.max_page_workers, min_parallel_windows=1) if report.pages else None)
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


def _volume_set(policy, path, snapshot_sha256):
    """Digest check of the split export ``path`` belongs to (None if it is not a volume or index).

    ``complete`` only if ``snapshot_sha256`` (the bytes returned) is what one
    unchanged, verified index generation lists for ``path``.
    """
    from .export import _index_for
    index = _index_for(path)
    if index is None:
        return None
    try:
        policy.check(index, missing=True)
    except (PathDenied, LimitExceeded):
        return dict(state="unverified", count=0, problems=["index not readable here"])
    found = verify_volume_set(path, snapshot_sha256)
    if found["state"] == "none":
        return None
    return dict(state=found["state"], count=found["count"], problems=found["problems"][:20])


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
    spec = dict(mode=mode, items=[], format="markdown",
                keep_pleading_numbers=args.get("keep_pleading_numbers", False),
                strip_repeated_headers_footers=args.get("strip_repeated_headers_footers", False),
                bates_prefix=args.get("bates_prefix", ""))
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
            if (path.suffix.lower() not in (".pdf", *IMAGE_EXTENSIONS)) or mode == "local_ai":
                raise InvalidOptions()
            spec["pages"] = args["pages"]
        output = args.get("output") or {}
        spec["format"] = output.get("format", "markdown")
        if output.get("split_pages"):
            if (path.suffix.lower() not in (".pdf", *IMAGE_EXTENSIONS)) or mode == "local_ai" or spec["format"] != "markdown":
                raise InvalidOptions()
            spec["split_pages"] = output["split_pages"]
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
            if batch.MANIFEST in fs.listdir(fd) and not batch.read_manifest(".", dir_fd=fd):
                raise PathDenied()
    child = is_within(dest, root)
    spec.update(folder=str(root), output_dir=str(dest))
    extensions = {"." + e.lower().lstrip(".") for e in args["extensions"]} or set(SUPPORTED_EXTENSIONS)
    if not extensions.issubset(SUPPORTED_EXTENSIONS):
        raise UnsupportedFormat()
    manifests, targets = {}, set()
    with policy.directory(root) as parent:
        for folder, dirs, names, fd in fs.fwalk(".", dir_fd=parent):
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
                entry = fs.stat_at(name, dir_fd=fd, follow_symlinks=False)
                if fs.reparse(entry) or not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                    # Keep no usable path to a rejected object in a resumable job.
                    spec["items"].append(dict(source_id=opaque(source), skip=True, reason=PathDenied.code))
                    if len(spec["items"]) > args["max_files"]:
                        raise LimitExceeded()
                    continue
                if policy.check(source) != source:
                    raise PathDenied()
                if is_appledouble(name, dir_fd=fd):
                    continue   # a macOS ._name metadata companion, not a document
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
                if item.get("skip"):
                    # Containment is established: clear a placeholder a killed publish left
                    # before trusting the skip, or the retry would report a missing output.
                    recover(policy.check(target.parent, directory=True, write=True))
                    if not os.path.lexists(target):
                        item.update(skip=False, expected=None)
                if len(spec["items"]) >= args["max_files"]:
                    raise LimitExceeded()
                spec["items"].append(item)
    return spec


def _publish(policy, spec, item, result):
    """Publish one result (or its volumes). Returns ``(output path, [volume paths])``."""
    target = Path(item["target"])
    if _target(policy, target, item["overwrite"]) != target:
        raise PathDenied()
    source = Path(item["source"])
    dest = Path(spec.get("output_dir", target.parent))
    with policy.directory(dest, write=True) as fd:
        manifest = batch.read_manifest(".", dir_fd=fd)
        if not manifest and batch.MANIFEST in fs.listdir(fd):
            raise PathDenied()
        record = ExportRecord(manifest.get(target.relative_to(dest).as_posix()),
                              commit_here=fs.WINDOWS and "folder" not in spec and dest == target.parent)
    volumes, digests, recovered = [], {}, []
    with policy.output_directory(target.parent):
        name = Path(target.name)
        split = spec.get("split_pages")
        if split:
            # One folder, name.volumes/, published by a single rename. A partial set never
            # replaces anything; with overwrite a verified previous set is renamed aside.
            published = publish_volumes(source, batch.partial_path(name) if result.failed_pages else name,
                                        result.body, split, overwrite=item["overwrite"] and not result.failed_pages)
            actual = published["index"]
            volumes = [str(target.parent / path) for path in published["volumes"]]
            recovered = [str(target.parent / path) for path in published.get("recovered", ())]
            if published["replaced"]:
                recovered.append(str(target.parent / published["replaced"]))
            digests = published["digests"]
        elif result.failed_pages:
            actual = publish_output(source, batch.partial_path(name), result.body, spec["format"],
                                    unique=True, record=record)
            digests = {actual.name: record.digest}
        else:
            actual = publish_output(source, name, result.body, spec["format"],
                                    overwrite=item["overwrite"], expected=item["expected"], record=record)
            digests = {actual.name: record.digest}
            if record.backup:
                recovered.append(str(target.parent / record.backup))
    actual = target.parent / actual
    if record.recorded:
        return str(actual), volumes, recovered
    with policy.output_directory(dest):
        from .security import _directory_lock
        with (destination_lock(Path(".")) if fs.WINDOWS else _directory_lock(Path("."))):
            batch.record_exports(".", {(target.parent / n).relative_to(dest).as_posix(): d
                                       for n, d in digests.items()})
    return str(actual), volumes, recovered


def _page_detail(page, source):
    detail = dict(number=page.number, status=page.status, **page.review())
    # OCR cell values are document content, just like conversion warnings.
    detail["reasons"] = [untrusted(opaque(source), reason) if "table cells" in reason else reason
                         for reason in detail["reasons"]]
    return detail


def convert_one(policy, egress, spec, item, token, progress, checkpoint):
    from .engine import Execution
    from .engine.docling_engine import clear_converter_cache
    from .engine.image_engine import image_frame_count
    from .engine.slots import default_workers, shared_slots
    source = Path(item["source"])
    ai = None
    if spec["mode"] == "local_ai":
        if spec["model"] != os.getenv("DOC2MD_LOCAL_MODEL"):
            raise InvalidOptions()
        ai = AiOptions(model=spec["model"], base_url=os.getenv("DOC2MD_LOCAL_URL", AiOptions.base_url))
    elif spec["mode"] not in ("local_ocr", "force_ocr"):
        raise CloudDisabled()
    pages = spec.get("pages")
    options = ConvertOptions(keep_pleading_numbers=spec.get("keep_pleading_numbers", False),
                             strip_repeated_headers_footers=spec.get("strip_repeated_headers_footers", False),
                             bates_prefix=spec.get("bates_prefix", ""),
                             force_ocr=spec["mode"] == "force_ocr", ai=ai, checkpoint_store=checkpoint,
                             page_range=(pages["start"], pages["end"]) if pages else None)
    egress.audit("convert_folder" if spec.get("folder") else "convert_document", source,
                 "local" if ai is None else ai.provider)
    warnings, info, low = [], [], []
    offset = pages["start"] - 1 if pages else 0
    # Page checkpoints live in the private job store, so resume_job continues
    # from the last finished window. Pass a cap (max_workers), never a fixed count,
    # so the RAM-safe Docling worker budget and shared Docling slot pool apply.
    job_id, idx = checkpoint.key
    limits = policy.limits
    docling_cap = min(limits.max_page_workers, default_workers(docling=True))
    execution = Execution(
        page_store=checkpoint.store.page_store(job_id, idx),
        quiet_workers=True,
        max_workers=limits.max_page_workers,
        slots=shared_slots(limits.max_page_workers, docling_count=docling_cap),
        min_parallel_windows=1,
    )
    try:
        with policy.snapshot(source) as copy:
            ext = copy.suffix.lower()
            if ext == ".pdf":
                with pdf(copy, policy.limits) as doc:
                    if pages:
                        if not offset < pages["end"] <= len(doc):
                            raise InvalidOptions()
                        doc.select(range(offset, pages["end"]))  # in memory: screen the range only
                    findings = screen(doc, opaque(source), limit=20, cancel=token)
                    info = [dict(entry, page=entry["page"] + offset) for entry in findings["info"]]
                    for warning in findings["warnings"]:
                        warning["page"] += offset
                        warnings.append(warning)
                    if findings["truncated"]:
                        warnings.append({"code": "MORE_FINDINGS"})
                    low = [p.number + 1 + offset for p in doc if len(p.get_text().strip()) < 40]
            elif ext in IMAGE_EXTENSIONS:
                frame_count = image_frame_count(copy)
                if frame_count > policy.limits.max_pages:
                    raise LimitExceeded()
                if pages and not offset < pages["end"] <= frame_count:
                    raise InvalidOptions()
            result = convert(copy, options, progress=progress, cancel=token, execution=execution)
    finally:
        # Release any Docling converter loaded in-process during single-window runs.
        clear_converter_cache()
    if result.outcome == "failed":
        # Pages failed and none converted: report the file as failed, publish nothing.
        error = result.all_failed()
        result.release()
        raise error
    try:
        token.raise_if_cancelled()
        output, volumes, recovered = (_publish(policy, spec, item, result) if item.get("target")
                                      else (None, [], []))
    except BaseException:
        if hasattr(result.body, "keep"):
            result.body.keep()
        raise
    for kept in recovered[:20]:
        # Kept for the user: a file an interrupted earlier publish left for review, or the
        # previous export or volume set, moved aside (doc2md never deletes it).
        warnings.append(dict(code="RECOVERED_FILE", path=kept))
    for warning in result.warnings[:20]:
        warnings.append(dict(code="CONVERSION_WARNING", text=untrusted(opaque(source), warning[:300])))
    chars = result.markdown_chars
    selected = [p for p in result.pages if p.status != "skipped"]
    return dict(status=result.status, output_path=output, chars=chars,
                trust_summary=result.trust_summary(),
                page_details=[_page_detail(p, source) for p in selected],
                page_count=len(selected), method=result.method, warnings=warnings, info=info,
                low_text_pages=low, failed_pages=result.failed_pages, blank_pages=result.blank_pages,
                failed_ranges=ranges(result.failed_pages) or None, page_counts=result.page_counts(),
                volumes=volumes, est_tokens=(chars + 3) // 4,
                tokens=result.usage.input_tokens + result.usage.output_tokens), result.body
