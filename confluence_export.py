"""Confluence 页面导出为 Markdown（含图片下载与 zip 打包）。

移植自 ai-jira-ticket 的 TS 实现（v2 API 拉 view 格式 HTML + 定制转换规则），
升级点：认证下载页面内图片到 images/，MD 内改写为相对路径引用。
"""
from __future__ import annotations

import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup
from markdownify import MarkdownConverter

import config
from confluence_client import _session

# /wiki/spaces/KEY/pages/123456/Slug 或 /wiki/pages/123456；兼容 ?pageId=123456
_PAGE_URL_RE = re.compile(r"https?://\S+?/pages/(\d+)(?=[/?#\s]|$)\S*", re.IGNORECASE)
_PAGE_ID_PARAM_RE = re.compile(r"https?://\S+?[?&]pageId=(\d+)\S*", re.IGNORECASE)

MAX_IMAGE_BYTES = 30 * 1024 * 1024  # 单张图片上限，防止异常大附件


class ExportError(Exception):
    """带用户可读信息的导出失败。"""


@dataclass
class ExportResult:
    page_id: str
    title: str
    url: str
    markdown: str
    workdir: Path            # 临时目录（用完由调用方清理）
    md_path: Path
    image_paths: list[Path] = field(default_factory=list)
    zip_path: Path | None = None   # 有图片时为打包文件

    @property
    def file_to_send(self) -> Path:
        return self.zip_path if self.zip_path else self.md_path

    def cleanup(self) -> None:
        shutil.rmtree(self.workdir, ignore_errors=True)


def parse_confluence_urls(text: str) -> list[tuple[str, str]]:
    """从文本中提取 Confluence 页面链接，返回 [(page_id, url)]，按出现顺序去重。"""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for regex in (_PAGE_URL_RE, _PAGE_ID_PARAM_RE):
        for m in regex.finditer(text or ""):
            page_id = m.group(1)
            if page_id not in seen:
                seen.add(page_id)
                found.append((page_id, m.group(0).rstrip(">|,)")))
    return found


# ---------- 取页面 ----------

def _fetch_page(page_id: str) -> dict:
    resp = _session.get(
        f"{config.ATLASSIAN_BASE_URL}/wiki/api/v2/pages/{page_id}",
        params={"body-format": "view"},
        timeout=30,
    )
    if resp.status_code == 404:
        raise ExportError(f"页面 {page_id} 不存在（或已删除）")
    if resp.status_code in (401, 403):
        raise ExportError(f"没有页面 {page_id} 的访问权限（以 API token 属主账号的权限为准）")
    resp.raise_for_status()
    return resp.json()


# ---------- HTML 预处理（移植 TS 版三条规则 + 图片下载改写） ----------

def _slugify(name: str, fallback: str) -> str:
    name = re.sub(r"[^\w一-鿿.-]+", "-", name).strip("-.")
    return name[:80] or fallback


def _unique_name(name: str, used: set[str]) -> str:
    if name not in used:
        used.add(name)
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    for i in range(2, 1000):
        cand = f"{stem}-{i}.{ext}" if ext else f"{stem}-{i}"
        if cand not in used:
            used.add(cand)
            return cand
    raise ExportError("图片文件名冲突过多")


def _attachment_download_links(page_id: str) -> dict[str, str]:
    """页面全部附件的 文件名 → 认证可用的下载 URL（v1 API _links.download）。"""
    links: dict[str, str] = {}
    url = f"{config.ATLASSIAN_BASE_URL}/wiki/rest/api/content/{page_id}/child/attachment"
    params: dict | None = {"limit": 100}
    while url:
        resp = _session.get(url, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        for item in data.get("results", []):
            links[item["title"]] = config.ATLASSIAN_BASE_URL + "/wiki" + item["_links"]["download"]
        nxt = data.get("_links", {}).get("next")
        url = config.ATLASSIAN_BASE_URL + "/wiki" + nxt if nxt else None
        params = None
    return links


def _download_images(soup: BeautifulSoup, images_dir: Path, page_id: str) -> list[Path]:
    """下载指向本 Confluence 站的图片，src 改写为 images/<文件名> 相对路径。

    直接请求 <img src> 的 /wiki/download/... 浏览器端点会 401，
    所以优先用附件 API 提供的下载链接按文件名匹配。
    """
    site = urlparse(config.ATLASSIAN_BASE_URL).netloc
    attachment_links: dict[str, str] | None = None  # 懒加载，纯文字页免一次 API
    saved: list[Path] = []
    used_names: set[str] = set()
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src") or ""
        # 表情符号图标不当作文档图片，用 alt 文本代替
        if "emoticon" in (" ".join(img.get("class", []))) or "/icons/emoticons/" in src:
            img.replace_with(img.get("alt") or "")
            continue
        if not src or src.startswith("data:"):
            continue
        absolute = urljoin(config.ATLASSIAN_BASE_URL + "/wiki/", src)
        host = urlparse(absolute).netloc
        # 本站附件/媒体（含 Atlassian 媒体 CDN）才下载，站外图片保留原链接
        if host != site and "atlassian" not in host:
            continue
        if attachment_links is None:
            attachment_links = _attachment_download_links(page_id)
        filename = unquote(Path(urlparse(absolute).path).name)
        download_url = attachment_links.get(filename, absolute)
        try:
            resp = _session.get(download_url, timeout=30, stream=True)
            resp.raise_for_status()
        except Exception:
            img["alt"] = (img.get("alt") or "") + "（图片下载失败）"
            continue

        raw_name = unquote(Path(urlparse(absolute).path).name) or "image"
        if "." not in raw_name:  # 媒体接口常无扩展名，按 Content-Type 补
            ext = (resp.headers.get("Content-Type", "").split("/")[-1].split(";")[0] or "png")
            raw_name = f"{raw_name}.{ext}"
        name = _unique_name(_slugify(raw_name, f"image-{len(saved) + 1}.png"), used_names)

        images_dir.mkdir(parents=True, exist_ok=True)
        path = images_dir / name
        size = 0
        with open(path, "wb") as f:
            for chunk in resp.iter_content(65536):
                size += len(chunk)
                if size > MAX_IMAGE_BYTES:
                    break
                f.write(chunk)
        if size > MAX_IMAGE_BYTES:
            path.unlink(missing_ok=True)
            img["alt"] = (img.get("alt") or "") + "（图片过大未导出）"
            continue
        img["src"] = f"images/{name}"
        saved.append(path)
    return saved


def _preprocess(soup: BeautifulSoup) -> None:
    # ① 去 <colgroup>：否则表格转换会失败退化成原始 HTML
    for cg in soup.find_all("colgroup"):
        cg.decompose()
    # ② 表格单元格拍平：Confluence 会把单元格内容包 <p>，多段落压成单行并转义 |；
    #    单元格里的 <img> 用占位符原位保留，拍平后重新挂回（否则 md 表格会被换行破坏）
    for cell in soup.find_all(["td", "th"]):
        stored_imgs: list = []
        for im in cell.find_all("img"):
            idx = len(stored_imgs)
            stored_imgs.append(im)
            im.replace_with(f"\x00{idx}\x00")
        text = " ".join(t.strip() for t in cell.stripped_strings if t.strip())
        cell.clear()
        for j, part in enumerate(re.split(r"\x00(\d+)\x00", text)):
            if j % 2 == 1:
                cell.append(stored_imgs[int(part)])
            elif part:
                cell.append(part.replace("|", "\\|"))
    # ③ 代码块：syntaxhighlighter <pre> 提取语言，规范成 <pre><code class=language-x>
    for pre in soup.find_all("pre"):
        params = pre.get("data-syntaxhighlighter-params", "")
        m = re.search(r"brush:\s*([\w+-]+)", params)
        lang = m.group(1) if m else ""
        if not pre.find("code"):
            code = soup.new_tag("code")
            code.string = pre.get_text()
            if lang:
                code["class"] = f"language-{lang}"
            pre.clear()
            pre.append(code)
    # 相对链接补全为绝对 Confluence 链接
    for a in soup.find_all("a", href=True):
        if a["href"].startswith("/"):
            a["href"] = config.ATLASSIAN_BASE_URL + a["href"]


class _Converter(MarkdownConverter):
    """ATX 标题、fenced 代码块（语言取自 code class）、表格单元格内保留行内图片。"""

    class Options(MarkdownConverter.Options):
        heading_style = "ATX"
        bullets = "-"
        keep_inline_images_in = ["td", "th", "li", "a", "p", "span", "div", "strong", "em"]
        code_language_callback = staticmethod(
            lambda el: (el.find("code") or el).get("class", [""])[0].replace("language-", "")
            if (el.find("code") or el).get("class") else "")


# ---------- 主入口 ----------

def export_page(page_id: str) -> ExportResult:
    """导出页面：返回 md（无图）或 zip（有图，含 <slug>.md + images/）。"""
    data = _fetch_page(page_id)
    title = data.get("title") or f"page-{page_id}"
    webui = (data.get("_links", {}) or {}).get("webui", "")
    page_url = config.ATLASSIAN_BASE_URL + "/wiki" + webui if webui else \
        f"{config.ATLASSIAN_BASE_URL}/wiki/pages/{page_id}"
    html = (data.get("body", {}).get("view", {}) or {}).get("value", "")
    if not html:
        raise ExportError(f"页面「{title}」没有可导出的正文内容")

    workdir = Path(tempfile.mkdtemp(prefix="confl-export-"))
    try:
        soup = BeautifulSoup(html, "html.parser")
        images = _download_images(soup, workdir / "images", page_id)
        _preprocess(soup)
        body_md = _Converter().convert_soup(soup)
        body_md = re.sub(r"\n{3,}", "\n\n", body_md).strip()

        now = datetime.now(config.APP_TZ)
        markdown = (f"# {title}\n\n"
                    f"> 源文档：{page_url}\n> 导出时间：{now:%Y-%m-%d %H:%M}（洛杉矶时间）\n\n"
                    f"{body_md}\n")

        slug = _slugify(title, f"page-{page_id}")
        md_path = workdir / f"{slug}.md"
        md_path.write_text(markdown, encoding="utf-8")

        zip_path = None
        if images:
            zip_path = workdir / f"{slug}.zip"
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(md_path, md_path.name)
                for p in images:
                    zf.write(p, f"images/{p.name}")

        return ExportResult(page_id=page_id, title=title, url=page_url, markdown=markdown,
                            workdir=workdir, md_path=md_path, image_paths=images,
                            zip_path=zip_path)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


if __name__ == "__main__":
    import sys

    ids = parse_confluence_urls(" ".join(sys.argv[1:]))
    if not ids:
        raise SystemExit("用法: python confluence_export.py <Confluence 页面 URL>")
    for pid, url in ids:
        r = export_page(pid)
        print(f"导出「{r.title}」: {r.file_to_send}  图片 {len(r.image_paths)} 张")
        print(r.markdown[:800])
