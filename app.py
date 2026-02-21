from __future__ import annotations

import io
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, List, Tuple

import streamlit as st
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject


class ImageStrategy(str, Enum):
    KEEP = "保留图片"
    COMPRESS = "压缩图片"
    REMOVE = "移除图片（减小体积）"


@dataclass
class PageScanInfo:
    page_index: int
    is_scanned: bool


@dataclass
class ProcessResult:
    output_name: str
    data: bytes
    source_files: List[str] = field(default_factory=list)


@dataclass
class Report:
    skipped_encrypted: List[str] = field(default_factory=list)
    scanned_files: Dict[str, List[int]] = field(default_factory=dict)


def _is_image_xobject(obj) -> bool:
    try:
        return obj.get("/Subtype") == NameObject("/Image")
    except Exception:
        return False


def _estimate_page_image_area_ratio(page) -> float:
    """
    基于 XObject 中图片像素尺寸做粗略估算，不追求绝对精确。
    用于判断是否“像扫描件”。
    """
    try:
        resources = page.get("/Resources")
        if not resources or "/XObject" not in resources:
            return 0.0

        xobjects = resources["/XObject"].get_object()
        if not xobjects:
            return 0.0

        page_box = page.mediabox
        page_area = float(page_box.width) * float(page_box.height)
        if page_area <= 0:
            return 0.0

        total_image_area = 0.0
        for _, obj_ref in xobjects.items():
            obj = obj_ref.get_object()
            if not _is_image_xobject(obj):
                continue
            width = float(obj.get("/Width", 0))
            height = float(obj.get("/Height", 0))
            total_image_area += width * height

        # 因坐标系不同，做截断，作为启发式比例
        ratio = total_image_area / max(page_area, 1.0)
        return min(ratio, 1.0)
    except Exception:
        return 0.0


def is_scanned_page(page, text_len_threshold: int = 30, image_ratio_threshold: float = 0.55) -> bool:
    text = ""
    try:
        text = (page.extract_text() or "").strip()
    except Exception:
        text = ""

    image_ratio = _estimate_page_image_area_ratio(page)
    return len(text) <= text_len_threshold and image_ratio >= image_ratio_threshold


def remove_page_images(page) -> None:
    try:
        resources = page.get("/Resources")
        if not resources or "/XObject" not in resources:
            return

        xobjects = resources["/XObject"].get_object()
        for name in list(xobjects.keys()):
            obj = xobjects[name].get_object()
            if _is_image_xobject(obj):
                del xobjects[name]
    except Exception:
        # 单页处理失败时不中断全流程
        return


def compress_page_images(page, quality: int = 45) -> None:
    """
    尝试压缩页内图片。若环境无 Pillow 或当前 pypdf 版本不支持替换，自动跳过。
    """
    try:
        from PIL import Image
    except Exception:
        return

    if not hasattr(page, "images"):
        return

    try:
        for image_file in page.images:
            try:
                pil_image = image_file.image
                if pil_image.mode not in ("RGB", "L"):
                    pil_image = pil_image.convert("RGB")

                buffer = io.BytesIO()
                pil_image.save(buffer, format="JPEG", quality=quality, optimize=True)
                buffer.seek(0)

                compressed = Image.open(buffer)
                image_file.replace(compressed)
            except Exception:
                continue
    except Exception:
        return


def process_single_pdf(
    file_name: str,
    file_bytes: bytes,
    image_strategy: ImageStrategy,
    smart_scan_protect: bool,
    report: Report,
) -> PdfWriter | None:
    in_mem = io.BytesIO(file_bytes)
    try:
        reader = PdfReader(in_mem)
    except Exception:
        report.skipped_encrypted.append(file_name)
        return None

    if reader.is_encrypted:
        try:
            # 仅尝试空密码，不成功则跳过
            unlock_ok = reader.decrypt("")
            if unlock_ok == 0:
                report.skipped_encrypted.append(file_name)
                return None
        except Exception:
            report.skipped_encrypted.append(file_name)
            return None

    writer = PdfWriter()
    scanned_page_indexes: List[int] = []

    for idx, page in enumerate(reader.pages, start=1):
        page_is_scanned = False
        if image_strategy == ImageStrategy.REMOVE and smart_scan_protect:
            page_is_scanned = is_scanned_page(page)
            if page_is_scanned:
                scanned_page_indexes.append(idx)

        if image_strategy == ImageStrategy.REMOVE:
            if not (smart_scan_protect and page_is_scanned):
                remove_page_images(page)
        elif image_strategy == ImageStrategy.COMPRESS:
            compress_page_images(page)

        writer.add_page(page)

    if scanned_page_indexes:
        report.scanned_files[file_name] = scanned_page_indexes

    return writer


def merge_in_batches(
    uploaded_files,
    image_strategy: ImageStrategy,
    smart_scan_protect: bool,
    batch_size_mb: int,
) -> Tuple[List[ProcessResult], Report]:
    report = Report()
    results: List[ProcessResult] = []

    threshold = max(batch_size_mb, 1) * 1024 * 1024
    current_batch_files: List[Tuple[str, bytes]] = []
    current_batch_size = 0

    def flush_batch(batch_index: int) -> None:
        nonlocal current_batch_files, current_batch_size
        if not current_batch_files:
            return

        out_writer = PdfWriter()
        merged_sources: List[str] = []

        for fname, fbytes in current_batch_files:
            processed_writer = process_single_pdf(
                file_name=fname,
                file_bytes=fbytes,
                image_strategy=image_strategy,
                smart_scan_protect=smart_scan_protect,
                report=report,
            )
            if processed_writer is None:
                continue

            merged_sources.append(fname)
            for p in processed_writer.pages:
                out_writer.add_page(p)

        if len(out_writer.pages) > 0:
            output_buffer = io.BytesIO()
            out_writer.write(output_buffer)
            output_name = f"merged_batch_{batch_index}.pdf"
            results.append(
                ProcessResult(
                    output_name=output_name,
                    data=output_buffer.getvalue(),
                    source_files=merged_sources,
                )
            )

        current_batch_files = []
        current_batch_size = 0

    batch_index = 1
    for uploaded in uploaded_files:
        fbytes = uploaded.getvalue()
        current_batch_files.append((uploaded.name, fbytes))
        current_batch_size += len(fbytes)

        if current_batch_size >= threshold:
            flush_batch(batch_index)
            batch_index += 1

    flush_batch(batch_index)
    return results, report


def main() -> None:
    st.set_page_config(page_title="PDF 批量合并与瘦身", layout="wide")
    st.title("PDF 批量合并与瘦身工具")

    st.markdown(
        "支持：图片压缩 / 图片删除、加密文件跳过与清单、按阈值分批合并、扫描件智能保护。"
    )

    uploaded_files = st.file_uploader(
        "上传待合并 PDF（可多选）",
        type=["pdf"],
        accept_multiple_files=True,
    )

    image_strategy = st.selectbox(
        "图片处理方式",
        options=[s.value for s in ImageStrategy],
        index=0,
        help="可保留、压缩或删除图片以减小输出体积。",
    )
    image_strategy_enum = ImageStrategy(image_strategy)

    smart_enabled = image_strategy_enum == ImageStrategy.REMOVE
    smart_scan_protect = st.checkbox(
        "开启扫描件智能保护（仅在“移除图片”时可用）",
        value=False,
        disabled=not smart_enabled,
        help="开启后，先识别扫描页；扫描页保留图片，非扫描页删除图片。",
    )

    batch_size_mb = st.number_input(
        "分批合并阈值（MB）",
        min_value=1,
        value=200,
        step=10,
        help="累计到该体积后自动结束当前批次并开始下一批次。",
    )

    run = st.button("开始处理", type="primary", disabled=not uploaded_files)

    if run and uploaded_files:
        with st.spinner("处理中，请稍候..."):
            results, report = merge_in_batches(
                uploaded_files=uploaded_files,
                image_strategy=image_strategy_enum,
                smart_scan_protect=smart_scan_protect,
                batch_size_mb=int(batch_size_mb),
            )

        st.subheader("处理结果")
        if not results:
            st.warning("没有生成可下载文件。可能所有文件都因加密或损坏被跳过。")
        else:
            for r in results:
                st.success(f"{r.output_name} 已生成，来源文件数：{len(r.source_files)}")
                st.download_button(
                    label=f"下载 {r.output_name}",
                    data=r.data,
                    file_name=r.output_name,
                    mime="application/pdf",
                )

        st.subheader("处理日志")
        if report.skipped_encrypted:
            st.error("以下文件因加密/读取失败被跳过：")
            for name in report.skipped_encrypted:
                st.write(f"- {name}")
        else:
            st.info("未发现因加密而跳过的文件。")

        if report.scanned_files:
            st.warning("检测到包含扫描页的文件（已按策略保护）：")
            for fname, pages in report.scanned_files.items():
                st.write(f"- {fname}（扫描页：{', '.join(map(str, pages))}）")
        else:
            if image_strategy_enum == ImageStrategy.REMOVE and smart_scan_protect:
                st.info("未检测到扫描页。")


if __name__ == "__main__":
    main()
