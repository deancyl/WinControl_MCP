"""Build self-contained, zero-CDN offline HTML docs:
- docs/manual.html (User Operation Manual, opened by desktop app '操作手册')
- docs/wiki.html   (Developer Technical Wiki)
"""

from __future__ import annotations

import base64
import html
import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DOCS_DIR = BASE_DIR / "docs"
MANUAL_DIR = DOCS_DIR / "manual"
ICON_PNG = BASE_DIR / "assets" / "wincontrol.png"
VERSION = "v0.3.1"

MANUAL_CHAPTERS: list[tuple[str, str, Path]] = [
    ("start", "一、认识界面与 3 分钟上手", MANUAL_DIR / "01-quick-start.md"),
    ("tunnel", "二、打通公网 (Cloudflare / Tailscale)", MANUAL_DIR / "02-tunnel-cloudflare-tailscale.md"),
    ("gemini", "三、账号与接入（正向 + 省额委派）", MANUAL_DIR / "03-connect-gemini.md"),
    ("safety", "四、安全开关、脱敏与桌面遥控", MANUAL_DIR / "04-safety-and-controls.md"),
    ("scenarios", "五、高频玩法与提示词模板", MANUAL_DIR / "05-daily-scenarios.md"),
    ("faq", "六、常见问题 10 秒排障", MANUAL_DIR / "06-faq.md"),
]

WIKI_CHAPTERS: list[tuple[str, str, Path]] = [
    ("overview", "总览与导航", DOCS_DIR / "README.md"),
    ("architecture", "01. 系统架构与数据流", DOCS_DIR / "architecture.md"),
    ("setup", "02. 安装部署与 Gemini 接入", DOCS_DIR / "setup-and-gemini.md"),
    ("security", "03. 安全模型与纵深防御", DOCS_DIR / "security-model.md"),
    ("monitor", "04. 多客户端连接监控", DOCS_DIR / "multi-client-monitor.md"),
    ("tools", "05. MCP 工具参考手册", DOCS_DIR / "tools-reference.md"),
    ("ops", "06. 日常运维、日志与 FAQ", DOCS_DIR / "operations-and-troubleshooting.md"),
]


def _load_logo_data_uri() -> str:
    if ICON_PNG.is_file():
        b64 = base64.b64encode(ICON_PNG.read_bytes()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    return ""


def _inline_md(text: str, file_to_sec: dict[str, str]) -> str:
    # Protect inline code first
    code_tokens: list[str] = []

    def _stash_code(m: re.Match[str]) -> str:
        idx = len(code_tokens)
        code_tokens.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00CODE{idx}\x00"

    work = re.sub(r"`([^`]+)`", _stash_code, text)
    work = html.escape(work)

    # Links [label](href)
    def _repl_link(m: re.Match[str]) -> str:
        label = m.group(1)
        href = m.group(2).strip()
        if href in file_to_sec:
            return f'<a href="#sec-{file_to_sec[href]}" data-nav="{file_to_sec[href]}">{label}</a>'
        if href in ("wiki.html", "manual.html"):
            return f'<a href="{href}">{label}</a>'
        if href.startswith(("http://", "https://")):
            return f'<a href="{href}" target="_blank" rel="noopener noreferrer">{label}</a>'
        return f"<code>{label}</code>"

    work = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _repl_link, work)
    work = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", work)
    work = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", work)

    for idx, tok in enumerate(code_tokens):
        work = work.replace(f"\x00CODE{idx}\x00", tok)
    return work


def _render_md(md_text: str, sec_id: str, file_to_sec: dict[str, str]) -> tuple[str, list[tuple[str, str]]]:
    lines = md_text.replace("\r\n", "\n").splitlines()
    out: list[str] = []
    sub_toc: list[tuple[str, str]] = []
    i = 0
    n = len(lines)
    h_idx = 0

    def _is_table_sep(ln: str) -> bool:
        s = ln.strip()
        return "|" in s and bool(re.fullmatch(r"[\|\s:\-]+", s))

    while i < n:
        ln = lines[i]
        stripped = ln.strip()

        if not stripped:
            i += 1
            continue

        if stripped.startswith("> [←") or stripped.startswith("> [返回"):
            i += 1
            continue

        if re.fullmatch(r"-{3,}|\*{3,}", stripped):
            out.append("<hr/>")
            i += 1
            continue

        if stripped.startswith("```"):
            lang = stripped[3:].strip().lower()
            i += 1
            buf: list[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            if i < n:
                i += 1
            code_body = html.escape("\n".join(buf))
            if lang == "mermaid":
                out.append(
                    '<div class="mermaid-box">'
                    '<div class="code-hdr"><span>MERMAID 架构/流程图（在线 GitHub 自动渲染，离线以结构源码展示）</span>'
                    '<button class="copy-btn" onclick="copyCode(this)">复制</button></div>'
                    f"<pre><code>{code_body}</code></pre></div>"
                )
            else:
                tag = lang.upper() if lang else "命令 / 示例"
                out.append(
                    '<div class="code-box">'
                    f'<div class="code-hdr"><span>{html.escape(tag)}</span>'
                    '<button class="copy-btn" onclick="copyCode(this)">复制</button></div>'
                    f"<pre><code>{code_body}</code></pre></div>"
                )
            continue

        hm = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if hm:
            lvl = len(hm.group(1))
            title_raw = hm.group(2).strip()
            h_idx += 1
            hid = f"{sec_id}-h{h_idx}"
            if lvl == 2:
                sub_toc.append((hid, title_raw))
            out.append(f'<h{lvl} id="{hid}">{_inline_md(title_raw, file_to_sec)}</h{lvl}>')
            i += 1
            continue

        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip()[1:].strip())
                i += 1
            out.append(f'<blockquote>{"<br/>".join(_inline_md(x, file_to_sec) for x in q_lines if x)}</blockquote>')
            continue

        if "|" in stripped and i + 1 < n and _is_table_sep(lines[i + 1]):
            headers = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i].strip() and lines[i].strip():
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            tbl = ['<div class="tbl-wrap"><table><thead><tr>']
            for h in headers:
                tbl.append(f"<th>{_inline_md(h, file_to_sec)}</th>")
            tbl.append("</tr></thead><tbody>")
            for row in rows:
                tbl.append("<tr>")
                for col_idx in range(len(headers)):
                    cell = row[col_idx] if col_idx < len(row) else ""
                    tbl.append(f"<td>{_inline_md(cell, file_to_sec)}</td>")
                tbl.append("</tr>")
            tbl.append("</tbody></table></div>")
            out.append("".join(tbl))
            continue

        if re.match(r"^[-*]\s+", stripped) or re.match(r"^\d+\.\s+", stripped):
            is_ol = bool(re.match(r"^\d+\.\s+", stripped))
            tag = "ol" if is_ol else "ul"
            items: list[str] = []
            while i < n:
                cur = lines[i].strip()
                if not cur:
                    break
                m_ul = re.match(r"^[-*]\s+(.*)$", cur)
                m_ol = re.match(r"^\d+\.\s+(.*)$", cur)
                if is_ol and m_ol:
                    items.append(f"<li>{_inline_md(m_ol.group(1), file_to_sec)}</li>")
                elif (not is_ol) and m_ul:
                    items.append(f"<li>{_inline_md(m_ul.group(1), file_to_sec)}</li>")
                elif lines[i].startswith(("  ", "\t")) and items:
                    sub_txt = re.sub(r"^[-*]\s+", "• ", cur)
                    items[-1] = items[-1][:-5] + f"<div class='sub-li'>{_inline_md(sub_txt, file_to_sec)}</div></li>"
                else:
                    break
                i += 1
            out.append(f"<{tag}>" + "".join(items) + f"</{tag}>")
            continue

        p_lines: list[str] = []
        while i < n:
            cur = lines[i].strip()
            if not cur or cur.startswith(("#", ">", "```", "- ", "* ")) or re.match(r"^\d+\.\s+", cur) or re.fullmatch(r"-{3,}", cur):
                break
            if "|" in cur and i + 1 < n and _is_table_sep(lines[i + 1]):
                break
            p_lines.append(cur)
            i += 1
        out.append(f"<p>{_inline_md(' '.join(p_lines), file_to_sec)}</p>")

    return "\n".join(out), sub_toc


def _build_single(
    out_path: Path,
    page_title: str,
    brand_title: str,
    badge_text: str,
    search_placeholder: str,
    footer_left: str,
    switch_link_html: str,
    chapters: list[tuple[str, str, Path]],
    logo_uri: str,
) -> None:
    file_to_sec = {p.name: sec_id for sec_id, _, p in chapters}
    nav_parts: list[str] = []
    sec_parts: list[str] = []

    for idx, (sec_id, nav_title, md_path) in enumerate(chapters):
        md_text = md_path.read_text(encoding="utf-8")
        body_html, sub_toc = _render_md(md_text, sec_id, file_to_sec)
        active_cls = " active" if idx == 0 else ""

        sub_links = "".join(
            f'<a class="sub-link" href="#{hid}" onclick="openSec(\'{sec_id}\', \'{hid}\')">{html.escape(t)}</a>'
            for hid, t in sub_toc
        )
        nav_parts.append(
            f'<div class="nav-group">'
            f'<button class="nav-btn{active_cls}" data-sec="{sec_id}" onclick="openSec(\'{sec_id}\')">{html.escape(nav_title)}</button>'
            f'<div class="sub-nav">{sub_links}</div>'
            f"</div>"
        )
        prev_btn = (
            f'<button class="pager-btn" onclick="openSec(\'{chapters[idx - 1][0]}\')">← 上一章：{html.escape(chapters[idx - 1][1])}</button>'
            if idx > 0
            else "<span></span>"
        )
        next_btn = (
            f'<button class="pager-btn primary" onclick="openSec(\'{chapters[idx + 1][0]}\')">下一章：{html.escape(chapters[idx + 1][1])} →</button>'
            if idx + 1 < len(chapters)
            else "<span></span>"
        )
        sec_parts.append(
            f'<article id="sec-{sec_id}" class="wiki-sec{active_cls}" data-sec="{sec_id}" data-title="{html.escape(nav_title)}">'
            f"{body_html}"
            f'<div class="pager">{prev_btn}{next_btn}</div>'
            f"</article>"
        )

    favicon_tag = f'<link rel="icon" type="image/png" href="{logo_uri}" />' if logo_uri else ""
    logo_img = f'<img class="brand-logo" src="{logo_uri}" alt="WinControl Logo" />' if logo_uri else ""

    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{html.escape(page_title)}</title>
{favicon_tag}
<style>
  :root {{
    --bg: #0b1120;
    --panel: #111827;
    --card: #162033;
    --border: #1e293b;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-bg: rgba(56, 189, 248, 0.12);
    --green: #22c55e;
    --code-bg: #070c18;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: "Segoe UI", "Microsoft YaHei UI", system-ui, -apple-system, sans-serif;
    background: var(--bg);
    color: var(--text);
    display: flex;
    min-height: 100vh;
    line-height: 1.7;
  }}
  aside {{
    width: 295px;
    flex-shrink: 0;
    background: var(--panel);
    border-right: 1px solid var(--border);
    padding: 18px 14px;
    position: sticky;
    top: 0;
    height: 100vh;
    overflow-y: auto;
  }}
  .brand {{
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 4px 6px 14px;
    border-bottom: 1px solid var(--border);
    margin-bottom: 12px;
  }}
  .brand-logo {{
    width: 38px;
    height: 38px;
    border-radius: 8px;
    flex-shrink: 0;
  }}
  .brand h1 {{
    margin: 0;
    font-size: 16.5px;
    color: #f8fafc;
    letter-spacing: 0.2px;
    border: none;
    padding: 0;
  }}
  .brand .ver {{
    display: inline-block;
    margin-top: 4px;
    padding: 1px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    background: var(--accent-bg);
    color: var(--accent);
    border: 1px solid rgba(56, 189, 248, 0.3);
  }}
  .search-box {{
    width: 100%;
    padding: 8px 10px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--code-bg);
    color: var(--text);
    font-size: 13px;
    margin-bottom: 12px;
    outline: none;
  }}
  .search-box:focus {{ border-color: var(--accent); }}
  .nav-group {{ margin-bottom: 6px; }}
  .nav-btn {{
    width: 100%;
    text-align: left;
    background: transparent;
    border: 1px solid transparent;
    color: var(--text);
    padding: 8px 10px;
    border-radius: 8px;
    cursor: pointer;
    font-size: 13px;
    font-weight: 600;
    transition: background 0.15s, border-color 0.15s;
  }}
  .nav-btn:hover {{ background: rgba(148, 163, 184, 0.08); }}
  .nav-btn.active {{
    background: var(--accent-bg);
    color: var(--accent);
    border-color: rgba(56, 189, 248, 0.35);
  }}
  .sub-nav {{
    padding: 2px 0 4px 14px;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }}
  .sub-link {{
    color: var(--muted);
    text-decoration: none;
    font-size: 12px;
    padding: 2px 6px;
    border-radius: 4px;
  }}
  .sub-link:hover {{ color: var(--accent); background: rgba(56, 189, 248, 0.06); }}
  .side-footer {{
    margin-top: 16px;
    padding-top: 12px;
    border-top: 1px solid var(--border);
    font-size: 12px;
    color: var(--muted);
  }}
  main {{
    flex: 1;
    max-width: 960px;
    margin: 0 auto;
    padding: 28px 36px 64px;
  }}
  .wiki-sec {{ display: none; }}
  .wiki-sec.active {{ display: block; }}
  .search-banner {{
    display: none;
    background: var(--card);
    border: 1px solid var(--accent);
    border-radius: 10px;
    padding: 12px 16px;
    margin-bottom: 18px;
    font-size: 13px;
  }}
  .search-banner.show {{ display: block; }}
  .hit-item {{
    display: block;
    color: var(--accent);
    text-decoration: none;
    padding: 4px 0;
  }}
  .hit-item:hover {{ text-decoration: underline; }}
  h1 {{ font-size: 27px; margin: 0 0 14px; color: #f8fafc; border-bottom: 1px solid var(--border); padding-bottom: 10px; }}
  h2 {{ font-size: 20px; margin: 28px 0 12px; color: #f1f5f9; border-left: 3px solid var(--accent); padding-left: 10px; }}
  h3 {{ font-size: 16px; margin: 20px 0 8px; color: #bae6fd; }}
  h4 {{ font-size: 14px; margin: 14px 0 6px; color: #cbd5e1; }}
  p {{ margin: 10px 0; color: #cbd5e1; }}
  a {{ color: var(--accent); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  hr {{ border: 0; border-top: 1px solid var(--border); margin: 22px 0; }}
  ul, ol {{ padding-left: 22px; margin: 10px 0; color: #cbd5e1; }}
  li {{ margin: 6px 0; }}
  .sub-li {{ margin-top: 4px; color: var(--muted); font-size: 13.5px; }}
  blockquote {{
    margin: 14px 0;
    padding: 12px 16px;
    background: var(--card);
    border-left: 3px solid var(--accent);
    border-radius: 0 8px 8px 0;
    color: #cbd5e1;
    font-size: 13.5px;
  }}
  code {{
    font-family: Consolas, "Cascadia Code", monospace;
    background: var(--code-bg);
    color: #7dd3fc;
    padding: 1px 6px;
    border-radius: 5px;
    font-size: 12.5px;
    border: 1px solid #1e293b;
  }}
  .code-box, .mermaid-box {{
    margin: 14px 0;
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
    background: var(--code-bg);
  }}
  .code-hdr {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 6px 12px;
    background: #0f172a;
    border-bottom: 1px solid var(--border);
    font-size: 11.5px;
    color: var(--muted);
    font-weight: 600;
  }}
  .copy-btn {{
    background: #1e293b;
    color: #e2e8f0;
    border: 1px solid #334155;
    border-radius: 5px;
    padding: 2px 9px;
    font-size: 11px;
    cursor: pointer;
  }}
  .copy-btn:hover {{ background: #334155; }}
  pre {{
    margin: 0;
    padding: 12px 14px;
    overflow-x: auto;
    line-height: 1.5;
  }}
  pre code {{
    background: transparent;
    border: none;
    padding: 0;
    color: #e2e8f0;
    font-size: 12.5px;
  }}
  .tbl-wrap {{ overflow-x: auto; margin: 14px 0; }}
  table {{
    width: 100%;
    border-collapse: collapse;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    overflow: hidden;
    font-size: 13.5px;
  }}
  th, td {{
    padding: 9px 12px;
    border-bottom: 1px solid var(--border);
    text-align: left;
    vertical-align: top;
  }}
  th {{ background: #162033; color: #f8fafc; font-weight: 600; }}
  tr:hover td {{ background: rgba(56, 189, 248, 0.04); }}
  .pager {{
    display: flex;
    justify-content: space-between;
    gap: 12px;
    margin-top: 28px;
    padding-top: 16px;
    border-top: 1px solid var(--border);
  }}
  .pager-btn {{
    background: var(--card);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 14px;
    font-size: 13px;
    cursor: pointer;
  }}
  .pager-btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  .pager-btn.primary {{ background: #0c4a6e; border-color: #0284c7; color: #e0f2fe; }}
  .pager-btn.primary:hover {{ background: #0369a1; }}
  .footer-bar {{
    margin-top: 28px;
    padding-top: 14px;
    border-top: 1px solid var(--border);
    font-size: 12px;
    color: var(--muted);
    display: flex;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 8px;
  }}
  @media (max-width: 820px) {{
    body {{ flex-direction: column; }}
    aside {{ width: 100%; height: auto; position: static; }}
    main {{ padding: 18px 16px 40px; }}
  }}
</style>
</head>
<body>
  <aside>
    <div class="brand">
      {logo_img}
      <div>
        <h1>{html.escape(brand_title)}</h1>
        <span class="ver">{html.escape(badge_text)}</span>
      </div>
    </div>
    <input id="q" class="search-box" type="search" placeholder="{html.escape(search_placeholder)}" oninput="runSearch(this.value)" />
    <nav id="nav-list">
      {"".join(nav_parts)}
    </nav>
    <div class="side-footer">
      {switch_link_html}
    </div>
  </aside>
  <main>
    <div id="search-res" class="search-banner"></div>
    {"".join(sec_parts)}
    <div class="footer-bar">
      <span>{html.escape(footer_left)}</span>
      <span>WinControl_MCP {VERSION} · 纯本地离线阅读</span>
    </div>
  </main>
<script>
  function openSec(secId, anchorId) {{
    document.querySelectorAll('.wiki-sec').forEach(el => el.classList.toggle('active', el.dataset.sec === secId));
    document.querySelectorAll('.nav-btn').forEach(el => el.classList.toggle('active', el.dataset.sec === secId));
    if (anchorId) {{
      setTimeout(() => {{
        const t = document.getElementById(anchorId);
        if (t) t.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
      }}, 30);
    }} else {{
      window.scrollTo({{ top: 0, behavior: 'smooth' }});
    }}
  }}
  document.addEventListener('click', (e) => {{
    const a = e.target.closest('a[data-nav]');
    if (a) {{
      e.preventDefault();
      openSec(a.dataset.nav);
    }}
  }});
  function copyCode(btn) {{
    const code = btn.closest('.code-box, .mermaid-box').querySelector('pre code').innerText;
    navigator.clipboard.writeText(code).then(() => {{
      const old = btn.textContent;
      btn.textContent = '已复制';
      setTimeout(() => btn.textContent = old, 1200);
    }});
  }}
  function runSearch(val) {{
    const box = document.getElementById('search-res');
    const kw = (val || '').trim().toLowerCase();
    if (!kw) {{
      box.classList.remove('show');
      box.innerHTML = '';
      return;
    }}
    const hits = [];
    document.querySelectorAll('.wiki-sec').forEach(sec => {{
      const secId = sec.dataset.sec;
      const title = sec.dataset.title;
      const nodes = sec.querySelectorAll('h2, h3, p, li, td');
      for (const n of nodes) {{
        const txt = (n.innerText || '').trim();
        if (txt.toLowerCase().includes(kw)) {{
          const snippet = txt.length > 110 ? txt.slice(0, 110) + '...' : txt;
          hits.push({{ secId, title, snippet, id: n.id || '' }});
          if (hits.filter(h => h.secId === secId).length >= 3) break;
        }}
      }}
    }});
    if (!hits.length) {{
      box.innerHTML = '未找到匹配 <strong>' + kw.replace(/</g, '&lt;') + '</strong> 的内容。';
    }} else {{
      box.innerHTML = '<div style="margin-bottom:6px;color:#94a3b8;">找到 ' + hits.length + ' 条匹配结果：</div>' +
        hits.map(h => `<a class="hit-item" href="#sec-${{h.secId}}" onclick="openSec('${{h.secId}}', '${{h.id}}'); return false;">[${{h.title}}] ${{h.snippet.replace(/</g, '&lt;')}}</a>`).join('');
    }}
    box.classList.add('show');
  }}
</script>
</body>
</html>
"""
    out_path.write_text(page, encoding="utf-8", newline="\n")
    print(f"[OK] Generated {out_path} ({len(page):,} bytes, {len(chapters)} chapters)")


def build() -> None:
    logo_uri = _load_logo_data_uri()
    _build_single(
        out_path=DOCS_DIR / "manual.html",
        page_title=f"WinControl_MCP 操作手册 ({VERSION})",
        brand_title="WinControl 操作手册",
        badge_text=f"{VERSION} · 上手指南",
        search_placeholder="搜索：Cloudflare、省额委派、Antigravity、账号、报错...",
        footer_left="WinControl_MCP 用户操作手册（手把手图文教程）",
        switch_link_html='需要查看架构原理与 24 个工具参数？<br/><a href="wiki.html">→ 打开开发者技术 Wiki</a>',
        chapters=MANUAL_CHAPTERS,
        logo_uri=logo_uri,
    )
    _build_single(
        out_path=DOCS_DIR / "wiki.html",
        page_title=f"WinControl_MCP 技术 Wiki ({VERSION})",
        brand_title="WinControl 技术 Wiki",
        badge_text=f"{VERSION} · 开发者文档",
        search_placeholder="搜索架构、工具名、安全规则...",
        footer_left="WinControl_MCP 开发者技术 Wiki",
        switch_link_html='刚上手需要保姆级配置步骤？<br/><a href="manual.html">→ 返回用户操作手册</a>',
        chapters=WIKI_CHAPTERS,
        logo_uri=logo_uri,
    )


if __name__ == "__main__":
    build()
