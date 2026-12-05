#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
淘票票电影票监控通知脚本 (Playwright 手机端模拟, 与 APP 放票数据一致)

功能:
  - 通过 Playwright 手机端模拟访问淘票票 H5, 数据与 APP 端一致(网页端会少两天排片)
  - 监控指定电影院(MOViE MOViE, ID=73505)的目标电影(奥德赛)场次
  - 当目标日期(周六/周日, 由 TARGET_WEEKDAY 配置)有场次放出时, 通过微信(PushPlus)通知

原理(基于抓包确认的 H5 接口):
  1. 打开影院列表页 movie-cinemas.html?showid=xxx&date=<目标日>
     页面 JS 会调用 mtop.film.MtopCinemaAPI.getCinemaListInPage
     接口请求参数 data.showDate 决定查询日期:
       - date 参数在放票窗口内 -> showDate = 目标日的秒级时间戳
       - date 参数超出窗口/无效  -> showDate = 0 或回落为默认日期
     以此判定"目标日是否已放票"
  2. 放票后, 滚动加载全部分页, 查找 cinemaId == 73505
  3. 命中后打开场次页 showtimes.html?showid&cinemaId&date
     页面 JS 调用 mtop.film.MtopScheduleAPI.getNewCinemaSchedules
     取 showScheduleMap 中对应目标日期的场次明细(时间/影厅/价格)
  4. 通过 PushPlus 推送微信通知(同一目标日只通知一次)

使用方法:
  1. 安装依赖:  pip install requests playwright tzdata
  2. 安装浏览器: python -m playwright install chromium
  3. 修改下方 [配置区] 的参数
  4. 运行:      python monitor.py
  5. 测试:      python monitor.py --once
  6. 调试:      python monitor.py --debug --once
"""

import argparse
import json
import logging
import os
import random
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import requests

# 通知请求绕过系统代理(本地代理掉线时会导致 PushPlus 推送失败,
# 2026-10-28 17:59 开票通知就因此丢失, 教训)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

try:
    from zoneinfo import ZoneInfo
    SH_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    SH_TZ = None  # 回退: 使用本机时区(GMT+8 用户)


# ============================================================
#                        配置区
# ============================================================

# --- 淘票票配置 ---
CINEMA_ID = "73505"           # <-- 必填: 电影院ID (MOViE MOViE)
CINEMA_NAME = "MOViE MOViE"   # 电影院名称(仅用于通知显示)
MOVIE_NAME = "复仇者联盟5"     # 目标电影名称(通知显示用)
# 片名匹配关键词: 排片接口里按此子串匹配 showName 自动发现 showid
# (实际片名可能带副标题, 如"复仇者联盟5:毁灭日"; 留空则必须手动配 SHOWID)
MOVIE_NAME_KEYWORD = "复仇者联盟"
SHOWID = "1436069"            # 电影 showid (复仇者联盟5, 2026-12-04 已确认; 兜底用关键词匹配)
AUTO_DISCOVER_SHOWID = False  # 首页卡片发现(旧方案, H5 已限制; 关键词匹配优先)
CITY_NAME = "上海"             # 城市(需与电影院所在城市一致)

# 目标日期: 指定具体日期(YYYY-MM-DD, 支持 20 天以上的远期排片监控)
# 留空("")则按 TARGET_WEEKDAY 计算最近的目标星期
TARGET_DATE = "2026-12-19"
TARGET_WEEKDAY = 5            # 目标星期: 0=周一 ... 5=周六, 6=周日 (TARGET_DATE 设置时自动覆盖)

# 重点关注场次: 命中会发高亮强提醒
# 方式1: 精确时间列表(24小时制 HH:MM), 如 ["19:30"]
WATCH_TIMES = []
# 方式2: 时段范围 [开始, 结束), 场次开映时间落在区间内即算命中, 如 ["12:00", "18:00"] = 下午场
WATCH_TIME_RANGE = ["12:00", "18:00"]

# --- 监控配置 ---
CHECK_INTERVAL = 60           # 检查间隔(秒), 建议不少于30
# --- 密集模式(临近开票窗口用, 进程内复用会话, 30秒一轮) ---
FAST_INTERVAL = 30            # 密集模式检查间隔(秒)
MAX_SCROLL_PAGES = 30         # 影院列表最大滚动页数(每页10家)
PAGE_SIZE = 10                # 影院列表每页数量
REQUEST_TIMEOUT = 15          # 单次请求超时(秒)
MAX_RETRIES = 3               # 页面加载失败重试次数
RETRY_DELAY = 5               # 重试间隔(秒)
SAVE_DEBUG = False            # 是否保存原始响应用于调试

# --- 通知配置 ---
# 选择通知方式: "pushplus" / "wecom" / "serverchan"
NOTIFY_METHOD = "pushplus"

# 方式1: PushPlus (微信推送)
# 获取: 访问 pushplus.plus, 微信扫码登录, 获取Token
# 云端版: 强制从环境变量读取(GitHub Actions Secrets 注入), 仓库内不放明文 token
PUSHPLUS_TOKEN = os.environ.get("PUSHPLUS_TOKEN", "")

# 方式2: 企业微信群机器人
# 获取: 企业微信群 -> 右上角... -> 添加机器人 -> 复制Webhook地址
WECOM_WEBHOOK = ""           # 如: https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx

# 方式3: Server酱
# 获取: 访问 sct.ftqq.com, 微信扫码登录, 获取SendKey
SERVERCHAN_KEY = ""


# ============================================================
#                        日志配置
# ============================================================

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(SCRIPT_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
STATE_FILE = os.path.join(SCRIPT_DIR, "notified_dates.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(
            os.path.join(LOG_DIR, f'monitor_{datetime.now().strftime("%Y%m%d")}.log'),
            encoding="utf-8",
        ),
    ],
)
logger = logging.getLogger("monitor")

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
# 若指定了 TARGET_DATE, 星期以该日期为准(避免配置不一致)
if TARGET_DATE:
    try:
        TARGET_WEEKDAY = datetime.strptime(TARGET_DATE, "%Y-%m-%d").weekday()
    except ValueError:
        logger.warning(f"TARGET_DATE 格式错误: {TARGET_DATE}, 回退为 TARGET_WEEKDAY={TARGET_WEEKDAY}")
TARGET_DAY_NAME = WEEKDAY_NAMES[TARGET_WEEKDAY]  # 目标日中文名, 用于日志/通知文案

HOME_URL = "https://m.taopiaopiao.com/tickets/moviemain/pages/home/index.html"
MOVIE_CINEMAS_URL = "https://m.taopiaopiao.com/movies/movie-cinemas.html"
SHOWTIMES_URL = "https://m.taopiaopiao.com/movies/showtimes.html"


# ============================================================
#                        工具函数
# ============================================================


def _shanghai_ts(date_str: str) -> int:
    """日期(YYYY-MM-DD) -> 上海时区当天0点的秒级时间戳"""
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    if SH_TZ:
        return int(dt.replace(tzinfo=SH_TZ).timestamp())
    return int(time.mktime(dt.timetuple()))  # 本机时区(中国用户为GMT+8)


def _sec_to_date(sec: int) -> str:
    """秒级时间戳 -> 日期(YYYY-MM-DD, 上海时区)"""
    if SH_TZ:
        return datetime.fromtimestamp(sec, tz=SH_TZ).strftime("%Y-%m-%d")
    return datetime.fromtimestamp(sec).strftime("%Y-%m-%d")


def get_next_saturdays(count: int = 4) -> List[str]:
    """返回监控目标日期列表 (YYYY-MM-DD)

    - 配置了 TARGET_DATE: 以该日期为第一个目标日, 之后按周递增(支持远期排片监控)
    - 未配置: 计算最近的目标星期(今天若为目标日则从下周算起)
    """
    if TARGET_DATE:
        try:
            base = datetime.strptime(TARGET_DATE, "%Y-%m-%d")
        except ValueError:
            logger.warning(f"TARGET_DATE 解析失败: {TARGET_DATE}, 回退为按星期计算")
            base = None
        if base:
            return [(base + timedelta(days=i * 7)).strftime("%Y-%m-%d") for i in range(count)]

    saturdays = []
    today = datetime.now()
    days_ahead = (TARGET_WEEKDAY - today.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    for i in range(count):
        sat = today + timedelta(days=days_ahead + i * 7)
        saturdays.append(sat.strftime("%Y-%m-%d"))
    return saturdays


def _fmt_price(fen) -> str:
    """分 -> '¥xx.xx' 展示"""
    try:
        return f"¥{int(fen) / 100:g}"
    except (TypeError, ValueError):
        return str(fen) if fen else ""


def _parse_jsonp(body: str) -> dict:
    """解析 MTOP 的 JSONP 响应: mtopjsonp4({...}) -> dict"""
    m = re.search(r"mtopjsonp\d*\((.*)\)\s*$", body, re.DOTALL)
    if not m:
        m = re.search(r"\((.*)\)\s*$", body, re.DOTALL)
    return json.loads(m.group(1))


def _save_debug_file(name: str, content):
    """保存调试信息"""
    if not SAVE_DEBUG:
        return
    debug_dir = os.path.join(LOG_DIR, "debug")
    os.makedirs(debug_dir, exist_ok=True)
    path = os.path.join(debug_dir, f"{name}_{datetime.now():%H%M%S}.json")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(content, ensure_ascii=False, indent=2))
        logger.debug(f"调试文件已保存: {path}")
    except Exception:
        pass


def load_notified() -> set:
    """读取已通知过的目标日日期"""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def save_notified(dates: list):
    """保存已通知过的目标日日期"""
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(dates), f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"保存通知状态失败: {e}")


# ============================================================
#            Playwright 会话获取器 (持久会话 + API捕获)
# ============================================================


class SessionFetcher:
    """持久化的手机端模拟会话, 在页面内捕获 MTOP API 请求/响应

    关键: 复用同一个浏览器上下文(保留cookie/城市选择),
    通过监听页面发出的请求/响应拿到淘票票真实接口数据(与APP一致)。
    """

    API_CINEMA_LIST = "getcinemalistinpage"
    API_SCHEDULES = "getnewcinemaschedules"

    DEVICE = {
        "user_agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) "
            "Version/17.0 Mobile/15E148 Safari/604.1"
        ),
        "viewport": {"width": 390, "height": 844},
        "device_scale_factor": 3,
        "is_mobile": True,
        "has_touch": True,
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
    }

    STEALTH_JS = """
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh']});
        Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
        window.chrome = window.chrome || {runtime: {}};
    """

    CLICK_CITY_JS = """(city) => {
        const els = [...document.querySelectorAll('*')];
        const el = els.find(e => e.textContent.trim() === city && e.children.length === 0);
        if (el) { el.click(); return city; }
        return 'not-found';
    }"""

    def __init__(self):
        if not PLAYWRIGHT_AVAILABLE:
            raise RuntimeError(
                "未安装 Playwright, 请运行: pip install playwright && python -m playwright install chromium"
            )
        self._pw = None
        self._browser = None
        self._context = None
        self.page = None
        self._session_ready = False
        self.captures = {
            "cinema_requests": [],    # getCinemaListInPage 请求参数
            "cinema_responses": [],   # getCinemaListInPage 响应 (cinemas)
            "schedule_responses": [], # getNewCinemaSchedules 响应 (rv)
        }

    # ---- 生命周期 ----

    def start(self):
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )
        logger.info("Playwright 浏览器已启动 (手机端模拟)")

    def stop(self):
        try:
            if self._context:
                self._context.close()
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._context = None
        self.page = None
        self._browser = None
        self._pw = None
        self._session_ready = False
        logger.info("Playwright 浏览器已关闭")

    def reset_session(self):
        """销毁当前上下文(下次检查时重建会话)"""
        try:
            if self._context:
                self._context.close()
        except Exception:
            pass
        self._context = None
        self.page = None
        self._session_ready = False
        self.clear_captures()
        logger.info("浏览器会话已重置")

    # ---- 捕获 ----

    def clear_captures(self):
        for k in self.captures:
            self.captures[k] = []

    def _on_request(self, req):
        url = req.url
        if self.API_CINEMA_LIST not in url.lower():
            return
        try:
            qs = urllib.parse.parse_qs(url.split("?")[-1])
            d = (qs.get("data") or [""])[0]
            obj = json.loads(d)
            self.captures["cinema_requests"].append(
                {
                    "pageIndex": obj.get("pageIndex"),
                    "showDate": obj.get("showDate"),
                    "cityCode": obj.get("cityCode"),
                }
            )
            logger.debug(
                f"[影院列表请求] pageIndex={obj.get('pageIndex')} "
                f"showDate={obj.get('showDate')} cityCode={obj.get('cityCode')}"
            )
        except Exception:
            pass

    def _on_response(self, resp):
        url = resp.url.lower()
        try:
            if self.API_CINEMA_LIST in url:
                obj = _parse_jsonp(resp.text())
                rv = (obj.get("data") or {}).get("returnValue") or {}
                cinemas = rv.get("cinemas") or []
                self.captures["cinema_responses"].append({"cinemas": cinemas})
                logger.debug(f"[影院列表响应] 本页 {len(cinemas)} 家")
                _save_debug_file("cinema_list", rv)
            elif self.API_SCHEDULES in url:
                obj = _parse_jsonp(resp.text())
                rv = (obj.get("data") or {}).get("returnValue") or {}
                self.captures["schedule_responses"].append({"rv": rv})
                logger.debug("[场次响应] 已捕获 getNewCinemaSchedules")
                _save_debug_file("schedules", rv)
        except Exception:
            pass

    def _new_context(self):
        context = self._browser.new_context(**self.DEVICE)
        context.add_init_script(self.STEALTH_JS)
        page = context.new_page()
        page.on("request", self._on_request)
        page.on("response", self._on_response)
        return context, page

    # ---- 导航 ----

    def navigate(self, url: str, wait_ms: int = 6000) -> bool:
        """在当前页面导航到指定 URL, 失败自动重试"""
        for attempt in range(MAX_RETRIES):
            try:
                self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
                self.page.wait_for_timeout(wait_ms)
                return True
            except Exception as e:
                logger.warning(f"页面加载失败 (第{attempt + 1}/{MAX_RETRIES}次): {e}")
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY + random.uniform(0, 2))
        return False

    def ensure_session(self) -> bool:
        """确保会话可用: 启动浏览器(如未启动), 打开首页并选择城市(仅首次或重置后执行)"""
        if self._browser is None:
            try:
                self.start()
            except Exception as e:
                logger.error(f"浏览器启动失败: {e}")
                return False
        if self.page is None:
            self._context, self.page = self._new_context()
            self._session_ready = False
        if self._session_ready:
            return True

        try:
            self.page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
            self.page.wait_for_timeout(4000)
            clicked = self.page.evaluate(self.CLICK_CITY_JS, CITY_NAME)
            self.page.wait_for_timeout(5000)
            logger.info(f"会话建立完成 (选择城市: {clicked})")
            self._session_ready = True
            return True
        except Exception as e:
            logger.error(f"会话建立失败: {e}")
            self.reset_session()
            return False

    SEARCH_URLS = [
        "https://m.taopiaopiao.com/movies/search.html?keyword={kw}",
        "https://m.taopiaopiao.com/tickets/moviemain/pages/search/index.html?keyword={kw}",
    ]

    EXTRACT_SHOWID_JS = """() => {
        const html = document.documentElement.outerHTML;
        const pats = [/[?&]showid=(\\d+)/i, /"showId"\\s*:\\s*"?(\\d+)/i, /"showid"\\s*:\\s*"?(\\d+)/i];
        for (const p of pats) {
            const m = html.match(p);
            if (m) return m[1];
        }
        return '';
    }"""

    CLICK_MOVIE_JS = """(name) => {
        const els = [...document.querySelectorAll('*')];
        const exact = els.filter(e => (e.textContent || '').trim() === name && e.children.length === 0);
        if (exact.length) { exact[0].click(); return 'exact'; }
        const loose = els.filter(e => (e.textContent || '').includes(name) && e.children.length <= 1);
        if (loose.length) { loose[0].click(); return 'loose'; }
        return 'not-found';
    }"""

    def search_showid(self, keyword: str) -> str:
        """通过搜索页查找电影 showid; 找不到返回 "" """
        enc = urllib.parse.quote(keyword)
        for tpl in self.SEARCH_URLS:
            url = tpl.format(kw=enc)
            try:
                if not self.navigate(url, wait_ms=4000):
                    continue
                logger.info(f"搜索页尝试: {url[:80]} -> {self.page.url[:80]}")
                # 1) 直接从页面 HTML 提取 showid
                sid = self.page.evaluate(self.EXTRACT_SHOWID_JS)
                if sid:
                    logger.info(f"搜索页直接提取到 showid = {sid}")
                    return sid
                # 2) 点击结果里的电影卡片, 再从 URL/页面提取
                clicked = self.page.evaluate(self.CLICK_MOVIE_JS, keyword)
                logger.info(f"搜索结果点击: {clicked}")
                if clicked != "not-found":
                    self.page.wait_for_timeout(5000)
                    pages = self._context.pages if self._context else [self.page]
                    for pg in reversed(pages):
                        mm = re.search(r"[?&]showid=(\d+)", pg.url)
                        if mm:
                            logger.info(f"点击卡片后发现 showid = {mm.group(1)}")
                            return mm.group(1)
                    sid = self.page.evaluate(self.EXTRACT_SHOWID_JS)
                    if sid:
                        logger.info(f"点击后页面提取到 showid = {sid}")
                        return sid
            except Exception as e:
                logger.warning(f"搜索页异常({url[:50]}): {e}")
        return ""

    def discover_showid(self, movie_name: str, fallback: str) -> str:
        """发现目标电影的 showid: 先试首页卡片, 再退到搜索页"""
        try:
            if not self.ensure_session():
                return fallback
            self.page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
            self.page.wait_for_timeout(4000)
            clicked = self.page.evaluate(
                """(name) => {
                    const els = [...document.querySelectorAll('[aria-label]')];
                    const el = els.find(e => (e.getAttribute('aria-label') || '').includes(name));
                    if (el) { el.click(); return true; }
                    return false;
                }""",
                movie_name,
            )
            if not clicked:
                logger.warning(f"首页未找到《{movie_name}》卡片, 改用搜索页查找...")
                sid = self.search_showid(movie_name)
                if sid:
                    return sid
                logger.error(f"搜索也未找到《{movie_name}》, 请手动配置 SHOWID")
                return fallback
            self.page.wait_for_timeout(6000)

            # 可能在新标签页打开
            target_page = self.page
            if self._context and len(self._context.pages) > 1:
                target_page = self._context.pages[-1]
            m = re.search(r"[?&]showid=(\d+)", target_page.url)
            if m:
                sid = m.group(1)
                logger.info(f"自动发现 showid = {sid} (URL: {target_page.url[:100]})")
                if target_page is not self.page:
                    try:
                        target_page.close()
                    except Exception:
                        pass
                return sid
            logger.warning(f"点击卡片后未从 URL 提取到 showid ({target_page.url[:100]}), "
                           f"使用配置 showid={fallback}")
            return fallback
        except Exception as e:
            logger.warning(f"自动发现 showid 失败: {e}, 使用配置 showid={fallback}")
            return fallback


# ============================================================
#                       淘票票监控器
# ============================================================


class TaopiaopiaoMonitor:
    """淘票票场次监控器 (Playwright 手机模拟 + MTOP API 捕获)"""

    def __init__(
        self,
        cinema_id: str,
        movie_name: str,
        target_weekday: int,
        showid: str = SHOWID,
    ):
        self.cinema_id = cinema_id
        self.movie_name = movie_name
        self.target_weekday = target_weekday
        self.showid = showid
        self.fetcher = SessionFetcher()

    # ---- 单次检查 ----

    def check_target(self) -> dict:
        """检查目标影院在目标日是否放出目标影片场次(影院维度)

        走 showtimes.html?cinemaId=X&date=Y, 一次请求即可拿到该影院当天
        全部影片的排片(showScheduleMap), 再从目标 showid 的日期组里取场次。
        比"全城影院列表扫描"更适合艺术片/影展片(它们不一定出现在大众列表里)。

        返回 dict: {"status": "found"|"not_released"|"not_found"|"error", "date": ..., ...}
        """
        global SHOWID
        try:
            if not self.fetcher.ensure_session():
                return {"status": "error", "date": "", "reason": "会话建立失败"}

            target_date = get_next_saturdays(1)[0]
            url = f"{SHOWTIMES_URL}?cinemaId={self.cinema_id}&date={target_date}"
            self.fetcher.clear_captures()
            logger.info(f"目标{TARGET_DAY_NAME}: {target_date}, 查询 {CINEMA_NAME} 当日排片...")
            if not self.fetcher.navigate(url, wait_ms=7000):
                return {"status": "error", "date": target_date, "reason": "影院排片页加载失败"}

            caps = self.fetcher.captures["schedule_responses"]
            if not caps:
                logger.warning("未捕获到排片接口响应(页面可能异常)")
                return {"status": "error", "date": target_date, "reason": "未捕获排片接口"}

            target_ms = _shanghai_ts(target_date) * 1000
            found: List[Dict] = []
            for r in caps:
                rv = r.get("rv", {})
                ssm = rv.get("showScheduleMap") or {}
                # 确定目标 showid 列表: 显式配置 + 按片名关键词从 showVos 匹配(覆盖版本变体)
                sids: List[str] = []
                if SHOWID:
                    sids.append(str(SHOWID))
                keyword = MOVIE_NAME_KEYWORD or self.movie_name
                for sv in rv.get("showVos") or []:
                    name = sv.get("showName", "")
                    if keyword in name:
                        sid = str(sv.get("showId", ""))
                        if sid and sid not in sids:
                            sids.append(sid)
                new_sids = [s for s in sids if str(getattr(self, "showid", "")) != s]
                if sids and new_sids:
                    self.showid = sids[0]
                    if SHOWID not in sids:
                        SHOWID = sids[0]
                    logger.info(f"发现目标影片 showid: {sids} (关键词「{keyword}」)")
                if not sids:
                    continue
                for sid in sids:
                    for g in ssm.get(sid) or []:
                        gdate = int(g.get("date", 0))
                        if gdate == target_ms or _sec_to_date(gdate // 1000) == target_date:
                            found = self._shows_from_group(g, target_date)
                            if found:
                                break
                    if found:
                        break
                if found:
                    break

            if not found:
                logger.info(
                    f"{TARGET_DAY_NAME} {target_date} 《{self.movie_name}》在 "
                    f"{CINEMA_NAME} 暂无场次, 继续监控"
                )
                return {"status": "not_found", "date": target_date}

            hit = _match_watch_times(found)
            logger.info(
                f">>> 命中! {CINEMA_NAME} {target_date} 《{self.movie_name}》 "
                f"{len(found)} 场: {' | '.join(s['time'] for s in found)}"
                + (f"  ⭐ 目标场次 {hit}" if hit else "")
            )
            return {"status": "found", "date": target_date, "shows": found}
        except Exception as e:
            logger.error(f"检查异常: {e}", exc_info=True)
            self.fetcher.reset_session()
            return {"status": "error", "date": "", "reason": str(e)}

    def _scan_cinema_list(self, saturday: str) -> dict:
        """打开影院列表页(带目标日日期), 校验放票窗口, 滚动扫描找目标影院"""
        sid = self.showid
        url = (
            f"{MOVIE_CINEMAS_URL}?showid={sid}"
            f"&showname={urllib.parse.quote(self.movie_name)}&date={saturday}"
        )
        self.fetcher.clear_captures()
        logger.info(f"目标{TARGET_DAY_NAME}: {saturday}, 加载影院列表...")
        if not self.fetcher.navigate(url, wait_ms=6000):
            return {"status": "error", "date": saturday, "reason": "影院列表页加载失败"}

        reqs = self.fetcher.captures["cinema_requests"]
        if not reqs:
            logger.warning("未捕获到影院列表接口请求, 页面可能异常")
            return {"status": "error", "date": saturday, "reason": "未捕获到影院列表接口"}

        # 校验放票窗口: 接口 showDate 必须等于目标日
        try:
            sd = int(reqs[0].get("showDate") or 0)
        except (TypeError, ValueError):
            sd = 0
        if sd == 0:
            logger.info(f"{TARGET_DAY_NAME} {saturday} 尚未放票 (接口返回默认日期), 继续监控")
            return {"status": "not_released", "date": saturday}
        if _sec_to_date(sd) != saturday:
            logger.info(
                f"{TARGET_DAY_NAME} {saturday} 尚未放票 (接口当前日期: {_sec_to_date(sd)}), 继续监控"
            )
            return {"status": "not_released", "date": saturday}

        logger.info(f"{TARGET_DAY_NAME} {saturday} 已在放票窗口内, 滚动扫描全部影院分页...")

        # 滚动加载分页, 查找目标影院
        page = self.fetcher.page
        target = None
        reached_last_page = False
        for i in range(MAX_SCROLL_PAGES):
            resps = self.fetcher.captures["cinema_responses"]
            for r in resps:
                for c in r.get("cinemas", []):
                    if str(c.get("cinemaId", "")) == self.cinema_id:
                        target = c
                        break
                if target:
                    break
            if target:
                break
            # 已加载到最后一页(不足一页)则停止滚动
            if resps and any(len(r.get("cinemas", [])) < PAGE_SIZE for r in resps):
                reached_last_page = True
                break
            page.mouse.wheel(0, 3000)
            page.wait_for_timeout(1200)

        if target:
            logger.info(
                f">>> 命中! {target.get('cinemaName')} {TARGET_DAY_NAME}有场: "
                f"{target.get('scheduleCount')} 场, {target.get('showTimeStr')}, "
                f"最低 ¥{int(target.get('minPrice') or 0) / 100:g}"
            )
            return {"status": "found", "date": saturday, "cinema": target}

        resps = self.fetcher.captures["cinema_responses"]
        total = sum(len(r.get("cinemas", [])) for r in resps)
        if reached_last_page:
            logger.info(
                f"{TARGET_DAY_NAME} {saturday} 已扫描全部 {len(resps)} 页(共 {total} 家影院), "
                f"暂无《{self.movie_name}》在 {CINEMA_NAME} 的场次"
            )
        else:
            logger.info(
                f"{TARGET_DAY_NAME} {saturday} 已扫描 {len(resps)} 页, 仍未到底页, "
                f"请调大 MAX_SCROLL_PAGES 后重试"
            )
        return {"status": "not_found", "date": saturday}

    def _fetch_schedules(self, saturday: str) -> List[Dict]:
        """打开场次页, 从 getNewCinemaSchedules 提取目标日场次明细"""
        sid = self.showid
        target_ms = _shanghai_ts(saturday) * 1000
        url = (
            f"{SHOWTIMES_URL}?showid={sid}"
            f"&cinemaId={self.cinema_id}&date={saturday}"
        )
        self.fetcher.clear_captures()
        if not self.fetcher.navigate(url, wait_ms=7000):
            logger.warning("场次页加载失败")
            return []

        for r in self.fetcher.captures["schedule_responses"]:
            rv = r.get("rv", {})
            ssm = rv.get("showScheduleMap") or {}
            groups = ssm.get(sid) or []
            for g in groups:
                if int(g.get("date", 0)) == target_ms:
                    return self._shows_from_group(g, saturday)
            # 该影院可能有多个 showid(不同版本/场次), 全部日期组找目标日期
            for g in groups:
                if _sec_to_date(int(g.get("date", 0)) // 1000) == saturday:
                    return self._shows_from_group(g, saturday)

        logger.warning(f"场次接口返回中未找到{TARGET_DAY_NAME} {saturday} 的场次组")
        return []

    @staticmethod
    def _shows_from_group(group: dict, saturday: str) -> List[Dict]:
        """将某日期组的 scheduleVos 转换为展示用场次列表"""
        shows = []
        vos = group.get("scheduleVos") or []
        for v in sorted(vos, key=lambda x: str(x.get("showTime", ""))):
            t = v.get("showTime", "")
            hm = v.get("openTime", "")
            if len(t) >= 16:
                hm = t[11:16]
            shows.append(
                {
                    "date": saturday,
                    "time": hm,
                    "hall": v.get("hallName", ""),
                    "price": v.get("tradePrice", ""),     # 分
                    "ori_price": v.get("cinemaPrice", ""),  # 分
                    "version": v.get("showVersion", ""),
                    "sell_flag": v.get("sellFlag", "0"),
                }
            )
        return shows

    def close(self):
        self.fetcher.stop()


# ============================================================
#                   微信通知器
# ============================================================


class WeChatNotifier:
    """微信通知器 - PushPlus / 企业微信 / Server酱"""

    @staticmethod
    def send(message: str, title: str = None) -> bool:
        if not title:
            title = f"淘票票{TARGET_DAY_NAME}场次监控提醒"
        method = NOTIFY_METHOD.lower()
        if method == "pushplus":
            return WeChatNotifier._pushplus(message, title)
        elif method == "wecom":
            return WeChatNotifier._wecom(message)
        elif method == "serverchan":
            return WeChatNotifier._serverchan(message, title)
        logger.error(f"未知通知方式: {method}")
        return False

    @staticmethod
    def _pushplus(message: str, title: str) -> bool:
        if not PUSHPLUS_TOKEN:
            logger.error("未配置 PUSHPLUS_TOKEN")
            return False
        try:
            resp = requests.post(
                "http://www.pushplus.plus/send",
                json={
                    "token": PUSHPLUS_TOKEN,
                    "title": title,
                    "content": message,
                    "template": "txt",
                },
                timeout=10,
            )
            data = resp.json()
            if data.get("code") == 200:
                logger.info("PushPlus通知发送成功")
                return True
            logger.error(f"PushPlus通知失败: {data}")
            return False
        except Exception as e:
            logger.error(f"PushPlus通知异常: {e}")
            return False

    @staticmethod
    def _wecom(message: str) -> bool:
        if not WECOM_WEBHOOK:
            logger.error("未配置 WECOM_WEBHOOK")
            return False
        try:
            resp = requests.post(
                WECOM_WEBHOOK,
                json={"msgtype": "text", "text": {"content": message}},
                timeout=10,
            )
            data = resp.json()
            if data.get("errcode") == 0:
                logger.info("企业微信通知发送成功")
                return True
            logger.error(f"企业微信通知失败: {data}")
            return False
        except Exception as e:
            logger.error(f"企业微信通知异常: {e}")
            return False

    @staticmethod
    def _serverchan(message: str, title: str) -> bool:
        if not SERVERCHAN_KEY:
            logger.error("未配置 SERVERCHAN_KEY")
            return False
        try:
            resp = requests.post(
                f"https://sctapi.ftqq.com/{SERVERCHAN_KEY}.send",
                data={"title": title, "desp": message},
                timeout=10,
            )
            data = resp.json()
            if data.get("code") == 0:
                logger.info("Server酱通知发送成功")
                return True
            logger.error(f"Server酱通知失败: {data}")
            return False
        except Exception as e:
            logger.error(f"Server酱通知异常: {e}")
            return False


# ============================================================
#                   通知消息格式化
# ============================================================


def _is_watch_time(t: str) -> bool:
    """判断场次时间(HH:MM)是否命中重点关注配置(精确列表 或 时段范围)"""
    t = (t or "").strip()
    if not t:
        return False
    if t in WATCH_TIMES:
        return True
    if WATCH_TIME_RANGE and len(WATCH_TIME_RANGE) == 2:
        lo, hi = WATCH_TIME_RANGE
        return bool(lo <= t < hi)
    return False


def _match_watch_times(shows: list) -> list:
    """返回 shows 中命中重点关注配置的场次时间列表(去重)"""
    hits = []
    for s in shows:
        t = (s.get("time") or "").strip()
        if t and _is_watch_time(t) and t not in hits:
            hits.append(t)
    return hits


def format_notification(result: dict) -> str:
    """将检查结果格式化为微信通知文本"""
    saturday = result.get("date", "")
    shows = result.get("shows", [])
    try:
        dt = datetime.strptime(saturday, "%Y-%m-%d")
        wd = WEEKDAY_NAMES[dt.weekday()]
    except Exception:
        wd = ""

    hit_watch = _match_watch_times(shows)
    on_sale_shows = [s for s in shows if str(s.get("sell_flag", "0")) == "0"]
    on_sale_times = [(s.get("time") or "").strip() for s in on_sale_shows]
    hit_on_sale = [t for t in hit_watch if t in on_sale_times]

    lines = []
    if hit_on_sale:
        lines.append(f"🚨 目标场次 {'/'.join(hit_on_sale)} 已开售! 快去抢票!")
    elif hit_watch:
        lines.append(f"⏳ 目标场次 {'/'.join(hit_watch)} 已排片, 尚未开售")
    elif on_sale_shows:
        lines.append(f"🎬 淘票票{TARGET_DAY_NAME}场次已开售!")
    else:
        lines.append(f"📋 淘票票{TARGET_DAY_NAME}已排片(暂未开售)")
    lines.append(f"《{MOVIE_NAME}》 @ {CINEMA_NAME}")
    lines.append("")
    lines.append(
        f"📅 {saturday} ({wd}) · 共 {len(shows)} 场"
        f"(可购票 {len(on_sale_shows)} 场)"
    )

    prices = []  # 可售场次价格(元, 数值)
    for s in shows:
        t = s.get("time", "")
        hall = s.get("hall", "")
        price = _fmt_price(s.get("price", ""))
        ver = s.get("version", "")
        is_on_sale = str(s.get("sell_flag", "0")) == "0"
        sell = "  ✅可购票" if is_on_sale else "  ⏳待开售"
        if s.get("price") and is_on_sale:
            try:
                prices.append(int(s["price"]) / 100)
            except (TypeError, ValueError):
                pass
        parts = [t]
        if hall:
            parts.append(hall)
        if price:
            parts.append(price)
        if ver:
            parts.append(ver)
        is_watch = _is_watch_time(t)
        prefix = "⭐ " if is_watch else "🕐 "
        suffix = sell + ("  【重点关注】" if is_watch else "")
        lines.append(prefix + " | ".join(parts) + suffix)

    lines.append("")
    if prices:
        lines.append(f"💰 最低 ¥{min(prices):g}")
    sid_part = f"showid={SHOWID}&" if SHOWID else ""
    lines.append(
        f"🔗 {SHOWTIMES_URL}?{sid_part}cinemaId={CINEMA_ID}&date={saturday}"
    )
    lines.append(f"⏱ 通知时间 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    return "\n".join(lines)


# ============================================================
#                        主程序
# ============================================================


def validate_config() -> bool:
    if not CINEMA_ID:
        logger.error("请配置 CINEMA_ID (电影院ID)")
        return False
    if NOTIFY_METHOD == "pushplus" and not PUSHPLUS_TOKEN:
        logger.error("请配置 PUSHPLUS_TOKEN")
        return False
    if NOTIFY_METHOD == "wecom" and not WECOM_WEBHOOK:
        logger.error("请配置 WECOM_WEBHOOK")
        return False
    if NOTIFY_METHOD == "serverchan" and not SERVERCHAN_KEY:
        logger.error("请配置 SERVERCHAN_KEY")
        return False
    return True


def run_monitor(once: bool = False, interval: int = CHECK_INTERVAL,
                showid_override: Optional[str] = None, fast: bool = False,
                fast_rounds: int = 8):
    """fast=True: 密集模式, 进程内复用会话每30秒一轮, 命中推送后退出.

    用于 GitHub Actions: cron 每5分钟触发一次 job, 每次 job 内密集跑
    fast_rounds 轮(默认8轮 × 30秒 = 4分钟), 把 30 秒粒度覆盖到整个窗口.
    """
    global SHOWID
    if not validate_config():
        return

    logger.info("=" * 50)
    logger.info("        淘票票电影票监控通知脚本")
    logger.info("=" * 50)
    logger.info(f"  电影院: {CINEMA_NAME} (ID: {CINEMA_ID})")
    logger.info(f"  电影:   《{MOVIE_NAME}》")
    target_desc = get_next_saturdays(1)[0]
    logger.info(f"  目标日: {target_desc} ({WEEKDAY_NAMES[datetime.strptime(target_desc, '%Y-%m-%d').weekday()]})")
    if WATCH_TIMES:
        logger.info(f"  重点场次: {'/'.join(WATCH_TIMES)} (命中发强提醒)")
    if WATCH_TIME_RANGE and len(WATCH_TIME_RANGE) == 2:
        logger.info(f"  重点时段: {WATCH_TIME_RANGE[0]}–{WATCH_TIME_RANGE[1]} (命中发强提醒)")
    if not SHOWID:
        logger.info(f"  showid:  未配置, 将按关键词「{MOVIE_NAME_KEYWORD}」自动发现")
    if fast:
        interval = FAST_INTERVAL
        logger.info(f"  ⚡ 密集模式: 每 {interval} 秒一轮, 最多 {fast_rounds} 轮, 命中即退出")
    else:
        logger.info(f"  间隔:   {interval}秒")
    logger.info(f"  数据源: Playwright 手机端(与APP放票一致)")
    logger.info(f"  通知:   {NOTIFY_METHOD}")
    logger.info("=" * 50)

    monitor = TaopiaopiaoMonitor(CINEMA_ID, MOVIE_NAME, TARGET_WEEKDAY)

    # 自动发现 showid (尽力而为)
    showid = showid_override or SHOWID
    if not showid_override and AUTO_DISCOVER_SHOWID:
        showid = monitor.fetcher.discover_showid(MOVIE_NAME, SHOWID)
    monitor.showid = showid
    SHOWID = showid  # 同步全局, 通知里的链接要用
    logger.info(f"使用 showid: {showid}")

    notified = load_notified()
    if notified:
        logger.info(f"已通知过的日期: {sorted(notified)}")

    check_count = 0
    try:
        while True:
            check_count += 1
            logger.info(f"--- 第 {check_count} 次检查 ---")
            try:
                result = monitor.check_target()
                status = result.get("status", "error")
                date_str = result.get("date", "")

                if status == "found":
                    shows = result.get("shows", [])
                    # 把场次分成两类: 已开售(sellFlag=0) / 已排片待开售
                    on_sale = [s for s in shows if str(s.get("sell_flag", "0")) == "0"]
                    on_sale_times = [(s.get("time") or "").strip() for s in on_sale]
                    # 目标场次是否已开售
                    hit_on_sale = [t for t in WATCH_TIMES if t in on_sale_times]
                    # 目标场次是否存在(不论是否可售)
                    all_times = [(s.get("time") or "").strip() for s in shows]
                    hit_scheduled = [t for t in WATCH_TIMES if t in all_times]

                    # 去重键区分状态: 开票(onsale) / 排片待售(scheduled)
                    if hit_on_sale:
                        keys = [f"{date_str}@{t}:onsale" for t in hit_on_sale]
                    elif hit_scheduled:
                        keys = [f"{date_str}@{t}:scheduled" for t in hit_scheduled]
                    elif on_sale:
                        keys = [f"{date_str}:onsale"]
                    else:
                        keys = [f"{date_str}:scheduled"]

                    pending = [k for k in keys if k not in notified]
                    if not pending:
                        logger.info(f"{TARGET_DAY_NAME} {date_str} 状态无变化(已通知过), 继续监控")
                    else:
                        if hit_on_sale:
                            title = f"🚨 {MOVIE_NAME} {date_str} {'/'.join(hit_on_sale)} 已开售! 快抢!"
                            logger.info(f"！！！ 目标场次【已开售】! {date_str} {hit_on_sale} — 立刻抢票!")
                        elif hit_scheduled:
                            title = f"⏳ {MOVIE_NAME} {date_str} {'/'.join(hit_scheduled)} 已排片待开售"
                            logger.info(f"目标场次【已排片但未开售】: {date_str} {hit_scheduled}, 继续等待开票")
                        elif on_sale:
                            title = None
                            logger.info(f"{TARGET_DAY_NAME} {date_str} 有可售场次 {on_sale_times}")
                        else:
                            title = None
                            logger.info(f"{TARGET_DAY_NAME} {date_str} 已排片但均不可售")

                        message = format_notification(result)
                        logger.info("\n" + message)
                        if WeChatNotifier.send(message, title=title):
                            notified.update(keys)
                            save_notified(sorted(notified))
                            logger.info(f"已记录通知状态: {keys}")
                            # 密集模式: 目标已推送成功, 立即结束(票已到手/任务完成)
                            if fast and (hit_on_sale or hit_scheduled):
                                logger.info("⚡ 密集模式: 目标场次已通知, 本轮任务完成, 退出")
                                break
                        else:
                            logger.error("通知发送失败, 将在下次检查时重试")
                elif status == "not_released":
                    logger.info(f"{TARGET_DAY_NAME} {date_str} 尚未放票, 继续监控")
                elif status == "not_found":
                    logger.info(f"{TARGET_DAY_NAME} {date_str} 暂无 {CINEMA_NAME} 场次, 继续监控")
                else:
                    logger.error(f"检查失败: {result.get('reason')}")
            except KeyboardInterrupt:
                raise
            except Exception as e:
                logger.error(f"监控异常: {e}", exc_info=True)

            if once:
                logger.info("--once 模式: 只检查一次, 退出")
                break

            if fast and check_count >= fast_rounds:
                logger.info(f"⚡ 密集模式: 已完成 {fast_rounds} 轮, 本轮 job 结束")
                break

            logger.info(f"等待 {interval} 秒后再次检查...")
            try:
                time.sleep(interval)
            except KeyboardInterrupt:
                raise
    except KeyboardInterrupt:
        logger.info("用户中断, 退出监控")
    finally:
        monitor.close()


def main():
    parser = argparse.ArgumentParser(description="淘票票电影票监控通知脚本")
    parser.add_argument("--once", action="store_true", help="只检查一次并退出(测试用)")
    parser.add_argument("--debug", action="store_true", help="打印调试日志并保存原始响应")
    parser.add_argument("--interval", type=int, default=None, help="覆盖检查间隔(秒)")
    parser.add_argument("--showid", default=None, help="指定电影 showid (跳过自动发现)")
    parser.add_argument("--fast", action="store_true", help="密集模式: 复用会话每30秒查一轮, 命中退出(Actions用)")
    parser.add_argument("--fast-rounds", type=int, default=8, help="密集模式最多检查轮数(默认8轮≈4分钟)")
    args = parser.parse_args()

    if args.debug:
        global SAVE_DEBUG
        SAVE_DEBUG = True
        logger.setLevel(logging.DEBUG)

    if not PLAYWRIGHT_AVAILABLE:
        print()
        print("[WARNING] 未检测到 Playwright, 无法运行!")
        print("  安装方法: pip install playwright")
        print("           python -m playwright install chromium")
        print()
        return

    run_monitor(
        once=args.once,
        interval=args.interval or CHECK_INTERVAL,
        showid_override=args.showid,
        fast=args.fast,
        fast_rounds=args.fast_rounds,
    )


if __name__ == "__main__":
    main()
