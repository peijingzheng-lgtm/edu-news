#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日教育资讯云端流水线（教育拾光 · 教研助手）
================================================
每天由 GitHub Actions 定时触发，做三件事：
  1. 用 Gemini（带 Google 联网搜索）检索并生成当日 10 篇教育资讯
  2. 把新期次合并进 data.js（保留全部历史期次），同时刷新针对性追问
  3. 把当日资讯推送到企业微信群机器人

环境变量（在 GitHub 仓库 Settings → Secrets 里配置，切勿写进代码）：
  GEMINI_KEY      Google AI Studio 的 API key
  WECHAT_WEBHOOK  企业微信群机器人 Webhook URL

设计原则：
  - 只用 Python 标准库，GitHub Actions 无需 pip install，减少故障点
  - 对 Gemini API 的 key 格式与端点做兼容（新 key 可能是 AQ. 开头的授权 key）
  - 全程详细日志，便于在 Actions 运行记录里排错
  - 任一环节失败都有明确报错，不会静默写入坏数据
"""

import os
import re
import json
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------- 配置
DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.js")
WECHAT_WEBHOOK = os.environ.get("WECHAT_WEBHOOK", "").strip()
GEMINI_KEY = os.environ.get("GEMINI_KEY", "").strip()

# 归档网页（推送文末固定放这一条链接；企业微信里可点击）
ARCHIVE_URL = "https://edu-news-archive.app.workbuddy.host/?sharecode=VIF2HNKSD7"

# Gemini 模型候选（按优先级，逐个尝试直到成功）
# 注意：Google 已对免费层下线 gemini-2.5-flash / 2.5-flash-lite，官方推荐新用户用 3.5-flash-lite
# flash-latest / flash-lite-latest 是官方别名端点，永远指向当前可用版本；各模型免费层配额独立，
# 主力模型当日配额耗尽（429）时自动切换到后续候选。
MODELS = ["gemini-3.5-flash-lite", "gemini-flash-lite-latest",
          "gemini-3.5-flash", "gemini-flash-latest"]

WEEK_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def log(msg):
    print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg), flush=True)


# ---------------------------------------------------------------- 工具：HTTP
def http_post(url, payload, headers, timeout=90):
    """标准库 POST，返回 (status, body_text)。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = dict(headers)
    headers.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, "EXCEPTION: %s" % e


def http_get_text(url, timeout=15):
    """标准库 GET，返回文本；失败抛异常。带浏览器 UA 防反爬。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# ---------------------------------------------------------------- 真实搜索（Google News RSS 为主 + Bing/DDG 补充，全部无需 key）
PAPER_URL_PATTERNS = (
    # 万方论文详情页：d.wanfangdata.com.cn/periodical/xxx 等
    ("wanfangdata.com.cn", ("/periodical", "/thesis", "/degree", "/conference", "/proceeding", "/patent", "d.wanfangdata.com.cn")),
    # 知网论文详情页：kns.cnki.net/kcms2/article/abstract 等（排除 dict/zhifu/advSearch 等门户页）
    ("cnki", ("kcms", "article", "abstract", "detail.aspx")),
    # 百度学术聚合页（公开摘要，规则允许）
    ("xueshu.baidu.com/paper", ()),
)


def bing_academic_search(query, n=8):
    """必应学术检索：服务端渲染、收录知网/万方等中文学术源，返回论文题录页。"""
    try:
        html = http_get_text("https://cn.bing.com/academic/search?q=%s&form=ZDHLS"
                             % urllib.parse.quote(query))
        out = []
        for m in re.finditer(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', html, re.S):
            u = m.group(1).replace("&amp;", "&")
            title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
            if is_paper_url(u) and title and len(title) > 8:
                if all(x["uri"] != u for x in out):
                    out.append({"uri": u, "title": title})
        log("Bing学术 [%s]：页面 %d 字，解析 %d 条" % (query[:24], len(html), len(out)))
        return out[:n]
    except Exception as e:
        log("Bing学术搜索失败 [%s]: %s" % (query[:20], str(e)[:120]))
        return []


def is_paper_url(u):
    """判断是否为期刊论文的公开题录/摘要页（排除门户首页）。"""
    for key, pats in PAPER_URL_PATTERNS:
        if key in u:
            if not pats or any(p in u for p in pats):
                return True
    return False


def xueshu_search(query, n=8):
    """百度学术检索：服务端渲染、无需 key，返回论文聚合页（xueshu.baidu.com/paper/...）。"""
    try:
        html = http_get_text("https://xueshu.baidu.com/s?wd=%s&ie=utf-8&rn=%d"
                             % (urllib.parse.quote(query), n))
        out = []
        for m in re.finditer(r'<a[^>]+href="(/paper/[^"]+)"[^>]*>(.*?)</a>', html, re.S):
            href = "https://xueshu.baidu.com" + m.group(1)
            title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
            if title and all(x["uri"].split("?")[0] != href.split("?")[0] for x in out):
                out.append({"uri": href, "title": title})
        log("百度学术 [%s]：页面 %d 字，解析 %d 条" % (query[:24], len(html), len(out)))
        return out[:n]
    except Exception as e:
        log("百度学术搜索失败 [%s]: %s" % (query[:20], str(e)[:120]))
        return []



def google_news_rss(query, when='7d', n=12):
    """Google News RSS 新闻流：真实、新鲜（可限定最近N天）、结构稳定。链接为跳转链接，浏览器打开自动转到原文。"""
    try:
        q = query + (' when:' + when if when else '')
        url = ('https://news.google.com/rss/search?q=%s&hl=zh-CN&gl=CN&ceid=CN:zh-Hans'
               % urllib.parse.quote(q))
        xml = http_get_text(url, timeout=15)
        out = []

        def grab(block, tag):
            mm = re.search(r'<%s>(.*?)</%s>' % (tag, tag), block, re.S)
            return mm.group(1).strip() if mm else ''

        for m in re.finditer(r'<item>(.*?)</item>', xml, re.S):
            item = m.group(1)
            title = grab(item, 'title')
            link = grab(item, 'link')
            pub = grab(item, 'pubDate')
            src = ''
            src_url = ''
            sm = re.search(r'<source[^>]*url="([^"]+)"[^>]*>(.*?)</source>', item, re.S)
            if sm:
                src_url = sm.group(1).strip()
                src = re.sub(r'<[^>]+>', '', sm.group(2)).strip()
            if title and link.startswith('http'):
                title = title.split(' - ')[0].strip()  # Google News 标题常带“ - 来源”后缀
                d = ''
                dm = re.search(r'(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})', pub)
                if dm:
                    MON = {'Jan': 1, 'Feb': 2, 'Mar': 3, 'Apr': 4, 'May': 5, 'Jun': 6,
                           'Jul': 7, 'Aug': 8, 'Sep': 9, 'Oct': 10, 'Nov': 11, 'Dec': 12}
                    d = '%s年%s月%s日' % (dm.group(3), MON.get(dm.group(2), '?'), dm.group(1))
                out.append({'uri': link, 'title': title, 'src': src, 'src_url': src_url, 'pub': d})
        return out[:n]
    except Exception as e:
        log('GNRSS 失败 [%s]: %s' % (query[:16], str(e)[:100]))
        return []


def is_junk_url(url):
    """过滤首页/门户/百科/词典/问答/学校概况页等非资讯页。"""
    try:
        p = urllib.parse.urlparse(url)
        host = p.netloc.replace("www.", "")
        path = p.path.rstrip("/")
        # 百科/词典/文库/问答/下载类
        if any(k in host for k in ("baike", "wikipedia", "zhidao", "wenku", "dict", "book118")):
            return True
        # 知乎问答页/回答页（问答不是资讯文章）
        if host.endswith("zhihu.com") and ("/question/" in path or "/answer/" in path):
            return True
        # 学校/机构官网的介绍性页面（学校概况/关于我们/师资等）
        if any(k in path for k in ("/xxgk", "/about", "/intro", "/gaiKuang", "/schoolIntro", "/zzjg")):
            return True
        # 腾讯新闻热点分享页（view.inews.qq.com / news.qq.com/k/）需客户端渲染，浏览器常打不开
        if "inews.qq.com" in host or host == "news.qq.com":
            return True
        # 首页/纯门户（路径为空或只是 index）
        if path in ("", "/index.html", "/index.htm", "/default.html"):
            return True
        # 常见门户根路径
        if path.count("/") <= 0 and "." not in path:
            return True
        return False
    except Exception:
        return True


EDU_HINTS = ("教育", "学校", "课堂", "课程", "教学", "教研", "教师", "老师", "学生", "阅读",
             "书香", "研学", "德育", "馆", "邮局", "儿童", "家校", "育人", "双减", "课堂",
             "PBL", "项目化", "跨学科", " AI ", "人工智能", "少年邮局", "论文", "期刊")


def is_probably_edu(title):
    """标题里带教育相关词才可能是对口文章（粗过滤，防财经/娱乐混入）。"""
    return any(k in title for k in EDU_HINTS)


def decode_gnews_url(url, timeout=20):
    """Google News 跳转链接 → 真实原文 URL（batchexecute 官方接口，免搜索不被限流）。"""
    if 'news.google.com' not in url:
        return ''
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
        html = http_get_text(url, timeout=timeout) if False else urllib.request.urlopen(req, timeout=timeout).read().decode('utf-8', 'ignore')
        gid = re.search(r'data-n-a-id="([^"]+)"', html)
        gts = re.search(r'data-n-a-ts="([^"]+)"', html)
        gsg = re.search(r'data-n-a-sg="([^"]+)"', html)
        if not (gid and gts and gsg):
            return ''
        inner = json.dumps(['garturlreq',
                            [['X', 'X', ['X', 'X'], None, None, 1, 1, 'US:en', None, 1, None, None, None, None, 0, 1],
                             'X', 'X', 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
                            gid.group(1), int(gts.group(1)), gsg.group(1)])
        freq = json.dumps([[['Fbv4je', inner, None, 'generic']]])
        body = ('f.req=' + urllib.parse.quote(freq)).encode()
        req2 = urllib.request.Request('https://news.google.com/_/DotsSplashUi/data/batchexecute',
                                      data=body, method='POST',
                                      headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
                                               'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8'})
        resp = urllib.request.urlopen(req2, timeout=timeout).read().decode('utf-8', 'ignore')
        i = resp.find('garturlres')
        if i == -1:
            return ''
        seg = resp[i:i + 800]
        j = seg.find('http')
        if j == -1:
            return ''
        k = j
        while k < len(seg) and seg[k] not in ('"', '\\'):
            k += 1
        return seg[j:k]
    except Exception:
        return ''


def resolve_gnews_to_original(url, title, src_url=''):
    """Google News 跳转链接 → 真实原文 URL。
    优先 batchexecute 官方接口直接解出原文（100% 准确、零搜索），
    失败再用 RSS 自带站点域名做 site: 限定搜索，最后全网按标题搜；
    搜索两步都有相似度校验，绝不换成无关页面；实在找不到保留跳转链接。"""
    if 'news.google.com' not in url:
        return url
    decoded = decode_gnews_url(url)
    if decoded and 'news.google.com' not in decoded:
        return decoded
    t_chars = set(c for c in title if '\u4e00' <= c <= '\u9fff')
    if not t_chars:
        return url

    def similar(cand_title):
        return len(t_chars & set(c for c in (cand_title or '') if '\u4e00' <= c <= '\u9fff'))

    threshold = max(3, len(t_chars) // 4)
    try:
        # 第一步：site: 限定原文站点
        if src_url:
            dom = urllib.parse.urlparse(src_url).netloc
            if dom:
                for r in bing_search('site:%s %s' % (dom, title[:24]), n=5):
                    if 'news.google.com' in r['uri'] or is_junk_url(r['uri']):
                        continue
                    if similar(r.get('title', '')) >= threshold:
                        return r['uri']
        # 第二步：全网按标题搜
        best, best_score = None, 0
        for r in bing_search(title, n=8):
            if 'news.google.com' in r['uri'] or is_junk_url(r['uri']):
                continue
            score = similar(r.get('title', ''))
            if score > best_score:
                best_score, best = score, r['uri']
        if best and best_score >= threshold:
            return best
    except Exception:
        pass
    return url


def bing_search(query, n=10):
    try:
        html = http_get_text("https://www.bing.com/search?q=%s&setmkt=zh-CN&count=%d"
                             % (urllib.parse.quote(query), n))
        out = []
        for m in re.finditer(r'<li class="b_algo".*?<h2[^>]*><a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
                             html, re.S):
            url = m.group(1)
            title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
            if url.startswith("http") and "bing.com" not in url and "microsoft" not in url:
                out.append({"uri": url, "title": title})
        log("Bing [%s]：解析 %d 条" % (query[:24], len(out)))
        return out[:n]
    except Exception as e:
        log("Bing 搜索失败 [%s]: %s" % (query[:20], str(e)[:120]))
        return []


def ddg_search(query, n=8):
    try:
        html = http_get_text("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query))
        out = []
        for m in re.finditer(r'class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
            href = m.group(1)
            title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
            if "uddg=" in href:  # DDG 跳转链接，解出真实 URL
                try:
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                    href = q.get("uddg", [href])[0]
                except Exception:
                    pass
            if href.startswith("http"):
                out.append({"uri": href, "title": title})
        log("DDG [%s]：解析 %d 条" % (query[:24], len(out)))
        return out[:n]
    except Exception as e:
        log("DDG 搜索失败 [%s]: %s" % (query[:20], str(e)[:120]))
        return []


def fetch_real_sources():
    """按内容需求执行多组真实搜索（Google News RSS 优先，Bing/DDG 补充），汇总去重形成来源池。"""
    queries = [
        "教育论坛 研讨会 专家演讲 学校",
        "中小学 项目化学习 跨学科 案例",
        "中小学 人工智能 教育 课堂 应用",
        "学校 德育 五育并举 研学",
        "红领巾邮局 少年邮局 邮文化 学校",
        "馆校合作 博物馆 课程 中小学",
        "儿童友好社区 课程 儿童参与 教育",
        "家校社协同育人 共同体 学校",
        "姊妹学校 交流 合作 签约 学校",
        "深港 教育 交流 姊妹校",
        "跨区域 教育合作 结对 帮扶 学校",
        "在地文化 乡土课程 学校 课程开发",
        "全学科阅读 书香校园 整本书阅读 学校",
    ]
    # 期刊论文定向查询（单独处理：只收录万方/知网/百度学术论文页 URL）
    # Bing 抓取端可能不理会 site: 限定符，所以三条路径并用：DDG site: + Bing site: + Bing 关键词变体
    paper_queries = [
        ("site:wanfangdata.com.cn 儿童友好 馆校合作 课程", "儿童友好 馆校合作 课程开发 万方数据 论文"),
        ("site:wanfangdata.com.cn 少年邮局 OR 邮文化 OR 集邮 教育", "少年邮局 OR 邮文化 教育 万方数据 论文"),
        ("site:wanfangdata.com.cn 全学科阅读 OR 整本书阅读 小学", "全学科阅读 OR 整本书阅读 小学 万方数据 论文"),
    ]
    pool = {}
    hits = 0
    for q in queries:
        results = google_news_rss(q)
        if len(results) < 4:
            results = results + bing_search(q)
        if results:
            hits += 1
            for r in results:
                if (r['uri'] not in pool and not is_junk_url(r['uri'])
                        and is_probably_edu(r.get('title', ''))):
                    pool[r['uri']] = r
        time.sleep(1)  # 礼貌间隔，防限流
    # 论文查询：只收真正的论文题录/摘要页，不套新闻类过滤
    paper_hits = 0
    for q_site, q_kw in paper_queries:
        q_dom = q_site.replace("site:wanfangdata.com.cn", '"d.wanfangdata.com.cn"')
        results = (bing_academic_search(q_kw, 8) + xueshu_search(q_kw, 8)
                   + ddg_search(q_site, 8) + bing_search(q_site, 8) + bing_search(q_dom, 8))
        for r in results:
            u = r['uri']
            if u in pool:
                continue
            if is_paper_url(u):
                pool[u] = r
                paper_hits += 1
        time.sleep(1)
    log("真实搜索完成：%d/%d 组查询命中，过滤后来源池 %d 条（期刊论文 %d 条）"
        % (hits, len(queries), len(pool), paper_hits))
    _paper = [u for u in pool if is_paper_url(u)]
    log("来源池含期刊论文题录 %d 条：%s" % (len(_paper), " ; ".join(u[:70] for u in _paper[:5])))
    return list(pool.values())


# ---------------------------------------------------------------- 读取 data.js
def _extract_balanced(text, start_idx, open_ch, close_ch):
    """从 start_idx 处的 open_ch 开始，按括号配对提取一段完整内容（含首尾括号）。"""
    depth = 0
    in_str = False
    esc = False
    for i in range(start_idx, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return text[start_idx:i + 1]
    raise ValueError("括号未闭合：%s" % open_ch)


def load_data():
    """读取 data.js，返回 (archive_list, questions_dict)。"""
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        text = f.read()

    m_arch = re.search(r"window\.ARCHIVE\s*=\s*\[", text)
    m_q = re.search(r"window\.EDU_QUESTIONS\s*=\s*\{", text)
    if not m_arch or not m_q:
        raise ValueError("data.js 中未找到 window.ARCHIVE 或 window.EDU_QUESTIONS")

    arch_json = _extract_balanced(text, m_arch.end() - 1, "[", "]")
    q_json = _extract_balanced(text, m_q.end() - 1, "{", "}")
    archive = json.loads(arch_json)
    questions = json.loads(q_json)
    log("已读取 data.js：%d 个历史期次，%d 个主题问题库" % (len(archive), len(questions)))
    return archive, questions


def save_data(archive, questions):
    """写回 data.js，保持与原格式一致（ARCHIVE 在前，EDU_QUESTIONS 在后）。"""
    header = ("// 教育资讯归档数据 —— window.ARCHIVE 数组，最新期次在数组最前面\n"
              "// 每条期次字段：date / label / lead / trend / cat1 / cat2\n"
              "// 每篇文章字段：t（标题）/ s（来源·日期）/ a（摘要）/ u（链接）/ th（主题标签数组）\n"
              "// 由 GitHub Actions 云端流水线每日自动更新\n")
    body = ("window.ARCHIVE = " + json.dumps(archive, ensure_ascii=False, indent=2) + ";\n\n"
            "// window.EDU_QUESTIONS：按主题存放的针对性教研追问（由 AI 根据最新内容刷新）\n"
            "// 主题标签由每日自动化 AI 动态打标，遇新方向自动新增主题类别\n"
            "window.EDU_QUESTIONS = " + json.dumps(questions, ensure_ascii=False, indent=2) + ";\n")
    with open(DATA_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(header + body)
    log("已写回 data.js：%d 个期次" % len(archive))


# ---------------------------------------------------------------- 构造 prompt
def build_prompt(archive, today_cn, pool):
    """把用户的全部内容规则浓缩成一条 prompt。来源池由脚本真实搜索获得，Gemini 只能从中选。"""
    # 历史标题清单（用于去重）
    history = []
    for iss in archive[:15]:
        for cat in ("cat1", "cat2"):
            for art in iss.get(cat, []):
                history.append(art.get("t", ""))
    hist_text = "\n".join("- " + t for t in history[:150]) if history else "（无历史）"

    # 已有主题名（用于聚类）
    themes = sorted(set(
        t for iss in archive for cat in ("cat1", "cat2")
        for art in iss.get(cat, []) for t in art.get("th", [])
    ))

    # 真实来源池文本（最多 60 条，避免 prompt 过长）
    pool_lines = []
    for i, s in enumerate(pool[:60], 1):
        meta = s.get('src') or ''
        uri = s.get('uri', '')
        if is_paper_url(uri):
            meta = ('[期刊论文题录] ' + meta).strip()
        if s.get('pub'):
            meta += (' ' if meta else '') + s['pub']
        pool_lines.append('%d. %s [%s] | %s' % (i, s.get('title', '')[:60], meta or '来源未知', uri))
    pool_text = "\n".join(pool_lines) if pool_lines else "（搜索失败，无来源池）"

    return """你是「教育拾光 · 教研助手」的每日资讯编辑。今天是 %s。请从下方【真实检索结果池】中挑选文章，生成今天的一期内容。

【选择铁律·最高优先级】下方的检索结果池是刚刚用搜索引擎真实抓取的文章（标题 | URL），全部真实可访问。你只能从这个池子里挑选文章来撰写：
1. 每篇文章的 u 字段必须从池子里【原样复制】对应的 URL，一字不改，禁止自己编造、拼接或改写任何 URL；
2. 禁止使用池子之外的文章——哪怕你"知道"某篇文章，只要它不在池子里，就不能用；
3. 标题 t 和摘要 a 必须基于池子里该条目的标题与你的知识合理撰写，但不得虚构池子里没有的事实；
4. 若池子里某方向文章不足，宁可该方向少写几篇，绝不用编造的文章凑数；
5. 优先挑选日期较新（2026年）和与主题最对口的文章；
6. 只能选【具体的一篇文章】：新闻报道、公众号文章、论文题录页均可；严禁选择网站首页、门户首页、官网首页、百科词条、词典、下载站等非文章页面（如 moe.gov.cn/index.html、baike.baidu.com、smartedu.cn 首页这类都禁止选用）；
7. 每篇的 s 字段中的日期必须尽量具体（如 2026年11月），不要一律写"2026年"；
8. 【对口性硬约束】每篇文章必须与对应栏目主题直接相关（教育/学校/课程/教学/教研）。凡与教育无关的内容（如股票财经、娱乐、科技数码、军事等）即使出现在池子里也严禁选用；同一事件/话题最多选 1 篇（不同媒体的同一报道视为重复，只取其中信息量最大的一篇）；如果池子里对口的文章不足 10 篇，就只输出实际对口的数量，绝不用无关文章凑数。

【真实检索结果池】
%s

【数量与分类】共 10 篇，两类各 5 篇（池子不足时可少于 5，但不允许编造补足）：
- 第一类 教育实践前沿：K12课堂改革、PBL/跨学科/研学（主题「项目化学习与综合实践」）、AI+教育/数字化（主题「AI与数字化」）、五育并举（德育/体美劳育类归入主题「五育并举」）；其中至少 2 篇是教育论坛/会议/讲座/专家发言类（要点明谁主办、核心观点）。
- 第二类 课题研究：归属课题「儿童友好社区建设视域下小型人文场馆的课程开发与共享实践研究——以红领巾邮局为例」。①课题方向约3篇：儿童友好社区、小型人文场馆课程、馆校合作、红领巾邮局/少年邮局/邮文化、儿童参与社区治理、跨区域合作、协同育人、在地化资源；②全学科阅读约2篇：全学科阅读、书香校园、整本书阅读、阅读推广实践。两类方向每天都要尽量有。

【来源约束】
- 两类中每类尽量各含 1-2 篇微信公众号文章（URL 含 mp.weixin.qq.com），来源标注格式「XX公众号·日期」。
- 第二类【必须纳入 1-2 篇】知网/万方期刊论文：池中带 [期刊论文题录] 标记的条目就是论文题录页，只要存在至少 1 条标记条目，就必须从中选 1-2 篇放入第二类；仅在池中没有任何标记条目时才可缺失。来源标注「《期刊名》年份·期刊论文」（期刊名与年份从标题/URL 推断，万方 URL 中的期刊缩写如 cbybq 对应《传播与版权》）；摘要基于题录标题与可推断信息撰写 2 句，不得虚构数据。
- 网页新闻来源标注「媒体名·日期」。日期尽量用文章标题/池子信息中可推断的真实日期，不得全部写同一天。

【与历史去重】以下标题已收录过，不要重复：
%s

【每篇文章字段】
- t：标题（基于池中条目）
- s：来源·日期（按上面的格式）
- a：核心摘要 2 句（是什么/谁讲了什么、亮点、可借鉴之处），简体中文、精炼
- u：原文链接（【原样复制】池中的 URL）
- th：主题标签数组，1-2 个。只能从下面固定清单中选，禁止自创新主题名、禁止使用已废弃的旧名（如「五育并举与德育」「社区协同与资源共享」）：
  第一类（教育实践前沿）可用：项目化学习与综合实践、AI与数字化、五育并举；
  第二类（课题研究）可用：少年邮局与邮文化、场馆课程与馆校合作、儿童友好与儿童参与、全学科阅读与书香校园、跨区域合作、在地化资源（社区协同、协同育人、乡土课程、在地文化类均归入此主题）。
  规则：第一个标签必须是文章所属栏目的主题；姊妹校/深港/跨区域结对/协同育人共同体类统一打「跨区域合作」；跨栏目双属性文章（如 AI+跨区域）第一标签按栏目归属选，第二标签可选另一主题，最多 2 个。

【期次字段】
- date：以「%s」开头（同日第二期加「晚间」）
- label：简短形式（如「12月7日」）
- lead：今日看点，2-3 句，提炼当天最值得关注的亮点及内在关联，须呼应具体文章
- trend：趋势小结，2-3 句，归纳当天文章反映的趋势动向，须呼应具体文章
- cat1：第一类的数组
- cat2：第二类的数组

【追问刷新】对当天有新文章的主题，基于该主题全部文章生成 3-6 条针对性追问：必须引用具体案例细节做对照/迁移/批判性设问，紧扣红领巾邮局、小型人文场馆课程、儿童参与、全学科阅读、跨区域合作、协同育人、在地化资源，禁止空泛套话。

【输出格式】只输出一个 JSON 对象，不要任何解释文字、不要 markdown 代码围栏。结构如下：
{
  "issue": {"date": "...", "label": "...", "lead": "...", "trend": "...", "cat1": [...], "cat2": [...]},
  "questions": {"主题名": ["追问1", "追问2"], ...}
}
questions 里只需给出当天有新文章的主题（会覆盖同名旧主题），其余主题不用重复。""" % (
        today_cn, pool_text, hist_text, today_cn)


# ---------------------------------------------------------------- Gemini 调用
def _extract_sources(candidate):
    """从 groundingMetadata 提取 Gemini 实际检索到的真实网页来源。"""
    sources = []
    gm = candidate.get("groundingMetadata", {}) or {}
    chunks = gm.get("groundingChunks", []) or []
    for ch in chunks:
        web = ch.get("web", {}) or {}
        uri = web.get("uri", "")
        title = web.get("title", "")
        if uri and uri.startswith("http"):
            sources.append({"uri": uri, "title": title})
    # 有些响应结构把来源放在 groundingAttributions / webSearchQueries 之外的检索条目
    if not sources:
        for sup in gm.get("supportingSources", []) or []:
            uri = sup.get("uri", "")
            if uri and uri.startswith("http"):
                sources.append({"uri": uri, "title": sup.get("title", "")})
    # 去重（按 uri）
    seen = set()
    uniq = []
    for s in sources:
        if s["uri"] not in seen:
            seen.add(s["uri"])
            uniq.append(s)
    return uniq


def _gemini_try(model, key_header_mode, use_search, prompt):
    """一次尝试：指定模型 + key 传递方式 + 是否联网搜索。返回 (文本, 真实来源列表) 或抛异常。"""
    url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model
    if key_header_mode == "x-goog-api-key":
        headers = {"x-goog-api-key": GEMINI_KEY}
    else:  # 新版授权 key 可能走 Bearer
        headers = {"Authorization": "Bearer " + GEMINI_KEY}
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": 16384},
    }
    if use_search:
        body["tools"] = [{"google_search": {}}]
    status, text = http_post(url, body, headers, timeout=120)
    if status != 200:
        raise RuntimeError("HTTP %s: %s" % (status, text[:300]))
    obj = json.loads(text)
    candidates = obj.get("candidates", [])
    if not candidates:
        raise RuntimeError("无 candidates：%s" % text[:300])
    cand = candidates[0]
    parts = cand.get("content", {}).get("parts", [])
    out = "".join(p.get("text", "") for p in parts if "text" in p)
    if not out:
        raise RuntimeError("空输出：%s" % text[:300])
    sources = _extract_sources(cand) if use_search else []
    log("  本次响应携带真实搜索来源 %d 条" % len(sources))
    return out, sources


def call_gemini(prompt):
    """依次尝试各种组合，返回 (生成文本, 真实来源列表)；全部失败则抛异常。"""
    attempts = []
    # 逐模型尝试：先联网搜索，失败再试非联网（实测 x-goog-api-key 可用，Bearer 恒 401 已弃）
    for m in MODELS:
        attempts.append((m, "x-goog-api-key", True))
        attempts.append((m, "x-goog-api-key", False))

    last_err = None
    for model, kh, search in attempts:
        tag = "%s / %s / search=%s" % (model, kh, search)
        try:
            log("调用 Gemini：%s ..." % tag)
            out, sources = _gemini_try(model, kh, search, prompt)
            log("调用成功：%s（输出 %d 字，真实来源 %d）" % (tag, len(out), len(sources)))
            # 链接真实性已由脚本搜索的来源池保证，search 仅是加分项
            return out, sources
        except Exception as e:
            last_err = e
            log("失败：%s -> %s" % (tag, str(e)[:200]))
    raise RuntimeError("Gemini 全部尝试失败，最后错误：%s" % last_err)


# ---------------------------------------------------------------- 解析生成结果
def parse_generation(text):
    """从模型输出里稳健提取 JSON 对象。"""
    s = text.strip()
    # 去掉 markdown 围栏
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    # 找第一个 { 到最后一个 }
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("输出中未找到 JSON 对象：%s" % s[:200])
    obj = json.loads(s[start:end + 1])
    if "issue" not in obj or "cat1" not in obj["issue"] or "cat2" not in obj["issue"]:
        raise ValueError("JSON 缺少 issue.cat1/cat2：%s" % str(obj)[:200])
    return obj


def title_overlap(t1, t2):
    """两标题中文字符集合的交集占较短标题的比例，>=0.7 视为同一事件的换写。"""
    c1 = set(c for c in (t1 or '') if '\u4e00' <= c <= '\u9fff')
    c2 = set(c for c in (t2 or '') if '\u4e00' <= c <= '\u9fff')
    if not c1 or not c2:
        return 0.0
    return len(c1 & c2) / min(len(c1), len(c2))


def norm_url(u):
    """URL 归一化（去掉 www 前缀、尾部斜杠与查询参数差异），用于跨期 URL 查重。"""
    try:
        p = urllib.parse.urlparse(u or '')
        return (p.netloc.replace('www.', ''), p.path.rstrip('/'))
    except Exception:
        return (u or '', '')


def drop_history_dups(issue, archive, today_date):
    """跨期硬去重：任何在历史期次推送过的文章（标题相似或 URL 相同）一律丢弃。
    同日期的待覆盖期次不算历史。返回 (丢弃数, 历史 URL 集合)。"""
    hist_urls = set()
    hist_titles = []
    for iss in archive:
        if iss.get('date') == today_date:
            continue
        for cat in ('cat1', 'cat2'):
            for a in iss.get(cat, []):
                hist_urls.add(norm_url(a.get('u', '')))
                hist_urls.add(norm_url(a.get('src_url', '')))
                hist_titles.append(a.get('t', ''))
    dropped = 0
    seen_urls, seen_titles = set(), []
    for cat in ('cat1', 'cat2'):
        keep = []
        for a in issue.get(cat, []):
            t, u = a.get('t', ''), a.get('u', '')
            nu = norm_url(u)
            dup = (nu in hist_urls or nu in seen_urls
                   or any(title_overlap(t, h) >= 0.7 for h in hist_titles)
                   or any(title_overlap(t, h) >= 0.7 for h in seen_titles))
            if dup:
                dropped += 1
                log('跨期/重复去重：丢弃《%s》' % t[:40])
            else:
                keep.append(a)
                seen_urls.add(nu)
                seen_titles.append(t)
        issue[cat] = keep
    return dropped, hist_urls


def validate_issue(issue):
    """基本校验，防止坏数据入库。"""
    for cat in ("cat1", "cat2"):
        arts = issue.get(cat, [])
        if len(arts) != 5:
            log("警告：%s 篇数为 %d（期望5），仍继续" % (cat, len(arts)))
        for a in arts:
            for k in ("t", "s", "a", "u"):
                if not a.get(k):
                    raise ValueError("文章缺少字段 %s：%s" % (k, a.get("t", "?")))
            if not isinstance(a.get("th", []), list):
                raise ValueError("th 必须是数组：%s" % a.get("t"))


# ---------------------------------------------------------------- 链接真实性修正
def fix_links_with_sources(issue, sources):
    """用 Gemini 检索到的真实来源 URL 修正文章链接，杜绝编造的 URL。"""
    if not sources:
        log("警告：无真实来源，链接保持原样（可能为幻觉）")
        return 0
    from urllib.parse import urlparse

    def domain(url):
        try:
            return urlparse(url).netloc.replace("www.", "")
        except Exception:
            return ""

    fixed = 0
    for cat in ("cat1", "cat2"):
        for art in issue.get(cat, []):
            title = art.get("t", "")
            old = art.get("u", "")
            # 从真实来源里找一个与标题最相关的：优先标题词有交集，其次域名匹配
            best = None
            best_score = 0
            title_chars = set(c for c in title if "\u4e00" <= c <= "\u9fff")
            for s in sources:
                score = 0
                stitle = s.get("title", "") or ""
                # 中文字符交集
                inter = len(title_chars & set(c for c in stitle if "\u4e00" <= c <= "\u9fff"))
                score += inter
                # 来源标注里的域名/媒体名与来源域名匹配
                if domain(old) and domain(old) == domain(s["uri"]):
                    score += 3
                if score > best_score:
                    best_score = score
                    best = s
            if best and best_score >= 2:
                if best["uri"] != old:
                    log("  修正链接 [%s] %s -> %s" % (title[:20], domain(old), domain(best["uri"])))
                    art["u"] = best["uri"]
                    fixed += 1
    log("链接修正完成：%d/%d 篇替换为真实来源" % (
        fixed, len(issue.get("cat1", [])) + len(issue.get("cat2", []))))
    return fixed


def drop_fake_articles(issue, pool):
    """丢弃链接不在真实来源池中的文章——宁缺毋滥，绝不入库编造 URL。"""
    urls = set(s["uri"] for s in pool)
    if not urls:
        log("警告：来源池为空，跳过过滤（本期数据不可信）")
        return
    dropped = 0
    for cat in ("cat1", "cat2"):
        keep = []
        for a in issue.get(cat, []):
            if a.get("u") in urls:
                keep.append(a)
            else:
                dropped += 1
                log("  丢弃编造链接文章：%s | %s" % (a.get("t", "?")[:28], a.get("u", "")[:60]))
        issue[cat] = keep
    log("过滤完成：丢弃 %d 篇编造链接，保留 %d/%d 篇真实来源" % (
        dropped,
        len(issue.get("cat1", [])) + len(issue.get("cat2", [])),
        dropped + len(issue.get("cat1", [])) + len(issue.get("cat2", []))))


# ---------------------------------------------------------------- 篇数不足自动补满
TARGET_TOTAL = 10
CAT1_THEMES = ("项目化学习与综合实践", "AI与数字化", "五育并举")
CAT2_THEMES = ("少年邮局与邮文化", "场馆课程与馆校合作", "儿童友好与儿童参与",
               "全学科阅读与书香校园", "跨区域合作", "在地化资源")


def build_topup_prompt(need, issue, pool, today_cn, banned_urls=None):
    """构造补写 prompt：只要 need 篇，排除已选用 URL，规则与主 prompt 一致。"""
    banned = set(banned_urls or [])
    used_urls = []
    used_titles = []
    for cat in ("cat1", "cat2"):
        for art in issue.get(cat, []):
            used_urls.append(art.get("u", ""))
            used_titles.append(art.get("t", ""))
    used_set = set(u for u in used_urls if u) | banned
    # 排除已用/已失效 URL 后的剩余来源池
    rest = [s for s in pool if s.get("uri") not in used_set and s.get("src_url", "") not in used_set]
    pool_lines = []
    for i, s in enumerate(rest[:60], 1):
        meta = s.get('src') or ''
        uri = s.get('uri', '')
        if is_paper_url(uri):
            meta = ('[期刊论文题录] ' + meta).strip()
        if s.get('pub'):
            meta += (' ' if meta else '') + s['pub']
        pool_lines.append('%d. %s [%s] | %s' % (i, s.get('title', '')[:60], meta or '来源未知', uri))
    pool_text = "\n".join(pool_lines) if pool_lines else "（无剩余可用来源）"
    used_text = "\n".join("- " + u for u in used_urls if u)

    return """你是「教育拾光 · 教研助手」的每日资讯编辑。今天是 %s。今天的内容已选好，还差 %d 篇补满 10 篇，请从下方【真实检索结果池】中挑选文章补齐。

【选择铁律·最高优先级】
1. 每篇文章的 u 字段必须从池子里【原样复制】对应 URL，一字不改，禁止编造、拼接或改写；
2. 禁止使用池子之外的文章；
3. 严禁与【已选用 URL 清单】中的任何一篇重复（同一事件不同媒体的报道也算重复）；
4. 只能选【具体的一篇文章】，严禁首页/门户/百科/下载站等非文章页面；
5. 每篇必须与教育主题直接相关，无关内容严禁选用；池子中对口的不足 %d 篇就只输出实际数量，绝不凑数。

【真实检索结果池】
%s

【已选用 URL 清单（禁止重复）】
%s

【数量】只输出 %d 篇，两类都可以有。若池中有带 [期刊论文题录] 标记的条目（万方/知网题录页），优先补入 1 篇，来源标注「《期刊名》年份·期刊论文」，摘要基于题录标题与可推断信息撰写 2 句、不得虚构。

【每篇文章字段】
- t：标题；- s：来源·日期（「媒体名·日期」格式，日期尽量具体）；
- a：核心摘要 2 句（是什么/亮点/可借鉴之处），简体中文；
- u：原文链接（【原样复制】池中 URL）；
- th：主题标签数组，1-2 个，第一个标签决定栏目归属，只能从以下清单选：
  第一类：项目化学习与综合实践、AI与数字化、五育并举；
  第二类：少年邮局与邮文化、场馆课程与馆校合作、儿童友好与儿童参与、全学科阅读与书香校园、跨区域合作、在地化资源。
  禁止自创主题名或使用已废弃旧名。

【输出格式】只输出一个 JSON 对象，不要解释文字、不要 markdown 围栏：
{"issue": {"cat1": [...], "cat2": [...]}}""" % (
        today_cn, need, need, pool_text, used_text or "（无）", need)


def topup_issue(issue, pool, today_cn, banned_urls=None):
    """生成篇数不足 10 时，用来源池定向补写。补写失败只记日志，不影响主流程。"""
    banned = set(banned_urls or [])
    for round_no in (1, 2):
        total = len(issue.get("cat1", [])) + len(issue.get("cat2", []))
        need = TARGET_TOTAL - total
        if need <= 0:
            return
        log("当前仅 %d 篇（目标 %d），发起第 %d 轮定向补写（需 %d 篇）" % (total, TARGET_TOTAL, round_no, need))
        try:
            generated, _ = call_gemini(build_topup_prompt(need, issue, pool, today_cn, banned))
            result = parse_generation(generated)
        except Exception as e:
            log("补写第 %d 轮调用失败，放弃补写：%s" % (round_no, str(e)[:150]))
            return
        raw = []
        for cat in ("cat1", "cat2"):
            raw.extend(result.get("issue", {}).get(cat, []) or [])
        if not raw:
            log("补写第 %d 轮无有效产出，停止" % round_no)
            return
        # 复用主流程的链接修正与假链接过滤
        tmp = {"cat1": raw, "cat2": []}
        try:
            fix_links_with_sources(tmp, pool)
            drop_fake_articles(tmp, pool)
        except Exception as e:
            log("补写第 %d 轮链接处理异常，放弃：%s" % (round_no, str(e)[:120]))
            return

        def find_src_url(t):
            for s in pool:
                st = s.get('title', '')
                if st and (st in t or t in st):
                    return s.get('src_url', '')
            return ''

        used_urls = set(a.get("u", "") for cat in ("cat1", "cat2") for a in issue.get(cat, [])) | banned
        used_titles = set(a.get("t", "") for cat in ("cat1", "cat2") for a in issue.get(cat, []))
        added = 0
        for art in tmp["cat1"]:
            if len(issue["cat1"]) + len(issue["cat2"]) >= TARGET_TOTAL:
                break
            t, u = art.get("t", ""), art.get("u", "")
            if not t or not u or u in used_urls or t in used_titles:
                continue
            th = art.get("th", [])
            first = th[0] if th else ""
            if first in CAT1_THEMES:
                dest = "cat1"
            elif first in CAT2_THEMES:
                dest = "cat2"
            else:
                log("  丢弃主题不合规补篇：%s | th=%s" % (t[:28], first))
                continue
            # gnews 跳转链接 → 直链
            art["u"] = resolve_gnews_to_original(u, t, find_src_url(t))
            issue[dest].append(art)
            used_urls.add(u)
            used_titles.add(t)
            added += 1
        log("补写第 %d 轮新增 %d 篇，当前 %d 篇" % (round_no, added, len(issue["cat1"]) + len(issue["cat2"])))
        if added == 0:
            return
    log("补写结束：当前共 %d 篇" % (len(issue["cat1"]) + len(issue["cat2"])))


# ---------------------------------------------------------------- 链接可达性验证
VERIFY_TIMEOUT = 12
# 这些状态码说明服务器活着但拒绝爬虫（反爬/风控），浏览器通常仍可访问，视为可用
BOT_BLOCK_CODES = {401, 403, 405, 406, 429, 999}


def check_url_alive(u):
    """实际请求一次链接，判断文章页是否可访问。GET 只读 2KB，超时 12 秒。"""
    if not u or not u.startswith("http"):
        return False
    uas = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile Safari/604.1",
    ]
    for ua in uas:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": ua, "Accept": "text/html,application/xhtml+xml"})
            with urllib.request.urlopen(req, timeout=VERIFY_TIMEOUT) as r:
                if 200 <= r.getcode() < 400:
                    r.read(2048)  # 确认真的能读到内容
                    return True
                return False
        except urllib.error.HTTPError as e:
            if e.code in BOT_BLOCK_CODES:
                return True
            if e.code in (404, 410):
                return False
            continue  # 其他错误换 UA 再试一次
        except Exception:
            continue  # 超时/连接失败换 UA 再试一次
    return False


def verify_issue_links(issue, pool):
    """逐篇验证链接可直接打开。失效的先尝试换来源池同名直链，仍不行就丢弃。
    返回 (丢弃篇数, 失效 URL 集合)。"""
    dead = set()
    dropped = 0
    for cat in ("cat1", "cat2"):
        keep = []
        for a in issue.get(cat, []):
            u = a.get("u", "")
            t = a.get("t", "")
            if check_url_alive(u):
                keep.append(a)
                continue
            dead.add(u)
            # 尝试：来源池里同一条目的原始直链（src_url）
            alt = ""
            for s in pool:
                st = s.get('title', '')
                src = s.get('src_url', '')
                if st and src and src != u and (st in t or t in st):
                    alt = src
                    break
            if alt and check_url_alive(alt):
                log("  链接失效，已换成原始直链：%s" % t[:28])
                a["u"] = alt
                keep.append(a)
                continue
            dropped += 1
            log("  丢弃打不开的文章：%s | %s" % (t[:28], u[:60]))
        issue[cat] = keep
    if dropped:
        log("链接验证：丢弃 %d 篇打不开的文章，待补写" % dropped)
    else:
        log("链接验证：全部 %d 篇可直接访问" % (len(issue["cat1"]) + len(issue["cat2"])))
    return dropped, dead


# ---------------------------------------------------------------- 企业微信推送
def build_push_text(issue):
    """生成企业微信文本（尽量精简，控制在 2048 字节内）。"""
    d = issue["date"]
    lines = ["【教育拾光 · 教研助手】%s 今日教育资讯 10 篇" % d, ""]
    lines.append("━━ 第一类 · 教育实践前沿 ━━")
    for i, a in enumerate(issue["cat1"], 1):
        lines.append("%d. %s" % (i, a["t"]))
        lines.append("   %s" % a["s"])
        lines.append("   %s" % a["a"])
    lines.append("")
    lines.append("━━ 第二类 · 课题研究 ━━")
    for i, a in enumerate(issue["cat2"], 1):
        lines.append("%d. %s" % (i, a["t"]))
        lines.append("   %s" % a["s"])
        lines.append("   %s" % a["a"])
    lines.append("")
    lines.append("（原文链接见归档网页）")
    lines.append("")
    lines.append("归档网页：")
    lines.append(ARCHIVE_URL)
    text = "\n".join(lines)

    # 企业微信 text 限制约 2048 字节，超了就把摘要压到第一句
    if len(text.encode("utf-8")) > 2000:
        log("推送文本超长，压缩摘要为第一句")
        lines = ["【教育拾光 · 教研助手】%s 今日教育资讯 10 篇" % d, ""]
        lines.append("━━ 第一类 · 教育实践前沿 ━━")
        for i, a in enumerate(issue["cat1"], 1):
            first = re.split(r"[。！？]", a["a"])[0]
            lines.append("%d. %s\n   %s\n   %s。" % (i, a["t"], a["s"], first))
        lines.append("")
        lines.append("━━ 第二类 · 课题研究 ━━")
        for i, a in enumerate(issue["cat2"], 1):
            first = re.split(r"[。！？]", a["a"])[0]
            lines.append("%d. %s\n   %s\n   %s。" % (i, a["t"], a["s"], first))
        lines += ["", "（原文链接见归档网页）", "", "归档网页：", ARCHIVE_URL]
        text = "\n".join(lines)
    return text


def push_wechat(issue):
    if not WECHAT_WEBHOOK:
        log("未配置 WECHAT_WEBHOOK，跳过推送")
        return False
    text = build_push_text(issue)
    log("推送文本 %d 字节" % len(text.encode("utf-8")))
    status, body = http_post(WECHAT_WEBHOOK,
                             {"msgtype": "text", "text": {"content": text}},
                             {}, timeout=30)
    log("企业微信返回 HTTP %s: %s" % (status, body[:200]))
    try:
        ok = json.loads(body).get("errcode") == 0
    except Exception:
        ok = False
    if not ok:
        raise RuntimeError("企业微信推送失败：%s" % body[:200])
    log("已推送到企业微信群（单条消息）")
    return True


# ---------------------------------------------------------------- 主流程
def main():
    log("=== 每日教育资讯云端流水线开始 ===")
    if not GEMINI_KEY:
        log("致命错误：未配置 GEMINI_KEY")
        sys.exit(1)

    now = datetime.now(timezone(timedelta(hours=8)))
    today_cn = "%d年%d月%d日（%s）" % (now.year, now.month, now.day, WEEK_CN[now.weekday()])
    label = "%d月%d日" % (now.month, now.day)
    log("今天：%s" % today_cn)

    archive, questions = load_data()

    # 第一步：脚本真实搜索，形成来源池（链接 100% 真实的根本保证）
    pool = fetch_real_sources()

    prompt = build_prompt(archive, today_cn, pool)
    log("prompt 长度 %d 字" % len(prompt))

    issue = None
    for attempt in range(1, 4):
        generated, sources = call_gemini(prompt)
        log("第 %d 次生成，原始输出前 300 字：%s" % (attempt, generated[:300].replace("\n", " ")))
        try:
            result = parse_generation(generated)
        except Exception as e:
            log("第 %d 次解析失败：%s" % (attempt, e))
            continue
        cand = result["issue"]
        total = len(cand.get("cat1", [])) + len(cand.get("cat2", []))
        if total < 3:
            log("第 %d 次生成仅 %d 篇（不足3），重试" % (attempt, total))
            continue
        issue = cand
        break
    if issue is None:
        raise RuntimeError("连续 3 次生成均无效（空或不可解析），终止以保护数据")

    issue["date"] = issue.get("date", today_cn)
    if not issue["date"].startswith("%d年%d月%d日" % (now.year, now.month, now.day)):
        issue["date"] = today_cn
    issue["label"] = label
    # 跨期硬去重：历史期次已推送过的文章一律丢弃（同日期待覆盖期次除外）
    drop_history_dups(issue, archive, issue["date"])
    # 用真实来源池修正 + 丢弃编造链接
    fix_links_with_sources(issue, pool)
    drop_fake_articles(issue, pool)
    # Google News 跳转链接 → 真实原文直链（国内可直接访问）
    def find_src_url(t):
        for s in pool:
            st = s.get('title', '')
            if st and (st in t or t in st):
                return s.get('src_url', '')
        return ''
    for cat in ("cat1", "cat2"):
        for art in issue.get(cat, []):
            art["u"] = resolve_gnews_to_original(art.get("u", ""), art.get("t", ""), find_src_url(art.get("t", "")))
    validate_issue(issue)

    # 链接可达性验证 + 补写循环：保证入库的每篇都能直接点开
    # 第1遍：验证主生成文章（失效换直链或丢弃）→ 补写缺口；
    # 第2遍：验证补写来的文章（可能再丢几篇）→ 再补一轮。
    dead_urls = set()
    for pass_no in (1, 2):
        dropped, dead = verify_issue_links(issue, pool)
        dead_urls |= dead
        topup_issue(issue, pool, today_cn, dead_urls)
        total = len(issue["cat1"]) + len(issue["cat2"])
        log("验证-补写第 %d 遍后：当前 %d 篇，本轮丢弃 %d 篇" % (pass_no, total, dropped))
        if total >= TARGET_TOTAL and dropped == 0:
            break
    # 最终跨期去重：补写可能带入历史重复，再查一遍并补缺口
    d2, hist_urls = drop_history_dups(issue, archive, issue["date"])
    if d2:
        log("最终去重丢弃 %d 篇，发起补充补写" % d2)
        topup_issue(issue, pool, today_cn, dead_urls | hist_urls)
    validate_issue(issue)

    # 合并：同日期期次直接覆盖（避免同日多次运行堆叠重复期次），否则插到最前
    dup_idx = next((i for i, a in enumerate(archive) if a.get("date") == issue["date"]), -1)
    if dup_idx >= 0:
        archive[dup_idx] = issue
        log("同日期期次已存在，覆盖原期次")
    else:
        archive.insert(0, issue)
    # 刷新针对性追问（同名主题整体覆盖）
    for k, qs in result.get("questions", {}).items():
        if isinstance(qs, list) and qs:
            questions[k] = qs
    save_data(archive, questions)

    push_wechat(issue)
    log("=== 完成 ===")


if __name__ == "__main__":
    main()
