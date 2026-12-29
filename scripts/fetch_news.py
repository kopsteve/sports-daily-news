#!/usr/bin/env python3
"""每日抓取 NBA 马刺队和英超利物浦队新闻各 10 条，推送到个人微信。

推送渠道（按优先级）:
  1. wechat_official: 公众号/接口测试号模板消息（config.json 中配置）
  2. serverchan_sendkey: Server酱 Turbo
  3. pushplus_token: PushPlus
数据源:
  - 中文: 直播吧 news.zhibo8.com (NBA / 足球频道，按球队关键词过滤)
  - 英文: ESPN 球队新闻 API (马刺 team=sa，利物浦 team=364)
用法:
  python3 fetch_news.py              # 抓取并推送
  python3 fetch_news.py --dry-run    # 只抓取并打印内容，不推送
  python3 fetch_news.py --wechat-users  # 拉取公众号粉丝 openid 列表
"""

import base64
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"

TZ_CN = timezone(timedelta(hours=8))
UA = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}

TEAMS = {
    "spurs": {
        "zh_name": "马刺 (NBA)",
        "zh_keyword": "马刺",
        "zh_page": "https://news.zhibo8.com/nba/",
        "en_name": "Spurs (NBA)",
        "esn_api": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/news?team=sa&limit=20",
        "color": "#111111",
    },
    "liverpool": {
        "zh_name": "利物浦 (英超)",
        "zh_keyword": "利物浦",
        "zh_page": "https://news.zhibo8.com/zuqiu/",
        "en_name": "Liverpool (Premier League)",
        "esn_api": "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/news?team=364&limit=20",
        "color": "#c8102e",
    },
}

PER_SOURCE = 5   # 每个来源最多取几条
TOTAL_PER_TEAM = 10


def log(msg):
    ts = datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S")
    print("[%s] %s" % (ts, msg), flush=True)


def http_get(url, timeout=25, retries=2):
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="ignore")
        except Exception as e:  # noqa: BLE001 - 网络请求边界统一重试
            last_err = e
            if attempt < retries:
                time.sleep(2)
    raise last_err


def http_post_json(url, payload, timeout=25):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={**UA, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def http_post_form(url, fields, timeout=25):
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={**UA, "Content-Type": "application/x-www-form-urlencoded"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


# ---------- 中文: 直播吧 ----------

ZH_ITEM_RE = re.compile(
    r'<li>\s*<a[^>]*href="(//news\.zhibo8\.com/(?:nba|zuqiu)/(\d{4}-\d{2}-\d{2})/[^"]+)"[^>]*>(.*?)</a>',
    re.S,
)


def fetch_zh(page_url, keyword):
    raw = http_get(page_url)
    items, seen = [], set()
    for idx, (href, date_str, title_html) in enumerate(ZH_ITEM_RE.findall(raw)):
        title = html.unescape(re.sub(r"<[^>]+>", "", title_html)).strip()
        if keyword not in title:
            continue
        url = "https:" + href
        if url in seen:
            continue
        seen.add(url)
        try:
            day = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=TZ_CN)
        except ValueError:
            continue
        # 列表按最新在前排序：用"当日 12:00 + 序号"近似时间，保留先后顺序
        ts = day.timestamp() + 12 * 3600 + (10000 - idx)
        items.append({
            "title": title,
            "url": url,
            "ts": ts,
            "time_str": date_str[5:],
            "source": "直播吧",
            "lang": "zh",
        })
    return items


# ---------- 英文: ESPN 球队 API ----------

def fetch_en(api_url):
    data = json.loads(http_get(api_url))
    items = []
    for a in data.get("articles", []):
        title = (a.get("headline") or "").strip()
        links = a.get("links") or {}
        url = ((links.get("web") or {}).get("href") or "").strip()
        published = a.get("published") or ""
        if not title or not url or not published:
            continue
        try:
            dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
        except ValueError:
            continue
        items.append({
            "title": title,
            "url": url,
            "ts": dt.timestamp(),
            "time_str": dt.astimezone(TZ_CN).strftime("%m-%d %H:%M"),
            "source": "ESPN",
            "lang": "en",
        })
    return items


# ---------- 合并与筛选 ----------

def pick_mixed(zh_items, en_items, total=TOTAL_PER_TEAM, per_source=PER_SOURCE):
    zh_items = sorted(zh_items, key=lambda x: x["ts"], reverse=True)
    en_items = sorted(en_items, key=lambda x: x["ts"], reverse=True)
    picked = zh_items[:per_source] + en_items[:per_source]
    if len(picked) < total:
        rest = sorted(zh_items[per_source:] + en_items[per_source:],
                      key=lambda x: x["ts"], reverse=True)
        picked += rest[: total - len(picked)]
    picked.sort(key=lambda x: x["ts"], reverse=True)
    # 按 URL 或标题去重
    result, seen = [], set()
    for it in picked:
        key = it["url"] or it["title"]
        if key in seen:
            continue
        seen.add(key)
        result.append(it)
    return result[:total]


def build_markdown(team_items):
    today = datetime.now(TZ_CN).strftime("%Y-%m-%d")
    lines = []
    for cfg, items in team_items:
        lines.append("### %s" % cfg["zh_name"])
        lines.append("")
        if not items:
            lines.append("今日暂无新闻")
        for i, it in enumerate(items, 1):
            tag = "" if it["lang"] == "zh" else "[EN] "
            lines.append("%d. %s[%s](%s) (%s · %s)" % (
                i, tag, it["title"], it["url"], it["source"], it["time_str"]))
        lines.append("")
    title = "马刺 & 利物浦 每日新闻 (%s)" % today
    return title, "\n".join(lines)


HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>__TITLE__</title>
<style>
body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",Arial,sans-serif;max-width:720px;margin:0 auto;padding:16px;color:#222;background:#fafafa}
h1{font-size:20px;margin:8px 0 4px}
.date{color:#888;font-size:13px;margin-bottom:8px}
h2{font-size:17px;margin:24px 0 8px;padding-left:8px;border-left:4px solid #333}
ol{padding-left:22px;margin:0}
li{margin:10px 0;line-height:1.5}
a{color:#1a4b8c;text-decoration:none}
.meta{color:#999;font-size:12px;white-space:nowrap}
.en{display:inline-block;color:#fff;background:#999;border-radius:3px;font-size:10px;padding:0 4px;margin-right:4px;vertical-align:1px}
footer{color:#bbb;font-size:12px;margin-top:28px;text-align:center}
</style>
</head>
<body>
<h1>马刺 &amp; 利物浦 每日新闻</h1>
<div class="date">__DATE__ · 每队 10 条（中英混合）</div>
__SECTIONS__
<footer>由 fetch_news.py 自动生成</footer>
</body>
</html>
"""


def build_html(team_items, now):
    """生成手机友好的新闻汇总页（供 GitHub Pages 托管）。"""
    esc = html.escape
    sections = []
    for cfg, items in team_items:
        lis = []
        if not items:
            lis.append("<li>今日暂无新闻</li>")
        for it in items:
            tag = '<span class="en">EN</span>' if it["lang"] == "en" else ""
            lis.append(
                '<li>%s<a href="%s" target="_blank" rel="noopener">%s</a> '
                '<span class="meta">%s · %s</span></li>' % (
                    tag, esc(it["url"], quote=True), esc(it["title"]),
                    esc(it["source"]), esc(it["time_str"])))
        sections.append('<h2 style="border-color:%s">%s</h2>\n<ol>\n%s\n</ol>' % (
            cfg["color"], esc(cfg["zh_name"]), "\n".join(lis)))
    return (HTML_PAGE
            .replace("__TITLE__", esc("马刺 & 利物浦 每日新闻 %s" % now.strftime("%Y-%m-%d")))
            .replace("__DATE__", now.strftime("%Y-%m-%d"))
            .replace("__SECTIONS__", "\n".join(sections)))


def github_upload(gh_cfg, path, content_bytes, now):
    """用 GitHub Contents API 覆盖更新仓库中的文件（token 取自 gh CLI 登录态）。"""
    gh_bin = shutil.which("gh") or "/usr/local/bin/gh"
    token = subprocess.run([gh_bin, "auth", "token"], capture_output=True,
                           text=True, check=True).stdout.strip()
    repo = gh_cfg["repo"].strip()
    branch = (gh_cfg.get("branch") or "main").strip()
    api = "https://api.github.com/repos/%s/contents/%s" % (repo, path)
    headers = {**UA, "Authorization": "Bearer %s" % token,
               "Accept": "application/vnd.github+json"}

    def call(method, url, body=None):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            detail = e.read().decode("utf-8", "ignore")[:200]
            raise RuntimeError("GitHub API %s %s -> %s %s" % (method, url, e.code, detail))

    existing = call("GET", "%s?ref=%s" % (api, urllib.parse.quote(branch)))
    payload = {
        "message": "update news %s" % now.strftime("%Y-%m-%d %H:%M"),
        "content": base64.b64encode(content_bytes).decode("ascii"),
        "branch": branch,
    }
    if existing and existing.get("sha"):
        payload["sha"] = existing["sha"]
    return call("PUT", api, json.dumps(payload).encode("utf-8"))


# ---------- 推送: 自己的微信公众号（模板消息） ----------

def wechat_get_access_token(appid, appsecret):
    url = ("https://api.weixin.qq.com/cgi-bin/token?grant_type=client_credential"
           "&appid=%s&secret=%s" % (urllib.parse.quote(appid), urllib.parse.quote(appsecret)))
    resp = json.loads(http_get(url))
    if not resp.get("access_token"):
        raise RuntimeError("获取 access_token 失败: %s" % json.dumps(resp, ensure_ascii=False))
    return resp["access_token"]


def wechat_list_openids(appid, appsecret):
    """拉取公众号粉丝的 openid 列表，用于一次性获取自己的 openid。"""
    token = wechat_get_access_token(appid, appsecret)
    resp = json.loads(http_get(
        "https://api.weixin.qq.com/cgi-bin/user/get?access_token=%s" % token))
    openids = (resp.get("data") or {}).get("openid") or []
    return resp, openids


def send_wechat(wo, short_title, digest, time_str, url=None):
    """通过公众号（或接口测试号）模板消息推送给指定 openid。

    注意: 模板消息字段值约 20 字符就会被截断，长内容请走 url 跳转页。
    config 中 wechat_official 结构:
      appid / appsecret / openid / template_id
      fields: 语义 -> 模板变量名映射，如 {"title": "first", "content": "keyword1", "time": "keyword2"}
      url: 可选，消息点击跳转地址
    """
    token = wechat_get_access_token(wo["appid"].strip(), wo["appsecret"].strip())
    values = {"title": short_title, "content": digest, "time": time_str}
    data = {}
    for semantic, key in (wo.get("fields") or {}).items():
        key = (key or "").strip()
        if key and semantic in values:
            data[key] = {"value": values[semantic]}
    if not data:
        raise RuntimeError("config.json 中 wechat_official.fields 未配置")
    payload = {
        "touser": wo["openid"].strip(),
        "template_id": wo["template_id"].strip(),
        "data": data,
    }
    link = (url or wo.get("url") or "").strip()
    if link:
        payload["url"] = link
    return http_post_json(
        "https://api.weixin.qq.com/cgi-bin/message/template/send?access_token=%s" % token,
        payload)


def main():
    dry_run = "--dry-run" in sys.argv

    # 辅助模式: 用 appid/secret 拉取粉丝 openid 列表（一次性获取自己的 openid）
    if "--wechat-users" in sys.argv:
        if not CONFIG_FILE.exists():
            log("错误: 缺少配置文件 %s" % CONFIG_FILE)
            return 1
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        wo = cfg.get("wechat_official") or {}
        if not (wo.get("appid") and wo.get("appsecret")):
            log("错误: 请先在 config.json 的 wechat_official 中填写 appid 和 appsecret")
            return 1
        resp, openids = wechat_list_openids(wo["appid"].strip(), wo["appsecret"].strip())
        print("接口响应:", json.dumps(resp, ensure_ascii=False))
        for oid in openids:
            print("openid:", oid)
        return 0

    team_items = []
    for key, cfg in TEAMS.items():
        zh, en = [], []
        try:
            zh = fetch_zh(cfg["zh_page"], cfg["zh_keyword"])
        except Exception as e:  # noqa: BLE001 - 单个源失败不影响整体
            log("警告: 中文源抓取失败 (%s): %s" % (key, e))
        try:
            en = fetch_en(cfg["esn_api"])
        except Exception as e:  # noqa: BLE001
            log("警告: ESPN 源抓取失败 (%s): %s" % (key, e))
        picked = pick_mixed(zh, en)
        log("%s: 中文候选 %d 条, 英文候选 %d 条, 选取 %d 条" % (
            cfg["zh_name"], len(zh), len(en), len(picked)))
        team_items.append((cfg, picked))

    title, content = build_markdown(team_items)

    if dry_run:
        print("\n=== 标题 ===\n" + title)
        print("\n=== 正文 (markdown) ===\n" + content)
        return 0

    cfg = {}
    if CONFIG_FILE.exists():
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    wo = dict(cfg.get("wechat_official") or {})
    # GitHub Actions 环境: 凭证从 Secrets 注入的环境变量读取（仓库里不放 config.json）
    if all(os.environ.get(k) for k in ("WECHAT_APPID", "WECHAT_APPSECRET",
                                       "WECHAT_OPENID", "WECHAT_TEMPLATE_ID")):
        wo = {
            "appid": os.environ["WECHAT_APPID"],
            "appsecret": os.environ["WECHAT_APPSECRET"],
            "openid": os.environ["WECHAT_OPENID"],
            "template_id": os.environ["WECHAT_TEMPLATE_ID"],
            "fields": {"title": "first", "content": "keyword1", "time": "keyword2"},
        }
    sendkey = (cfg.get("serverchan_sendkey") or "").strip()
    token = (cfg.get("pushplus_token") or "").strip()
    now = datetime.now(TZ_CN)

    if all((wo.get(k) or "").strip() for k in ("appid", "appsecret", "openid", "template_id")):
        short_title = "马刺&利物浦每日新闻 %s" % now.strftime("%m-%d")
        counts = [len(items) for _, items in team_items]
        digest = "马刺%d条·利物浦%d条，点击查看全文" % (counts[0], counts[1])
        page_url = ""
        html_doc = build_html(team_items, now)
        gh_cfg = cfg.get("github_pages") or {}
        if os.environ.get("GITHUB_ACTIONS") == "true":
            # Actions 里直接写入工作区 index.html，由 workflow 的后续步骤提交推送
            Path("index.html").write_text(html_doc, encoding="utf-8")
            page_url = (os.environ.get("PAGE_URL") or
                        gh_cfg.get("page_url") or
                        "https://kopsteve.github.io/sports-daily-news/").strip()
            log("已生成 index.html，待 workflow 提交")
        elif gh_cfg.get("repo") and gh_cfg.get("page_url"):
            try:
                github_upload(gh_cfg, "index.html", html_doc.encode("utf-8"), now)
                page_url = gh_cfg["page_url"].strip()
                log("已更新 GitHub Pages 内容: %s" % page_url)
            except Exception as e:  # noqa: BLE001 - 页面失败不阻塞推送
                log("警告: GitHub Pages 上传失败: %s" % e)
        if page_url:
            page_url += "?d=" + now.strftime("%m%d%H")
        try:
            resp = send_wechat(wo, short_title, digest, now.strftime("%Y-%m-%d %H:%M"), url=page_url)
        except Exception as e:  # noqa: BLE001 - 推送失败明确记录
            log("错误: 公众号推送异常: %s" % e)
            return 1
        log("公众号模板消息响应: %s" % json.dumps(resp, ensure_ascii=False))
        if resp.get("errcode") != 0:
            log("错误: 推送失败")
            return 1
    elif sendkey:
        # Server酱 Turbo: 免费每天 5 条
        resp = http_post_form("https://sctapi.ftqq.com/%s.send" % sendkey, {
            "title": title,
            "desp": content,
        })
        log("Server酱 响应: %s" % json.dumps(resp, ensure_ascii=False))
        if resp.get("code") != 0:
            log("错误: 推送失败")
            return 1
    elif token:
        resp = http_post_json("https://www.pushplus.plus/send", {
            "token": token,
            "title": title,
            "content": content,
            "template": "markdown",
        })
        log("PushPlus 响应: %s" % json.dumps(resp, ensure_ascii=False))
        if resp.get("code") != 200:
            log("错误: 推送失败")
            return 1
    else:
        log("错误: config.json 中公众号、Server酱、PushPlus 均未配置完整")
        return 1

    log("推送成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
